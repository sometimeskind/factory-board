-- Answers from the Operations room (homelab#4901, chunk 3 of homelab#4820): how far the room is
-- read, and the post that says what became of an answer.
--
-- The reader (factory_board/answers.py) takes one message at a time. It acts on the message, and
-- then `matrix_read_to` moves the position past it and queues what the room is told, in one
-- transaction. So a message is done with once, whatever stops the reader and however many there
-- are.

-- ---- The outbox takes the confirmation ----

ALTER TABLE matrix_outbox
    DROP CONSTRAINT matrix_outbox_kind_allowed,
    ADD CONSTRAINT matrix_outbox_kind_allowed CHECK (
        kind IN (
            'page', 'repeat', 'folded', 'resolved', 'run', 'report', 'postmortem',
            'decision', 'decision-count', 'decision-closed',
            'pause', 'resume', 'usage-gate', 'start-limit', 'gate-open',
            'answer-result'
        )
    ),
    DROP CONSTRAINT matrix_outbox_event_kind_allowed,
    ADD CONSTRAINT matrix_outbox_event_kind_allowed CHECK (
        event_kind IN (
            'incident-start', 'incident-update', 'incident-close', 'incident-postmortem',
            'decision', 'decision-closed',
            'pause', 'resume', 'gate', 'gate-open',
            'answer-result'
        )
    );

-- ---- How far the room is read ----

-- One row, from the first read on: the room, and Synapse's token for the place after the last
-- message that is done with. No message is kept, and no text of one.
CREATE TABLE matrix_read (
    one boolean PRIMARY KEY DEFAULT true
        CONSTRAINT matrix_read_one_row CHECK (one),
    room_id text NOT NULL
        CONSTRAINT matrix_read_room_id_word CHECK (room_id ~ '^[^[:space:]]{1,255}$'),
    position text NOT NULL
        CONSTRAINT matrix_read_position_word
            CHECK (char_length(position) BETWEEN 1 AND 1000 AND position !~ '[[:space:]]'),
    read_at timestamptz NOT NULL
);

ALTER TABLE matrix_read ENABLE ROW LEVEL SECURITY;
ALTER TABLE matrix_read FORCE ROW LEVEL SECURITY;
CREATE POLICY matrix_read_owner ON matrix_read
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

GRANT SELECT (room_id, position) ON matrix_read TO board_process;
CREATE POLICY matrix_read_select ON matrix_read
    FOR SELECT TO board_process
    USING (current_setting('board.actor', true) = 'process:matrix');

-- Move the position in `room_id` from `was` to `now_at`, and with `said` queue an `answer-result`
-- about `item` (about none when there is no such item). `was` is null for the first read of a
-- room, which begins there: what was written before it is never read.
--
-- False, and nothing is moved or queued, when the position is no longer `was`: another process
-- was on the same message and is done with it.
CREATE FUNCTION matrix_read_to(
    room_id text, was text, now_at text, item text DEFAULT NULL, said text DEFAULT NULL
) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    known text;
BEGIN
    PERFORM public.matrix_sender_only();
    IF was IS NULL THEN
        INSERT INTO public.matrix_read AS r (room_id, position, read_at)
            VALUES (matrix_read_to.room_id, matrix_read_to.now_at, clock_timestamp())
            ON CONFLICT (one) DO UPDATE
                SET room_id = EXCLUDED.room_id,
                    position = EXCLUDED.position,
                    read_at = EXCLUDED.read_at
                WHERE r.room_id <> EXCLUDED.room_id;
    ELSE
        UPDATE public.matrix_read AS r
            SET position = matrix_read_to.now_at, read_at = clock_timestamp()
            WHERE r.room_id = matrix_read_to.room_id AND r.position = matrix_read_to.was;
    END IF;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF said IS NOT NULL THEN
        SELECT i.id INTO known FROM public.items AS i WHERE i.id = matrix_read_to.item;
        PERFORM public.matrix_queue(
            'room:operations', 'Operations', COALESCE('item:' || known, 'room:operations'),
            'answer-result', public.board_cut(said, 12000), known, 'answer-result'
        );
    END IF;
    RETURN true;
END
$$;

REVOKE ALL ON FUNCTION matrix_read_to(text, text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION matrix_read_to(text, text, text, text, text) TO board_process;
