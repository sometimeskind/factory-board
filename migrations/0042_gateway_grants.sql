-- What the tool gateway granted a run (homelab#4471, chunk 3 of homelab#4421): the board's copy
-- of each grant, as the gateway sends it, and the operator's revoke.
--
-- The gateway owns the grants. A row here gives a run nothing: a board that claude.ai reaches
-- is not the authority for a write on the cluster. What the board adds is the revoke, which
-- only takes away: the gateway reads it back and ends the grant.
--
-- No tier writes the table. The two functions below run as the owner and check their caller.
-- A grant's facts are written once. After that the gateway can only mark it ended, once, and
-- the operator can only revoke it, once. Nothing deletes a row.

CREATE TABLE gateway_grants (
    -- The gateway's own ID for it (`GrantId`, factory_board/kinds.py, has the same pattern).
    id text PRIMARY KEY
        CONSTRAINT gateway_grants_id_format CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
    run text NOT NULL REFERENCES claims (run),
    -- What the run may do and on what, by the gateway's own names, as in gateway_refusals.
    capability text NOT NULL
        CONSTRAINT gateway_grants_capability_format
            CHECK (capability ~ '^[a-z][a-z0-9_-]{0,39}$'),
    target text NOT NULL
        CONSTRAINT gateway_grants_target_line
            CHECK (char_length(target) BETWEEN 1 AND 200 AND target !~ '[[:cntrl:]]'),
    justification text NOT NULL
        CONSTRAINT gateway_grants_justification_line
            CHECK (char_length(justification) BETWEEN 1 AND 300
                AND justification !~ '[[:cntrl:]]'),
    -- What or who decided it, as the gateway names it.
    granted_by text NOT NULL
        CONSTRAINT gateway_grants_granted_by_line
            CHECK (char_length(granted_by) BETWEEN 1 AND 100 AND granted_by !~ '[[:cntrl:]]'),
    expires_at timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    -- Why it ended, once the gateway says that it has.
    ended text
        CONSTRAINT gateway_grants_ended_allowed
            CHECK (ended IN ('expired', 'revoked', 'claim-ended')),
    ended_at timestamptz,
    -- The operator's revoke, whatever the gateway has said or says later.
    revoked_at timestamptz,
    revoked_by text
        CONSTRAINT gateway_grants_revoked_by_person
            CHECK (revoked_by ~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'),
    -- A grant is for one run, and a run lasts hours: a time further off is a mistake. One in
    -- the past is a grant sent late.
    CONSTRAINT gateway_grants_expires_within_a_week
        CHECK (expires_at BETWEEN recorded_at - interval '168 hours'
            AND recorded_at + interval '168 hours'),
    CONSTRAINT gateway_grants_ended_together CHECK ((ended IS NULL) = (ended_at IS NULL)),
    CONSTRAINT gateway_grants_revoked_together
        CHECK ((revoked_at IS NULL) = (revoked_by IS NULL))
);

CREATE INDEX gateway_grants_by_run ON gateway_grants (run);

ALTER TABLE gateway_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_grants FORCE ROW LEVEL SECURITY;

CREATE POLICY gateway_grants_owner ON gateway_grants
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- Every tier reads it, as it reads the claims: get_item shows a claim with its grants.
GRANT SELECT ON gateway_grants TO board_operator, board_agent, board_process;
CREATE POLICY gateway_grants_select ON gateway_grants
    FOR SELECT TO board_operator, board_agent, board_process
    USING (true);

-- Records a grant the gateway made, or marks one it sent before as ended, and returns what it
-- did: `recorded` (a new grant, ended already when `ended` says so); `ended` (one that was not
-- marked ended now is); `unchanged` (the same send again). Or why it did nothing: `none` when
-- no claim was ever made for the run; `differs` when the grant is held with another fact;
-- `over` when it has ended and the send says that it has not, or that it ended otherwise.
-- It never touches a revoke. The tool gateway only.
CREATE FUNCTION record_gateway_grant(
    grant_id text,
    run text,
    capability text,
    target text,
    justification text,
    granted_by text,
    expires_at timestamptz,
    ended text
)
    RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    held public.gateway_grants;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the tool gateway records a grant'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM 1 FROM public.claims AS c WHERE c.run = record_gateway_grant.run;
    IF NOT FOUND THEN
        RETURN 'none';
    END IF;
    SELECT * INTO held FROM public.gateway_grants AS g WHERE g.id = grant_id FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO public.gateway_grants (
            id, run, capability, target, justification, granted_by, expires_at, ended, ended_at
        )
            VALUES (
                grant_id,
                record_gateway_grant.run,
                record_gateway_grant.capability,
                record_gateway_grant.target,
                record_gateway_grant.justification,
                record_gateway_grant.granted_by,
                record_gateway_grant.expires_at,
                record_gateway_grant.ended,
                CASE WHEN record_gateway_grant.ended IS NOT NULL THEN now() END
            )
            ON CONFLICT (id) DO NOTHING;
        IF FOUND THEN
            RETURN 'recorded';
        END IF;
        -- Another send of the same ID came first: this one is held to it.
        SELECT * INTO STRICT held
            FROM public.gateway_grants AS g WHERE g.id = grant_id FOR UPDATE;
    END IF;
    IF held.run IS DISTINCT FROM record_gateway_grant.run
        OR held.capability IS DISTINCT FROM record_gateway_grant.capability
        OR held.target IS DISTINCT FROM record_gateway_grant.target
        OR held.justification IS DISTINCT FROM record_gateway_grant.justification
        OR held.granted_by IS DISTINCT FROM record_gateway_grant.granted_by
        OR held.expires_at IS DISTINCT FROM record_gateway_grant.expires_at THEN
        RETURN 'differs';
    END IF;
    IF held.ended IS NOT DISTINCT FROM record_gateway_grant.ended THEN
        RETURN 'unchanged';
    END IF;
    IF held.ended IS NOT NULL THEN
        RETURN 'over';
    END IF;
    UPDATE public.gateway_grants AS g
        SET ended = record_gateway_grant.ended, ended_at = now()
        WHERE g.id = grant_id;
    RETURN 'ended';
END
$$;

REVOKE ALL ON FUNCTION
    record_gateway_grant(text, text, text, text, text, text, timestamptz, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    record_gateway_grant(text, text, text, text, text, text, timestamptz, text) TO board_process;

-- The operator takes a grant away. Returns `revoked`; `repeat` when it was revoked already and
-- `ended` when the gateway marked it ended before (both change nothing); or `none` when there
-- is no such grant. A grant past its expiry that the gateway has not marked ended is revoked
-- like any other. The operator only.
CREATE FUNCTION revoke_gateway_grant(grant_id text)
    RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    held public.gateway_grants;
BEGIN
    IF actor IS NULL OR actor !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the operator revokes a grant'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO held FROM public.gateway_grants AS g WHERE g.id = grant_id FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'none';
    END IF;
    IF held.revoked_at IS NOT NULL THEN
        RETURN 'repeat';
    END IF;
    IF held.ended IS NOT NULL THEN
        RETURN 'ended';
    END IF;
    UPDATE public.gateway_grants AS g
        SET revoked_at = now(), revoked_by = actor
        WHERE g.id = grant_id;
    RETURN 'revoked';
END
$$;

REVOKE ALL ON FUNCTION revoke_gateway_grant(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION revoke_gateway_grant(text) TO board_operator;
