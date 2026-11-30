-- A usage-limit end the runner does not believe is released as `usage-limit-repeat`, and that
-- release counts toward the decision item as an expiry and a `result-refused` release do
-- (0008, 0014), under its own words (homelab#3272).
--
-- The runner does not believe a usage-limit end on an item that had a believed one in the
-- last day, or past its daily maximum: the text of the end is the agent's, so believing every
-- one would let an injected item hold the factory paused. Until now it left such a claim to
-- expire, so the run's seat stayed taken until then, and the decision said the run "ran out
-- of time", which it never did: a session read that as "the issue is too big" (2026-11-29).
--
-- Now a `usage-limit-repeat` release is a failed run like `result-refused`: the item is back
-- in the queue at once, `releases` goes up and `expiries` does not, and two failed runs in a
-- row, any mix of the three, write the decision. Its summary names each one: "ran out of
-- time", "left no result that could be accepted", or "ended on a usage limit again, which was
-- not believed". The decision stays urgent (0015). Every other reason counts nowhere, as
-- before; `usage-limit`, the believed end, among them.

-- ---- A disbelieved usage limit may name its decision ----

ALTER TABLE claims DROP CONSTRAINT claims_decision_on_failed_run;
ALTER TABLE claims ADD CONSTRAINT claims_decision_on_failed_run
    CHECK (
        decision_id IS NULL
        OR ending IS NOT DISTINCT FROM 'expired'
        OR (
            ending IS NOT DISTINCT FROM 'released'
            AND reason IN ('result-refused', 'usage-limit-repeat')
        )
    );

-- ---- The decision counts it, in its own words ----

-- As in 0015, with `usage-limit-repeat` among the failed runs and its wording. Its owner,
-- arguments and grants (none) are kept.
CREATE OR REPLACE FUNCTION board_decide_after_failed_runs(failed public.items, holder text, actor text)
    RETURNS text
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    counted text[];
    told text[];
    new_id text;
    keyed text;
BEGIN
    SELECT array_agg(c.run ORDER BY c.claimed_at, c.run),
           array_agg(
               format(
                   'run %s %s',
                   c.run,
                   CASE WHEN c.ending = 'expired' THEN 'ran out of time'
                        WHEN c.reason = 'usage-limit-repeat'
                            THEN 'ended on a usage limit again, which was not believed'
                        ELSE 'left no result that could be accepted'
                   END
               )
               ORDER BY c.claimed_at, c.run
           )
        INTO counted, told
        FROM public.claims AS c
        WHERE c.item_id = failed.id
          AND c.decision_id IS NULL
          AND (
              c.ending = 'expired'
              OR (c.ending = 'released' AND c.reason IN ('result-refused', 'usage-limit-repeat'))
          );
    IF COALESCE(cardinality(counted), 0) < 2 THEN
        RETURN NULL;
    END IF;

    LOOP
        new_id := public.board_new_item_id();
        EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
    END LOOP;
    -- An item with no subject has only a key, and so does its decision.
    keyed := CASE WHEN failed.subject_type IS NULL THEN 'expired:' || failed.id END;
    INSERT INTO public.items (
        id, assignee, subject_repo, subject_type, subject_ref, key, kind, fields,
        claimed_by, urgent, created_by
    ) VALUES (
        new_id,
        'operator',
        failed.subject_repo,
        COALESCE(failed.subject_type, 'finding'),
        COALESCE(failed.subject_ref, keyed),
        keyed,
        'decision',
        jsonb_build_object(
            'kind', 'decision',
            'ticket', CASE WHEN failed.subject_type = 'issue' THEN
                jsonb_build_object(
                    'repo', failed.subject_repo, 'number', failed.subject_ref::bigint
                )
            END,
            'summary', format(
                'The %s item %s failed twice in a row (%s), so the pipeline does not start '
                'it again by itself. Only the first option starts it again; any other '
                'answer, a reply or a reject closes it.',
                failed.kind, failed.id, array_to_string(told, ', then ')
            ),
            'options', jsonb_build_array(
                'Try again: the item goes back in the queue, for two more runs',
                'Stop: close the item as superseded'
            )
        ),
        holder,
        true,
        actor
    );
    INSERT INTO public.item_after (item_id, after_id) VALUES (failed.id, new_id);
    UPDATE public.claims AS c
        SET decision_id = new_id
        WHERE c.run = ANY (counted);
    RETURN new_id;
END
$$;

-- ---- The release ----

-- As in 0014, with `usage-limit-repeat` beside `result-refused`: it needs the decision's
-- holder and may write the decision. The arguments are the same, so its grants are kept.
CREATE OR REPLACE FUNCTION release_claim(item text, reason text, wake timestamptz, holder text DEFAULT NULL)
    RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    found_item public.items%ROWTYPE;
    failed_run boolean := release_claim.reason IN ('result-refused', 'usage-limit-repeat');
BEGIN
    IF actor IS NULL
        OR (actor <> 'process:dispatcher' AND actor !~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
    THEN
        RAISE EXCEPTION 'only the dispatcher or the run that holds a claim releases it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF reason IS NULL OR reason !~ '^[a-z][a-z0-9-]{0,39}$' THEN
        RAISE EXCEPTION 'a reason is a short lower-case name' USING ERRCODE = 'check_violation';
    END IF;
    IF (holder IS NOT NULL OR failed_run)
        AND (holder IS NULL OR holder !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
    THEN
        RAISE EXCEPTION 'the decision is held by a person' USING ERRCODE = 'check_violation';
    END IF;

    SELECT * INTO found_item
        FROM public.items AS i
        WHERE i.id = release_claim.item
        FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    IF found_item.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', item USING ERRCODE = 'BRD01';
    END IF;
    IF found_item.claimed_by IS NULL OR found_item.claimed_by !~ '^run:' THEN
        RAISE EXCEPTION 'item % is held by %, not by a run',
            item, COALESCE(found_item.claimed_by, 'nobody')
            USING ERRCODE = 'BRD03';
    END IF;
    IF actor <> 'process:dispatcher' AND actor <> found_item.claimed_by THEN
        RAISE EXCEPTION 'item % is held by another run', item
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF found_item.claim_expires <= now() THEN
        RAISE EXCEPTION 'the claim on item % has run out; it can only expire', item
            USING ERRCODE = 'BRD03';
    END IF;
    IF wake IS NOT NULL THEN
        IF found_item.kind <> 'deploy-check' THEN
            RAISE EXCEPTION 'only a deploy-check is released until a later time'
                USING ERRCODE = 'check_violation';
        END IF;
        IF wake <= now() OR wake > now() + interval '24 hours' THEN
            RAISE EXCEPTION 'a release until a later time is for at most a day ahead'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;

    UPDATE public.items AS i
        SET claimed_by = NULL,
            claim_expires = NULL,
            releases = i.releases + 1,
            not_before = COALESCE(release_claim.wake, i.not_before)
        WHERE i.id = release_claim.item;
    UPDATE public.claims AS c
        SET ended_at = now(), ending = 'released', reason = release_claim.reason
        WHERE c.item_id = release_claim.item AND c.ended_at IS NULL;
    IF failed_run THEN
        PERFORM public.board_decide_after_failed_runs(found_item, release_claim.holder, actor);
    END IF;
    RETURN true;
END
$$;
