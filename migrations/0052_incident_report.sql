-- The report of a serious incident (homelab#4664, chunk 1 of homelab#4630; decision 8qv6mmcs).
-- When a run closes its `incident` item at P0 or P1, or with data at risk, the board tells the
-- operator what was done and what is left: one urgent `session` item, and one post in the page's
-- room. It is information and asks nothing. One report, at the close: the page's own post in the
-- room stands as the start.

-- ---- The report's key ----

-- As in 0030, and so may a `session` item with no ticket under the report's key,
-- `alert:<ref>:report:<the incident item's ID>`.
ALTER TABLE items
    DROP CONSTRAINT items_holds_false_on_operator_issue,
    ADD CONSTRAINT items_holds_false_on_operator_issue CHECK (
        holds
        OR (
            assignee = 'operator'
            AND (
                subject_type IS NOT DISTINCT FROM 'issue'
                OR COALESCE(
                    subject_type = 'finding'
                    AND subject_ref = key
                    AND (
                        (
                            kind IN ('decision', 'session')
                            AND key ~ '^alert:[0-9a-f]{16}:[1-9][0-9]{0,5}$'
                        )
                        OR (
                            kind = 'session'
                            AND key ~ '^alert:[0-9a-f]{16}:report:[a-hjkmnp-z2-9]{8}$'
                        )
                    ),
                    false
                )
            )
        )
    );

-- And such a key is the board's alone, whatever the item says it holds. An item is closed once,
-- so nothing is ever open under the key when the board writes the report: without this, an item
-- a run had written under it would refuse that run's close.
ALTER TABLE items
    ADD CONSTRAINT items_report_key_is_the_board_s CHECK (
        key !~ '^alert:[0-9a-f]{16}:report:' OR created_by = 'process:board'
    );

-- ---- The post ----

ALTER TABLE matrix_outbox
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed
        CHECK (kind IN ('page', 'repeat', 'folded', 'resolved', 'run', 'report'));

-- As in 0037, and a report is passed over with a run's close when the resolve looks for the
-- group's last notification: a second resolve in a row after a report still gets no post, and
-- the resolve of a page that was folded goes to the incident's room.
CREATE OR REPLACE FUNCTION matrix_post(key text, kind text) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    page public.items%ROWTYPE;
    room public.items%ROWTYPE;
    last_post public.matrix_outbox%ROWTYPE;
    named text;
    said text;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager' THEN
        RAISE EXCEPTION 'only the Alertmanager hook posts a notification'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF matrix_post.kind IS NULL
       OR matrix_post.kind NOT IN ('page', 'repeat', 'folded', 'resolved') THEN
        RAISE EXCEPTION 'a notification is a page, a repeat, folded or resolved, not %', kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT public.matrix_on() THEN
        RETURN false;
    END IF;
    -- The group's newest item: the open one, when there is one.
    SELECT * INTO page
        FROM public.items AS i
        WHERE i.key = matrix_post.key AND i.subject_type = 'alert'
        ORDER BY i.closed_at IS NULL DESC, i.created_at DESC, i.id
        LIMIT 1;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    room := page;
    named := public.matrix_group_name(page.key, page.fields);
    IF matrix_post.kind = 'resolved' THEN
        SELECT * INTO last_post
            FROM public.matrix_outbox AS o
            WHERE o.about = matrix_post.key AND o.kind NOT IN ('run', 'report')
            ORDER BY o.id DESC
            LIMIT 1;
        IF NOT FOUND OR last_post.kind = 'resolved' THEN
            RETURN false;
        END IF;
        PERFORM public.matrix_queue(
            last_post.room_key, named, page.key, 'resolved',
            format('Resolved: %s', named)
        );
        RETURN true;
    ELSIF matrix_post.kind = 'folded' THEN
        SELECT i.* INTO room
            FROM public.alert_folds AS f
            JOIN public.items AS i ON i.id = f.into_id
            WHERE f.key = matrix_post.key;
        IF NOT FOUND THEN
            RETURN false;
        END IF;
        said := format(
            'Fired again: %s. It is folded into this incident, item %s.', named, room.id
        );
    ELSIF matrix_post.kind = 'repeat' THEN
        said := format('Alertmanager notified again: %s is still firing. Item %s.', named, page.id);
    ELSE
        said := concat_ws(
            E'\n',
            format('Page: %s', named),
            'Severity: ' || (page.fields #>> '{alert,labels,severity}'),
            format('Item %s (%s)', page.id, page.kind)
        );
    END IF;
    PERFORM public.matrix_queue(
        room.key, public.matrix_group_name(room.key, room.fields), page.key, matrix_post.kind, said
    );
    RETURN true;
END
$$;

-- The report's post, in the room the page has: like a run's close, it opens none. It never costs
-- the run its close or the operator the item: whatever fails here is a warning, and no post.
CREATE FUNCTION matrix_queue_report(page_key text, page_fields jsonb, said text) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
BEGIN
    IF NOT public.matrix_on()
       OR NOT EXISTS (SELECT FROM public.matrix_rooms AS r WHERE r.key = page_key) THEN
        RETURN;
    END IF;
    PERFORM public.matrix_queue(
        page_key, public.matrix_group_name(page_key, page_fields), page_key, 'report', said
    );
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'the report on page % has no post in its room: %', page_key, SQLERRM;
END
$$;

REVOKE ALL ON FUNCTION matrix_queue_report(text, jsonb, text) FROM PUBLIC;

-- ---- The report ----

-- A text cut to `longest` characters, which says that it was cut.
CREATE FUNCTION board_cut(said text, longest integer) RETURNS text
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN char_length(said) <= longest THEN said
        ELSE left(said, longest - 3) || '...'
    END
$$;

REVOKE ALL ON FUNCTION board_cut(text, integer) FROM PUBLIC;

-- The item is held by the person in `board.operator`, or by the board without one, as 0051's
-- are. Its summary has the run's own; the post has names and IDs only, as every post does. Both
-- texts are cut to what their row takes (kinds.py: Prose and CommandText; 0036).
CREATE FUNCTION items_write_incident_report() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    holder text := current_setting('board.operator', true);
    report_key text := format('%s:report:%s', NEW.key, NEW.id);
    -- Names, and nothing that is not one.
    graded text := substring(NEW.result ->> 'severity' FROM '^P[0-3]$');
    how text := COALESCE(substring(NEW.result ->> 'outcome' FROM '^[a-z][a-z-]{0,39}$'), 'done');
    at_risk boolean := COALESCE(NEW.result -> 'data_at_risk' = 'true'::jsonb, false);
    headline text;
    wrote text;
    report_id text;
BEGIN
    IF NOT at_risk AND COALESCE(graded NOT IN ('P0', 'P1'), true) THEN
        RETURN NULL;
    END IF;
    IF holder IS NULL OR holder !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        holder := 'process:board';
    END IF;
    headline := concat_ws(
        ', ', graded, CASE WHEN at_risk THEN 'data at risk' END, format('closed as %s', how)
    );
    SELECT string_agg(format('item %s (%s)', i.id, i.kind), ', ' ORDER BY i.created_at, i.id)
        INTO wrote
        FROM public.items AS i
        WHERE i.created_by = NEW.closed_by;

    LOOP
        INSERT INTO public.items (
            id, assignee, subject_type, subject_ref, key, kind, holds, fields,
            claimed_by, urgent, created_by
        ) VALUES (
            public.board_new_item_id(),
            'operator',
            'finding',
            report_key,
            report_key,
            'session',
            false,
            jsonb_build_object(
                'kind', 'session',
                'ticket', NULL,
                'summary', public.board_cut(
                    concat_ws(
                        ' ', format('Incident report: %s.', headline), NEW.result ->> 'summary'
                    ),
                    500
                ),
                'prompt', public.board_cut(
                    format(
                        'Go through an incident''s report with me: item %s, %s. It is information '
                        'and needs no answer. Read the item with get_item: its timeline says what '
                        'was done. %s',
                        NEW.id,
                        headline,
                        COALESCE(
                            'What is left is in the items the run wrote: ' || wrote || '.',
                            'The run wrote no items.'
                        )
                    ),
                    2000
                )
            ),
            holder,
            true,
            'process:board'
        )
            ON CONFLICT (id) DO NOTHING
            RETURNING id INTO report_id;
        -- The ID was taken: another one.
        EXIT WHEN FOUND;
    END LOOP;

    PERFORM public.matrix_queue_report(
        NEW.key,
        NEW.fields,
        public.board_cut(
            concat_ws(
                E'\n',
                format('Incident report: %s. Item %s.', headline, report_id),
                'The run wrote ' || wrote || '.'
            ),
            4000
        )
    );
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_write_incident_report() FROM PUBLIC;

-- A run's close, and no other: a folded page's item and one whose group resolved close as
-- superseded, and a claim that is released or runs out closes nothing. The name puts it after
-- `items_close_ends_claim` (0008), whose close the room is told of first (0037).
CREATE TRIGGER items_incident_close_writes_report
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.kind = 'incident'
        AND NEW.resolution = 'done'
        AND NEW.closed_by ~ '^run:'
    )
    EXECUTE FUNCTION items_write_incident_report();
