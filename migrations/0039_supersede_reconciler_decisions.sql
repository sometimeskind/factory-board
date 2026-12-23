-- The reconciler takes back any decision it wrote itself once the fact it asked about goes
-- away (homelab#4376). It asks the operator about a PR or an issue in a `decision` the
-- operator holds, under a key that names the question. 0038 let it supersede one of them, a
-- dependency block's, for one cause, a moved head. The others stayed open after the PR was
-- merged or closed, and so did a block's when its PR was.
--
-- The rule stays 0038's, with a table of keys and causes in place of the one pair: a
-- decision the reconciler wrote itself, that a person holds and nobody closed, under a key
-- below, with a cause of that key's row. It closes as superseded with {"cause": <cause>} and
-- nothing else, so it can't stand in for the operator's answer (their choice of 2026-12-11,
-- 0024): it takes the question back. Whether the fact went away is the reconciler's to
-- check, as every fact on GitHub is.

-- The causes that supersede the decision under a key. NULL for any other key, and for none.
-- The server holds the same table (SUPERSEDE_CAUSES in factory_board/kinds.py).
CREATE FUNCTION board_supersede_causes(key text) RETURNS text[]
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN key ~ '^dependency-block:[^:/#]+:[0-9]+:[0-9a-f]{12}$' THEN
            ARRAY['head-moved', 'approved', 'merged', 'closed']
        WHEN key ~ '^continuation-limit:[^:/#]+:[0-9]+$' THEN ARRAY['merged', 'closed']
        WHEN key ~ '^fixable-limit:[^:/#]+:[0-9]+$' THEN ARRAY['merged', 'closed']
        WHEN key ~ '^closed-unmerged:[^:/#]+:[0-9]+$' THEN ARRAY['reopened', 'merged']
        WHEN key ~ '^reverted-version:[^:/#]+:[0-9]+:[0-9]+$' THEN
            ARRAY['approved', 'merged', 'closed']
        WHEN key ~ '^unverified-image:[^:/#]+:[0-9]+:[0-9a-f]{12}$' THEN
            ARRAY['head-moved', 'approved', 'verified', 'merged', 'closed']
        WHEN key ~ '^chain-build:[^:/#]+:[0-9]+$' THEN ARRAY['carried']
        WHEN key ~ '^chain-digest:[^:/#]+:[0-9]+$' THEN ARRAY['carried']
        WHEN key ~ '^orphaned-limit:[^:/#]+:[0-9]+$' THEN ARRAY['closed', 'assessed']
    END
$$;

-- Refused (SQLSTATE BRD07) for any other item and any other cause, and for a closed item as
-- any change is (BRD01): an answer given first stands. The row is locked first, so an answer
-- and this can't both land.
CREATE FUNCTION supersede_decision(target text, cause text)
    RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    it public.items;
    causes text[];
BEGIN
    IF actor IS DISTINCT FROM 'process:reconciler' THEN
        RAISE EXCEPTION 'only the reconciler supersedes a decision it wrote'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO it FROM public.items AS i WHERE i.id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no item %', target USING ERRCODE = 'BRD07';
    END IF;
    IF it.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', target USING ERRCODE = 'BRD01';
    END IF;
    causes := public.board_supersede_causes(it.key);
    -- A holder that is not there makes the match NULL, which is no match.
    IF causes IS NULL OR NOT coalesce(
        it.assignee = 'operator'
        AND it.kind = 'decision'
        AND it.claimed_by ~ '^human:'
        AND it.created_by = actor,
        false
    ) THEN
        RAISE EXCEPTION 'item % is not a decision of the reconciler''s that a person holds under '
            'a key a fact supersedes', target
            USING ERRCODE = 'BRD07';
    END IF;
    IF cause IS NULL OR NOT (cause = ANY (causes)) THEN
        RAISE EXCEPTION 'item % is superseded with the cause %, not %',
            target, array_to_string(causes, ' or '), coalesce(cause, '(none)')
            USING ERRCODE = 'BRD07';
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'superseded',
            result = jsonb_build_object('cause', cause)
        WHERE i.id = target;
END
$$;

REVOKE ALL ON FUNCTION supersede_decision(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION supersede_decision(text, text) TO board_process;

-- 0038's one pair is a row of the table now.
DROP FUNCTION supersede_block_decision(text);
