-- The approver stage's kind (homelab#4538, chunk 1 of homelab#4532). The tool gateway has a
-- request it can't decide by a rule: it opens an `approver` item, the dispatcher starts a run
-- with a fresh context on it, and that run gives its verdict to the gateway.
--
-- The board carries the request's ID and nothing else. It never sees what was asked for, or
-- the verdict, so a board that claude.ai reaches can't make a grant:
--   - the fields hold the ID alone (`items_approver_request_only`);
--   - the result is one of four fixed texts (`items_approver_result_fixed`);
--   - `process:gateway` opens and withdraws an item, by the two functions below, and nobody
--     else writes one, the operator included. The run that holds one may close it.
--
-- One item per request, ever: a failed approver is not tried again.

-- ---- The kind, and what it holds ----

-- The lists of 0031, with `approver` added. A stage's item has the stage as its kind
-- (items_kind_fits_assignee), which holds for this one unchanged.
ALTER TABLE items
    DROP CONSTRAINT items_assignee_allowed,
    ADD CONSTRAINT items_assignee_allowed CHECK (assignee IN (
        'operator',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan', 'approver'
    )),
    DROP CONSTRAINT items_kind_allowed,
    ADD CONSTRAINT items_kind_allowed CHECK (kind IN (
        'pr-approve', 'pr-merge', 'terraform-apply', 'kubectl', 'music-tool',
        'decision', 'session', 'manual',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan', 'approver'
    )),
    -- `RequestId` (factory_board/kinds.py) has the same pattern. Always urgent, so the
    -- `claimable` view ranks it with the urgent items as it stands. COALESCE, so a missing
    -- value fails the check instead of passing it as null.
    ADD CONSTRAINT items_approver_request_only CHECK (
        kind <> 'approver'
        OR COALESCE(
            subject_type IS NULL
            AND urgent
            AND fields - 'request' = '{"kind": "approver"}'::jsonb
            AND jsonb_typeof(fields -> 'request') = 'string'
            AND fields ->> 'request' ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'
            AND key = 'approver:' || (fields ->> 'request'),
            false
        )
    ),
    -- `ApproverResult` (factory_board/kinds.py) is the first of these, the run's own close.
    ADD CONSTRAINT items_approver_result_fixed CHECK (
        kind <> 'approver'
        OR (closed_at IS NULL AND result IS NULL)
        OR COALESCE(
            (resolution = 'done'
                AND result = '{"kind": "approver", "outcome": "finished"}'::jsonb)
            OR (resolution = 'superseded'
                AND result IN (
                    '{"cause": "withdrawn"}'::jsonb,
                    '{"cause": "expired"}'::jsonb,
                    '{"cause": "released"}'::jsonb
                )),
            false
        )
    );

-- At most one item per request, open or closed (items_open_key covers the open ones only).
CREATE UNIQUE INDEX items_approver_once ON items (key) WHERE kind = 'approver';

-- ---- Nobody else writes one ----

-- No tier inserts one: open_approver does, as the owner. Nor does any tier take the key of a
-- request for another item, which would stand in its way.
CREATE POLICY items_insert_no_approver ON items
    AS RESTRICTIVE
    FOR INSERT TO board_operator, board_agent, board_process
    WITH CHECK (assignee <> 'approver' AND (key IS NULL OR key !~ '^approver:'));

-- The run that holds one closes it, and no other tier changes one: not the operator's reject,
-- bump or defer, nor the reconciler's close of an item nobody holds.
CREATE POLICY items_update_approver_by_its_run ON items
    AS RESTRICTIVE
    FOR UPDATE TO board_operator, board_agent, board_process
    USING (
        assignee <> 'approver'
        OR (claimed_by = current_setting('board.actor', true) AND claimed_by ~ '^run:')
    );

-- A reply is text on the item, which its run would read.
CREATE POLICY replies_insert_not_on_approver ON replies
    AS RESTRICTIVE
    FOR INSERT TO board_operator, board_agent, board_process
    WITH CHECK (
        NOT EXISTS (
            SELECT FROM items AS i WHERE i.id = replies.item_id AND i.kind = 'approver'
        )
    );

-- ---- The gateway's two steps ----

-- Opens the item for a request a run made. Returns what it did, the request's item, and the
-- alert labels (`alertname`, `namespace`, `severity`) of the `incident` item the asking run
-- holds: `{}` when it holds none. The action is `opened`; `repeat` when the request's item is
-- open already; `closed` when the request had its item and that closed, which opens nothing;
-- or `none`, with no item, when no claim was ever made for the run. The asking run is not
-- kept on the item. The tool gateway only.
CREATE FUNCTION open_approver(
    request text, run text, OUT action text, OUT item text, OUT labels jsonb
)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    new_id text;
    still_open boolean;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the tool gateway opens an approver item'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF open_approver.request IS NULL
        OR open_approver.request !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$' THEN
        RAISE EXCEPTION 'a request''s ID is up to 64 letters, digits, ''.'', ''_'' or ''-'''
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM 1 FROM public.claims AS c WHERE c.run = open_approver.run;
    IF NOT FOUND THEN
        action := 'none';
        RETURN;
    END IF;

    SELECT jsonb_object_agg(l.name, l.value) INTO labels
        FROM public.items AS i,
             jsonb_each(i.fields #> '{alert,labels}') AS l(name, value)
        WHERE i.kind = 'incident'
          AND i.closed_at IS NULL
          AND i.claimed_by = 'run:' || open_approver.run
          AND i.claim_expires > now()
          AND l.name IN ('alertname', 'namespace', 'severity')
          AND jsonb_typeof(l.value) = 'string';
    labels := COALESCE(labels, '{}'::jsonb);

    LOOP
        new_id := public.board_new_item_id();
        EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
    END LOOP;
    INSERT INTO public.items (id, assignee, kind, fields, key, urgent, created_by)
        VALUES (
            new_id,
            'approver',
            'approver',
            jsonb_build_object('kind', 'approver', 'request', open_approver.request),
            'approver:' || open_approver.request,
            true,
            'process:gateway'
        )
        ON CONFLICT DO NOTHING;
    IF FOUND THEN
        action := 'opened';
        item := new_id;
        RETURN;
    END IF;
    SELECT i.id, i.closed_at IS NULL INTO STRICT item, still_open
        FROM public.items AS i
        WHERE i.kind = 'approver' AND i.key = 'approver:' || open_approver.request;
    action := CASE WHEN still_open THEN 'repeat' ELSE 'closed' END;
END
$$;

REVOKE ALL ON FUNCTION open_approver(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION open_approver(text, text) TO board_process;

-- Withdraws a request's item, whether or not a run holds it: it closes as superseded with
-- `{"cause": "withdrawn"}`, which ends the claim and with it both of the run's tokens. Returns
-- `withdrawn`; `closed` for one that was closed before, which changes nothing; or `none` when
-- there is no such item. An item of another kind is refused (BRD07: the store reads this code
-- as "not closable"). The tool gateway only.
CREATE FUNCTION withdraw_approver(item text) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    found_item public.items%ROWTYPE;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the tool gateway withdraws an approver item'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO found_item
        FROM public.items AS i
        WHERE i.id = withdraw_approver.item
        FOR UPDATE;
    IF NOT FOUND THEN
        RETURN 'none';
    END IF;
    IF found_item.kind <> 'approver' THEN
        RAISE EXCEPTION 'item % is a % item: only an approver item is withdrawn',
            item, found_item.kind
            USING ERRCODE = 'BRD07';
    END IF;
    IF found_item.closed_at IS NOT NULL THEN
        RETURN 'closed';
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'superseded',
            result = jsonb_build_object('cause', 'withdrawn')
        WHERE i.id = withdraw_approver.item;
    RETURN 'withdrawn';
END
$$;

REVOKE ALL ON FUNCTION withdraw_approver(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION withdraw_approver(text) TO board_process;

-- ---- A seat of its own ----

-- A run waits on its approver while it sits in a normal or an urgent seat itself, so an
-- approver never needs one of those: it has the type `approver`, beside the two of 0011.
ALTER TABLE claims
    DROP CONSTRAINT claims_seat_type_allowed,
    ADD CONSTRAINT claims_seat_type_allowed
        CHECK (seat_type IN ('normal', 'urgent', 'approver'));

-- As in 0031, with one change: the seat type `approver`, which takes an `approver` item and no
-- other, and an `approver` item is claimed from such a seat only. Same arguments, so the
-- grants of 0011 stay.
CREATE OR REPLACE FUNCTION claim_item(
    item text,
    run text,
    cap_minutes integer,
    token_sha256 text,
    current_hash text,
    seat text,
    seat_type text
) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    found_item public.items%ROWTYPE;
    seated text;
BEGIN
    IF actor IS DISTINCT FROM 'process:dispatcher' THEN
        RAISE EXCEPTION 'only the dispatcher claims an item for a run'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF run IS NULL OR run !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'a run ID is letters, digits, ''.'', ''_'' or ''-'''
            USING ERRCODE = 'check_violation';
    END IF;
    IF token_sha256 IS NULL OR token_sha256 !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'a token hash is 64 lower-case hex characters'
            USING ERRCODE = 'check_violation';
    END IF;
    IF cap_minutes IS NULL OR cap_minutes NOT BETWEEN 1 AND 1440 THEN
        RAISE EXCEPTION 'a time cap is 1 to 1440 minutes' USING ERRCODE = 'check_violation';
    END IF;
    IF current_hash IS NOT NULL AND current_hash !~ '^[A-Za-z0-9._:-]{1,128}$' THEN
        RAISE EXCEPTION 'a staleness hash is up to 128 letters, digits, ''.'', ''_'', '':'' or ''-'''
            USING ERRCODE = 'check_violation';
    END IF;
    IF seat IS NULL OR seat !~ '^[a-z]+(-[a-z]+)*$' OR char_length(seat) > 40 THEN
        RAISE EXCEPTION 'a seat is a city''s name of up to 40 lower-case letters and ''-'''
            USING ERRCODE = 'check_violation';
    END IF;
    IF seat_type IS NULL OR seat_type NOT IN ('normal', 'urgent', 'approver') THEN
        RAISE EXCEPTION 'a seat''s type is normal, urgent or approver'
            USING ERRCODE = 'check_violation';
    END IF;

    SELECT * INTO found_item
        FROM public.items AS i
        WHERE i.id = claim_item.item
        FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no item % to claim', item USING ERRCODE = 'BRD03';
    END IF;
    IF found_item.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', item USING ERRCODE = 'BRD01';
    END IF;
    -- Read after the lock, so it sees whatever was committed while this waited for the row.
    IF NOT EXISTS (SELECT FROM public.claimable AS c WHERE c.id = claim_item.item) THEN
        RAISE EXCEPTION
            'item % is not claimable: it is held by %, deferred, waiting, or not a stage''s item',
            item, COALESCE(found_item.claimed_by, 'nobody')
            USING ERRCODE = 'BRD03';
    END IF;
    IF found_item.kind NOT IN ('health', 'digest') AND EXISTS (SELECT FROM public.pause) THEN
        RAISE EXCEPTION
            'the factory is paused: only a health or a digest item is claimed, not a % item',
            found_item.kind
            USING ERRCODE = 'BRD05';
    END IF;
    IF EXISTS (SELECT FROM public.claims AS c WHERE c.run = claim_item.run) THEN
        RAISE EXCEPTION 'run % has claimed before; a run claims once', run
            USING ERRCODE = 'check_violation';
    END IF;

    IF seat_type = 'urgent' AND NOT found_item.urgent THEN
        RAISE EXCEPTION 'seat % is for an urgent item, and item % is not urgent', seat, item
            USING ERRCODE = 'check_violation';
    END IF;
    IF (seat_type = 'approver') <> (found_item.kind = 'approver') THEN
        RAISE EXCEPTION
            'an approver seat takes an approver item and no other seat does: seat % is %, and item % is a % item',
            seat, seat_type, item, found_item.kind
            USING ERRCODE = 'check_violation';
    END IF;
    -- One claim at a time is made (the dispatcher is one process), and the unique index
    -- stands behind this for the case that two ever race.
    SELECT c.run INTO seated
        FROM public.claims AS c
        WHERE c.seat = claim_item.seat AND c.ended_at IS NULL;
    IF FOUND THEN
        RAISE EXCEPTION 'seat % is taken by run %', seat, seated USING ERRCODE = 'BRD03';
    END IF;

    IF found_item.kind = 'assess' THEN
        IF current_hash IS NULL AND found_item.subject_type = 'issue' THEN
            RAISE EXCEPTION 'an assess item on an issue is claimed with the issue''s hash'
                USING ERRCODE = 'check_violation';
        END IF;
    ELSIF found_item.kind IN ('work', 'plan') AND found_item.input_hash IS NOT NULL THEN
        IF current_hash IS NULL THEN
            RAISE EXCEPTION 'a % item that carries a hash is claimed with the issue''s hash',
                found_item.kind
                USING ERRCODE = 'check_violation';
        END IF;
        IF current_hash <> found_item.input_hash THEN
            UPDATE public.items AS i
                SET closed_at = now(),
                    resolution = 'superseded',
                    result = jsonb_build_object('cause', 'stale', 'input_hash', current_hash)
                WHERE i.id = claim_item.item;
            RETURN 'stale';
        END IF;
    ELSIF current_hash IS NOT NULL THEN
        RAISE EXCEPTION
            'only an assess item, or a work item or a plan item that carries a hash, takes one'
            USING ERRCODE = 'check_violation';
    END IF;

    UPDATE public.items AS i
        SET claimed_by = 'run:' || claim_item.run,
            claim_expires = now() + make_interval(mins => claim_item.cap_minutes + 10),
            input_hash = CASE
                WHEN i.kind = 'assess' THEN COALESCE(claim_item.current_hash, i.input_hash)
                ELSE i.input_hash
            END
        WHERE i.id = claim_item.item;
    INSERT INTO public.claims (run, item_id, token_sha256, expires_at, seat, seat_type)
        VALUES (
            claim_item.run,
            claim_item.item,
            claim_item.token_sha256,
            now() + make_interval(mins => claim_item.cap_minutes + 10),
            claim_item.seat,
            claim_item.seat_type
        );
    RETURN 'claimed';
END
$$;

-- ---- A failed approver is not tried again ----

-- As in 0014, with one change: an `approver` item whose claim ran out closes as superseded
-- with `{"cause": "expired"}` and gets no decision. The claim is ended first, so it is kept as
-- expired and not as closed. Same arguments, so the grants stay.
CREATE OR REPLACE FUNCTION expire_claims(holder text)
    RETURNS TABLE (expired_item text, expired_run text, decision text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    expired public.items%ROWTYPE;
    ended_run text;
    new_id text;
BEGIN
    IF actor IS DISTINCT FROM 'process:dispatcher' THEN
        RAISE EXCEPTION 'only the dispatcher counts expired claims'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF holder IS NULL OR holder !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'the decision is held by a person' USING ERRCODE = 'check_violation';
    END IF;

    FOR expired IN
        SELECT i.*
            FROM public.items AS i
            WHERE i.closed_at IS NULL AND i.claimed_by ~ '^run:' AND i.claim_expires <= now()
            ORDER BY i.claim_expires, i.id
            FOR UPDATE
    LOOP
        UPDATE public.items AS i
            SET claimed_by = NULL, claim_expires = NULL, expiries = i.expiries + 1
            WHERE i.id = expired.id;
        ended_run := NULL;
        UPDATE public.claims AS c
            SET ended_at = now(), ending = 'expired'
            WHERE c.item_id = expired.id AND c.ended_at IS NULL
            RETURNING c.run INTO ended_run;
        new_id := NULL;
        IF expired.kind = 'approver' THEN
            UPDATE public.items AS i
                SET closed_at = now(),
                    resolution = 'superseded',
                    result = jsonb_build_object('cause', 'expired')
                WHERE i.id = expired.id;
        ELSE
            new_id := public.board_decide_after_failed_runs(expired, expire_claims.holder, actor);
        END IF;

        expired_item := expired.id;
        expired_run := COALESCE(ended_run, split_part(expired.claimed_by, ':', 2));
        decision := new_id;
        RETURN NEXT;
    END LOOP;
END
$$;

-- As in 0018, with two changes: an `approver` item closes as superseded with
-- `{"cause": "released"}` whatever the reason, which the claim keeps, and gets no decision;
-- and its run does not release it, so the reason is never the run's own word. Same arguments,
-- so the grants stay.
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
    IF actor <> 'process:dispatcher' AND found_item.kind = 'approver' THEN
        RAISE EXCEPTION 'an approver run does not release its item: it closes it'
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
    IF found_item.kind = 'approver' THEN
        UPDATE public.items AS i
            SET closed_at = now(),
                resolution = 'superseded',
                result = jsonb_build_object('cause', 'released')
            WHERE i.id = release_claim.item;
    ELSIF failed_run THEN
        PERFORM public.board_decide_after_failed_runs(found_item, release_claim.holder, actor);
    END IF;
    RETURN true;
END
$$;
