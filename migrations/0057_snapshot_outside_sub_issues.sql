-- A parent's open sub-issues in repos the issue snapshot does not cover (homelab#4795, chunk 1
-- of homelab#4743): how many there are, as the reconciler counts them, so that a page can say
-- a parent's sub-issues in the snapshot are not all of them.

ALTER TABLE snapshot_issues
    -- 0 for an issue reported without it, and for the rows from before this migration. An
    -- issue has at most 100 sub-issues (GitHub's own bound).
    ADD COLUMN outside_sub_issues integer NOT NULL DEFAULT 0
        CONSTRAINT snapshot_issues_outside_sub_issues_bound
            CHECK (outside_sub_issues BETWEEN 0 AND 100);

-- The reconciler inserts it with the rest of the row (0033's policy); still no UPDATE. The
-- readers' SELECT is on the whole table.
GRANT INSERT (outside_sub_issues) ON snapshot_issues TO board_process;
