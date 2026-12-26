-- A pause an incident run sets (homelab#4587, chunk 1 of homelab#4566). The run that holds an
-- open `incident` item may pause the factory once it blames a factory merge, and the pause
-- records which incident and which merge. A page by itself still never pauses anything.
--
-- Whose pause stands decides who lifts it. An incident's pause is the one a later chunk lifts
-- on checks; one set by the operator or the reconciler is the operator's to lift. So
-- theirs wins, whichever came first: an incident run's call leaves it as it is, and their
-- `pause` over an incident's makes it theirs.
--
-- Claims under a pause are unchanged (0011, 0044): only `health` and `digest`.

-- ---- Whose pause it is ----

-- The incidents of an incident's pause, in the order they were added, one entry per incident:
-- {"incident": <item>, "repo", "number": the merge it blames, "by": <run>, "at"}. A pause has
-- entries exactly when a run set it, so `paused_by` alone says whose it is. The table's grants
-- (0010) cover the column: every tier reads it, none writes it.
ALTER TABLE pause
    ADD COLUMN incidents jsonb NOT NULL DEFAULT '[]'::jsonb,
    DROP CONSTRAINT pause_paused_by_format,
    ADD CONSTRAINT pause_paused_by_format
        CHECK (paused_by ~ '^((human|run):[A-Za-z0-9][A-Za-z0-9._-]{0,99}|process:reconciler)$'),
    ADD CONSTRAINT pause_incidents_on_a_run_s
        CHECK (
            jsonb_typeof(incidents) = 'array'
            AND (incidents <> '[]'::jsonb) = (paused_by ~ '^run:')
        );

-- ---- The operator's and the reconciler's pause ----

-- As in 0011, and an incident's pause becomes the caller's: its time, name and reason are
-- theirs, and its incidents are gone. `is_new` is true then. Their own standing pause is kept.
CREATE OR REPLACE FUNCTION set_pause(why text)
    RETURNS TABLE (paused_at timestamptz, paused_by text, reason text, is_new boolean)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    actor text := current_setting('board.actor', true);
    written boolean;
BEGIN
    IF actor IS NULL
        OR (
            actor !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$'
            AND actor <> 'process:reconciler'
        )
    THEN
        RAISE EXCEPTION 'only the operator or the reconciler pauses the factory'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    INSERT INTO public.pause AS p (paused_at, paused_by, reason)
        VALUES (clock_timestamp(), actor, why)
        ON CONFLICT (only_row) DO UPDATE
            SET paused_at = EXCLUDED.paused_at,
                paused_by = EXCLUDED.paused_by,
                reason = EXCLUDED.reason,
                incidents = EXCLUDED.incidents
            WHERE p.paused_by ~ '^run:';
    written := FOUND;
    RETURN QUERY
        SELECT p.paused_at, p.paused_by, p.reason, written FROM public.pause AS p;
END
$$;

-- ---- An incident's pause ----

-- The run holding an open `incident` item pauses the factory for it, naming the merge it
-- blames. Returns the pause that stands now, and what the call did:
--   `paused`  none stood: this one is the incident's, with the run's name and reason;
--   `added`   an incident's stood: this incident and its merge are added, nothing else changes;
--   `repeat`  this incident is in it already: nothing changes, whatever merge is named;
--   `kept`    the operator's or the reconciler's stands: nothing changes.
-- Refused: any caller but the run whose live claim is on the item, and an item that is closed
-- (BRD01) or of another kind.
CREATE FUNCTION pause_for_incident(item text, merge_repo text, merge_number integer, why text)
    RETURNS TABLE (
        paused_at timestamptz, paused_by text, reason text, incidents jsonb, action text
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    actor text := current_setting('board.actor', true);
    target public.items%ROWTYPE;
    standing public.pause%ROWTYPE;
    entries jsonb;
    did text;
BEGIN
    IF actor IS NULL OR actor !~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the run that holds an incident item pauses the factory for it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    SELECT * INTO target
        FROM public.items AS i
        WHERE i.id = pause_for_incident.item
        FOR UPDATE;
    IF NOT FOUND
       OR target.claimed_by IS DISTINCT FROM actor
       OR target.claim_expires IS NULL
       OR target.claim_expires <= now() THEN
        RAISE EXCEPTION 'item % is not held by %, whose claim runs', pause_for_incident.item, actor
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF target.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', target.id
            USING ERRCODE = 'BRD01';
    END IF;
    IF target.kind <> 'incident' THEN
        RAISE EXCEPTION 'a run pauses the factory for an incident item, and item % is a % item',
            target.id, target.kind
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF merge_repo IS NULL
       OR merge_repo !~ '^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$'
       OR merge_number IS NULL
       OR merge_number < 1 THEN
        RAISE EXCEPTION 'an incident''s pause names the merge it blames: a repository and a PR'
            USING ERRCODE = 'check_violation';
    END IF;
    entries := jsonb_build_array(jsonb_build_object(
        'incident', target.id,
        'repo', merge_repo,
        'number', merge_number,
        'by', actor,
        'at', clock_timestamp()
    ));
    LOOP
        INSERT INTO public.pause (paused_at, paused_by, reason, incidents)
            VALUES (clock_timestamp(), actor, why, entries)
            ON CONFLICT (only_row) DO NOTHING;
        IF FOUND THEN
            did := 'paused';
            EXIT;
        END IF;
        SELECT * INTO standing FROM public.pause AS p FOR UPDATE;
        -- Lifted since the insert met it: none stands, so try again.
        CONTINUE WHEN NOT FOUND;
        IF standing.paused_by !~ '^run:' THEN
            did := 'kept';
        ELSIF standing.incidents
              @> jsonb_build_array(jsonb_build_object('incident', target.id)) THEN
            did := 'repeat';
        ELSE
            UPDATE public.pause AS p SET incidents = p.incidents || entries;
            did := 'added';
        END IF;
        EXIT;
    END LOOP;
    RETURN QUERY
        SELECT p.paused_at, p.paused_by, p.reason, p.incidents, did FROM public.pause AS p;
END
$$;

REVOKE ALL ON FUNCTION pause_for_incident(text, text, integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pause_for_incident(text, text, integer, text) TO board_agent;

-- ---- The lift ----

-- As in 0010, with the incidents of the pause it lifted. They were on its row, so a later
-- pause has none of them. Dropped first: a replaced function can't return another column.
DROP FUNCTION lift_pause();

CREATE FUNCTION lift_pause()
    RETURNS TABLE (paused_at timestamptz, paused_by text, reason text, incidents jsonb)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    actor text := current_setting('board.actor', true);
BEGIN
    IF actor IS NULL OR actor !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the operator lifts the pause'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN QUERY
        DELETE FROM public.pause AS p
            RETURNING p.paused_at, p.paused_by, p.reason, p.incidents;
END
$$;

REVOKE ALL ON FUNCTION lift_pause() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION lift_pause() TO board_operator;
