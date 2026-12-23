-- What the incident rooms are told (homelab#4063, chunk 18 of homelab#3696): a page, its
-- later notifications, its resolve, and each run's close on its item. Each is a row in the
-- outbox of 0036, written in the transaction of what it reports.
--
-- Nothing is queued unless the server says that Matrix is configured: the store sets
-- `board.matrix` to `on` in each transaction then, as it sets `board.actor`.
--
-- A post is the board's own text, and points at the evidence: the group's alertname,
-- namespace and severity as its item names them, item and run IDs, and the names of an
-- outcome, a reason or a kind. Never a run's summary, a note, an annotation or a reply.

-- ---- Queueing ----

CREATE FUNCTION matrix_on() RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT COALESCE(current_setting('board.matrix', true) = 'on', false)
$$;

-- An alert group in a line: `WidgetPressHot (widgets)`, or its key when its alerts share no
-- alertname.
CREATE FUNCTION matrix_group_name(key text, fields jsonb) RETURNS text
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT left(
        COALESCE(fields #>> '{alert,labels,alertname}', key)
            || COALESCE(' (' || (fields #>> '{alert,labels,namespace}') || ')', ''),
        255
    )
$$;

-- One post to the room of `room_key`, which it opens when there is none. The lock holds the
-- other writers of that room off until this transaction ends, so its posts commit in the
-- order of their IDs. Every caller takes it last, after its locks on the items.
CREATE FUNCTION matrix_queue(
    room_key text, room_name text, about text, kind text, body text
) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_queue:' || room_key, 0));
    INSERT INTO public.matrix_rooms AS r (key, name)
        VALUES (room_key, room_name)
        ON CONFLICT DO NOTHING;
    INSERT INTO public.matrix_outbox (room_key, about, kind, body)
        VALUES (matrix_queue.room_key, matrix_queue.about, matrix_queue.kind, matrix_queue.body);
END
$$;

REVOKE ALL ON FUNCTION matrix_on() FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_group_name(text, jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_queue(text, text, text, text, text) FROM PUBLIC;

-- ---- The hook's posts ----

-- What the Alertmanager hook did with a notification for the group under `key`:
--   `page`      it wrote the group's item;
--   `repeat`    the group fired again while its item is open;
--   `folded`    the group fired again, and is folded into an open incident: the post goes to
--               that incident's room;
--   `resolved`  the group resolved: the post goes where the group's last firing went, however
--               long ago its item closed. A group no post told of firing gets none, and
--               neither does a second resolve in a row.
-- Returns whether it queued a post.
--
-- It waits two seconds for a lock at most, so it can't hold the hook up.
CREATE FUNCTION matrix_post(key text, kind text) RETURNS boolean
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
            WHERE o.about = matrix_post.key AND o.kind <> 'run'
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

REVOKE ALL ON FUNCTION matrix_post(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_post(text, text) TO board_process;

-- ---- A run's close ----

-- A claim on a page's item ended: how, with the outcome (and an incident's severity), and the
-- items the run wrote, each with its kind and the issue or PR it is about. Only in a room the
-- page has: a run's close opens none.
--
-- The post never costs the run its close: whatever fails here is a warning, and no post.
CREATE FUNCTION claims_post_close() RETURNS trigger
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
        format('Run %s %s. Item %s.%s', NEW.run, how, page.id, COALESCE(wrote, ''))
    );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'run % ended without a post to its page''s room: %', NEW.run, SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION claims_post_close() FROM PUBLIC;

CREATE TRIGGER claims_post_close
    AFTER UPDATE ON claims
    FOR EACH ROW
    WHEN (OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL)
    EXECUTE FUNCTION claims_post_close();
