-- What the one Operations room needs of the outbox (homelab#4822, chunk 2 of homelab#4820):
-- which page a post belongs to, what it tells the room, and the event a sent post became. With
-- them the sender (factory_board/rooms.py) puts a page in the room's main timeline and what
-- follows it in the page's thread.
--
-- Whether posts go to that room or to a room per group is the server's setting, read when a
-- post is sent: what is queued, and when, is as it was.

ALTER TABLE matrix_outbox
    -- The item of the page whose thread the post belongs in: the page's own, or the incident's
    -- for a firing folded into it. Null on a post queued before this migration.
    ADD COLUMN page_item text
        CONSTRAINT matrix_outbox_page_item_format CHECK (page_item ~ '^[a-hjkmnp-z2-9]{8}$'),
    -- What the post tells the Operations room. A post queued before this migration is an update.
    ADD COLUMN event_kind text NOT NULL DEFAULT 'incident-update'
        CONSTRAINT matrix_outbox_event_kind_allowed CHECK (
            event_kind IN (
                'incident-start', 'incident-update', 'incident-close', 'incident-postmortem'
            )
        ),
    -- Synapse's ID for the message, and the room it is in, once it is sent.
    ADD COLUMN event_id text
        CONSTRAINT matrix_outbox_event_id_word CHECK (event_id ~ '^[^[:space:]]{1,255}$'),
    ADD COLUMN event_room text
        CONSTRAINT matrix_outbox_event_room_word CHECK (event_room ~ '^[^[:space:]]{1,255}$');

CREATE INDEX matrix_outbox_page ON matrix_outbox (page_item) WHERE kind = 'page';

-- For the sender, as 0036's columns are: IDs and names, and still not the text.
GRANT SELECT (page_item, event_kind, event_id, event_room) ON matrix_outbox TO board_process;

-- ---- A sent post's event ----

-- As in 0036, and it keeps the event. Both are left out by a server from before this migration.
DROP FUNCTION matrix_sent(bigint, integer);
CREATE FUNCTION matrix_sent(
    post bigint, attempt integer, event_id text DEFAULT NULL, event_room text DEFAULT NULL
) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.matrix_sender_only();
    UPDATE public.matrix_outbox AS o
        SET sent_at = clock_timestamp(),
            leased_until = NULL,
            event_id = matrix_sent.event_id,
            event_room = matrix_sent.event_room
        WHERE o.id = matrix_sent.post
          AND o.attempts = matrix_sent.attempt
          AND o.sent_at IS NULL
          AND o.gave_up_at IS NULL;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION matrix_sent(bigint, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_sent(bigint, integer, text, text) TO board_process;

-- ---- Queueing ----

-- As in 0037, with the page's item and the event's kind. Its four callers are replaced below.
DROP FUNCTION matrix_queue(text, text, text, text, text);
CREATE FUNCTION matrix_queue(
    room_key text, room_name text, about text, kind text, body text, page_item text,
    event_kind text
) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_queue:' || room_key, 0));
    INSERT INTO public.matrix_rooms AS r (key, name)
        VALUES (room_key, room_name)
        ON CONFLICT DO NOTHING;
    INSERT INTO public.matrix_outbox (room_key, about, kind, body, page_item, event_kind)
        VALUES (
            matrix_queue.room_key, matrix_queue.about, matrix_queue.kind, matrix_queue.body,
            matrix_queue.page_item, matrix_queue.event_kind
        );
END
$$;

REVOKE ALL ON FUNCTION matrix_queue(text, text, text, text, text, text, text) FROM PUBLIC;

-- As in 0053. A folded firing belongs to its incident's page, and a resolve to the page the
-- group's last firing belonged to.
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
            format('Resolved: %s', named),
            last_post.page_item, 'incident-update'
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
        room.key, public.matrix_group_name(room.key, room.fields), page.key, matrix_post.kind, said,
        room.id,
        CASE WHEN matrix_post.kind = 'page' THEN 'incident-start' ELSE 'incident-update' END
    );
    RETURN true;
END
$$;

-- As in 0037. A claim that ended with its item's close tells of the close; one that was released
-- or ran out leaves the page open, and is an update.
CREATE OR REPLACE FUNCTION claims_post_close() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    page public.items%ROWTYPE;
    how text;
    wrote text;
BEGIN
    IF NOT public.matrix_on() THEN
        RETURN NULL;
    END IF;
    SELECT * INTO page
        FROM public.items AS i
        WHERE i.id = NEW.item_id
          AND i.kind IN ('assess', 'incident')
          AND i.subject_type = 'alert'
          AND i.key ~ '^alert:[0-9a-f]{16}$';
    IF NOT FOUND OR NOT EXISTS (SELECT FROM public.matrix_rooms AS r WHERE r.key = page.key) THEN
        RETURN NULL;
    END IF;
    how := CASE
        WHEN NEW.ending = 'released' THEN
            format('gave the page back to the queue: %s', NEW.reason)
        WHEN NEW.ending = 'expired' THEN 'ran out of time'
        WHEN page.resolution = 'done' THEN
            -- Names, and nothing that is not one.
            concat_ws(', ',
                'closed its item' || COALESCE(
                    ': ' || substring(page.result ->> 'outcome' FROM '^[a-z][a-z-]{0,39}$'), ''),
                substring(page.result ->> 'severity' FROM '^P[0-3]$'))
        ELSE format('ended: the item was closed as %s', page.resolution)
    END;
    SELECT string_agg(format(
               E'\nIt wrote item %s (%s%s)', w.id, w.kind,
               CASE
                   WHEN w.subject_type IN ('issue', 'pr') THEN
                       format(', %s %s#%s', w.subject_type, w.subject_repo, w.subject_ref)
                   ELSE ''
               END
           ), '' ORDER BY w.created_at, w.id) INTO wrote
        FROM (
            SELECT i.* FROM public.items AS i
            WHERE i.created_by = 'run:' || NEW.run
            ORDER BY i.created_at, i.id
            LIMIT 20
        ) AS w;
    PERFORM public.matrix_queue(
        page.key, public.matrix_group_name(page.key, page.fields), page.key, 'run',
        format('Run %s %s. Item %s.%s', NEW.run, how, page.id, COALESCE(wrote, '')),
        page.id,
        CASE
            WHEN NEW.ending IN ('released', 'expired') THEN 'incident-update'
            ELSE 'incident-close'
        END
    );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'run % ended without a post to its page''s room: %', NEW.run, SQLERRM;
    RETURN NULL;
END
$$;

-- As in 0052. The incident item whose close writes the report is the group's newest: no other
-- opened under its key while it was open, and this runs in its close.
CREATE OR REPLACE FUNCTION matrix_queue_report(page_key text, page_fields jsonb, said text)
    RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    page_id text;
BEGIN
    IF NOT public.matrix_on()
       OR NOT EXISTS (SELECT FROM public.matrix_rooms AS r WHERE r.key = page_key) THEN
        RETURN;
    END IF;
    SELECT i.id INTO page_id
        FROM public.items AS i
        WHERE i.key = page_key AND i.subject_type = 'alert'
        ORDER BY i.created_at DESC, i.id
        LIMIT 1;
    PERFORM public.matrix_queue(
        page_key, public.matrix_group_name(page_key, page_fields), page_key, 'report', said,
        page_id, 'incident-update'
    );
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'the report on page % has no post in its room: %', page_key, SQLERRM;
END
$$;

-- As in 0053.
CREATE OR REPLACE FUNCTION items_post_postmortem() RETURNS trigger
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
        ),
        page.id, 'incident-postmortem'
    );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'postmortem item % closed without a post to its page''s room: %',
        NEW.id, SQLERRM;
    RETURN NULL;
END
$$;
