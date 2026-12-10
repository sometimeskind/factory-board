-- The `run` verb (homelab#3241): the operator has the gateway run a `kubectl` item once,
-- instead of pasting its command into the phone's VM.
--
-- A run is one row per item, so an item is run at most once, ever. The operator asks for it
-- (`request_run`); the gateway takes what is asked and marks it running in the same
-- transaction (`take_runs`), so no run is handed out twice; the gateway records the outcome
-- (`record_run`). A success closes the item as done. A failure leaves it open with the
-- error, and nothing runs it again: the operator closes it, and a session writes a new item
-- if the step is still wanted. A run that was handed out and never recorded stays running
-- for the same reason: whether it ran is not known, and a second `create job` duplicates
-- the work.
--
-- No tier writes the table. The three functions run as the owner and check their caller.

CREATE TABLE item_runs (
    item_id text PRIMARY KEY REFERENCES items (id),
    requested_at timestamptz NOT NULL,
    requested_by text NOT NULL
        CONSTRAINT item_runs_requested_by_person
            CHECK (requested_by ~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'),
    -- When the gateway took it: from then on it is running, and never handed out again.
    handed_at timestamptz,
    handed_to text
        CONSTRAINT item_runs_handed_to_process
            CHECK (handed_to ~ '^process:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'),
    finished_at timestamptz,
    -- 0 is a success; anything else a failure.
    exit_status integer
        CONSTRAINT item_runs_exit_status_range CHECK (exit_status BETWEEN 0 AND 255),
    -- The last lines of the run's output, as the gateway wrote them.
    output text[] NOT NULL DEFAULT '{}'
        CONSTRAINT item_runs_output_lines CHECK (cardinality(output) <= 20)
        CONSTRAINT item_runs_output_length
            CHECK (char_length(array_to_string(output, '')) <= 6000),
    CONSTRAINT item_runs_handed_together CHECK ((handed_at IS NULL) = (handed_to IS NULL)),
    CONSTRAINT item_runs_finished_after_handed
        CHECK (finished_at IS NULL OR handed_at IS NOT NULL),
    CONSTRAINT item_runs_finished_with_status
        CHECK ((finished_at IS NULL) = (exit_status IS NULL))
);

CREATE INDEX item_runs_requested ON item_runs (requested_at) WHERE handed_at IS NULL;

ALTER TABLE item_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE item_runs FORCE ROW LEVEL SECURITY;

CREATE POLICY item_runs_owner ON item_runs
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- Every tier reads it: get_item shows an item's run.
GRANT SELECT ON item_runs TO board_operator, board_agent, board_process;
CREATE POLICY item_runs_select ON item_runs
    FOR SELECT TO board_operator, board_agent, board_process
    USING (true);

-- The operator asks for a run. Refused (SQLSTATE BRD06, with the reason) unless the item
-- is an open `kubectl` item a person holds, not break-glass, not for the workstation, of a
-- verb the gateway runs, and with no run yet. A waiting item is refused as done is (BRD02),
-- and a closed one as any change is (BRD01). Counts as the operator acting on its issue.
CREATE FUNCTION request_run(target text)
    RETURNS timestamptz
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    it public.items;
    verb text;
    asked timestamptz;
BEGIN
    IF actor IS NULL OR actor !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the operator runs an item'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO it FROM public.items AS i WHERE i.id = target FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no item %', target USING ERRCODE = 'BRD06';
    END IF;
    IF it.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', target USING ERRCODE = 'BRD01';
    END IF;
    IF it.assignee <> 'operator' OR it.kind <> 'kubectl' THEN
        RAISE EXCEPTION 'run works on a kubectl item only; % is a % item', target, it.kind
            USING ERRCODE = 'BRD06';
    END IF;
    IF it.claimed_by IS NULL OR it.claimed_by !~ '^human:' THEN
        RAISE EXCEPTION 'run works on an item you hold; % is held by %',
            target, coalesce(it.claimed_by, 'nobody')
            USING ERRCODE = 'BRD06';
    END IF;
    IF coalesce((it.fields ->> 'break_glass')::boolean, false)
        OR it.machine IS DISTINCT FROM 'phone-vm' THEN
        RAISE EXCEPTION 'item % is break-glass: its command runs on the workstation, by hand',
            target
            USING ERRCODE = 'BRD06';
    END IF;
    verb := it.fields #>> '{action,verb}';
    IF verb IS NULL OR verb NOT IN ('rollout restart', 'create job', 'annotate') THEN
        RAISE EXCEPTION 'the gateway does not run kubectl %: run item %''s command on the phone''s VM',
            coalesce(verb, '(no verb)'), target
            USING ERRCODE = 'BRD06';
    END IF;
    IF EXISTS (
        SELECT 1
        FROM public.item_after AS a JOIN public.items AS before ON before.id = a.after_id
        WHERE a.item_id = target AND before.closed_at IS NULL
    ) THEN
        RAISE EXCEPTION 'item % waits on an open item and cannot run yet', target
            USING ERRCODE = 'BRD02';
    END IF;
    INSERT INTO public.item_runs (item_id, requested_at, requested_by)
        VALUES (target, clock_timestamp(), actor)
        ON CONFLICT (item_id) DO NOTHING
        RETURNING requested_at INTO asked;
    IF asked IS NULL THEN
        RAISE EXCEPTION 'item % has a run already: an item runs once', target
            USING ERRCODE = 'BRD06';
    END IF;
    INSERT INTO public.operator_acts (subject_repo, subject_ref, acted_at)
        SELECT named.repo, named.issue, now()
            FROM public.item_issues(it) AS named
            ORDER BY 1, 2
        ON CONFLICT (subject_repo, subject_ref) DO UPDATE SET acted_at = EXCLUDED.acted_at;
    RETURN asked;
END
$$;

REVOKE ALL ON FUNCTION request_run(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_run(text) TO board_operator;

-- The gateway takes the runs asked for, oldest first, at most `most`: each is marked
-- running in this transaction and is never handed out again. A run whose item closed
-- before it was taken (the operator pressed Done or Reject) is left where it is, untaken.
CREATE FUNCTION take_runs(most integer)
    RETURNS TABLE (item_id text, fields jsonb, requested_at timestamptz, requested_by text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    actor text := current_setting('board.actor', true);
BEGIN
    IF actor IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the gateway takes runs' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF most IS NULL OR most < 1 OR most > 50 THEN
        RAISE EXCEPTION 'take between 1 and 50 runs at a time' USING ERRCODE = 'check_violation';
    END IF;
    RETURN QUERY
        WITH due AS (
            SELECT r.item_id
            FROM public.item_runs AS r JOIN public.items AS i ON i.id = r.item_id
            WHERE r.handed_at IS NULL AND i.closed_at IS NULL
            ORDER BY r.requested_at, r.item_id
            LIMIT most
            -- The item's row too: a close at the same moment either comes first and the
            -- run is not taken, or waits until it is.
            FOR UPDATE OF r, i SKIP LOCKED
        ),
        taken AS (
            UPDATE public.item_runs AS r
                SET handed_at = clock_timestamp(), handed_to = actor
                FROM due
                WHERE r.item_id = due.item_id
                RETURNING r.item_id, r.requested_at, r.requested_by
        )
        SELECT t.item_id, i.fields, t.requested_at, t.requested_by
            FROM taken AS t JOIN public.items AS i ON i.id = t.item_id
            ORDER BY t.requested_at, t.item_id;
END
$$;

REVOKE ALL ON FUNCTION take_runs(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION take_runs(integer) TO board_process;

-- The gateway records how a run it took ended. Exit status 0 closes the item as done, with
-- the result {"cause": "run", "exit_status": 0}, unless the operator closed it meanwhile;
-- anything else leaves it open, and nothing takes it again. Returns whether it closed.
-- Refused (BRD06) for a run that is not the caller's, or not running.
CREATE FUNCTION record_run(target text, status integer, lines text[])
    RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
BEGIN
    IF actor IS DISTINCT FROM 'process:gateway' THEN
        RAISE EXCEPTION 'only the gateway records a run' USING ERRCODE = 'insufficient_privilege';
    END IF;
    UPDATE public.item_runs AS r
        SET finished_at = clock_timestamp(), exit_status = status, output = coalesce(lines, '{}')
        WHERE r.item_id = target
          AND r.handed_to = actor
          AND r.finished_at IS NULL;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'item % has no run that the gateway took and has not recorded', target
            USING ERRCODE = 'BRD06';
    END IF;
    IF status <> 0 THEN
        RETURN false;
    END IF;
    UPDATE public.items AS i
        SET closed_at = now(),
            resolution = 'done',
            result = jsonb_build_object('cause', 'run', 'exit_status', 0)
        WHERE i.id = target AND i.closed_at IS NULL;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION record_run(text, integer, text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_run(text, integer, text[]) TO board_process;
