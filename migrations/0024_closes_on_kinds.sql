-- Which kinds of item a fact may close (homelab#3687). 0022 let a writer put any fact on any
-- item a person holds, so a session could write a `decision` that closes on a PR's merge,
-- and the reconciler would then close it as done with no answer from the operator. The
-- operator chose the rule on 2026-12-11: a merge can't stand in for an answer.
--
--   pr-merged, pr-ready   on every kind a person holds but a `decision` (and a
--                         `pr-approve` item, which takes only its own fact)
--   applied               on a `terraform-apply` item (0022 checked this already)
--   pr-approved           on a `pr-approve` item, its own PR (0022 checked this already)
--
-- Two guards. A trigger refuses the insert, and close_for_fact refuses the close. Not a
-- CHECK: one would be checked on the rows already there, and a NOT VALID one on every later
-- update of them, so an item written in the window between 0022 and this could no longer
-- be closed by the operator either. The function's guard covers such an item.

-- The kinds each fact may close. NULL for a type that is no fact.
CREATE FUNCTION board_closes_on_kinds(fact jsonb) RETURNS text[]
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE fact ->> 'type'
        WHEN 'pr-merged' THEN
            ARRAY['session', 'manual', 'kubectl', 'music-tool', 'pr-merge', 'terraform-apply']
        WHEN 'pr-ready' THEN
            ARRAY['session', 'manual', 'kubectl', 'music-tool', 'pr-merge', 'terraform-apply']
        WHEN 'applied' THEN ARRAY['terraform-apply']
        WHEN 'pr-approved' THEN ARRAY['pr-approve']
    END
$$;

CREATE FUNCTION items_refuse_closes_on_kind() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    kinds text[] := public.board_closes_on_kinds(NEW.closes_on);
BEGIN
    -- A type that is no fact is items_closes_on_well_formed's to refuse.
    IF kinds IS NOT NULL AND NOT (NEW.kind = ANY (kinds)) THEN
        RAISE EXCEPTION 'a % item takes no % fact: only the operator closes it',
            NEW.kind, NEW.closes_on ->> 'type'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;

-- After items_pr_approve_closes_on_own_pr in name order, so it also sees the fact that
-- trigger writes. A BEFORE trigger's WHEN reads NEW as the earlier triggers left it.
CREATE TRIGGER items_zz_closes_on_kind
    BEFORE INSERT ON items
    FOR EACH ROW
    WHEN (NEW.closes_on IS NOT NULL)
    EXECUTE FUNCTION items_refuse_closes_on_kind();

-- close_for_fact as in 0022, with the kind refused before the cause is read.
CREATE OR REPLACE FUNCTION close_for_fact(target text, cause text)
    RETURNS jsonb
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
        RAISE EXCEPTION 'only the reconciler closes an item for its fact'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO it FROM public.items AS i WHERE i.id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no item %', target USING ERRCODE = 'BRD07';
    END IF;
    IF it.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', target USING ERRCODE = 'BRD01';
    END IF;
    IF it.assignee <> 'operator' OR it.claimed_by IS NULL OR it.claimed_by !~ '^human:' THEN
        RAISE EXCEPTION 'item % is held by %, not by a person: close_for_fact does not close it '
            'for a declared fact', target, coalesce(it.claimed_by, 'nobody')
            USING ERRCODE = 'BRD07';
    END IF;
    IF it.closes_on IS NULL THEN
        RAISE EXCEPTION 'item % declared no closes_on: only the operator closes it', target
            USING ERRCODE = 'BRD07';
    END IF;
    IF NOT coalesce(it.kind = ANY (public.board_closes_on_kinds(it.closes_on)), false) THEN
        RAISE EXCEPTION 'item % is a % item, which no fact closes: only the operator closes it',
            target, it.kind
            USING ERRCODE = 'BRD07';
    END IF;
    causes := public.board_closes_on_causes(it.closes_on);
    IF cause IS NULL OR causes IS NULL OR NOT (cause = ANY (causes)) THEN
        RAISE EXCEPTION 'item % closes on %, with the cause %, not %',
            target, it.closes_on ->> 'type', array_to_string(causes, ' or '),
            coalesce(cause, '(none)')
            USING ERRCODE = 'BRD07';
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'done',
            result = jsonb_build_object('cause', cause, 'fact', it.closes_on)
        WHERE i.id = target;
    RETURN it.closes_on;
END
$$;

REVOKE ALL ON FUNCTION close_for_fact(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION close_for_fact(text, text) TO board_process;
