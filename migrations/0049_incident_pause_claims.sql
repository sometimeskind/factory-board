-- What an incident's pause lets through (homelab#4598, chunk 2 of homelab#4566). A pause an
-- incident run set (0048) holds back everything but the work that fixes the incident, so the
-- fix gets through while the factory is paused. The operator's and the reconciler's pause,
-- one that took over an incident's included, holds back everything but `health` and `digest`,
-- as before.
--
-- The rule is one view, `pause_lets_through`: claim_item refuses by it, and list_claimable
-- shows it. Everything is worked out when it is read, from the pause's incidents, the items,
-- the claims and the table below, so a pause that is lifted or taken over leaves nothing
-- behind.

-- ---- What a run on an incident asked for ----

-- The items a run holding an `incident` item asked for and did not write itself, so their rows
-- don't say it: the `approver` item of a request it made (open_approver, below), and the open
-- `work` item write_work_item returned to it instead of writing one (ask_incident_work,
-- below). The run is not kept, as it is not on the `approver` item (0044): the incident is what
-- the pause asks about. No tier writes it, and nothing changes or deletes a row.
CREATE TABLE incident_asks (
    item_id text NOT NULL REFERENCES items (id),
    incident_id text NOT NULL REFERENCES items (id),
    asked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (item_id, incident_id)
);

ALTER TABLE incident_asks ENABLE ROW LEVEL SECURITY;
ALTER TABLE incident_asks FORCE ROW LEVEL SECURITY;

CREATE POLICY incident_asks_owner ON incident_asks
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- The dispatcher's tier reads it, through the views below.
GRANT SELECT ON incident_asks TO board_process;
CREATE POLICY incident_asks_select ON incident_asks
    FOR SELECT TO board_process
    USING (true);

-- The run holding an open `incident` item was returned the issue's open `work` item: it is the
-- fix's now. Called in the transaction that found the item open. False when the item has
-- closed since, which records nothing: the caller looks again. A run only, while its claim on
-- the incident runs.
CREATE FUNCTION ask_incident_work(item text) RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    held text;
    work public.items%ROWTYPE;
BEGIN
    IF actor IS NOT NULL AND actor ~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        SELECT i.id INTO held
            FROM public.items AS i
            WHERE i.kind = 'incident'
              AND i.closed_at IS NULL
              AND i.claimed_by = actor
              AND i.claim_expires > now();
    END IF;
    IF held IS NULL THEN
        RAISE EXCEPTION 'only the run that holds an incident item asks for a work item for it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO work
        FROM public.items AS i
        WHERE i.id = ask_incident_work.item
        FOR UPDATE;
    IF NOT FOUND OR work.kind <> 'work' OR work.subject_type IS DISTINCT FROM 'issue' THEN
        RAISE EXCEPTION 'item % is not an issue''s work item', ask_incident_work.item
            USING ERRCODE = 'check_violation';
    END IF;
    IF work.closed_at IS NOT NULL THEN
        RETURN false;
    END IF;
    INSERT INTO public.incident_asks (item_id, incident_id)
        VALUES (work.id, held)
        ON CONFLICT DO NOTHING;
    RETURN true;
END
$$;

REVOKE ALL ON FUNCTION ask_incident_work(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ask_incident_work(text) TO board_agent;

-- As in 0044, with one change: an item opened for a run that holds an open `incident` item is
-- recorded in incident_asks. The item itself still says nothing of the run or the incident.
-- Same arguments, so the grants stay.
CREATE OR REPLACE FUNCTION open_approver(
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
        INSERT INTO public.incident_asks (item_id, incident_id)
            SELECT new_id, i.id
                FROM public.items AS i
                WHERE i.kind = 'incident'
                  AND i.closed_at IS NULL
                  AND i.claimed_by = 'run:' || open_approver.run
                  AND i.claim_expires > now();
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

-- ---- The fix of the incidents in the pause ----

-- The `work` items of the fix, open and closed: none unless an incident's pause stands, since
-- no other pause names an incident (pause_incidents_on_a_run_s, 0048).
--   - Each item about an issue that a run of an incident in the pause wrote, or was returned
--     (incident_asks). A run is an incident's when its claim is on that item: the claim, and
--     not a field the writer sets, as `fix_forward` tells one (0030).
--   - What goes on from one, down the chain. `done` is an item of the fix whose run closed
--     naming a PR: a continuation item on that PR, and the issue's next item, which the board
--     wrote once that PR was live (board_write_next_work, 0017: it `follows` the PR). The chain
--     stays on the issue it started on, though a PR may reference others.
-- UNION, so an item reached twice is taken once and the recursion ends.
--
-- It reads `result` and `fields`, which the server validates and the database does not: a value
-- of the wrong shape matches nothing and never raises.
--
-- `pause` has one row at most, and is too small to be analyzed by itself: the LIMIT 1 tells the
-- planner, which would guess hundreds.
--
-- The views read as the caller (security_invoker): claim_item as the owner, list_claimable as
-- the dispatcher's tier.
CREATE VIEW pause_fix_work WITH (security_invoker = true) AS
    WITH RECURSIVE paused_for AS (
        SELECT named.entry ->> 'incident' AS incident_id
        FROM (SELECT standing.incidents FROM pause AS standing LIMIT 1) AS p,
             jsonb_array_elements(p.incidents) AS named(entry)
    ),
    fix (id, issue_repo, issue_ref) AS (
        SELECT i.id, i.subject_repo, i.subject_ref
        FROM items AS i
        WHERE i.kind = 'work'
          AND i.subject_type = 'issue'
          AND (
              i.created_by IN (
                  SELECT 'run:' || c.run
                  FROM claims AS c
                  JOIN paused_for AS f ON f.incident_id = c.item_id
              )
              OR i.id IN (
                  SELECT a.item_id
                  FROM incident_asks AS a
                  JOIN paused_for AS f ON f.incident_id = a.incident_id
              )
          )
        UNION
        SELECT later.id, fix.issue_repo, fix.issue_ref
        FROM fix
        JOIN items AS done ON done.id = fix.id AND done.resolution = 'done'
        JOIN items AS later ON later.kind = 'work' AND (
            (
                later.subject_type = 'pr'
                AND later.subject_repo = done.result #>> '{pr,repo}'
                AND later.subject_ref = done.result #>> '{pr,number}'
            )
            OR (
                later.created_by = 'process:board'
                AND later.subject_type = 'issue'
                AND later.subject_repo = fix.issue_repo
                AND later.subject_ref = fix.issue_ref
                AND later.fields #>> '{follows,repo}' = done.result #>> '{pr,repo}'
                AND later.fields #>> '{follows,number}' = done.result #>> '{pr,number}'
            )
        )
    )
    SELECT DISTINCT fix.id FROM fix;

-- The fix's PRs: the ones the closes of the runs that held those items name. `pr` is the PR as
-- the close has it, `{"repo", "number"}`.
CREATE VIEW pause_fix_prs WITH (security_invoker = true) AS
    SELECT DISTINCT
           w.result #>> '{pr,repo}' AS repo,
           w.result #>> '{pr,number}' AS ref,
           w.result -> 'pr' AS pr
    FROM pause_fix_work AS f
    JOIN items AS w ON w.id = f.id
    WHERE w.resolution = 'done'
      AND w.result #>> '{pr,repo}' IS NOT NULL
      AND w.result #>> '{pr,number}' ~ '^[1-9][0-9]*$';

-- The digest PRs that carry one of the fix's merges: a satellite's merge goes live inside
-- homelab's digest PR. The reconciler names the merges a digest PR carries in `carries`, on the
-- PR's `review` and `deploy-check` items, and a name counts only when it is one of the fix's
-- PRs. The PR's newest such item speaks for it: a new head may carry something else.
CREATE VIEW pause_fix_carriers WITH (security_invoker = true) AS
    WITH newest AS (
        SELECT DISTINCT ON (i.subject_repo, i.subject_ref)
               i.subject_repo, i.subject_ref, i.fields -> 'carries' AS carries
        FROM items AS i
        WHERE i.kind IN ('review', 'deploy-check') AND i.subject_type = 'pr'
        ORDER BY i.subject_repo, i.subject_ref, i.created_at DESC, i.id DESC
    )
    SELECT DISTINCT n.subject_repo AS repo, n.subject_ref AS ref
    FROM newest AS n
    JOIN pause_fix_prs AS f ON n.carries @> jsonb_build_array(f.pr);

-- ---- What the pause lets through ----

-- The open items the pause that stands lets a run be started on, whether or not they are in
-- `claimable`; no row while none stands. Any pause: `health` and `digest`. An incident's, the
-- one a run set, also:
--   - any `incident` item;
--   - an `approver` item opened for a run that held an open `incident` item;
--   - the fix's `work` items;
--   - the `review` and `deploy-check` items on the fix's PRs, and those of a digest PR that
--     name one of them in `carries`: each by its own word.
-- Nothing else: no `assess`, so a fix whose deploy check is unhealthy leaves the pause standing.
CREATE VIEW pause_lets_through WITH (security_invoker = true) AS
    WITH prs AS MATERIALIZED (
        SELECT f.repo, f.ref, f.pr FROM pause_fix_prs AS f
    )
    SELECT i.id
    FROM items AS i
    CROSS JOIN (SELECT standing.paused_by FROM pause AS standing LIMIT 1) AS p
    WHERE i.closed_at IS NULL
      AND (
          i.kind IN ('health', 'digest')
          OR (
              p.paused_by ~ '^run:'
              AND (
                  i.kind = 'incident'
                  OR (i.kind = 'approver' AND i.id IN (SELECT a.item_id FROM incident_asks AS a))
                  OR (i.kind = 'work' AND i.id IN (SELECT f.id FROM pause_fix_work AS f))
                  OR (
                      i.kind IN ('review', 'deploy-check')
                      AND i.subject_type = 'pr'
                      AND EXISTS (
                          SELECT FROM prs
                          WHERE (prs.repo = i.subject_repo AND prs.ref = i.subject_ref)
                             OR i.fields -> 'carries' @> jsonb_build_array(prs.pr)
                      )
                  )
              )
          )
      );

GRANT SELECT ON pause_fix_work, pause_fix_prs, pause_fix_carriers, pause_lets_through
    TO board_process;

-- As in 0044, with one change: a pause refuses what `pause_lets_through` does not list. Under
-- the operator's and the reconciler's that is every kind but `health` and `digest`, as before.
-- Same arguments, so the grants of 0011 stay.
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
    pauser text;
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
    -- The views are read only while a pause stands: a claim without one plans none of them.
    -- Then in one statement, so the pause and what it lets through are read together.
    IF EXISTS (SELECT FROM public.pause) THEN
        SELECT p.paused_by INTO pauser
            FROM public.pause AS p
            WHERE NOT EXISTS (
                SELECT FROM public.pause_lets_through AS l WHERE l.id = claim_item.item
            );
    END IF;
    IF pauser ~ '^run:' THEN
        RAISE EXCEPTION
            'the factory is paused for an incident: only a health or a digest item and the incident''s own work are claimed, and % item % is neither',
            found_item.kind, item
            USING ERRCODE = 'BRD05';
    ELSIF pauser IS NOT NULL THEN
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
