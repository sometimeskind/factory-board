-- The factory's stops in the Operations room (homelab#4902, chunk 4 of homelab#4820): a pause
-- and its resume, a usage gate, and a start limit that holds for long, each with its end.
--
-- Each post is queued by a trigger, in the transaction of what it tells, so each is queued once
-- and by whatever route it came. None is queued unless the server says that the Operations room
-- is configured: the store sets `board.operations` to `on` in each transaction then, as it sets
-- `board.matrix`.
--
-- A post never costs the board what it tells of: whatever fails here is a warning, and no post.

-- ---- The outbox takes them ----

-- These posts go to no alert group's room. They share one key, so they go out in order, and a
-- page never waits behind one of them.
ALTER TABLE matrix_rooms
    DROP CONSTRAINT matrix_rooms_key_format,
    ADD CONSTRAINT matrix_rooms_key_format CHECK (
        key IN ('space:incidents', 'room:operations') OR key ~ '^alert:[0-9a-f]{16}$'
    );

ALTER TABLE matrix_outbox
    DROP CONSTRAINT matrix_outbox_about_format,
    ADD CONSTRAINT matrix_outbox_about_format CHECK (
        about ~ '^(alert:[0-9a-f]{16}|room:operations)$'
    ),
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed CHECK (
        kind IN (
            'page', 'repeat', 'folded', 'resolved', 'run', 'report', 'postmortem',
            'pause', 'resume', 'usage-gate', 'start-limit', 'gate-open'
        )
    ),
    DROP CONSTRAINT matrix_outbox_event_kind_allowed,
    ADD CONSTRAINT matrix_outbox_event_kind_allowed CHECK (
        event_kind IN (
            'incident-start', 'incident-update', 'incident-close', 'incident-postmortem',
            'pause', 'resume', 'gate', 'gate-open'
        )
    ),
    -- Whose pause a `pause` tells of.
    ADD COLUMN cause text
        CONSTRAINT matrix_outbox_cause_allowed
            CHECK (cause IN ('tripwire', 'incident', 'operator')),
    ADD CONSTRAINT matrix_outbox_cause_on_a_pause
        CHECK ((cause IS NOT NULL) = (event_kind = 'pause')),
    -- The post whose thread this one belongs in, when that is no page.
    ADD COLUMN head bigint
        CONSTRAINT matrix_outbox_head_fkey REFERENCES matrix_outbox (id);

CREATE INDEX matrix_outbox_gates ON matrix_outbox (id) WHERE kind IN ('usage-gate', 'start-limit');

-- For the sender, as 0058's columns are.
GRANT SELECT (cause, head) ON matrix_outbox TO board_process;

-- ---- Taking a post ----

-- As in 0036, and a post for the Operations room is taken only by a sender that has one
-- (`operations`). Without it the sender would make a room for the key. Such a post is still given
-- up a day after it was queued. A server from before this migration names no `operations`.
DROP FUNCTION matrix_take(integer);
CREATE FUNCTION matrix_take(lease_seconds integer, operations boolean DEFAULT false)
    RETURNS TABLE (
        post bigint, attempt integer, room_key text, room_name text, room_id text,
        txn_id text, body text, remade text[]
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    moment timestamptz;
    taken bigint;
BEGIN
    PERFORM public.matrix_sender_only();
    IF lease_seconds IS NULL OR lease_seconds NOT BETWEEN 1 AND 3600 THEN
        RAISE EXCEPTION 'a lease is 1 to 3600 seconds' USING ERRCODE = 'check_violation';
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_take', 0));
    -- After the lock: now() is when the transaction began.
    moment := clock_timestamp();
    IF EXISTS (
        SELECT FROM public.matrix_outbox AS o
        WHERE o.sent_at IS NULL AND o.gave_up_at IS NULL AND o.leased_until > moment
    ) THEN
        RETURN;
    END IF;
    UPDATE public.matrix_outbox AS o
        SET gave_up_at = moment,
            leased_until = NULL,
            last_error = COALESCE(o.last_error, 'expired')
        WHERE o.sent_at IS NULL
          AND o.gave_up_at IS NULL
          AND o.created_at <= moment - interval '24 hours';
    SELECT o.id INTO taken
        FROM public.matrix_outbox AS o
        WHERE o.sent_at IS NULL
          AND o.gave_up_at IS NULL
          AND o.next_attempt_at <= moment
          AND (matrix_take.operations OR o.room_key <> 'room:operations')
          AND NOT EXISTS (
              SELECT FROM public.matrix_outbox AS before
              WHERE before.room_key = o.room_key
                AND before.id < o.id
                AND before.sent_at IS NULL
                AND before.gave_up_at IS NULL
          )
        ORDER BY o.next_attempt_at, o.id
        LIMIT 1
        FOR UPDATE SKIP LOCKED;
    IF taken IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
        UPDATE public.matrix_outbox AS o
            SET attempts = o.attempts + 1,
                leased_until = moment + make_interval(secs => lease_seconds)
            FROM public.matrix_rooms AS r
            WHERE o.id = taken AND r.key = o.room_key
            RETURNING o.id, o.attempts, o.room_key, r.name, r.room_id, o.txn_id, o.body,
                      o.remade;
END
$$;

REVOKE ALL ON FUNCTION matrix_take(integer, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_take(integer, boolean) TO board_process;

-- ---- Queueing ----

CREATE FUNCTION matrix_operations_on() RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT COALESCE(current_setting('board.operations', true) = 'on', false)
$$;

-- One post for the Operations room that is about no page. The lock is matrix_queue's (0058), so
-- the posts commit in the order of their IDs.
CREATE FUNCTION matrix_queue_stop(
    kind text, event_kind text, body text, item text DEFAULT NULL, cause text DEFAULT NULL,
    head bigint DEFAULT NULL
) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_queue:room:operations', 0));
    INSERT INTO public.matrix_rooms (key, name)
        VALUES ('room:operations', 'Operations')
        ON CONFLICT DO NOTHING;
    INSERT INTO public.matrix_outbox (
        room_key, about, kind, event_kind, body, page_item, cause, head
    ) VALUES (
        'room:operations', 'room:operations', matrix_queue_stop.kind,
        matrix_queue_stop.event_kind, matrix_queue_stop.body, matrix_queue_stop.item,
        matrix_queue_stop.cause, matrix_queue_stop.head
    );
END
$$;

-- A time as the posts give it.
CREATE FUNCTION matrix_utc(moment timestamptz) RETURNS text
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT to_char(moment AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI') || ' UTC'
$$;

REVOKE ALL ON FUNCTION matrix_operations_on() FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_queue_stop(text, text, text, text, text, bigint) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_utc(timestamptz) FROM PUBLIC;

-- ---- The pause ----

-- A pause was set, taken over from an incident by the operator or the reconciler (0048), or
-- lifted, by whichever function. An incident that joins a pause changes none of its reason, and is
-- not told.
CREATE FUNCTION pause_post() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    first_one jsonb;
BEGIN
    IF NOT public.matrix_operations_on() THEN
        RETURN NULL;
    END IF;
    IF TG_OP = 'DELETE' THEN
        PERFORM public.matrix_queue_stop(
            'resume', 'resume',
            format(
                'Factory resumed by %s. It was paused since %s.',
                CASE
                    WHEN actor ~ '^human:' THEN 'the operator'
                    WHEN actor = 'process:reconciler' THEN 'the reconciler'
                    ELSE 'the board'
                END,
                public.matrix_utc(OLD.paused_at)
            )
        );
        RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF NEW.paused_by = OLD.paused_by THEN
            RETURN NULL;
        END IF;
    END IF;
    -- Only an incident's pause has one (0048).
    first_one := NEW.incidents -> 0;
    PERFORM public.matrix_queue_stop(
        'pause', 'pause',
        format(
            'Factory paused %s: %s',
            CASE
                WHEN NEW.paused_by ~ '^human:' THEN 'by the operator'
                WHEN NEW.paused_by ~ '^run:' THEN 'for an incident'
                ELSE 'by the reconciler'
            END,
            NEW.reason
        ) || CASE
            WHEN first_one IS NOT NULL THEN format(
                E'\nItem %s blames the merge %s#%s.',
                first_one ->> 'incident', first_one ->> 'repo', first_one ->> 'number'
            )
            ELSE ''
        END || CASE
            WHEN TG_OP = 'UPDATE' THEN E'\nIt takes the place of the incident''s pause.'
            ELSE ''
        END,
        item => first_one ->> 'incident',
        cause => CASE
            WHEN NEW.paused_by ~ '^human:' THEN 'operator'
            WHEN NEW.paused_by ~ '^run:' THEN 'incident'
            ELSE 'tripwire'
        END
    );
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'a change of the pause has no post in the Operations room: %', SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION pause_post() FROM PUBLIC;

CREATE TRIGGER pause_post
    AFTER INSERT OR UPDATE OR DELETE ON pause
    FOR EACH ROW
    EXECUTE FUNCTION pause_post();

-- ---- The gates ----

-- The stretches that are posted and have not ended: a gate's post with no claim since it was
-- queued. A claim is a run's start, and a pass that reports no gate is none. `starting` is a run
-- to leave out, whose claim is being made. A post that was given up told nobody, so its stretch
-- counts as not posted.
CREATE FUNCTION matrix_open_gates(starting text DEFAULT NULL)
    RETURNS TABLE (post bigint, stretch text)
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT o.id, o.kind
        FROM public.matrix_outbox AS o
        WHERE o.kind IN ('usage-gate', 'start-limit')
          AND o.gave_up_at IS NULL
          AND NOT EXISTS (
              SELECT FROM public.claims AS c
              WHERE c.claimed_at >= o.created_at AND c.run IS DISTINCT FROM starting
          )
        ORDER BY o.id
$$;

REVOKE ALL ON FUNCTION matrix_open_gates(text) FROM PUBLIC;

-- The dispatcher reported a pass (0025). The three usage gates are one stretch, whichever of them
-- holds, and are told at once; the start limit is a stretch of its own, told once it has held for
-- 15 minutes. No other gate is told. The gates' names are the dispatcher's.
--
-- Which window closed a usage gate is not in the status, so each window with a reset time is
-- given.
CREATE FUNCTION tick_status_post_gate() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    holding text;
    said text;
BEGIN
    IF NOT public.matrix_operations_on() THEN
        RETURN NULL;
    END IF;
    holding := CASE
        WHEN NEW.gate IN ('usage-share', 'own-share', 'usage-backoff') THEN 'usage-gate'
        WHEN NEW.gate = 'start-limit' AND NEW.pass_at >= NEW.gate_since + interval '15 minutes'
            THEN 'start-limit'
    END;
    IF holding IS NULL
       OR EXISTS (SELECT FROM public.matrix_open_gates() AS g WHERE g.stretch = holding) THEN
        RETURN NULL;
    END IF;
    IF holding = 'start-limit' THEN
        said := format(
            'Start limit: no run starts. The gate %s has held since %s.',
            NEW.gate, public.matrix_utc(NEW.gate_since)
        );
    ELSE
        SELECT format('Usage stop: no run starts. The gate %s holds.', NEW.gate)
               || COALESCE(string_agg(
                   format(
                       E'\n%s window: %s points, resets %s.',
                       w.named,
                       trim_scale(round((w.reading ->> 'points')::numeric, 1)),
                       public.matrix_utc((w.reading ->> 'resets_at')::timestamptz)
                   ),
                   '' ORDER BY w.place
               ), '') INTO said
            FROM (
                VALUES
                    (1, '5-hour', NEW.snapshot #> '{usage,w5}'),
                    (2, 'Weekly', NEW.snapshot #> '{usage,w7}')
            ) AS w (place, named, reading)
            WHERE (w.reading ->> 'resets_at') IS NOT NULL;
    END IF;
    PERFORM public.matrix_queue_stop(holding, 'gate', said);
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'the gate % has no post in the Operations room: %', NEW.gate, SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION tick_status_post_gate() FROM PUBLIC;

CREATE TRIGGER tick_status_post_gate
    AFTER INSERT OR UPDATE ON tick_status
    FOR EACH ROW
    EXECUTE FUNCTION tick_status_post_gate();

-- A run started: each posted stretch ends, and its thread says so.
CREATE FUNCTION claims_post_gate_open() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    ended bigint;
BEGIN
    IF NOT public.matrix_operations_on() THEN
        RETURN NULL;
    END IF;
    FOR ended IN SELECT g.post FROM public.matrix_open_gates(NEW.run) AS g LOOP
        PERFORM public.matrix_queue_stop(
            'gate-open', 'gate-open', format('Running again: run %s started.', NEW.run),
            head => ended
        );
    END LOOP;
    RETURN NULL;
EXCEPTION WHEN OTHERS THEN
    RAISE WARNING 'run % started without a post in the Operations room: %', NEW.run, SQLERRM;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION claims_post_gate_open() FROM PUBLIC;

CREATE TRIGGER claims_post_gate_open
    AFTER INSERT ON claims
    FOR EACH ROW
    EXECUTE FUNCTION claims_post_gate_open();
