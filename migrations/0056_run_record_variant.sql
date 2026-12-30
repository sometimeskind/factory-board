-- The variant a run ran under (homelab#3107): with `model`, which the record has since 0025,
-- these say which of a stage's variants its cost and its outcome count for.

ALTER TABLE run_records
    -- The effort the role's settings named.
    ADD COLUMN effort text
        CONSTRAINT run_records_effort_format
            CHECK (effort ~ '^[a-z][a-z0-9-]{0,39}$'),
    -- The program that ran the model (`claude`, `agy`). How it said the run ended is
    -- `harness_end`.
    ADD COLUMN harness text
        CONSTRAINT run_records_harness_format
            CHECK (harness ~ '^[a-z][a-z0-9-]{0,39}$'),
    -- A hash of the role's text and scripts, without the settings that name the model and the
    -- effort: the first 12 hex digits.
    ADD COLUMN role_sha text
        CONSTRAINT run_records_role_sha_format
            CHECK (role_sha ~ '^[0-9a-f]{12}$');

-- The dispatcher writes them with the rest of the record, once; still no UPDATE.
GRANT INSERT (effort, harness, role_sha) ON run_records TO board_process;
