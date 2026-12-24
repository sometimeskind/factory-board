-- The issue snapshot takes the state `waiting` (homelab#3538): the issue's next assess is
-- deferred to a date still ahead, and nothing else claims it. The reconciler counted such an
-- issue as `pipeline` until then. The server's list is `IssueState` in factory_board/kinds.py.

-- The list of 0033, with `waiting` added.
ALTER TABLE snapshot_issues
    DROP CONSTRAINT snapshot_issues_state_allowed,
    ADD CONSTRAINT snapshot_issues_state_allowed CHECK (state IN (
        'parked', 'operator', 'blocked', 'review', 'someone-else', 'queue', 'pipeline', 'waiting'
    ));
