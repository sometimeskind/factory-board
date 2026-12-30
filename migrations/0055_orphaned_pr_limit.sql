-- The reconciler asks the operator about an open PR that nothing moves, once assess has looked
-- at its head as often as it may (homelab#3662), under the key
-- orphaned-pr-limit:<repo>:<pr>:<12 of the head>. It takes that question back when the head
-- moves or the PR is merged or closed. The function is 0039's with this row added.
CREATE OR REPLACE FUNCTION board_supersede_causes(key text) RETURNS text[]
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN key ~ '^dependency-block:[^:/#]+:[0-9]+:[0-9a-f]{12}$' THEN
            ARRAY['head-moved', 'approved', 'merged', 'closed']
        WHEN key ~ '^continuation-limit:[^:/#]+:[0-9]+$' THEN ARRAY['merged', 'closed']
        WHEN key ~ '^fixable-limit:[^:/#]+:[0-9]+$' THEN ARRAY['merged', 'closed']
        WHEN key ~ '^closed-unmerged:[^:/#]+:[0-9]+$' THEN ARRAY['reopened', 'merged']
        WHEN key ~ '^reverted-version:[^:/#]+:[0-9]+:[0-9]+$' THEN
            ARRAY['approved', 'merged', 'closed']
        WHEN key ~ '^unverified-image:[^:/#]+:[0-9]+:[0-9a-f]{12}$' THEN
            ARRAY['head-moved', 'approved', 'verified', 'merged', 'closed']
        WHEN key ~ '^chain-build:[^:/#]+:[0-9]+$' THEN ARRAY['carried']
        WHEN key ~ '^chain-digest:[^:/#]+:[0-9]+$' THEN ARRAY['carried']
        WHEN key ~ '^orphaned-limit:[^:/#]+:[0-9]+$' THEN ARRAY['closed', 'assessed']
        WHEN key ~ '^orphaned-pr-limit:[^:/#]+:[0-9]+:[0-9a-f]{12}$' THEN
            ARRAY['head-moved', 'merged', 'closed']
    END
$$;
