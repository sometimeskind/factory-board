-- Proposed answers in the Operations room (homelab#4969, chunk 8 of homelab#4820): a session
-- drafts an answer to a decision, the board posts the draft in the decision's thread, and the
-- operator's `yes` to that post records it.
--
-- What is recorded is the row written here with the post, never what a caller says later. The
-- `yes` is the reader's to find (factory_board/answers.py), and the answer goes through the same
-- `answer` verb as any other: nothing here closes an item.

-- ---- The outbox takes them ----

-- As in 0063, with `answer-proposal`.
ALTER TABLE matrix_outbox
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed CHECK (
        kind IN (
            'page', 'repeat', 'folded', 'resolved', 'run', 'report', 'postmortem',
            'decision', 'decision-count', 'decision-closed',
            'pause', 'resume', 'usage-gate', 'start-limit', 'gate-open',
            'answer-result', 'answer-proposal'
        )
    ),
    DROP CONSTRAINT matrix_outbox_event_kind_allowed,
    ADD CONSTRAINT matrix_outbox_event_kind_allowed CHECK (
        event_kind IN (
            'incident-start', 'incident-update', 'incident-close', 'incident-postmortem',
            'decision', 'decision-closed',
            'pause', 'resume', 'gate', 'gate-open',
            'answer-result', 'answer-proposal'
        )
    );

CREATE INDEX matrix_outbox_proposals ON matrix_outbox (page_item, id)
    WHERE kind = 'answer-proposal';

-- ---- What was proposed ----

-- One row per proposal, beside its post, whose `page_item` is the decision: an option, with a note
-- or none, or a text alone. Only `yes_event` is ever changed: Synapse's ID for the `yes` the board
-- acted on, so that the same message seen again is told from a second one.
CREATE TABLE matrix_proposals (
    post bigint PRIMARY KEY
        CONSTRAINT matrix_proposals_post_fkey REFERENCES matrix_outbox (id),
    option integer
        CONSTRAINT matrix_proposals_option_number CHECK (option >= 1),
    note text,
    answer text,
    yes_event text
        CONSTRAINT matrix_proposals_yes_event_word CHECK (yes_event ~ '^[^[:space:]]{1,255}$'),
    CONSTRAINT matrix_proposals_option_or_answer CHECK ((option IS NULL) <> (answer IS NULL)),
    CONSTRAINT matrix_proposals_note_on_an_option CHECK (note IS NULL OR option IS NOT NULL)
);

-- No tier has a grant on it: only the two functions below, which run as the owner, use it.
ALTER TABLE matrix_proposals ENABLE ROW LEVEL SECURITY;
ALTER TABLE matrix_proposals FORCE ROW LEVEL SECURITY;
CREATE POLICY matrix_proposals_owner ON matrix_proposals
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- ---- Proposing ----

-- Queue the proposal of an answer to the open decision `item`, and return the post's text. For a
-- session only: a run shares its tier, and is refused by name. The item is not touched.
--
-- The server has checked the answer as `answer` does (`propose` in factory_board/server.py). What
-- only the database knows is checked here: the Operations room is configured, and the decision has
-- a post in the room that is read, so there is a thread. A text too long for one post is refused
-- and never cut: the operator says yes to what they see.
CREATE FUNCTION propose_answer(item text, option integer, answer text, note text) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    decision public.items%ROWTYPE;
    said text;
    queued bigint;
BEGIN
    IF (current_setting('board.actor', true) ~ '^session:.') IS NOT TRUE THEN
        RAISE EXCEPTION 'only a session proposes an answer'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT public.matrix_operations_on() THEN
        RAISE EXCEPTION 'the Operations room is not configured on this board, so a proposal can''t be posted'
            USING ERRCODE = 'check_violation';
    END IF;
    -- matrix_queue's own lock (0058), so the posts commit in the order of their IDs.
    PERFORM pg_advisory_xact_lock(hashtextextended('matrix_queue:room:operations', 0));
    SELECT i.* INTO decision
        FROM public.items AS i
        WHERE i.id = propose_answer.item AND i.kind = 'decision' AND i.closed_at IS NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'item % is no open decision', propose_answer.item
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (
        SELECT FROM public.matrix_outbox AS o
        JOIN public.matrix_read AS r ON r.room_id = o.event_room
        WHERE o.page_item = decision.id AND o.kind = 'decision' AND o.event_id IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'decision % has no post in the Operations room, so there is no thread to propose an answer in',
            decision.id
            USING ERRCODE = 'check_violation';
    END IF;
    said := format(
        E'Proposed answer to decision %s, drafted by an agent. Nothing is recorded yet: reply `yes` to this message to record exactly what follows.\n%s',
        decision.id,
        CASE
            WHEN propose_answer.option IS NULL THEN 'Text: ' || propose_answer.answer
            ELSE format(
                '%s. %s',
                propose_answer.option,
                decision.fields -> 'options' ->> (propose_answer.option - 1)
            ) || COALESCE(E'\nNote: ' || propose_answer.note, '')
        END
    );
    IF char_length(said) > 12000 THEN
        RAISE EXCEPTION 'the proposal is too long for one post: % characters with its heading, and a post has at most 12000',
            char_length(said)
            USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO public.matrix_outbox (room_key, about, kind, body, page_item, event_kind)
        VALUES (
            'room:operations', 'item:' || decision.id, 'answer-proposal', said, decision.id,
            'answer-proposal'
        )
        RETURNING id INTO queued;
    INSERT INTO public.matrix_proposals (post, option, note, answer)
        VALUES (queued, propose_answer.option, propose_answer.note, propose_answer.answer);
    RETURN said;
END
$$;

REVOKE ALL ON FUNCTION propose_answer(text, integer, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION propose_answer(text, integer, text, text) TO board_agent;

-- ---- The operator's yes ----

-- What the message `yes`, a reply to the message `proposal` about `item` in `room_id`, is worth,
-- with what that proposal holds:
--   `taken`     the answer may be recorded, and the message is kept as the one that said so;
--   `closed`    the decision is closed, and not by this message;
--   `replaced`  a newer proposal for the decision is posted or on its way;
--   `sending`   the board has sent a proposal for the decision and does not know yet which message
--               it became, so this may be it: the caller asks again later;
--   `unknown`   the board has no record of that message as a proposal.
-- A message that was `taken` before and whose decision has closed since is `taken` again: the
-- reader stopped before it was done with it, and finds out itself whether the answer is its own.
-- A proposal that was given up was never seen, so it replaces none.
CREATE FUNCTION matrix_take_yes(room_id text, proposal text, item text, yes text)
    RETURNS TABLE (state text, option integer, note text, answer text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    posted public.matrix_proposals%ROWTYPE;
    is_closed boolean;
BEGIN
    PERFORM public.matrix_sender_only();
    SELECT p.* INTO posted
        FROM public.matrix_proposals AS p
        JOIN public.matrix_outbox AS o ON o.id = p.post
        WHERE o.kind = 'answer-proposal'
          AND o.page_item = matrix_take_yes.item
          AND o.event_room = matrix_take_yes.room_id
          AND o.event_id = matrix_take_yes.proposal
        FOR UPDATE OF p;
    IF NOT FOUND THEN
        state := CASE
            WHEN EXISTS (
                SELECT FROM public.matrix_outbox AS o
                WHERE o.kind = 'answer-proposal'
                  AND o.page_item = matrix_take_yes.item
                  AND o.attempts > 0
                  AND o.sent_at IS NULL
                  AND o.gave_up_at IS NULL
            ) THEN 'sending'
            ELSE 'unknown'
        END;
        RETURN NEXT;
        RETURN;
    END IF;
    SELECT i.closed_at IS NOT NULL INTO is_closed
        FROM public.items AS i
        WHERE i.id = matrix_take_yes.item;
    state := CASE
        WHEN is_closed AND posted.yes_event = matrix_take_yes.yes THEN 'taken'
        WHEN is_closed THEN 'closed'
        WHEN EXISTS (
            SELECT FROM public.matrix_outbox AS o
            WHERE o.kind = 'answer-proposal'
              AND o.page_item = matrix_take_yes.item
              AND o.id > posted.post
              AND o.gave_up_at IS NULL
        ) THEN 'replaced'
        ELSE 'taken'
    END;
    IF state = 'taken' THEN
        UPDATE public.matrix_proposals AS p
            SET yes_event = matrix_take_yes.yes
            WHERE p.post = posted.post;
    END IF;
    option := posted.option;
    note := posted.note;
    answer := posted.answer;
    RETURN NEXT;
END
$$;

REVOKE ALL ON FUNCTION matrix_take_yes(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_take_yes(text, text, text, text) TO board_process;
