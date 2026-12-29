-- An assess run on a PR may send the PR back to work (homelab#3662).

-- As in 0030, and a run that holds a PR's open `assess` item with a live claim may also insert
-- the PR's continuation item: a `work` item about that PR, held by nobody. One about another
-- PR, and every other stage's item, stay refused. The rule of one open item per stage and
-- subject (`items_open_stage_subject`, 0001) covers it, and the fix-forward limit counts the
-- `work` items of an issue only, so it does not.
DROP POLICY items_insert_no_run_stage_item ON items;

CREATE POLICY items_insert_no_run_stage_item ON items
    AS RESTRICTIVE
    FOR INSERT TO board_agent
    WITH CHECK (
        assignee = 'operator'
        OR current_setting('board.actor', true) !~ '^run:'
        OR (
            assignee = 'work'
            AND subject_type = 'issue'
            AND claimed_by IS NULL
            AND EXISTS (
                SELECT FROM items AS held
                WHERE held.closed_at IS NULL
                  AND held.kind = 'assess'
                  AND held.claimed_by = current_setting('board.actor', true)
                  AND held.claim_expires > now()
                  AND held.subject_type = 'issue'
                  AND held.subject_repo = items.subject_repo
                  AND held.subject_ref = items.subject_ref
            )
        )
        OR (
            assignee = 'work'
            AND subject_type = 'issue'
            AND claimed_by IS NULL
            AND EXISTS (
                SELECT FROM items AS held
                WHERE held.closed_at IS NULL
                  AND held.kind = 'incident'
                  AND held.claimed_by = current_setting('board.actor', true)
                  AND held.claim_expires > now()
            )
            -- An open one is returned by the uniqueness rule, which comes after this check;
            -- one that closed is the run's one.
            AND NOT EXISTS (
                SELECT FROM items AS written
                WHERE written.kind = 'work'
                  AND written.closed_at IS NOT NULL
                  AND written.created_by = current_setting('board.actor', true)
                  AND written.subject_type = 'issue'
                  AND written.subject_repo = items.subject_repo
                  AND written.subject_ref = items.subject_ref
            )
        )
        OR (
            assignee = 'work'
            AND subject_type = 'pr'
            AND claimed_by IS NULL
            AND EXISTS (
                SELECT FROM items AS held
                WHERE held.closed_at IS NULL
                  AND held.kind = 'assess'
                  AND held.claimed_by = current_setting('board.actor', true)
                  AND held.claim_expires > now()
                  AND held.subject_type = 'pr'
                  AND held.subject_repo = items.subject_repo
                  AND held.subject_ref = items.subject_ref
            )
        )
    );
