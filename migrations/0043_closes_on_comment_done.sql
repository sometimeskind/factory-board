-- A `session` item may close on a comment on its ticket (homelab#4463, chunk 1 of
-- homelab#4443). Some steps end in no PR and no merge, only in a comment that says the item
-- is done, so none of 0022's facts fits them. One more:
--
--   {"type": "comment-done"}    cause `commented`; on a session item with a ticket only
--
-- It has no other field: the item's ID and its ticket are all the reconciler needs to find
-- the comment. The close records where the comment is, so `commented` needs its link and no
-- other cause takes one. Whether the comment says so, and whose it is, is the reconciler's to
-- check, as every fact on GitHub is; the board checks the link's shape.

-- As in 0022, with comment-done. NULL for a type that is no fact.
CREATE OR REPLACE FUNCTION board_closes_on_causes(fact jsonb) RETURNS text[]
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE fact ->> 'type'
        WHEN 'pr-merged' THEN ARRAY['merged']
        WHEN 'pr-ready' THEN ARRAY['ready']
        WHEN 'applied' THEN ARRAY['applied']
        WHEN 'pr-approved' THEN ARRAY['approved', 'merged']
        WHEN 'comment-done' THEN ARRAY['commented']
    END
$$;

-- As in 0024, with comment-done. NULL for a type that is no fact. The trigger
-- items_zz_closes_on_kind reads it on the insert.
CREATE OR REPLACE FUNCTION board_closes_on_kinds(fact jsonb) RETURNS text[]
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
        WHEN 'comment-done' THEN ARRAY['session']
    END
$$;

-- As in 0022, with comment-done, which has its type and nothing else. It accepts all it
-- accepted before, so the rows already there still pass items_closes_on_well_formed.
CREATE OR REPLACE FUNCTION board_closes_on_well_formed(fact jsonb) RETURNS boolean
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
        WHEN 'comment-done' THEN
            RETURN keys IS NOT DISTINCT FROM ARRAY['type'];
        ELSE
            RETURN false;
    END CASE;
END
$$;

-- The comment is on the item's ticket, so the item needs one: its subject is then an issue,
-- and a finding (its key) otherwise. A CHECK can hold every row here, unlike in 0024: no row
-- has this fact yet.
ALTER TABLE items
    ADD CONSTRAINT items_closes_on_comment_done_on_ticket
        CHECK (
            closes_on IS NULL
            OR closes_on ->> 'type' <> 'comment-done'
            OR subject_type IS NOT DISTINCT FROM 'issue'
        );

-- close_for_fact as in 0024, with the comment's link. Dropped and created again, not a second
-- function beside the first: with the default, a call with two arguments would fit both. The
-- default keeps the board that is still running while this applies working.
--
-- With the cause `commented` the result is {"cause", "fact", "comment": <link>}. Refused
-- (SQLSTATE BRD07) beside 0024's: `commented` with no link or with one that is not a GitHub
-- issue comment's URL, and a link with any other cause.
DROP FUNCTION close_for_fact(text, text);

CREATE FUNCTION close_for_fact(target text, cause text, link text DEFAULT NULL)
    RETURNS jsonb
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    it public.items;
    causes text[];
    closed_with jsonb;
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
    closed_with := jsonb_build_object('cause', cause, 'fact', it.closes_on);
    IF cause = 'commented' THEN
        -- The server's CommentLink.
        IF link IS NULL OR link !~ ('^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/'
            '[A-Za-z0-9._-]{1,100}/issues/[1-9][0-9]{0,9}#issuecomment-[1-9][0-9]{0,15}$')
        THEN
            RAISE EXCEPTION 'item % closes on the cause commented with the link of a GitHub '
                'issue comment only', target
                USING ERRCODE = 'BRD07';
        END IF;
        closed_with := closed_with || jsonb_build_object('comment', link);
    ELSIF link IS NOT NULL THEN
        RAISE EXCEPTION 'a comment''s link goes with the cause commented only, not %', cause
            USING ERRCODE = 'BRD07';
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'done',
            result = closed_with
        WHERE i.id = target;
    RETURN it.closes_on;
END
$$;

REVOKE ALL ON FUNCTION close_for_fact(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION close_for_fact(text, text, text) TO board_process;
