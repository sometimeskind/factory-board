-- An operator item may name the fact that shows its step is done, and the reconciler closes
-- it as done when GitHub shows that fact (homelab#3687, chunk 1 of homelab#3605 and
-- homelab#3565). Until now nothing but the operator could close an item a person holds:
-- items_update_process (0003) lets the process tier change only a row it holds itself, and
-- items_update_reconciler (0007) only a stage's item. That stays so. The one way past it is
-- close_for_fact below, which closes an item a person holds as done, for the reconciler,
-- and only with the cause the item's own fact names.
--
-- `closes_on` is a tagged object, written with the item and never changed (no tier has an
-- UPDATE grant on it, as an item's `after` edges have none):
--
--   {"type": "pr-merged", "repo": r, "number": n}            cause `merged`
--   {"type": "pr-ready", "repo": r, "branch": b}             cause `ready`
--   {"type": "applied", "module": m, "pr": {"repo": r, "number": n}}
--                                                            cause `applied`; on a
--                                                            terraform-apply item only
--   {"type": "pr-approved", "repo": r, "number": n}          cause `approved` or `merged`
--
-- The last is written by the board itself, on every pr-approve item a person holds (one a
-- session wrote): it names the item's own PR, and a writer can name no other. The
-- reconciler's own pr-approve and pr-merge items, which it holds, close as before.
--
-- Whether the fact holds is the reconciler's to check; the board checks that the cause it
-- gives is the one the item declared, and records both on the result.

-- The causes each fact closes on. NULL for a type that is no fact.
CREATE FUNCTION board_closes_on_causes(fact jsonb) RETURNS text[]
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE fact ->> 'type'
        WHEN 'pr-merged' THEN ARRAY['merged']
        WHEN 'pr-ready' THEN ARRAY['ready']
        WHEN 'applied' THEN ARRAY['applied']
        WHEN 'pr-approved' THEN ARRAY['approved', 'merged']
    END
$$;

-- `owner/name` as GitHub spells it, and a PR's number: the server's Repo and Number. SQL
-- does not promise to evaluate AND from the left, so a cast waits behind a CASE.
CREATE FUNCTION board_is_repo(value jsonb) RETURNS boolean
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN jsonb_typeof(value) IS DISTINCT FROM 'string' THEN false
        ELSE coalesce(
            (value #>> '{}') ~ '^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'
            AND split_part(value #>> '{}', '/', 2) NOT IN ('.', '..'),
            false
        )
    END
$$;

CREATE FUNCTION board_is_number(value jsonb) RETURNS boolean
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN jsonb_typeof(value) IS DISTINCT FROM 'number' THEN false
        WHEN (value #>> '{}') !~ '^[1-9][0-9]{0,9}$' THEN false
        ELSE (value #>> '{}')::bigint <= 2147483647
    END
$$;

-- A fact's shape: its type and exactly that type's keys, each well formed. A branch is the
-- server's Branch: no `..`, no `//`, and no `/` or `.` at the end.
CREATE FUNCTION board_closes_on_well_formed(fact jsonb) RETURNS boolean
    LANGUAGE plpgsql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    keys text[];
    branch text;
BEGIN
    IF fact IS NULL OR jsonb_typeof(fact) <> 'object' THEN
        RETURN false;
    END IF;
    SELECT array_agg(k ORDER BY k) INTO keys FROM jsonb_object_keys(fact) AS k;
    CASE fact ->> 'type'
        WHEN 'pr-merged', 'pr-approved' THEN
            RETURN keys IS NOT DISTINCT FROM ARRAY['number', 'repo', 'type']
                AND public.board_is_repo(fact -> 'repo')
                AND public.board_is_number(fact -> 'number');
        WHEN 'pr-ready' THEN
            IF keys IS DISTINCT FROM ARRAY['branch', 'repo', 'type']
                OR jsonb_typeof(fact -> 'branch') IS DISTINCT FROM 'string'
                OR NOT public.board_is_repo(fact -> 'repo')
            THEN
                RETURN false;
            END IF;
            branch := fact ->> 'branch';
            RETURN coalesce(
                branch ~ '^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$' AND branch !~ '\.\.|//|[/.]$',
                false
            );
        WHEN 'applied' THEN
            IF keys IS DISTINCT FROM ARRAY['module', 'pr', 'type']
                OR jsonb_typeof(fact -> 'module') IS DISTINCT FROM 'string'
                OR jsonb_typeof(fact -> 'pr') IS DISTINCT FROM 'object'
            THEN
                RETURN false;
            END IF;
            SELECT array_agg(k ORDER BY k) INTO keys FROM jsonb_object_keys(fact -> 'pr') AS k;
            RETURN coalesce((fact ->> 'module') ~ '^[a-z][a-z0-9-]{0,39}$', false)
                AND keys IS NOT DISTINCT FROM ARRAY['number', 'repo']
                AND public.board_is_repo(fact #> '{pr,repo}')
                AND public.board_is_number(fact #> '{pr,number}');
        ELSE
            RETURN false;
    END CASE;
END
$$;

-- Only an item a person holds on the operator's list carries a fact: an item a process
-- holds is closed by that process already. `applied` is a terraform-apply item's fact, and
-- `pr-approved` names the pr-approve item's own PR. The checks hold the old rows too: all
-- of them have no fact.
ALTER TABLE items
    ADD COLUMN closes_on jsonb
    CONSTRAINT items_closes_on_well_formed
        CHECK (closes_on IS NULL OR public.board_closes_on_well_formed(closes_on))
    CONSTRAINT items_closes_on_person_s_item
        CHECK (closes_on IS NULL OR (assignee = 'operator' AND claimed_by ~ '^human:'))
    CONSTRAINT items_closes_on_applied_on_terraform_apply
        CHECK (closes_on IS NULL OR closes_on ->> 'type' <> 'applied' OR kind = 'terraform-apply')
    CONSTRAINT items_closes_on_approved_on_own_pr
        CHECK (
            CASE
                WHEN closes_on ->> 'type' = 'pr-approved' THEN
                    kind = 'pr-approve'
                    AND closes_on ->> 'repo' = subject_repo
                    AND closes_on ->> 'number' = subject_ref
                ELSE true
            END
        );

-- A writer names the fact with the item. No UPDATE grant: it is never changed.
GRANT INSERT (closes_on) ON items TO board_agent, board_process;

-- The board writes the fact of a pr-approve item a person holds: its own PR's approval or
-- merge. A writer that names any other is refused. It runs as the caller, and NEW is the
-- caller's row, so no grant is needed for it.
CREATE FUNCTION items_pr_approve_closes_on() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    own jsonb;
BEGIN
    IF NEW.subject_repo IS NULL OR NEW.subject_ref IS NULL
        OR NEW.subject_ref !~ '^[1-9][0-9]{0,9}$'
    THEN
        -- Not a PR at all: the row's own checks refuse it.
        RETURN NEW;
    END IF;
    own := jsonb_build_object(
        'type', 'pr-approved',
        'repo', NEW.subject_repo,
        'number', NEW.subject_ref::bigint
    );
    IF NEW.closes_on IS NOT NULL AND NEW.closes_on IS DISTINCT FROM own THEN
        RAISE EXCEPTION 'a pr-approve item closes on its own PR''s approval or merge, which the '
            'board names itself; write it with no closes_on'
            USING ERRCODE = 'check_violation';
    END IF;
    NEW.closes_on := own;
    RETURN NEW;
END
$$;

CREATE TRIGGER items_pr_approve_closes_on_own_pr
    BEFORE INSERT ON items
    FOR EACH ROW
    WHEN (NEW.kind = 'pr-approve' AND NEW.claimed_by ~ '^human:')
    EXECUTE FUNCTION items_pr_approve_closes_on();

-- The open pr-approve items sessions wrote before this get their fact too, once, here:
-- the reconciler may then close them on the approval or the merge it already sees.
UPDATE items
    SET closes_on = jsonb_build_object(
        'type', 'pr-approved', 'repo', subject_repo, 'number', subject_ref::bigint
    )
    WHERE closed_at IS NULL AND kind = 'pr-approve' AND claimed_by ~ '^human:';

-- The reconciler closes an item a person holds as done, because GitHub shows the fact the
-- item declared. Refused (SQLSTATE BRD07, with the reason) when the item is not on the
-- operator's list, is held by no person, declared no fact, or declared one that does not
-- close on this cause. A closed item is refused as any change is (BRD01), and a waiting one
-- as done is (BRD02): the items_waiting_is_not_done trigger still fires. A done close lets
-- what waits on the item go ahead, as the operator's done does; nothing cascades.
--
-- The result is {"cause": <cause>, "fact": <closes_on>}. Returns the fact.
CREATE FUNCTION close_for_fact(target text, cause text)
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
