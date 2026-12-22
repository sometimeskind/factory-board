-- A run's token for the tool gateway (homelab#3991, chunk 2 of homelab#3699).
--
-- A claim mints two tokens: the run's board token (0008), and one whose audience is the tool
-- gateway. The run's board token then never leaves for another service, and the gateway's
-- trust in a run ends when the run's claim does: the gateway asks the board whose token it
-- was handed, on every call.

-- The SHA-256 of the run's gateway token. NULL on a claim made before this migration, and on
-- one the dispatcher made without it. No tier has a grant on the column, as on token_sha256.
ALTER TABLE claims
    ADD COLUMN gateway_token_sha256 text
        CONSTRAINT claims_gateway_token_format CHECK (gateway_token_sha256 ~ '^[0-9a-f]{64}$'),
    ADD CONSTRAINT claims_gateway_token_once UNIQUE (gateway_token_sha256),
    -- One token is never good at both services.
    ADD CONSTRAINT claims_gateway_token_differs CHECK (gateway_token_sha256 <> token_sha256);

-- Set the gateway token's hash on a claim that is still running, once. The dispatcher calls
-- it in the transaction that made the claim, so a claim is never seen without it.
CREATE FUNCTION set_gateway_token(run text, gateway_token_sha256 text)
    RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
BEGIN
    IF actor IS DISTINCT FROM 'process:dispatcher' THEN
        RAISE EXCEPTION 'only the dispatcher sets a run''s gateway token'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF gateway_token_sha256 IS NULL OR gateway_token_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'a token hash is 64 lower-case hex characters'
            USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.claims AS c
        SET gateway_token_sha256 = set_gateway_token.gateway_token_sha256
        WHERE c.run = set_gateway_token.run
          AND c.ended_at IS NULL
          AND c.gateway_token_sha256 IS NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'run % has no running claim without a gateway token', run
            USING ERRCODE = 'BRD03';
    END IF;
END
$$;

REVOKE ALL ON FUNCTION set_gateway_token(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION set_gateway_token(text, text) TO board_process;

-- Whose token the gateway was handed. One row for a token the board minted, none for any
-- other:
--   audience `gateway`: the run, its item and its stage, and whether the claim still runs
--     (the same test as run_of_token: not ended, not run out, the item open and still the
--     run's);
--   audience `board`: a run's board token, which is not the gateway's to accept. Nothing
--     about the run is told.
-- The tool gateway only.
CREATE FUNCTION gateway_token_run(token_sha256 text)
    RETURNS TABLE (
        audience text, token_run text, token_item text, token_stage text, claimed boolean
    )
    LANGUAGE plpgsql
    STABLE
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
BEGIN
    IF actor IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the tool gateway asks whose gateway token this is'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN QUERY
        SELECT 'gateway'::text,
               c.run,
               c.item_id,
               i.kind,
               (c.ended_at IS NULL
                AND c.expires_at > now()
                AND i.closed_at IS NULL
                AND i.claimed_by IS NOT DISTINCT FROM 'run:' || c.run)
        FROM public.claims AS c
        JOIN public.items AS i ON i.id = c.item_id
        WHERE c.gateway_token_sha256 = gateway_token_run.token_sha256;
    IF FOUND THEN
        RETURN;
    END IF;
    RETURN QUERY
        SELECT 'board'::text, NULL::text, NULL::text, NULL::text, NULL::boolean
        FROM public.claims AS c
        WHERE c.token_sha256 = gateway_token_run.token_sha256;
END
$$;

REVOKE ALL ON FUNCTION gateway_token_run(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION gateway_token_run(text) TO board_process;
