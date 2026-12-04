-- A healthy deploy check wakes no assess item on an issue the operator holds (homelab#3499).
--
-- When the last open deploy check that names an issue closed, the board woke assess with
-- `deploy-checks-closed`, whatever the operator had open on the issue. While an open item of
-- the operator's holds the issue, that run can only conclude the issue is covered, and it
-- closed `none` (homelab#3001, #3253, #3064, #3275 and #2698 in one week, about a dollar each on
-- Fable). Now the wake is skipped then. The issue is still assessed: the close of the
-- operator's last item that holds it wakes assess with `operator-items-closed`, as before.
--
-- One wake on a held issue is still written: the merge into an open assess item that nobody
-- holds and that waits on an open decision of its own failed runs, which starts no run. A merge
-- into any other open assess item would start one (a dated item becomes due, a held item gets
-- a pending wake), so it is skipped like the rest.
--
-- Unchanged: an urgent wake (a check of the round found the change unhealthy) and a `stuck`
-- close are written whatever the operator holds, and a healthy round of a PR whose work run
-- said `more` still writes the issue's next `work` item first.

-- ---- The facts that wake assess ----

-- As in 0017, with the one change above, in the deploy-check branch.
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
                -- The operator holds the issue (homelab#3499): an assess run would only find
                -- it covered. The close of the operator's last item that holds it wakes
                -- assess. One wake starts no run and is written as before: the merge into an
                -- open assess item that nobody holds and that waits on an open decision of
                -- its own failed runs (`claimable` leaves it out until that is answered).
                -- Merging into any other open item would start one: it makes a dated item
                -- due now, and on an item a run holds it becomes a pending wake.
                IF NOT urgent
                    AND COALESCE(NEW.result ->> 'outcome', '') <> 'stuck'
                    AND NOT EXISTS (
                        SELECT FROM public.items AS a
                        JOIN public.claims AS c ON c.item_id = a.id
                        JOIN public.items AS d ON d.id = c.decision_id
                        WHERE a.closed_at IS NULL
                          AND a.kind = 'assess'
                          AND a.subject_type = 'issue'
                          AND a.subject_repo = target.repo
                          AND a.subject_ref = target.issue
                          AND a.claimed_by IS NULL
                          AND d.closed_at IS NULL
                    )
                    AND EXISTS (
                        SELECT FROM public.items AS i
                        WHERE i.closed_at IS NULL
                          AND i.assignee = 'operator'
                          AND i.subject_type = 'issue'
                          AND i.subject_repo = target.repo
                          AND i.subject_ref = target.issue
                          AND i.holds
                    )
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
