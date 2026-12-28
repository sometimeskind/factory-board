-- The reconciler lifts an incident's pause (homelab#4653, chunk 3 of homelab#4566), and only
-- that one (0048), once three checks hold for every incident in it. It lifts on checks and not
-- on a run's word (decision 5nsu35wm):
--   `fix-live`         the incident's fix has a PR, none of its `work` items is open, and each
--                      PR's newest `deploy-check` item closed with the outcome `healthy`;
--   `pages-quiet`      its own alert group, and every group folded into it, resolved at least 30
--                      minutes ago and has not fired since;
--   `closed-resolved`  a run closed its item with the outcome `resolved`.
-- The operator is told of the lift, and when an incident in the pause closes in a way that
-- leaves the pause to them. Their own pause and the reconciler's stay the operator's to lift.

-- ---- Whether a group fires ----

-- Each alert group's last word from Alertmanager, whatever is open under its key, and since
-- when it says so: a repeat of the same word keeps the time. A group the hook has not heard of
-- since this migration has no row, and is not quiet.
--
-- No tier has a grant on this table or the next: the functions below run as the owner.
CREATE TABLE alert_states (
    key text PRIMARY KEY
        CONSTRAINT alert_states_key_format CHECK (key ~ '^alert:[0-9a-f]{16}$'),
    state text NOT NULL
        CONSTRAINT alert_states_state_allowed CHECK (state IN ('firing', 'resolved')),
    since timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE alert_states ENABLE ROW LEVEL SECURITY;
ALTER TABLE alert_states FORCE ROW LEVEL SECURITY;

CREATE POLICY alert_states_owner ON alert_states
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

CREATE FUNCTION board_note_alert(alert_key text, new_state text) RETURNS void
    LANGUAGE sql
    VOLATILE
    SET search_path = pg_catalog, pg_temp
AS $$
    INSERT INTO public.alert_states AS a (key, state)
        VALUES (alert_key, new_state)
        ON CONFLICT (key) DO UPDATE
            SET state = EXCLUDED.state, since = EXCLUDED.since
            WHERE a.state <> EXCLUDED.state
$$;

REVOKE ALL ON FUNCTION board_note_alert(text, text) FROM PUBLIC;

-- A page's notifications are noted by the two functions below, in the transaction that acts on
-- them. A routine group's (0050) touch no page's item and come through neither, so the hook
-- notes them with this one: a group whose rule turned routine still fires.
CREATE FUNCTION alert_noted(key text, state text) RETURNS void
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager' THEN
        RAISE EXCEPTION 'only the Alertmanager hook says whether an alert group fires'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    PERFORM public.board_note_alert(alert_noted.key, alert_noted.state);
END
$$;

REVOKE ALL ON FUNCTION alert_noted(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION alert_noted(text, text) TO board_process;

-- As in 0029, and the resolve is noted first, whether or not an item is open under the key.
CREATE OR REPLACE FUNCTION alert_resolved(key text, OUT action text, OUT item text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    holder text;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager' THEN
        RAISE EXCEPTION 'only the Alertmanager hook resolves an alert'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF alert_resolved.key IS NULL OR alert_resolved.key !~ '^alert:[0-9a-f]{16}$' THEN
        RAISE EXCEPTION 'an alert''s key is alert: and 16 lower-case hex characters'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM public.board_note_alert(alert_resolved.key, 'resolved');
    SELECT i.id, i.claimed_by INTO item, holder
        FROM public.items AS i
        WHERE i.key = alert_resolved.key
          AND i.closed_at IS NULL
          AND i.kind IN ('assess', 'incident')
          AND i.subject_type = 'alert'
        FOR UPDATE;
    IF NOT FOUND THEN
        action := 'none';
        item := NULL;
        RETURN;
    END IF;
    IF holder IS NULL THEN
        UPDATE public.items AS i
            SET closed_at = now(),
                resolution = 'superseded',
                result = jsonb_build_object('cause', 'alert-resolved')
            WHERE i.id = alert_resolved.item;
        action := 'closed';
        RETURN;
    END IF;
    UPDATE public.items AS i
        SET alert_resolved_at = COALESCE(i.alert_resolved_at, now()),
            timeline = CASE
                WHEN i.kind = 'incident' AND i.alert_resolved_at IS NULL
                    THEN i.timeline || jsonb_build_array(public.board_timeline_entry(
                        'process:alertmanager',
                        'note',
                        'The alert group resolved while a run held the page.'
                    ))
                ELSE i.timeline
            END
        WHERE i.id = alert_resolved.item;
    action := 'held';
END
$$;

-- As in 0030, and the firing is noted first. The hook calls this for every firing notification
-- of a page, before it writes an item, so it is where each one is seen.
CREATE OR REPLACE FUNCTION alert_fold_firing(key text) RETURNS text
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target text;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager' THEN
        RAISE EXCEPTION 'only the Alertmanager hook takes a firing notification'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF alert_fold_firing.key IS NULL OR alert_fold_firing.key !~ '^alert:[0-9a-f]{16}$' THEN
        RAISE EXCEPTION 'an alert''s key is alert: and 16 lower-case hex characters'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM public.board_note_alert(alert_fold_firing.key, 'firing');
    IF EXISTS (
        SELECT FROM public.items AS i
        WHERE i.key = alert_fold_firing.key AND i.closed_at IS NULL
    ) THEN
        RETURN NULL;
    END IF;
    SELECT i.id INTO target
        FROM public.alert_folds AS f
        JOIN public.items AS i ON i.id = f.into_id
        WHERE f.key = alert_fold_firing.key
          AND i.closed_at IS NULL
          AND i.kind = 'incident'
        FOR UPDATE OF i;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    UPDATE public.items AS i
        SET timeline = i.timeline || jsonb_build_array(public.board_timeline_entry(
            'process:alertmanager',
            'fold',
            format('Page %s fired again, and is folded into this incident.', alert_fold_firing.key)
        ))
        WHERE i.id = target;
    RETURN target;
END
$$;

-- ---- Every page that was folded into an incident ----

-- `alert_folds` (0030) says where a page's firings go now: a later fold of the same page into
-- another incident moves its row. The first incident's check still reads that page, so each fold
-- is kept here, and no row is changed or deleted.
CREATE TABLE incident_folds (
    incident_id text NOT NULL REFERENCES items (id),
    key text NOT NULL
        CONSTRAINT incident_folds_key_format CHECK (key ~ '^alert:[0-9a-f]{16}$'),
    PRIMARY KEY (incident_id, key)
);

ALTER TABLE incident_folds ENABLE ROW LEVEL SECURITY;
ALTER TABLE incident_folds FORCE ROW LEVEL SECURITY;

CREATE POLICY incident_folds_owner ON incident_folds
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

INSERT INTO incident_folds (incident_id, key)
    SELECT f.into_id, f.key FROM alert_folds AS f;

-- Only fold_page writes `alert_folds`, as the owner, so this runs as the owner too.
CREATE FUNCTION alert_folds_keep() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO public.incident_folds (incident_id, key)
        VALUES (NEW.into_id, NEW.key)
        ON CONFLICT DO NOTHING;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION alert_folds_keep() FROM PUBLIC;

CREATE TRIGGER alert_folds_keep
    AFTER INSERT OR UPDATE ON alert_folds
    FOR EACH ROW
    EXECUTE FUNCTION alert_folds_keep();

-- ---- The fix, by incident ----

-- The rule of 0049's `pause_fix_work`, with the incident each item is the fix of: an item may be
-- the fix of two. `pause_fix_work` and `pause_fix_prs` are read from these now, so what a claim
-- is let through by and what the lift checks are one rule.
--
-- The `work` items of the fix of each incident in the pause, open and closed: none unless an
-- incident's pause stands.
--   - Each item about an issue that a run of the incident wrote, or was returned
--     (incident_asks). A run is an incident's when its claim is on that item.
--   - What goes on from one, down the chain: a continuation item on the PR its run closed
--     naming, and the issue's next item, which the board wrote once that PR was live. The chain
--     stays on the issue it started on.
-- UNION, so an item reached twice is taken once per incident and the recursion ends. The LIMIT 1
-- is for the planner, as in 0049.
CREATE VIEW pause_incident_work WITH (security_invoker = true) AS
    WITH RECURSIVE paused_for AS (
        SELECT named.entry ->> 'incident' AS incident_id
        FROM (SELECT standing.incidents FROM pause AS standing LIMIT 1) AS p,
             jsonb_array_elements(p.incidents) AS named(entry)
    ),
    asked AS (
        SELECT f.incident_id, i.id
        FROM paused_for AS f
        JOIN claims AS c ON c.item_id = f.incident_id
        JOIN items AS i ON i.created_by = 'run:' || c.run
        UNION
        SELECT f.incident_id, a.item_id
        FROM paused_for AS f
        JOIN incident_asks AS a ON a.incident_id = f.incident_id
    ),
    fix (incident_id, id, issue_repo, issue_ref) AS (
        SELECT asked.incident_id, i.id, i.subject_repo, i.subject_ref
        FROM asked
        JOIN items AS i ON i.id = asked.id
        WHERE i.kind = 'work' AND i.subject_type = 'issue'
        UNION
        SELECT fix.incident_id, later.id, fix.issue_repo, fix.issue_ref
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
    SELECT DISTINCT fix.incident_id, fix.id FROM fix;

-- The PRs of each incident's fix, as 0049's `pause_fix_prs` has them.
CREATE VIEW pause_incident_prs WITH (security_invoker = true) AS
    SELECT DISTINCT
           f.incident_id,
           w.result #>> '{pr,repo}' AS repo,
           w.result #>> '{pr,number}' AS ref,
           w.result -> 'pr' AS pr
    FROM pause_incident_work AS f
    JOIN items AS w ON w.id = f.id
    WHERE w.resolution = 'done'
      AND w.result #>> '{pr,repo}' IS NOT NULL
      AND w.result #>> '{pr,number}' ~ '^[1-9][0-9]*$';

CREATE OR REPLACE VIEW pause_fix_work WITH (security_invoker = true) AS
    SELECT DISTINCT f.id FROM pause_incident_work AS f;

CREATE OR REPLACE VIEW pause_fix_prs WITH (security_invoker = true) AS
    SELECT DISTINCT f.repo, f.ref, f.pr FROM pause_incident_prs AS f;

-- The views over them read as the caller, the dispatcher's tier.
GRANT SELECT ON pause_incident_work, pause_incident_prs TO board_process;

-- ---- The checks ----

-- Whether an `incident` item closed as resolved, on the word of a run that held it.
CREATE FUNCTION board_incident_resolved(resolution text, result jsonb, closed_by text)
    RETURNS boolean
    LANGUAGE sql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT COALESCE(
        resolution = 'done' AND result ->> 'outcome' = 'resolved' AND closed_by ~ '^run:',
        false
    )
$$;

REVOKE ALL ON FUNCTION board_incident_resolved(text, jsonb, text) FROM PUBLIC;

-- The names of the checks that do not hold for an incident in the pause that stands, in the
-- order above; an empty list when all three hold. What is not known fails its check: a PR with
-- no deploy-check item, a group with no state.
--
-- A satellite's PR goes live inside homelab's digest PR, and its record, written closed with the
-- outcome that PR's check closed with, is its newest `deploy-check` item then.
CREATE FUNCTION incident_failing_checks(incident text) RETURNS text[]
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT array_remove(ARRAY[
        CASE WHEN
            NOT EXISTS (
                SELECT FROM public.pause_incident_prs AS p WHERE p.incident_id = incident
            )
            OR EXISTS (
                SELECT FROM public.pause_incident_work AS f
                JOIN public.items AS w ON w.id = f.id
                WHERE f.incident_id = incident AND w.closed_at IS NULL
            )
            OR EXISTS (
                SELECT FROM public.pause_incident_prs AS p
                WHERE p.incident_id = incident
                  AND 'healthy' IS DISTINCT FROM (
                      SELECT CASE WHEN c.resolution = 'done' THEN c.result ->> 'outcome' END
                      FROM public.items AS c
                      WHERE c.kind = 'deploy-check'
                        AND c.subject_type = 'pr'
                        AND c.subject_repo = p.repo
                        AND c.subject_ref = p.ref
                      ORDER BY c.created_at DESC, c.id DESC
                      LIMIT 1
                  )
            )
        THEN 'fix-live' END,
        CASE WHEN
            EXISTS (
                SELECT FROM (
                    SELECT i.key FROM public.items AS i WHERE i.id = incident
                    UNION
                    SELECT f.key FROM public.incident_folds AS f WHERE f.incident_id = incident
                ) AS page
                LEFT JOIN public.alert_states AS s ON s.key = page.key
                WHERE s.state IS DISTINCT FROM 'resolved'
                   OR s.since > now() - interval '30 minutes'
            )
        THEN 'pages-quiet' END,
        CASE WHEN
            NOT EXISTS (
                SELECT FROM public.items AS i
                WHERE i.id = incident
                  AND public.board_incident_resolved(i.resolution, i.result, i.closed_by)
            )
        THEN 'closed-resolved' END
    ], NULL)
$$;

REVOKE ALL ON FUNCTION incident_failing_checks(text) FROM PUBLIC;

-- ---- What the operator is told ----

-- An urgent `session` item for the operator that does not hold the page: `holds` false, no
-- ticket, under a key of the page's with the highest free number, as 0047's decision is.
--
-- Its holder is the person in `board.operator`, which the store sets in each transaction as it
-- sets `board.actor`: a close comes from many callers, and none of them names the operator.
-- Without it the board holds the item, so that no close fails for it: the operator then closes
-- it with `reject` or `reply`, as `done` takes an item they hold.
--
-- The texts are cut to what a `session` item takes (kinds.py: Prose and CommandText).
CREATE FUNCTION board_write_pause_item(page_key text, said text, opener text) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    holder text := current_setting('board.operator', true);
    keyed text;
BEGIN
    IF holder IS NULL OR holder !~ '^human:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        holder := 'process:board';
    END IF;
    FOR slot IN REVERSE 999999..1 LOOP
        keyed := format('%s:%s', page_key, slot);
        CONTINUE WHEN EXISTS (
            SELECT FROM public.items AS i WHERE i.key = keyed AND i.closed_at IS NULL
        );
        INSERT INTO public.items (
            id, assignee, subject_type, subject_ref, key, kind, holds, fields,
            claimed_by, urgent, created_by
        ) VALUES (
            public.board_new_item_id(),
            'operator',
            'finding',
            keyed,
            keyed,
            'session',
            false,
            jsonb_build_object(
                'kind', 'session',
                'ticket', NULL,
                'summary', btrim(left(said, 500)),
                'prompt', btrim(left(opener, 2000))
            ),
            holder,
            true,
            'process:board'
        )
            ON CONFLICT DO NOTHING;
        -- Another transaction took the key, or the ID is taken: the next number.
        EXIT WHEN FOUND;
    END LOOP;
END
$$;

REVOKE ALL ON FUNCTION board_write_pause_item(text, text, text) FROM PUBLIC;

-- An incident in the pause that stands closed other than as resolved: a run's `handed-off` or
-- `none`, or a superseded close. A closed item stays closed, so its check can never hold, and
-- the pause is the operator's to lift. Told in the close's transaction, however it closed.
--
-- It reads the pause without a lock: pause_for_incident locks the item first, so the incident
-- can't join a pause while it closes, and the lift, which holds the pause, may wait on a key
-- here.
CREATE FUNCTION items_tell_of_standing_pause() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    blamed jsonb;
    how text;
BEGIN
    IF public.board_incident_resolved(NEW.resolution, NEW.result, NEW.closed_by) THEN
        RETURN NULL;
    END IF;
    SELECT named.entry INTO blamed
        FROM public.pause AS p, jsonb_array_elements(p.incidents) AS named(entry)
        WHERE named.entry ->> 'incident' = NEW.id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    -- Names, and nothing that is not one.
    how := CASE
        WHEN NEW.resolution = 'done' THEN
            COALESCE(substring(NEW.result ->> 'outcome' FROM '^[a-z][a-z-]{0,39}$'), 'done')
        ELSE concat_ws(
            ': ',
            NEW.resolution,
            substring(NEW.result ->> 'cause' FROM '^[a-z][a-z-]{0,39}$')
        )
    END;
    PERFORM public.board_write_pause_item(
        NEW.key,
        format(
            'The incident''s pause stands: item %s (merge %s#%s) closed as %s, not as resolved by '
            'a run, so the reconciler can''t lift it. It is yours to lift, with resume.',
            NEW.id, blamed ->> 'repo', blamed ->> 'number', how
        ),
        format(
            'Decide with me whether to lift the factory''s pause. Incident item %s, which blames '
            'the merge %s#%s, closed as %s, so the reconciler can''t lift the pause. Read the '
            'item and its timeline with get_item and say whether the fix is live; resume lifts '
            'the pause, and I am the one to call it.',
            NEW.id, blamed ->> 'repo', blamed ->> 'number', how
        )
    );
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_tell_of_standing_pause() FROM PUBLIC;

CREATE TRIGGER items_tell_of_standing_pause
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL AND NEW.kind = 'incident')
    EXECUTE FUNCTION items_tell_of_standing_pause();

-- ---- The lift ----

-- The reconciler's one way to lift a pause. Returns what it did:
--   `lifted`   an incident's stood, and the three checks hold for each of its incidents: it is
--              gone, and the operator has an item that says so;
--   `waiting`  an incident's stands, and a check does not hold: nothing changes;
--   `kept`     the operator's or the reconciler's stands, one that took over an incident's
--              included: nothing changes;
--   `none`     no pause stands.
-- With it the pause it lifted or left, and on an incident's `checks`: for each incident, in the
-- pause's order, `{"incident": <item>, "failing": [<the checks that do not hold>]}`.
--
-- `lift_pause` (0048) stays the operator's alone, and lifts any pause.
CREATE FUNCTION lift_incident_pause()
    RETURNS TABLE (
        action text,
        paused_at timestamptz,
        paused_by text,
        reason text,
        incidents jsonb,
        checks jsonb
    )
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
#variable_conflict use_column
DECLARE
    standing public.pause%ROWTYPE;
    judged jsonb;
    proven boolean;
    did text;
    named text;
    page_key text;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:reconciler' THEN
        RAISE EXCEPTION 'only the reconciler lifts an incident''s pause on its checks'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    -- Locked, so no incident joins it and nobody takes it over until this has ended.
    SELECT * INTO standing FROM public.pause AS p FOR UPDATE;
    IF NOT FOUND THEN
        RETURN QUERY SELECT
            'none'::text, NULL::timestamptz, NULL::text, NULL::text, NULL::jsonb, NULL::jsonb;
        RETURN;
    END IF;
    IF standing.paused_by !~ '^run:' THEN
        RETURN QUERY SELECT
            'kept'::text, standing.paused_at, standing.paused_by, standing.reason,
            standing.incidents, NULL::jsonb;
        RETURN;
    END IF;

    -- One statement, so every check sees the same moment.
    SELECT jsonb_agg(
               jsonb_build_object('incident', one.id, 'failing', to_jsonb(one.failing))
               ORDER BY one.place
           ),
           bool_and(cardinality(one.failing) = 0)
        INTO judged, proven
        FROM (
            SELECT e.place,
                   e.entry ->> 'incident' AS id,
                   public.incident_failing_checks(e.entry ->> 'incident') AS failing
            FROM jsonb_array_elements(standing.incidents) WITH ORDINALITY AS e(entry, place)
        ) AS one;

    IF proven IS TRUE THEN
        DELETE FROM public.pause AS p WHERE p.paused_by ~ '^run:';
        SELECT string_agg(
                   format(
                       'item %s (merge %s#%s)',
                       e.entry ->> 'incident', e.entry ->> 'repo', e.entry ->> 'number'
                   ),
                   ', ' ORDER BY e.place
               )
            INTO named
            FROM jsonb_array_elements(standing.incidents) WITH ORDINALITY AS e(entry, place);
        SELECT i.key INTO page_key
            FROM public.items AS i
            WHERE i.id = standing.incidents #>> '{0,incident}';
        PERFORM public.board_write_pause_item(
            page_key,
            format(
                'The reconciler lifted the incident''s pause: the fix is live and healthy, the '
                'pages are quiet and the incident is closed as resolved, for %s.',
                named
            ),
            format(
                'Look back with me on the incident''s pause that the reconciler lifted. Read '
                'these incidents and their timelines with get_item: %s. The pause needs nothing '
                'more from me.',
                named
            )
        );
        did := 'lifted';
    ELSE
        did := 'waiting';
    END IF;
    RETURN QUERY SELECT
        did, standing.paused_at, standing.paused_by, standing.reason, standing.incidents, judged;
END
$$;

REVOKE ALL ON FUNCTION lift_incident_pause() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION lift_incident_pause() TO board_process;
