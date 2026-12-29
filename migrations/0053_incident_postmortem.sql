-- The postmortem stage's kind (homelab#4700, chunk 2 of homelab#4569). When a run closes its
-- `incident` item, the board writes one `postmortem` item that names it, for a run that looks
-- back at the incident and files an issue. When that run closes its item, the incident's room
-- gets the issue's link.
--
-- A run's insert policy (`items_insert_no_run_stage_item`) stays as it is: no run inserts a
-- `postmortem` item. The board writes it, as the owner.

-- ---- The kind, and what it is about ----

-- The lists of 0044, with `postmortem` added. A stage's item has the stage as its kind
-- (items_kind_fits_assignee), which holds for this one unchanged.
ALTER TABLE items
    DROP CONSTRAINT items_assignee_allowed,
    ADD CONSTRAINT items_assignee_allowed CHECK (assignee IN (
        'operator',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan', 'approver', 'postmortem'
    )),
    DROP CONSTRAINT items_kind_allowed,
    ADD CONSTRAINT items_kind_allowed CHECK (kind IN (
        'pr-approve', 'pr-merge', 'terraform-apply', 'kubectl', 'music-tool',
        'decision', 'session', 'manual',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan', 'approver', 'postmortem'
    )),
    -- `Postmortem` (factory_board/kinds.py): the incident item's ID, and nothing else. It has no
    -- subject: about the alert, it would be taken for the page's own item. COALESCE, so a
    -- missing value fails the check instead of passing it as null.
    ADD CONSTRAINT items_postmortem_on_incident CHECK (
        kind <> 'postmortem'
        OR COALESCE(
            subject_type IS NULL
            AND fields - 'incident' = '{"kind": "postmortem"}'::jsonb
            AND jsonb_typeof(fields -> 'incident') = 'string'
            AND fields ->> 'incident' ~ '^[a-hjkmnp-z2-9]{8}$'
            AND key = 'postmortem:' || (fields ->> 'incident'),
            false
        )
    ),
    -- Such a key is the board's alone: an item open under it would stand in the way of the
    -- incident's.
    ADD CONSTRAINT items_postmortem_key_is_the_board_s CHECK (
        key !~ '^postmortem:[a-hjkmnp-z2-9]{8}$' OR created_by = 'process:board'
    );

-- At most one per incident, open or closed (items_open_key covers the open ones only).
CREATE UNIQUE INDEX items_postmortem_once ON items (key) WHERE kind = 'postmortem';

-- ---- The queue ----

-- As in 0031, with a `postmortem` item last: it looks back, and nothing waits on it.
CREATE OR REPLACE VIEW claimable WITH (security_invoker = true) AS
    SELECT i.id,
           CASE
               WHEN i.urgent OR i.kind = 'incident' THEN 1
               ELSE CASE i.kind
                   WHEN 'health' THEN 2
                   WHEN 'digest' THEN 3
                   WHEN 'review' THEN 4
                   WHEN 'deploy-check' THEN 5
                   WHEN 'assess' THEN 6
                   WHEN 'plan' THEN 7
                   WHEN 'work' THEN 8
                   WHEN 'retro' THEN 9
                   WHEN 'postmortem' THEN 10
               END
           END AS rank
    FROM items AS i
    WHERE i.closed_at IS NULL
      AND i.assignee NOT IN ('operator', 'merge')
      AND i.claimed_by IS NULL
      AND (i.not_before IS NULL OR i.not_before <= now())
      AND NOT EXISTS (
          SELECT FROM item_after AS a
          JOIN items AS before ON before.id = a.after_id
          WHERE a.item_id = i.id AND before.closed_at IS NULL
      );

-- ---- The incident's `postmortem` item ----

-- Held by nobody, due now and not urgent, whatever the page was. It never costs the run its
-- close: whatever fails here is a warning, and no item.
CREATE FUNCTION items_write_postmortem() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    new_id text;
BEGIN
    LOOP
        new_id := public.board_new_item_id();
        EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
    END LOOP;
    INSERT INTO public.items (id, assignee, kind, fields, key, urgent, created_by)
        VALUES (
            new_id,
            'postmortem',
            'postmortem',
            jsonb_build_object('kind', 'postmortem', 'incident', NEW.id),
            'postmortem:' || NEW.id,
            false,
            'process:board'
        );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'incident item % closed without a postmortem item: %', NEW.id, SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_write_postmortem() FROM PUBLIC;

-- A run's close, whatever its outcome, and no other, as in 0052: a folded page's item and one
-- whose group resolved close as superseded, and a claim that is released or runs out closes
-- nothing.
CREATE TRIGGER items_incident_close_writes_postmortem
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.kind = 'incident'
        AND NEW.resolution = 'done'
        AND NEW.closed_by ~ '^run:'
    )
    EXECUTE FUNCTION items_write_postmortem();

-- ---- The post ----

ALTER TABLE matrix_outbox
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed CHECK (
        kind IN ('page', 'repeat', 'folded', 'resolved', 'run', 'report', 'postmortem')
    );

-- As in 0052, and a postmortem's post is passed over too when the resolve looks for the group's
-- last notification: it may come days after the page, and is none.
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
            WHERE o.about = matrix_post.key AND o.kind NOT IN ('run', 'report', 'postmortem')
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

-- The link of the issue the run filed, built here from the result's repository and number
-- (`PostmortemResult`), in the room of the incident's page. Only in a room the page has: this
-- opens none. It never costs the run its close or its result: whatever fails here is a warning,
-- and no post.
CREATE FUNCTION items_post_postmortem() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    page public.items%ROWTYPE;
    -- As `Repo` and `Number` (factory_board/kinds.py), and nothing that is not one.
    filed_in text := substring(
        NEW.result #>> '{issue,repo}'
        FROM '^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'
    );
    filed_as text := substring(NEW.result #>> '{issue,number}' FROM '^[1-9][0-9]{0,9}$');
BEGIN
    IF NOT public.matrix_on() OR filed_in IS NULL OR filed_as IS NULL THEN
        RETURN NULL;
    END IF;
    SELECT * INTO page
        FROM public.items AS i
        WHERE i.id = NEW.fields ->> 'incident' AND i.kind = 'incident';
    IF NOT FOUND OR NOT EXISTS (SELECT FROM public.matrix_rooms AS r WHERE r.key = page.key) THEN
        RETURN NULL;
    END IF;
    -- The link comes last, so nothing after it is taken for a part of it.
    PERFORM public.matrix_queue(
        page.key, public.matrix_group_name(page.key, page.fields), page.key, 'postmortem',
        format(
            'Postmortem of item %s: https://github.com/%s/issues/%s', page.id, filed_in, filed_as
        )
    );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'postmortem item % closed without a post to its page''s room: %',
        NEW.id, SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_post_postmortem() FROM PUBLIC;

CREATE TRIGGER items_postmortem_close_posts_issue
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.kind = 'postmortem'
        AND NEW.resolution = 'done'
        AND NEW.closed_by ~ '^run:'
    )
    EXECUTE FUNCTION items_post_postmortem();
