-- The issue snapshot (homelab#4122, chunk 3a of homelab#3090): every open issue in the
-- factory's repos with its state, as the reconciler computes it, for the overview page's
-- issues panel and for a gauge of each issue's state.
--
-- The reconciler replaces the snapshot of the repos it names on each report; the board keeps
-- the latest only. A repo's row says when its snapshot was received, so a repo with no open
-- issue still has an age, and a stale snapshot shows.
--
-- Access as for the items: grants by column and row-level security. Only the process tier
-- writes, and its policies hold the writer to `process:reconciler`; the operator's tier reads
-- for the page and the process tier for the metrics. The agent tier has no grant on either
-- table. No function here runs as the owner.

-- ---- The repos a snapshot covers ----

CREATE TABLE issue_snapshots (
    -- `owner/name` as GitHub spells it.
    repo text PRIMARY KEY
        CONSTRAINT issue_snapshots_repo_format
            CHECK (repo ~ '^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'),
    -- When the board received the repo's snapshot, at the database's time. No tier has a
    -- grant on it: the default writes it.
    received_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE issue_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE issue_snapshots FORCE ROW LEVEL SECURITY;

CREATE POLICY issue_snapshots_owner ON issue_snapshots
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- The operator reads it for the page; the process tier for the metrics, and the reconciler
-- the rows it replaces.
GRANT SELECT ON issue_snapshots TO board_operator, board_process;
CREATE POLICY issue_snapshots_select ON issue_snapshots
    FOR SELECT TO board_operator, board_process
    USING (true);

-- The reconciler replaces a repo's row: a DELETE, then an INSERT of the repo alone.
GRANT INSERT (repo) ON issue_snapshots TO board_process;
GRANT DELETE ON issue_snapshots TO board_process;
CREATE POLICY issue_snapshots_insert_reconciler ON issue_snapshots
    FOR INSERT TO board_process
    WITH CHECK (current_setting('board.actor', true) = 'process:reconciler');
CREATE POLICY issue_snapshots_delete_reconciler ON issue_snapshots
    FOR DELETE TO board_process
    USING (current_setting('board.actor', true) = 'process:reconciler');

-- ---- The issues in it ----

-- One row per open issue of a repo that has a snapshot. The server checks the same patterns
-- and bounds (`ReportedIssue`, factory_board/kinds.py).
CREATE TABLE snapshot_issues (
    repo text NOT NULL REFERENCES issue_snapshots (repo),
    number integer NOT NULL
        CONSTRAINT snapshot_issues_number_positive CHECK (number > 0),
    title text NOT NULL
        CONSTRAINT snapshot_issues_title_line
            CHECK (char_length(title) BETWEEN 1 AND 256 AND title !~ '[[:cntrl:]]'),
    -- When the issue was opened on GitHub.
    created_at timestamptz NOT NULL,
    -- The reconciler's state for the issue (scripts/backlog-queue.py's, and `pipeline`
    -- while a stage's item is open on it).
    state text NOT NULL
        CONSTRAINT snapshot_issues_state_allowed CHECK (state IN (
            'parked', 'operator', 'blocked', 'review', 'someone-else', 'queue', 'pipeline'
        )),
    -- Why it is in that state, as a short phrase.
    reason text NOT NULL
        CONSTRAINT snapshot_issues_reason_line
            CHECK (char_length(reason) BETWEEN 1 AND 200 AND reason !~ '[[:cntrl:]]'),
    -- The issue's labels: at most 20, each of at most 50 characters (GitHub's own bound).
    labels text[] NOT NULL DEFAULT '{}'
        CONSTRAINT snapshot_issues_labels_bound CHECK (
            cardinality(labels) <= 20
            AND array_position(labels, NULL) IS NULL
            AND char_length(array_to_string(labels, '')) <= 1000
        ),
    -- The parent issue's number, in the same repo, when it has one.
    parent integer
        CONSTRAINT snapshot_issues_parent_other CHECK (parent > 0 AND parent <> number),
    PRIMARY KEY (repo, number)
);

-- The page reads them oldest first.
CREATE INDEX snapshot_issues_by_age ON snapshot_issues (created_at);

ALTER TABLE snapshot_issues ENABLE ROW LEVEL SECURITY;
ALTER TABLE snapshot_issues FORCE ROW LEVEL SECURITY;

CREATE POLICY snapshot_issues_owner ON snapshot_issues
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

GRANT SELECT ON snapshot_issues TO board_operator, board_process;
CREATE POLICY snapshot_issues_select ON snapshot_issues
    FOR SELECT TO board_operator, board_process
    USING (true);

-- The reconciler deletes a repo's issues and inserts the new ones; nothing is updated.
GRANT INSERT (repo, number, title, created_at, state, reason, labels, parent)
    ON snapshot_issues TO board_process;
GRANT DELETE ON snapshot_issues TO board_process;
CREATE POLICY snapshot_issues_insert_reconciler ON snapshot_issues
    FOR INSERT TO board_process
    WITH CHECK (current_setting('board.actor', true) = 'process:reconciler');
CREATE POLICY snapshot_issues_delete_reconciler ON snapshot_issues
    FOR DELETE TO board_process
    USING (current_setting('board.actor', true) = 'process:reconciler');
