-- Decisions in the Operations room (homelab#4901, chunk 3 of homelab#4820): a post for each
-- decision the operator can act on, and one in its thread when it closes.
--
-- The sender (factory_board/rooms.py) asks for both on every pass, and only while the Operations
-- room is configured. So nothing here hangs on how an item was written, came due or closed: a
-- tool, a trigger, the end of a deferral and the close of what it waited on are all seen alike.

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
        about ~ '^(alert:[0-9a-f]{16}|item:[a-hjkmnp-z2-9]{8}|room:operations)$'
    ),
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed CHECK (
        kind IN (
            'page', 'repeat', 'folded', 'resolved', 'run', 'report', 'postmortem',
            'decision', 'decision-count', 'decision-closed'
        )
    ),
    DROP CONSTRAINT matrix_outbox_event_kind_allowed,
    ADD CONSTRAINT matrix_outbox_event_kind_allowed CHECK (
        event_kind IN (
            'incident-start', 'incident-update', 'incident-close', 'incident-postmortem',
            'decision', 'decision-closed'
        )
    ),
    -- A decision has up to ten options of 500 characters, and an answer up to 4000 of its own.
    -- Matrix takes an event of 64 KiB.
    DROP CONSTRAINT matrix_outbox_body_length,
    ADD CONSTRAINT matrix_outbox_body_length CHECK (char_length(body) BETWEEN 1 AND 12000);

-- `page_item` of a decision's posts is the decision, which heads a thread as a page does.
DROP INDEX matrix_outbox_page;
CREATE INDEX matrix_outbox_page ON matrix_outbox (page_item) WHERE kind IN ('page', 'decision');

-- Each decision is posted once, and again only when its post was given up; its close once.
CREATE UNIQUE INDEX matrix_outbox_decision_once ON matrix_outbox (page_item)
    WHERE kind = 'decision' AND gave_up_at IS NULL;
CREATE UNIQUE INDEX matrix_outbox_decision_closed_once ON matrix_outbox (page_item)
    WHERE kind = 'decision-closed';
CREATE INDEX matrix_outbox_decision_count ON matrix_outbox (id) WHERE kind = 'decision-count';

-- ---- Where the decisions began ----

-- One row, written by the first pass with the Operations room configured: the decisions that
-- could be acted on then. One post gives their number, and none of them gets one of its own.
CREATE TABLE matrix_decisions_start (
    one boolean PRIMARY KEY DEFAULT true
        CONSTRAINT matrix_decisions_start_one_row CHECK (one),
    counted text[] NOT NULL,
    counted_at timestamptz NOT NULL
);

-- No tier has a grant on it: only the function below, which runs as the owner, uses it.
ALTER TABLE matrix_decisions_start ENABLE ROW LEVEL SECURITY;
ALTER TABLE matrix_decisions_start FORCE ROW LEVEL SECURITY;
CREATE POLICY matrix_decisions_start_owner ON matrix_decisions_start
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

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

-- Queue what the room is not told yet about the decisions, and return how many posts that is:
--   `decision`         one that can be acted on now: open, held by a person (`answer` is refused on
--                      any other), not deferred to a time ahead, and waiting on no open item;
--   `decision-count`   in place of those, the first time: how many there were. A count that was
--                      given up is taken again, so a room that is made days after the setting still
--                      starts with one;
--   `decision-closed`  a decision whose post was sent has closed.
-- The texts of a decision and of its answer are the item's own, which the board's rule keeps to
-- pointers. Of any other close only its name is told.
CREATE FUNCTION matrix_queue_decisions() RETURNS integer
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    SET lock_timeout = '2s'
AS $$
DECLARE
    due text[];
    known text[];
    decision public.items%ROWTYPE;
    listed text;
    queued integer := 0;
BEGIN
    PERFORM public.matrix_sender_only();
    -- matrix_queue's own lock, before the first look: two senders never queue one post twice.
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_queue:room:operations', 0));
    due := ARRAY(
        SELECT i.id
        FROM public.items AS i
        WHERE i.assignee = 'operator'
          AND i.kind = 'decision'
          AND i.closed_at IS NULL
          AND i.claimed_by ~ '^human:'
          AND (i.not_before IS NULL OR i.not_before <= clock_timestamp())
          AND NOT EXISTS (
              SELECT FROM public.item_after AS a
              JOIN public.items AS before ON before.id = a.after_id
              WHERE a.item_id = i.id AND before.closed_at IS NULL
          )
          AND NOT EXISTS (
              SELECT FROM public.matrix_outbox AS o
              WHERE o.page_item = i.id AND o.kind = 'decision' AND o.gave_up_at IS NULL
          )
    );
    SELECT s.counted INTO known
        FROM public.matrix_decisions_start AS s
        WHERE NOT EXISTS (
            SELECT FROM public.matrix_outbox AS o
            WHERE o.kind = 'decision-count' AND o.gave_up_at >= s.counted_at
        );
    IF NOT FOUND THEN
        known := due;
        INSERT INTO public.matrix_decisions_start (counted, counted_at)
            VALUES (known, clock_timestamp())
            ON CONFLICT (one) DO UPDATE
                SET counted = EXCLUDED.counted, counted_at = EXCLUDED.counted_at;
        IF cardinality(known) > 0 THEN
            PERFORM public.matrix_queue(
                'room:operations', 'Operations', 'room:operations', 'decision-count',
                'Decisions are posted here from now on. ' || CASE cardinality(known)
                    WHEN 1 THEN '1 was open already and has no post of its own.'
                    ELSE format(
                        '%s were open already and have no posts of their own.', cardinality(known)
                    )
                END,
                NULL, 'decision'
            );
            queued := queued + 1;
        END IF;
    END IF;
    FOR decision IN
        SELECT i.*
            FROM public.items AS i
            WHERE i.id = ANY (due) AND i.id <> ALL (known)
            ORDER BY i.created_at, i.id
    LOOP
        SELECT string_agg(
                   format(
                       '%s. %s%s', o.number, o.said,
                       CASE
                           WHEN decision.fields ->> 'recommended' = o.number::text THEN format(
                               ' (recommended: %s)', decision.fields ->> 'recommended_reason'
                           )
                       END
                   ),
                   E'\n' ORDER BY o.number
               ) INTO listed
            FROM jsonb_array_elements_text(
                CASE
                    WHEN jsonb_typeof(decision.fields -> 'options') = 'array'
                        THEN decision.fields -> 'options'
                END
            ) WITH ORDINALITY AS o (said, number);
        PERFORM public.matrix_queue(
            'room:operations', 'Operations', 'item:' || decision.id, 'decision',
            public.board_cut(
                concat_ws(
                    E'\n',
                    format(
                        'Decision %s about %s', decision.id,
                        CASE
                            WHEN decision.subject_type IN ('issue', 'pr') THEN format(
                                '%s %s#%s',
                                decision.subject_type, decision.subject_repo, decision.subject_ref
                            )
                            WHEN decision.subject_type IS NOT NULL THEN concat_ws(
                                ' ',
                                decision.subject_type, decision.subject_repo, decision.subject_ref
                            )
                            ELSE decision.key
                        END
                    ),
                    decision.fields ->> 'summary',
                    listed
                ),
                12000
            ),
            decision.id, 'decision'
        );
        queued := queued + 1;
    END LOOP;
    FOR decision IN
        SELECT i.*
            FROM public.matrix_outbox AS o
            JOIN public.items AS i ON i.id = o.page_item
            WHERE o.kind = 'decision'
              AND o.gave_up_at IS NULL
              AND o.sent_at IS NOT NULL
              AND i.closed_at IS NOT NULL
              AND NOT EXISTS (
                  SELECT FROM public.matrix_outbox AS told
                  WHERE told.page_item = o.page_item AND told.kind = 'decision-closed'
              )
            ORDER BY i.closed_at, i.id
    LOOP
        PERFORM public.matrix_queue(
            'room:operations', 'Operations', 'item:' || decision.id, 'decision-closed',
            public.board_cut(
                format('Decision %s was ', decision.id) || CASE decision.resolution
                    WHEN 'answered' THEN format(
                        'answered: %s%s%s',
                        (decision.result ->> 'option') || '. ',
                        decision.result ->> 'answer',
                        ' (note: ' || (decision.result ->> 'note') || ')'
                    )
                    WHEN 'superseded' THEN format(
                        'withdrawn%s',
                        ': ' || substring(
                            decision.result ->> 'cause' FROM '^[a-z][a-z-]{0,39}$'
                        )
                    )
                    ELSE format('closed as %s', decision.resolution)
                END,
                12000
            ),
            decision.id, 'decision-closed'
        );
        queued := queued + 1;
    END LOOP;
    RETURN queued;
END
$$;

REVOKE ALL ON FUNCTION matrix_queue_decisions() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_queue_decisions() TO board_process;
