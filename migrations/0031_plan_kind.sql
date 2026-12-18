-- The plan stage's kind (homelab#4046, chunk 1 of homelab#4039). An issue that fails the work
-- gate only on its repository count or its size goes to a planning run instead of a `session`
-- item for the operator: an assess close of the outcome `plan` that names `plan`
-- (`AssessResult.plan`: `why`, `repos`, `note`) makes the board write the issue's `plan` item,
-- as a `wait` makes it write the dated `assess` item (0016). The plan item carries the assess
-- item's staleness hash, so it goes stale when the issue changes after assess, as a `work`
-- item does. Its close as `planned` wakes assess on the issue with the reason `planned`.
--
-- A run's insert policy (`items_insert_no_run_stage_item`) stays as it is: no run inserts a
-- `plan` item. The board writes it, as the owner.

-- ---- The kind, and what it is about ----

-- The lists of 0028, with `plan` added. A stage's item has the stage as its kind
-- (items_kind_fits_assignee), which holds for this one unchanged.
ALTER TABLE items
    DROP CONSTRAINT items_assignee_allowed,
    ADD CONSTRAINT items_assignee_allowed CHECK (assignee IN (
        'operator',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan'
    )),
    DROP CONSTRAINT items_kind_allowed,
    ADD CONSTRAINT items_kind_allowed CHECK (kind IN (
        'pr-approve', 'pr-merge', 'terraform-apply', 'kubectl', 'music-tool',
        'decision', 'session', 'manual',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident', 'plan'
    )),
    -- A plan item is about an issue, and nothing else. COALESCE, so a missing subject fails
    -- the check instead of passing it as null.
    ADD CONSTRAINT items_plan_on_issue CHECK (
        kind <> 'plan'
        OR COALESCE(subject_type = 'issue' AND subject_repo IS NOT NULL, false)
    );

-- ---- The queue ----

-- As in 0028, with a `plan` item after the `assess` items: assess decides what is planned,
-- and a plan comes before the work of other issues. `work` and `retro` move one down.
CREATE OR REPLACE VIEW claimable WITH (security_invoker = true) AS
    SELECT i.id,
           CASE
               WHEN i.urgent OR i.kind = 'incident' THEN 1
               ELSE CASE i.kind
                   WHEN 'health' THEN 2
                   WHEN 'digest' THEN 3
                   WHEN 'review' THEN 4
                   WHEN 'deploy-check' THEN 5
                   WHEN 'assess' THEN 6
                   WHEN 'plan' THEN 7
                   WHEN 'work' THEN 8
                   WHEN 'retro' THEN 9
               END
           END AS rank
    FROM items AS i
    WHERE i.closed_at IS NULL
      AND i.assignee NOT IN ('operator', 'merge')
      AND i.claimed_by IS NULL
      AND (i.not_before IS NULL OR i.not_before <= now())
      AND NOT EXISTS (
          SELECT FROM item_after AS a
          JOIN items AS before ON before.id = a.after_id
          WHERE a.item_id = i.id AND before.closed_at IS NULL
      );

-- ---- The claim: a plan item carries the issue's hash ----

-- As in 0011, with one change: a `plan` item that carries a hash is claimed with the issue's
-- current one, as a `work` item is, and closes as superseded (`{"cause": "stale"}`) when the
-- two differ. Same arguments, so the grants of 0011 stay.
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
    IF seat_type IS NULL OR seat_type NOT IN ('normal', 'urgent') THEN
        RAISE EXCEPTION 'a seat''s type is normal or urgent' USING ERRCODE = 'check_violation';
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

-- ---- The issue's `plan` item, from an assess close ----

-- A run can't write a stage's item but its issue's `work` item (0016), so `plan` is a field
-- of the close (`AssessResult.plan`), and this writes the item in the close's transaction, as
-- `items_write_dated_assess` does for a `wait`. The item is about the issue, held by nobody,
-- due now, written by `process:board`, urgent when the assess item was, and stamped with the
-- assess item's `input_hash`: the hash it was assessed under. Its fields are the `Plan`
-- model's: `{"kind": "plan", "issue": {"repo", "number"}, "why", "repos", "note"}`.
--
-- One item is open per stage and subject (items_open_stage_subject): when the issue has an
-- open `plan` item already, that one stays and nothing is written.
--
-- It reads `result`, which the server validates and the database does not. A close whose
-- `plan` is not an object writes nothing, and never raises: a close must not fail on it.
-- The reconciler's sweep finds an issue left with no item.
CREATE FUNCTION items_write_plan_item() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    new_id text;
BEGIN
    LOOP
        new_id := public.board_new_item_id();
        EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
    END LOOP;
    INSERT INTO public.items (
        id, assignee, subject_repo, subject_type, subject_ref, kind, fields, input_hash,
        urgent, created_by
    ) VALUES (
        new_id,
        'plan',
        NEW.subject_repo,
        'issue',
        NEW.subject_ref,
        'plan',
        jsonb_build_object(
            'kind', 'plan',
            'issue', jsonb_build_object(
                'repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint
            ),
            'why', NEW.result #> '{plan,why}',
            'repos', NEW.result #> '{plan,repos}',
            'note', NEW.result #> '{plan,note}'
        ),
        NEW.input_hash,
        NEW.urgent,
        'process:board'
    )
    ON CONFLICT DO NOTHING;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_write_plan_item() FROM PUBLIC;

-- Only a run closes an `assess` item as done with an outcome of this name (`AssessResult`);
-- the reconciler's closes carry a `cause`.
CREATE TRIGGER items_close_writes_plan_item
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.closed_at IS NOT NULL
        AND NEW.kind = 'assess'
        AND NEW.subject_type = 'issue'
        AND NEW.resolution = 'done'
        AND NEW.result ->> 'outcome' = 'plan'
        AND jsonb_typeof(NEW.result -> 'plan') = 'object'
    )
    EXECUTE FUNCTION items_write_plan_item();

-- ---- A plan item's close wakes assess ----

-- A plan run's close as `planned` (`PlanResult`) wakes assess on the issue with the reason
-- `planned`, urgent when the plan item was, through `board_wake_assess` (0013): it merges into
-- an open `assess` item nobody holds, waits as a pending wake on one a run holds, or writes a
-- new one. A close as `operator` wakes nothing here: its `decision` item holds the issue, and
-- that item's close wakes assess (`operator-items-closed`). Nor does a close for a fact, such
-- as a stale claim: the reconciler's own facts wake assess for those.
CREATE FUNCTION items_wake_assess_on_plan() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    -- The lock every wake takes (0009), so two closes at once see each other's.
    PERFORM pg_advisory_xact_lock(5, 2);
    PERFORM public.board_wake_assess(
        NEW.subject_repo, 'issue', NEW.subject_ref, ARRAY['planned'], NEW.urgent
    );
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_wake_assess_on_plan() FROM PUBLIC;

CREATE TRIGGER items_close_wakes_assess_on_plan
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.closed_at IS NOT NULL
        AND NEW.kind = 'plan'
        AND NEW.subject_type = 'issue'
        AND NEW.resolution = 'done'
        AND NEW.result ->> 'outcome' = 'planned'
    )
    EXECUTE FUNCTION items_wake_assess_on_plan();
