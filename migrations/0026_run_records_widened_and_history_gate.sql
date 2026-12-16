-- The factory's history for assess runs (homelab#3677, a part of homelab#3540): the run
-- records take the rest of what the tick knows about a run, and an item says who closed it.
-- `factory_history`, the one tool of `process:history-gate`, reads both; the server holds
-- it to that caller and to a run that holds a live assess claim. It reads at the process
-- tier, which reads these tables already: nothing here grants a read.

-- ---- The run records, widened ----

-- A map of counts by name, as the tick counts a run's calls through a gate: at most 4 KiB,
-- each name as the server's `CountName` (factory_board/kinds.py), each count a whole number
-- from 0 to 1 000 000. Called by the CHECKs below as the inserting tier, so it keeps the
-- default EXECUTE for PUBLIC.
CREATE FUNCTION board_run_counts_ok(counts jsonb) RETURNS boolean
    LANGUAGE sql
    IMMUTABLE
    STRICT
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT CASE
        WHEN jsonb_typeof(counts) <> 'object' THEN false
        ELSE octet_length(counts::text) <= 4096
            AND NOT jsonb_path_exists(
                counts, '$.keyvalue() ? (!(@.key like_regex "^[a-z][a-z0-9_-]{0,39}$"))'
            )
            AND NOT jsonb_path_exists(counts, '$.* ? (@.type() != "number")')
            AND NOT jsonb_path_exists(counts, '$.* ? (@ < 0 || @ > 1000000 || @ != @.floor())')
    END
$$;

ALTER TABLE run_records
    -- How the harness said the run ended (its own word, which the tick's `outcome` reads).
    ADD COLUMN harness_end text
        CONSTRAINT run_records_harness_end_format
            CHECK (harness_end ~ '^[a-z][a-z0-9_-]{0,39}$'),
    -- The run's calls through the Grafana gate, counted by name.
    ADD COLUMN grafana jsonb
        CONSTRAINT run_records_grafana_counts CHECK (board_run_counts_ok(grafana)),
    -- What the egress check did with the run's writes, counted by name.
    ADD COLUMN egress jsonb
        CONSTRAINT run_records_egress_counts CHECK (board_run_counts_ok(egress)),
    -- What the run said it lacked: its result's `wanted`, at most five.
    ADD COLUMN wanted jsonb
        CONSTRAINT run_records_wanted_list CHECK (
            CASE
                WHEN jsonb_typeof(wanted) <> 'array' THEN false
                ELSE jsonb_array_length(wanted) <= 5 AND octet_length(wanted::text) <= 4096
            END
        );

-- The dispatcher writes them with the rest of the record, once; still no UPDATE.
GRANT INSERT (harness_end, grafana, egress, wanted) ON run_records TO board_process;

-- ---- Who closed an item ----

-- The identity that closed the item: board.actor in the transaction that closed it, the
-- board's own closes (a cascade, a stale claim) included. Null on an item closed before this
-- migration, or by the owner with no actor set. No tier writes it: the trigger does.
ALTER TABLE items ADD COLUMN closed_by text;

-- Not a definer: it reads the caller's own setting and changes only the row being closed.
CREATE FUNCTION items_stamp_closed_by() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    NEW.closed_by := NULLIF(current_setting('board.actor', true), '');
    RETURN NEW;
END
$$;

REVOKE ALL ON FUNCTION items_stamp_closed_by() FROM PUBLIC;

CREATE TRIGGER items_stamp_closed_by
    BEFORE UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL)
    EXECUTE FUNCTION items_stamp_closed_by();

-- The history reads closed items by their close.
CREATE INDEX items_by_close ON items (closed_at) WHERE closed_at IS NOT NULL;
