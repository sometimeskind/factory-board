-- What a work run's close needs from the database: when a PR whose work run said `more` is
-- live and healthy, the board writes the issue's next `work` item, and assess is not woken.
--
-- One agent takes an issue from its first PR to its last (the `work` stage is ticket-long).
-- A PR stays the unit of review and of deploy, so the agent's run ends with each PR
-- (`WorkResult`, outcome `ready`), and something has to bring it back once that PR is
-- live. Assess used to be woken there, to decide on the next PR from scratch. Now the work
-- run says so itself (`more` in its close), and assess is woken only when the plan breaks:
-- an unhealthy deploy, the limit below, or no `more`.

-- ---- The limit counts the board's items too ----

-- 0009 counted the `work` items a run wrote for an issue since the operator last acted on
-- it. The board now writes such items as well (`process:board`), and each is one more PR
-- of the same issue, so they count: three `work` items an issue, whoever wrote them, until
-- the operator acts. A continuation item is about its PR and is not counted, as before.
CREATE OR REPLACE VIEW fix_forward WITH (security_invoker = true) AS
    SELECT i.subject_repo,
           i.subject_ref,
           count(*) AS work_items,
           count(*) >= 3 AS at_limit
    FROM items AS i
    LEFT JOIN operator_acts AS a
        ON a.subject_repo = i.subject_repo AND a.subject_ref = i.subject_ref
    WHERE i.kind = 'work'
      AND i.subject_type = 'issue'
      AND (i.created_by ~ '^run:' OR i.created_by = 'process:board')
      AND (a.acted_at IS NULL OR i.created_at > a.acted_at)
    GROUP BY i.subject_repo, i.subject_ref;

-- ---- The issue's next `work` item ----

-- Called when the last open deploy check that names an issue has closed, for a check that
-- a run closed as healthy. True when the issue's work goes on by itself, so assess is not
-- woken: the next `work` item was written, or one is open already.
--
-- It is written when all of these hold:
--   - the last work run that closed on the check's PR closed as `ready` with `more`. Only
--     a run that held this issue's `work` item or the PR's continuation item counts: the
--     PR in a close is the run's own word, and a run on another issue can't speak here;
--   - the issue has had a `work` item (the newest is the one the new item is made from: its
--     fields, with `follows` naming the PR that went live, and the hash it was assessed
--     under, so a changed issue still closes the new item as stale at the claim);
--   - the issue is under the limit of three.
-- Anything else is false, and the caller wakes assess as before: at the limit assess can
-- only write a `decision` item, which is what a fourth PR needs.
--
-- It reads `result` and `fields`, which the server validates and the database does not, so
-- a value of the wrong shape is "no" and never raises: a close must not fail on it.
--
-- Only the trigger below calls it; no tier may.
CREATE FUNCTION board_write_next_work(repo text, issue text, deploy_check public.items)
    RETURNS boolean
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    last_run record;
    base record;
    new_id text;
BEGIN
    IF deploy_check.subject_type IS DISTINCT FROM 'pr'
        OR deploy_check.resolution IS DISTINCT FROM 'done'
        OR deploy_check.result ->> 'outcome' IS DISTINCT FROM 'healthy'
    THEN
        RETURN false;
    END IF;
    SELECT w.result INTO last_run
    FROM public.items AS w
    WHERE w.kind = 'work'
      AND w.resolution = 'done'
      AND w.result #>> '{pr,repo}' = deploy_check.subject_repo
      AND w.result #>> '{pr,number}' = deploy_check.subject_ref
      -- The PR in a close is the run's own word. Only a run that held this issue's `work`
      -- item, or the PR's own continuation item, speaks for this issue's next PR.
      AND (
          (
              w.subject_type = 'issue'
              AND w.subject_repo = board_write_next_work.repo
              AND w.subject_ref = board_write_next_work.issue
          )
          OR (
              w.subject_type = 'pr'
              AND w.subject_repo = deploy_check.subject_repo
              AND w.subject_ref = deploy_check.subject_ref
          )
      )
    ORDER BY w.closed_at DESC, w.id DESC
    LIMIT 1;
    IF NOT FOUND
        OR last_run.result ->> 'outcome' IS DISTINCT FROM 'ready'
        OR jsonb_typeof(last_run.result -> 'more') IS DISTINCT FROM 'boolean'
        OR NOT (last_run.result -> 'more')::boolean
    THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT FROM public.items AS i
        WHERE i.closed_at IS NULL
          AND i.assignee = 'work'
          AND i.subject_type = 'issue'
          AND i.subject_repo = board_write_next_work.repo
          AND i.subject_ref = board_write_next_work.issue
    ) THEN
        RETURN true;
    END IF;
    SELECT i.fields, i.input_hash INTO base
    FROM public.items AS i
    WHERE i.kind = 'work'
      AND i.subject_type = 'issue'
      AND i.subject_repo = board_write_next_work.repo
      AND i.subject_ref = board_write_next_work.issue
    ORDER BY i.created_at DESC, i.id DESC
    LIMIT 1;
    IF NOT FOUND
        OR jsonb_typeof(base.fields) IS DISTINCT FROM 'object'
        -- The issue's work is in one repo: a PR elsewhere is not its next step.
        OR base.fields ->> 'repo' IS DISTINCT FROM deploy_check.subject_repo
    THEN
        RETURN false;
    END IF;
    IF EXISTS (
        SELECT FROM public.fix_forward AS f
        WHERE f.subject_repo = board_write_next_work.repo
          AND f.subject_ref = board_write_next_work.issue
          AND f.at_limit
    ) THEN
        RETURN false;
    END IF;
    LOOP
        new_id := public.board_new_item_id();
        EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
    END LOOP;
    INSERT INTO public.items (
        id, assignee, subject_repo, subject_type, subject_ref, kind, fields, input_hash,
        created_by
    ) VALUES (
        new_id,
        'work',
        board_write_next_work.repo,
        'issue',
        board_write_next_work.issue,
        'work',
        -- The fields as the `IssueWork` model writes them.
        base.fields || jsonb_build_object(
            'follows', jsonb_build_object(
                'repo', deploy_check.subject_repo, 'number', deploy_check.subject_ref::bigint
            )
        ),
        base.input_hash,
        'process:board'
    )
    ON CONFLICT DO NOTHING;
    -- Written, or someone wrote the issue's open `work` item at this very moment.
    RETURN true;
EXCEPTION WHEN data_exception THEN
    RETURN false;
END
$$;

REVOKE ALL ON FUNCTION board_write_next_work(text, text, public.items) FROM PUBLIC;

-- ---- The facts that wake assess ----

-- As in 0013, with one change for a deploy check: when the last open check that names an
-- issue closes and no check of the round found the change unhealthy, the issue's next
-- `work` item is tried first (`board_write_next_work`), and assess is woken only when
-- that says no.
CREATE OR REPLACE FUNCTION items_wake_assess() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target record;
    unhealthy boolean;
    urgent boolean;
    names_an_issue boolean := false;
BEGIN
    PERFORM pg_advisory_xact_lock(5, 2);
    IF NEW.assignee = 'operator' THEN
        IF EXISTS (
            SELECT FROM public.claims AS c
            JOIN public.items AS stuck ON stuck.id = c.item_id
            WHERE c.decision_id = NEW.id
              AND (
                  (NEW.resolution = 'answered' AND NEW.result ->> 'option' = '1')
                  OR stuck.kind = 'assess'
              )
        ) THEN
            RETURN NULL;
        END IF;
        IF NEW.subject_type = 'issue' THEN
            IF NOT NEW.holds THEN
                RETURN NULL;
            END IF;
        ELSIF NEW.kind NOT IN ('pr-approve', 'pr-merge')
            OR NEW.resolution NOT IN ('rejected', 'replied')
        THEN
            RETURN NULL;
        END IF;
        FOR target IN
            SELECT named.repo, named.issue FROM public.item_issues(NEW) AS named ORDER BY 1, 2
        LOOP
            IF NOT EXISTS (
                SELECT FROM public.items AS i
                WHERE i.closed_at IS NULL
                  AND i.assignee = 'operator'
                  AND i.subject_type = 'issue'
                  AND i.subject_repo = target.repo
                  AND i.subject_ref = target.issue
                  AND i.holds
            ) THEN
                PERFORM public.board_wake_assess(
                    target.repo, 'issue', target.issue, ARRAY['operator-items-closed'], false
                );
            END IF;
        END LOOP;
    ELSE
        -- Only a run closes as done with an outcome of this name (`DeployCheckResult`); the
        -- reconciler's closes carry a `cause`, or `nothing-to-deploy` and its like.
        unhealthy := COALESCE(
            NEW.resolution = 'done' AND NEW.result ->> 'outcome' = 'unhealthy', false
        );
        FOR target IN
            SELECT named.repo, named.issue FROM public.item_issues(NEW) AS named ORDER BY 1, 2
        LOOP
            names_an_issue := true;
            IF NOT EXISTS (
                SELECT FROM public.items AS i, LATERAL public.item_issues(i) AS other
                WHERE i.closed_at IS NULL
                  AND i.kind = 'deploy-check'
                  AND other.repo = target.repo
                  AND other.issue = target.issue
            ) THEN
                urgent := unhealthy OR EXISTS (
                    SELECT FROM public.items AS d, LATERAL public.item_issues(d) AS other
                    WHERE d.kind = 'deploy-check'
                      AND d.resolution = 'done'
                      AND d.result ->> 'outcome' = 'unhealthy'
                      AND other.repo = target.repo
                      AND other.issue = target.issue
                      AND d.closed_at > COALESCE(
                          (
                              SELECT max(c.claimed_at)
                              FROM public.claims AS c
                              JOIN public.items AS a ON a.id = c.item_id
                              WHERE a.kind = 'assess'
                                AND a.subject_type = 'issue'
                                AND a.subject_repo = target.repo
                                AND a.subject_ref = target.issue
                          ),
                          '-infinity'
                      )
                );
                -- A healthy round of a PR whose work run said `more`: the work goes on.
                IF NOT urgent
                    AND public.board_write_next_work(target.repo, target.issue, NEW)
                THEN
                    CONTINUE;
                END IF;
                PERFORM public.board_wake_assess(
                    target.repo, 'issue', target.issue, ARRAY['deploy-checks-closed'], urgent
                );
            END IF;
        END LOOP;
        IF NOT names_an_issue AND unhealthy AND NEW.subject_type = 'pr' THEN
            PERFORM public.board_wake_assess(
                NEW.subject_repo, 'pr', NEW.subject_ref, ARRAY['deploy-checks-closed'], true
            );
        END IF;
    END IF;
    RETURN NULL;
END
$$;
