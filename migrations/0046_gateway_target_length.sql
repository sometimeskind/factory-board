-- A refused request's target and a grant's may be up to 2,000 characters, not 200
-- (homelab#4540, chunk 1 of homelab#4535): a run asks the tool gateway for a URL or a search
-- query too, and the board keeps it whole. Still one line, still optional on a refusal and
-- required on a grant. The server's bound is `RefusedTarget` in factory_board/kinds.py.

-- The CHECK of 0041, with the new bound.
ALTER TABLE gateway_refusals
    DROP CONSTRAINT gateway_refusals_target_line,
    ADD CONSTRAINT gateway_refusals_target_line
        CHECK (char_length(target) BETWEEN 1 AND 2000 AND target !~ '[[:cntrl:]]');

-- The CHECK of 0042, with the new bound.
ALTER TABLE gateway_grants
    DROP CONSTRAINT gateway_grants_target_line,
    ADD CONSTRAINT gateway_grants_target_line
        CHECK (char_length(target) BETWEEN 1 AND 2000 AND target !~ '[[:cntrl:]]');

-- As in 0045, but the operator's item about a change that stays names at most 200 characters
-- of the target, a longer one cut and ended with `...`: its summary holds 500, and an item
-- that does not fit its model breaks the operator's whole list. The grant keeps the target
-- whole. Nothing else is changed, and its arguments are the same, so its grants are kept.
CREATE OR REPLACE FUNCTION record_gateway_grant(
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
        -- bound, which is why the target is cut, and the undo is in the option and not in the
        -- summary.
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
                    grant_id,
                    record_gateway_grant.capability,
                    CASE
                        WHEN char_length(record_gateway_grant.target) > 200
                            THEN left(record_gateway_grant.target, 197) || '...'
                        ELSE record_gateway_grant.target
                    END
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
