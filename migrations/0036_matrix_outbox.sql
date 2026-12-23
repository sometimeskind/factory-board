-- The incident rooms and their outbox (homelab#4063, chunk 18 of homelab#3696): what the
-- board owes Matrix, kept here so that Matrix being down, slow or refusing costs a post a
-- delay and nothing else. One process delivers it (factory_board/rooms.py), as
-- `process:matrix`. Nothing queues a post yet: 0037 does.

-- ---- The rooms ----

-- One row per room the board has or is to have: an alert group's, under the group's key, and
-- the Space that lists them. `room_id` is null until Synapse has made the room, and again
-- once it no longer serves it. The row, not the room, is what makes a group's room its only
-- one: the key is the primary key.
CREATE TABLE matrix_rooms (
    key text PRIMARY KEY
        CONSTRAINT matrix_rooms_key_format
            CHECK (key = 'space:incidents' OR key ~ '^alert:[0-9a-f]{16}$'),
    -- What the room is called when it is made.
    name text NOT NULL
        CONSTRAINT matrix_rooms_name_line
            CHECK (char_length(name) BETWEEN 1 AND 255 AND name !~ '[[:cntrl:]]'),
    -- Room version 12 and later has no server name in the ID.
    room_id text
        CONSTRAINT matrix_rooms_room_id_format CHECK (room_id ~ '^![^[:space:]]{1,254}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT matrix_rooms_room_id_once UNIQUE (room_id)
);

INSERT INTO matrix_rooms (key, name) VALUES ('space:incidents', 'Incidents');

-- ---- The outbox ----

-- One row per post, sent in the order of the IDs within a room. It is kept after it is sent.
CREATE TABLE matrix_outbox (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    room_key text NOT NULL REFERENCES matrix_rooms (key),
    -- The alert group the post is about: the room's own, or one folded into its incident.
    about text NOT NULL
        CONSTRAINT matrix_outbox_about_format CHECK (about ~ '^alert:[0-9a-f]{16}$'),
    kind text NOT NULL
        CONSTRAINT matrix_outbox_kind_allowed
            CHECK (kind IN ('page', 'repeat', 'folded', 'resolved', 'run')),
    body text NOT NULL
        CONSTRAINT matrix_outbox_body_length CHECK (char_length(body) BETWEEN 1 AND 4000),
    -- Matrix's transaction ID: the same on every try, so Synapse takes a retry for the same
    -- message. Random and not the row's ID, which a restored database would use again.
    txn_id text NOT NULL DEFAULT gen_random_uuid()::text,
    created_at timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    -- While a try is going on. A process that dies in one leaves it to run out.
    leased_until timestamptz,
    -- Why the last try failed: Synapse's error code, or a short name of the board's.
    last_error text
        CONSTRAINT matrix_outbox_last_error_code CHECK (last_error ~ '^[A-Za-z0-9_-]{1,64}$'),
    -- The rooms that were made again for this post: each at most once.
    remade text[] NOT NULL DEFAULT '{}',
    sent_at timestamptz,
    -- A day after it was queued, unsent: it is not tried again.
    gave_up_at timestamptz,
    CONSTRAINT matrix_outbox_one_end CHECK (sent_at IS NULL OR gave_up_at IS NULL)
);

CREATE INDEX matrix_outbox_open ON matrix_outbox (room_key, id)
    WHERE sent_at IS NULL AND gave_up_at IS NULL;
CREATE INDEX matrix_outbox_about ON matrix_outbox (about, id);

-- ---- Who may do what ----

-- No tier writes either table: the functions below run as the owner and check their caller
-- themselves. The process tier reads the rooms, and the outbox without the posts' text, as
-- the sender and for the metrics only.
ALTER TABLE matrix_rooms ENABLE ROW LEVEL SECURITY;
ALTER TABLE matrix_rooms FORCE ROW LEVEL SECURITY;
ALTER TABLE matrix_outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE matrix_outbox FORCE ROW LEVEL SECURITY;

CREATE POLICY matrix_rooms_owner ON matrix_rooms
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);
CREATE POLICY matrix_outbox_owner ON matrix_outbox
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

GRANT SELECT (key, room_id) ON matrix_rooms TO board_process;
CREATE POLICY matrix_rooms_select ON matrix_rooms
    FOR SELECT TO board_process
    USING (current_setting('board.actor', true) = 'process:matrix');
GRANT SELECT (id, room_key, kind, created_at, attempts, last_error, sent_at, gave_up_at)
    ON matrix_outbox TO board_process;
CREATE POLICY matrix_outbox_select ON matrix_outbox
    FOR SELECT TO board_process
    USING (current_setting('board.actor', true) IN ('process:matrix', 'process:metrics'));

CREATE FUNCTION matrix_sender_only() RETURNS void
    LANGUAGE plpgsql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:matrix' THEN
        RAISE EXCEPTION 'only the Matrix sender works the outbox'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
END
$$;

REVOKE ALL ON FUNCTION matrix_sender_only() FROM PUBLIC;

-- ---- The sender's steps ----

-- The next post to try, leased for `lease_seconds`, or no row. The oldest unsent post of a
-- room holds the later ones back, so a room reads in order.
--
-- One post is out at a time, over every sender there is: while a lease runs this returns no
-- row. That is what keeps two processes (a rollout's old and new pod) from making one room,
-- or the Space, twice. The advisory lock makes two takes at once see each other's lease.
--
-- A post queued a day ago is given up here, before it is tried again.
CREATE FUNCTION matrix_take(lease_seconds integer)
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

-- The three marks name the try they are about, and change nothing (they return false) when it
-- is not the post's last one: its lease ran out and another try has begun.

CREATE FUNCTION matrix_sent(post bigint, attempt integer) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.matrix_sender_only();
    UPDATE public.matrix_outbox AS o
        SET sent_at = clock_timestamp(), leased_until = NULL
        WHERE o.id = matrix_sent.post
          AND o.attempts = matrix_sent.attempt
          AND o.sent_at IS NULL
          AND o.gave_up_at IS NULL;
    RETURN FOUND;
END
$$;

-- The next try is 30 seconds after the first, then twice as long each time, to 30 minutes;
-- later when Synapse asked for longer (`wait_seconds`), to the same 30 minutes.
CREATE FUNCTION matrix_failed(
    post bigint, attempt integer, error text, wait_seconds double precision
) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.matrix_sender_only();
    UPDATE public.matrix_outbox AS o
        SET leased_until = NULL,
            last_error = matrix_failed.error,
            next_attempt_at = clock_timestamp() + make_interval(secs => LEAST(
                GREATEST(30 * 2 ^ LEAST(o.attempts - 1, 10), COALESCE(wait_seconds, 0)), 1800
            ))
        WHERE o.id = matrix_failed.post
          AND o.attempts = matrix_failed.attempt
          AND o.sent_at IS NULL
          AND o.gave_up_at IS NULL;
    RETURN FOUND;
END
$$;

-- Synapse made the room, or the board found it again. Recorded before anything is posted.
CREATE FUNCTION matrix_room_made(key text, room_id text) RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.matrix_sender_only();
    UPDATE public.matrix_rooms AS r
        SET room_id = matrix_room_made.room_id
        WHERE r.key = matrix_room_made.key AND r.room_id IS NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION '% has a room already, or is no key of one', key
            USING ERRCODE = 'check_violation';
    END IF;
END
$$;

-- Synapse no longer serves the room (it was purged, or the bot was put out of it): the board
-- forgets it, and makes the key a new one. At most once per post and key, so a server that
-- refuses everything is not filled with rooms. Returns whether it was forgotten.
CREATE FUNCTION matrix_room_gone(post bigint, attempt integer, key text, room_id text)
    RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.matrix_sender_only();
    UPDATE public.matrix_outbox AS o
        SET remade = o.remade || matrix_room_gone.key
        WHERE o.id = matrix_room_gone.post
          AND o.attempts = matrix_room_gone.attempt
          AND o.sent_at IS NULL
          AND o.gave_up_at IS NULL
          AND matrix_room_gone.key <> ALL (o.remade);
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    UPDATE public.matrix_rooms AS r
        SET room_id = NULL
        WHERE r.key = matrix_room_gone.key AND r.room_id = matrix_room_gone.room_id;
    RETURN true;
END
$$;

REVOKE ALL ON FUNCTION matrix_take(integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_sent(bigint, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_failed(bigint, integer, text, double precision) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_room_made(text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION matrix_room_gone(bigint, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_take(integer) TO board_process;
GRANT EXECUTE ON FUNCTION matrix_sent(bigint, integer) TO board_process;
GRANT EXECUTE ON FUNCTION matrix_failed(bigint, integer, text, double precision) TO board_process;
GRANT EXECUTE ON FUNCTION matrix_room_made(text, text) TO board_process;
GRANT EXECUTE ON FUNCTION matrix_room_gone(bigint, integer, text, text) TO board_process;
