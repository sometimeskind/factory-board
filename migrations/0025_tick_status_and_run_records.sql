-- What only the tick knows, kept on the board for the overview page (homelab#3672, a part of
-- homelab#3090): the status snapshot of its last pass, and the record of each run it
-- collected.
--
-- Access as for the items: grants by column and row-level security. Only the process tier
-- writes, and its policies hold the writer to `process:dispatcher`; the operator's tier and
-- the process tier read. The agent tier has no grant on either table. No function here runs
-- as the owner.

-- ---- The tick's status ----

-- One row at most: the snapshot of the dispatcher's last pass. Each report replaces it.
CREATE TABLE tick_status (
    -- One row at most: the key can only be true.
    only_row boolean PRIMARY KEY DEFAULT true
        CONSTRAINT tick_status_one_row CHECK (only_row),
    -- The time of the pass, as the tick says it.
    pass_at timestamptz NOT NULL,
    -- The gate that held the dispatcher on that pass, or null when none did.
    gate text
        CONSTRAINT tick_status_gate_format CHECK (gate ~ '^[a-z][a-z0-9-]{0,39}$'),
    -- Since which pass the gate has been what it is: kept while passes report the same
    -- gate, and set to the pass's time when it changes. The trigger below writes it.
    gate_since timestamptz NOT NULL,
    -- The whole snapshot, as the server checked it (`TickStatus`, factory_board/kinds.py):
    -- counts and names only.
    snapshot jsonb NOT NULL
        CONSTRAINT tick_status_snapshot_object CHECK (jsonb_typeof(snapshot) = 'object')
        CONSTRAINT tick_status_snapshot_size CHECK (octet_length(snapshot::text) <= 262144),
    -- When the board received it, at the database's time. The trigger below writes it.
    received_at timestamptz NOT NULL
);

ALTER TABLE tick_status ENABLE ROW LEVEL SECURITY;
ALTER TABLE tick_status FORCE ROW LEVEL SECURITY;

CREATE POLICY tick_status_owner ON tick_status
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- The operator reads it for the page; the process tier reads the row it replaces.
GRANT SELECT ON tick_status TO board_operator, board_process;
CREATE POLICY tick_status_select ON tick_status
    FOR SELECT TO board_operator, board_process
    USING (true);

-- The dispatcher writes the pass, the gate and the snapshot, and nothing else: `gate_since`
-- and `received_at` are the trigger's.
GRANT INSERT (pass_at, gate, snapshot) ON tick_status TO board_process;
GRANT UPDATE (pass_at, gate, snapshot) ON tick_status TO board_process;
CREATE POLICY tick_status_insert_dispatcher ON tick_status
    FOR INSERT TO board_process
    WITH CHECK (current_setting('board.actor', true) = 'process:dispatcher');
CREATE POLICY tick_status_update_dispatcher ON tick_status
    FOR UPDATE TO board_process
    USING (current_setting('board.actor', true) = 'process:dispatcher');

-- Stamps a report: when it was received, and since when its gate holds. A pass whose gate
-- is the stored one keeps `gate_since`; any other pass, the first included, sets it to its
-- own time. Whatever a writer puts in the two columns is overwritten, the owner's too.
CREATE FUNCTION tick_status_stamp() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    NEW.received_at := clock_timestamp();
    IF TG_OP = 'UPDATE' AND NEW.gate IS NOT DISTINCT FROM OLD.gate THEN
        NEW.gate_since := OLD.gate_since;
    ELSE
        NEW.gate_since := NEW.pass_at;
    END IF;
    RETURN NEW;
END
$$;

REVOKE ALL ON FUNCTION tick_status_stamp() FROM PUBLIC;

CREATE TRIGGER tick_status_stamp
    BEFORE INSERT OR UPDATE ON tick_status
    FOR EACH ROW
    EXECUTE FUNCTION tick_status_stamp();

-- ---- The runs' records ----

-- One record per claim, written once when the tick collects the run. A run with no claim
-- has no record (the foreign key), and a record is never changed: no tier may update or
-- delete one.
CREATE TABLE run_records (
    run text PRIMARY KEY REFERENCES claims (run),
    -- How the run ended, as the tick names it.
    outcome text NOT NULL
        CONSTRAINT run_records_outcome_format CHECK (outcome ~ '^[a-z][a-z0-9-]{0,39}$'),
    -- What the run cost, in dollars, when the tick knows it.
    cost_usd double precision
        CONSTRAINT run_records_cost_bound CHECK (cost_usd BETWEEN 0 AND 1000),
    -- The usage points of the 5-hour and the weekly window when the run started and ended.
    w5_start double precision
        CONSTRAINT run_records_w5_start_bound CHECK (w5_start BETWEEN 0 AND 1000),
    w5_end double precision
        CONSTRAINT run_records_w5_end_bound CHECK (w5_end BETWEEN 0 AND 1000),
    w7_start double precision
        CONSTRAINT run_records_w7_start_bound CHECK (w7_start BETWEEN 0 AND 1000),
    w7_end double precision
        CONSTRAINT run_records_w7_end_bound CHECK (w7_end BETWEEN 0 AND 1000),
    -- How long it ran.
    minutes double precision NOT NULL
        CONSTRAINT run_records_minutes_bound CHECK (minutes BETWEEN 0 AND 2880),
    -- The model the run started on.
    model text
        CONSTRAINT run_records_model_format
            CHECK (model ~ '^[a-z0-9][a-z0-9.-]{0,79}(\[[a-z0-9]{1,8}\])?$'),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- The page reads them over a time range.
CREATE INDEX run_records_by_time ON run_records (recorded_at);

ALTER TABLE run_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE run_records FORCE ROW LEVEL SECURITY;

CREATE POLICY run_records_owner ON run_records
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- The operator reads them for the page; the process tier reads the one it sent again.
GRANT SELECT ON run_records TO board_operator, board_process;
CREATE POLICY run_records_select ON run_records
    FOR SELECT TO board_operator, board_process
    USING (true);

-- The dispatcher inserts a record. `recorded_at` is the database's.
GRANT INSERT (run, outcome, cost_usd, w5_start, w5_end, w7_start, w7_end, minutes, model)
    ON run_records TO board_process;
CREATE POLICY run_records_insert_dispatcher ON run_records
    FOR INSERT TO board_process
    WITH CHECK (current_setting('board.actor', true) = 'process:dispatcher');
