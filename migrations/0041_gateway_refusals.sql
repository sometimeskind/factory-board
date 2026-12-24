-- What the tool gateway refused a run (homelab#4451, chunk 1 of homelab#4421): the request is
-- kept against the run that made it, and shown as `wanted` from the gateway, so refusals can
-- be counted.
--
-- A table of its own, and not a column of run_records: a refusal happens while the run is
-- going, and its record is written once, when the tick collects it. A refusal changes neither
-- the record nor the run's result.
--
-- No tier writes the table. The function below runs as the owner and checks its caller.
-- Nothing updates or deletes a row.

CREATE TABLE gateway_refusals (
    run text NOT NULL REFERENCES claims (run),
    -- Its place among the run's refusals, from 1. With the key it holds a run to 20.
    n smallint NOT NULL
        CONSTRAINT gateway_refusals_at_most_twenty CHECK (n BETWEEN 1 AND 20),
    -- What the run asked for, by the gateway's own name for it. The board has no list of them
    -- (`RefusedCapability`, factory_board/kinds.py, has the same pattern).
    capability text NOT NULL
        CONSTRAINT gateway_refusals_capability_format
            CHECK (capability ~ '^[a-z][a-z0-9_-]{0,39}$'),
    -- What the request was on, when it named something.
    target text
        CONSTRAINT gateway_refusals_target_line
            CHECK (char_length(target) BETWEEN 1 AND 200 AND target !~ '[[:cntrl:]]'),
    -- Why the run asked, in its own words.
    reason text NOT NULL
        CONSTRAINT gateway_refusals_reason_line
            CHECK (char_length(reason) BETWEEN 1 AND 300 AND reason !~ '[[:cntrl:]]'),
    refused_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run, n)
);

ALTER TABLE gateway_refusals ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_refusals FORCE ROW LEVEL SECURITY;

CREATE POLICY gateway_refusals_owner ON gateway_refusals
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- Every tier reads it, as it reads the claims: get_item shows a claim with its refusals.
GRANT SELECT ON gateway_refusals TO board_operator, board_agent, board_process;
CREATE POLICY gateway_refusals_select ON gateway_refusals
    FOR SELECT TO board_operator, board_agent, board_process
    USING (true);

-- Records one refused request of a run, whether or not its claim still runs, and returns what
-- it did: `recorded`; `full` when the run has 20 already (nothing is stored); `none` when no
-- claim was ever made for the run (nothing is stored). The tool gateway only.
CREATE FUNCTION record_gateway_refusal(run text, capability text, target text, reason text)
    RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    kept integer;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the tool gateway records a request it refused'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- The claim's row is locked, so two refusals of one run are counted one after the other.
    PERFORM 1
        FROM public.claims AS c
        WHERE c.run = record_gateway_refusal.run
        FOR NO KEY UPDATE;
    IF NOT FOUND THEN
        RETURN 'none';
    END IF;
    SELECT count(*) INTO kept
        FROM public.gateway_refusals AS g
        WHERE g.run = record_gateway_refusal.run;
    IF kept >= 20 THEN
        RETURN 'full';
    END IF;
    INSERT INTO public.gateway_refusals (run, n, capability, target, reason)
        VALUES (
            record_gateway_refusal.run,
            kept + 1,
            record_gateway_refusal.capability,
            record_gateway_refusal.target,
            record_gateway_refusal.reason
        );
    RETURN 'recorded';
END
$$;

REVOKE ALL ON FUNCTION record_gateway_refusal(text, text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_gateway_refusal(text, text, text, text) TO board_process;
