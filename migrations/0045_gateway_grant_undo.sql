-- A grant's undo and what became of it (homelab#4539, chunk 1 of homelab#4533): the tool
-- gateway makes changes that can be taken back (a scale to 0, a suspend, a paused sync), and
-- the operator can take one back for as long as it stands, also after its grant has ended.
--
-- The rules of 0042 hold: no tier writes the table, the board makes and extends no grant, and
-- a grant without an undo is recorded, ended and revoked as before.

ALTER TABLE gateway_grants
    -- What undoing the change puts back, in the gateway's words. Written once, with the grant
    -- or later. Null for a grant that has no undo.
    ADD COLUMN undo text
        CONSTRAINT gateway_grants_undo_line
            CHECK (char_length(undo) BETWEEN 1 AND 300 AND undo !~ '[[:cntrl:]]'),
    -- What became of the change: `kept` when the run marked it to stay, `undone` once it was
    -- taken back. Null while neither is so.
    ADD COLUMN outcome text
        CONSTRAINT gateway_grants_outcome_allowed CHECK (outcome IN ('undone', 'kept')),
    ADD CONSTRAINT gateway_grants_outcome_needs_undo CHECK (outcome IS NULL OR undo IS NOT NULL);

-- As in 0042, with the undo and the outcome. It returns what it did: `recorded`, `ended` (an
-- undo or an outcome may have come with the end), `updated` (an undo or an outcome and no
-- end) or `unchanged`. Or why it did nothing: `none`, `differs`, `over`, and
--   `undo-differs`  the grant is held with another undo;
--   `no-undo`       an outcome for a grant that has no undo, here or in the send;
--   `undone`        the change is undone, and the send says that it was kept.
-- A send that leaves the undo or the outcome out says nothing about it: what is held stays.
--
-- The first `kept` of a grant writes one item for the operator, held by `holder`, in the same
-- transaction. The grant's row is locked, so two sends at once write one.
DROP FUNCTION record_gateway_grant(text, text, text, text, text, text, timestamptz, text);

CREATE FUNCTION record_gateway_grant(
    grant_id text,
    run text,
    capability text,
    target text,
    justification text,
    granted_by text,
    expires_at timestamptz,
    ended text,
    undo text DEFAULT NULL,
    outcome text DEFAULT NULL,
    holder text DEFAULT NULL
)
    RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    held public.gateway_grants;
    did text;
    kept_undo text;
    new_id text;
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
        IF record_gateway_grant.outcome IS NOT NULL AND record_gateway_grant.undo IS NULL THEN
            RETURN 'no-undo';
        END IF;
        INSERT INTO public.gateway_grants (
            id, run, capability, target, justification, granted_by, expires_at, ended, ended_at,
            undo, outcome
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
                CASE WHEN record_gateway_grant.ended IS NOT NULL THEN now() END,
                record_gateway_grant.undo,
                record_gateway_grant.outcome
            )
            ON CONFLICT (id) DO NOTHING;
        IF FOUND THEN
            did := 'recorded';
        ELSE
            -- Another send of the same ID came first: this one is held to it.
            SELECT * INTO STRICT held
                FROM public.gateway_grants AS g WHERE g.id = grant_id FOR UPDATE;
        END IF;
    END IF;

    IF did IS NULL THEN
        IF held.run IS DISTINCT FROM record_gateway_grant.run
            OR held.capability IS DISTINCT FROM record_gateway_grant.capability
            OR held.target IS DISTINCT FROM record_gateway_grant.target
            OR held.justification IS DISTINCT FROM record_gateway_grant.justification
            OR held.granted_by IS DISTINCT FROM record_gateway_grant.granted_by
            OR held.expires_at IS DISTINCT FROM record_gateway_grant.expires_at THEN
            RETURN 'differs';
        END IF;
        IF held.ended IS NOT NULL AND held.ended IS DISTINCT FROM record_gateway_grant.ended THEN
            RETURN 'over';
        END IF;
        -- Null when either is null: an undo not held yet, or one not sent.
        IF held.undo <> record_gateway_grant.undo THEN
            RETURN 'undo-differs';
        END IF;
        IF record_gateway_grant.outcome IS NOT NULL
            AND held.undo IS NULL
            AND record_gateway_grant.undo IS NULL THEN
            RETURN 'no-undo';
        END IF;
        IF held.outcome = 'undone' AND record_gateway_grant.outcome <> 'undone' THEN
            RETURN 'undone';
        END IF;
        did := CASE
            WHEN held.ended IS DISTINCT FROM record_gateway_grant.ended THEN 'ended'
            WHEN (held.undo IS NULL AND record_gateway_grant.undo IS NOT NULL)
                OR (
                    record_gateway_grant.outcome IS NOT NULL
                    AND held.outcome IS DISTINCT FROM record_gateway_grant.outcome
                ) THEN 'updated'
            ELSE 'unchanged'
        END;
        IF did = 'unchanged' THEN
            RETURN did;
        END IF;
        UPDATE public.gateway_grants AS g
            SET ended = record_gateway_grant.ended,
                ended_at = CASE WHEN did = 'ended' THEN now() ELSE g.ended_at END,
                undo = COALESCE(g.undo, record_gateway_grant.undo),
                outcome = COALESCE(record_gateway_grant.outcome, g.outcome)
            WHERE g.id = grant_id;
    END IF;

    -- `held` is the grant as it was before this send, and all null for a new one.
    IF record_gateway_grant.outcome = 'kept' AND held.outcome IS NULL THEN
        IF holder IS NULL OR holder !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
            RAISE EXCEPTION 'the item about a change that stays is held by a person'
                USING ERRCODE = 'check_violation';
        END IF;
        kept_undo := COALESCE(held.undo, record_gateway_grant.undo);
        LOOP
            new_id := public.board_new_item_id();
            EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
        END LOOP;
        -- About the grant and no ticket: a change that stays holds no issue. The summary and
        -- each option fit the 500 characters of a `Prose` (kinds.py) with every part at its
        -- bound, which is why the undo is in the option and not in the summary.
        INSERT INTO public.items (
            id, assignee, subject_type, subject_ref, key, kind, fields, claimed_by, created_by
        ) VALUES (
            new_id,
            'operator',
            'finding',
            'grant-kept:' || grant_id,
            'grant-kept:' || grant_id,
            'decision',
            jsonb_build_object(
                'kind', 'decision',
                'ticket', NULL,
                'summary', format(
                    'A run marked its change to stay: grant %s, %s on %s. '
                    '`revoke` on that grant ID undoes it.',
                    grant_id, record_gateway_grant.capability, record_gateway_grant.target
                ),
                'options', jsonb_build_array(
                    'Leave the change in place',
                    format(
                        'Undo it with `revoke` on grant %s (this answer alone undoes nothing). '
                        'The undo: %s',
                        grant_id, kept_undo
                    )
                )
            ),
            holder,
            'process:board'
        );
    END IF;
    RETURN did;
END
$$;

REVOKE ALL ON FUNCTION record_gateway_grant(
    text, text, text, text, text, text, timestamptz, text, text, text, text
) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_gateway_grant(
    text, text, text, text, text, text, timestamptz, text, text, text, text
) TO board_process;

-- As in 0042, but a grant whose change can still be undone is revoked though it has ended:
-- one with an undo that is not `undone`, `kept` or not. `ended` is the answer for a grant
-- that has ended and leaves nothing to undo. Its arguments are the same, so its grants are
-- kept.
CREATE OR REPLACE FUNCTION revoke_gateway_grant(grant_id text)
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
    IF held.ended IS NOT NULL
        AND (held.undo IS NULL OR held.outcome IS NOT DISTINCT FROM 'undone') THEN
        RETURN 'ended';
    END IF;
    UPDATE public.gateway_grants AS g
        SET revoked_at = now(), revoked_by = actor
        WHERE g.id = grant_id;
    RETURN 'revoked';
END
$$;
