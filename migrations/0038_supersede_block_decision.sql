-- A dependency block's decision goes when its PR's head moves (homelab#4181). The reconciler
-- asks the operator what to do with a dependency bot's PR a review blocked, in a `decision`
-- keyed `dependency-block:<repo>:<pr>:<12 of the head>`, which the operator holds. When the
-- bot moves the head, that question is about a commit that is gone, and the new head's
-- block asks it again. Until now nobody but the operator could close the old one:
-- items_update_process (0003) lets a process change only a row it holds itself, and
-- close_for_fact (0022, 0024) closes on a declared fact, as done, and never a decision.
--
-- That stays so. This is one more way past the holder rule, for one item only: a decision
-- the reconciler wrote itself, under such a key, that a person holds and nobody closed. It
-- closes as superseded with {"cause": "head-moved"} and nothing else, so it can't stand in
-- for the operator's answer (their choice of 2026-12-11, 0024): it takes the question back.
-- Whether the head moved is the reconciler's to check, as every fact on GitHub is.

-- Refused (SQLSTATE BRD07) for any other item, and for a closed one as any change is
-- (BRD01): an answer given first stands. The row is locked first, so an answer and this
-- can't both land.
CREATE FUNCTION supersede_block_decision(target text)
    RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    it public.items;
BEGIN
    IF actor IS DISTINCT FROM 'process:reconciler' THEN
        RAISE EXCEPTION 'only the reconciler supersedes a dependency block''s decision'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO it FROM public.items AS i WHERE i.id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no item %', target USING ERRCODE = 'BRD07';
    END IF;
    IF it.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', target USING ERRCODE = 'BRD01';
    END IF;
    -- A key that is not there makes the match NULL, which is no match.
    IF NOT coalesce(
        it.assignee = 'operator'
        AND it.kind = 'decision'
        AND it.claimed_by ~ '^human:'
        AND it.created_by = actor
        AND it.key ~ '^dependency-block:[^:/#]+:[0-9]+:[0-9a-f]{12}$',
        false
    ) THEN
        RAISE EXCEPTION 'item % is not a dependency block''s decision a person holds: a moved '
            'head does not supersede it', target
            USING ERRCODE = 'BRD07';
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'superseded',
            result = jsonb_build_object('cause', 'head-moved')
        WHERE i.id = target;
END
$$;

REVOKE ALL ON FUNCTION supersede_block_decision(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION supersede_block_decision(text) TO board_process;
