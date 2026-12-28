-- A routine alert is a chore, not a page (homelab#4657). The Alertmanager hook writes one
-- `manual` item for the operator for a group whose alerts carry `routine="true"`, holds it
-- itself, as the nightly holds its keyed items, and closes it when the group resolves.
--
-- As in 0028, with that item beside the two stages'. It is about the finding its key names,
-- keyed `routine:<ref>` and never `alert:<ref>`: what reads a page's key (the folds, the
-- incident rooms, the leads) does not see it. It is never urgent, so it does not page the
-- operator from the board. The close needs nothing here: items_update_process (0003) lets a
-- process change a row it holds.
DROP POLICY items_insert_alertmanager_alert_only ON items;

CREATE POLICY items_insert_alertmanager_alert_only ON items
    AS RESTRICTIVE
    FOR INSERT TO board_process
    WITH CHECK (
        current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager'
        OR (
            assignee IN ('assess', 'incident')
            AND kind = assignee
            AND subject_type = 'alert'
            AND key = 'alert:' || subject_ref
            AND subject_ref ~ '^[0-9a-f]{16}$'
            AND claimed_by IS NULL
        )
        OR (
            assignee = 'operator'
            AND kind = 'manual'
            AND subject_type = 'finding'
            AND subject_repo IS NULL
            AND subject_ref = key
            AND key ~ '^routine:[0-9a-f]{16}$'
            AND claimed_by = 'process:alertmanager'
            AND NOT urgent
        )
    );
