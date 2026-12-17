-- Folding a page into an incident, and what an incident run may write (homelab#4003, chunk 3
-- of homelab#3696). A later page with the same cause folds into the open incident instead of
-- starting a second one. An incident run may write an urgent `work` item for an issue, which
-- the fix-forward limit does not count, and a decision or a session item that does not hold
-- the incident, under a key of the page's. A page never pauses the factory: nothing here does.

-- ---- Folds ----

-- Which page was folded into which incident: a group's key, and the `incident` item its later
-- firings go to while that item is open. One row per key; a later fold of the same key moves
-- it. No tier writes it: fold_page and alert_fold_firing below run as the owner.
CREATE TABLE alert_folds (
    key text PRIMARY KEY
        CONSTRAINT alert_folds_key_format CHECK (key ~ '^alert:[0-9a-f]{16}$'),
    into_id text NOT NULL REFERENCES items (id),
    folded_at timestamptz NOT NULL DEFAULT now(),
    folded_by text NOT NULL
        CONSTRAINT alert_folds_folded_by_run CHECK (folded_by ~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$')
);

CREATE INDEX alert_folds_into ON alert_folds (into_id);

ALTER TABLE alert_folds ENABLE ROW LEVEL SECURITY;
ALTER TABLE alert_folds FORCE ROW LEVEL SECURITY;

CREATE POLICY alert_folds_owner ON alert_folds
    FOR ALL TO CURRENT_USER
    USING (true) WITH CHECK (true);

-- Every tier reads it, as it reads the items.
GRANT SELECT ON alert_folds TO board_operator, board_agent, board_process;
CREATE POLICY alert_folds_select ON alert_folds
    FOR SELECT TO board_operator, board_agent, board_process
    USING (true);

-- The run holding an open `incident` item folds another page into it, named by its key
-- (`alert:<ref>`). The page's open item must be an `incident` item, and not the held one.
-- That item closes as superseded (`{"cause": "folded", "into": <held item>}`) when nobody
-- holds it; one a run holds stays with that run. Either way the key is folded: its later
-- firings go to the held item (alert_fold_firing), and the folds into the page's item move to
-- the held item when the page's item closes here. The board writes a `fold` entry on the held
-- item.
--
-- Returns `folded`, or `repeat` when the key is folded into the held item already, and the
-- page's item. Refused: a caller that is not the holding run, a closed or non-incident held
-- item, the held item's own key, a key with no open item (BRD01 when its item is closed), and
-- a page whose open item is of another kind.
CREATE FUNCTION fold_page(item text, folded_key text, OUT action text, OUT page_item text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    target public.items%ROWTYPE;
    page public.items%ROWTYPE;
BEGIN
    IF actor IS NULL OR actor !~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the run that holds an incident item folds a page into it'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF folded_key IS NULL OR folded_key !~ '^alert:[0-9a-f]{16}$' THEN
        RAISE EXCEPTION 'a page is named by its key: alert: and 16 lower-case hex characters'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO target
        FROM public.items AS i
        WHERE i.id = fold_page.item
        FOR UPDATE;
    IF NOT FOUND
       OR target.claimed_by IS DISTINCT FROM actor
       OR target.claim_expires IS NULL
       OR target.claim_expires <= now() THEN
        RAISE EXCEPTION 'item % is not held by %, whose claim runs', item, actor
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF target.closed_at IS NOT NULL THEN
        RAISE EXCEPTION 'item % is closed and cannot be changed', item USING ERRCODE = 'BRD01';
    END IF;
    IF target.kind <> 'incident' THEN
        RAISE EXCEPTION 'a page folds into an incident item, and item % is a % item',
            item, target.kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF folded_key = target.key THEN
        RAISE EXCEPTION 'page % is this incident''s own: a page does not fold into itself',
            folded_key
            USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (
        SELECT FROM public.alert_folds AS f
        WHERE f.key = folded_key AND f.into_id = fold_page.item
    ) THEN
        action := 'repeat';
        page_item := (
            SELECT i.id FROM public.items AS i
            WHERE i.key = folded_key
            ORDER BY i.created_at DESC, i.id DESC
            LIMIT 1
        );
        RETURN;
    END IF;
    SELECT * INTO page
        FROM public.items AS i
        WHERE i.key = folded_key AND i.closed_at IS NULL
        FOR UPDATE;
    IF NOT FOUND THEN
        IF EXISTS (SELECT FROM public.items AS i WHERE i.key = folded_key) THEN
            RAISE EXCEPTION 'page %''s item is closed: only an open incident is folded', folded_key
                USING ERRCODE = 'BRD01';
        END IF;
        RAISE EXCEPTION 'no item was written for page %', folded_key
            USING ERRCODE = 'check_violation';
    END IF;
    IF page.kind <> 'incident' THEN
        RAISE EXCEPTION 'page %''s item % is a % item: only an incident is folded',
            folded_key, page.id, page.kind
            USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO public.alert_folds AS f (key, into_id, folded_by)
        VALUES (folded_key, fold_page.item, actor)
        ON CONFLICT (key) DO UPDATE
            SET into_id = EXCLUDED.into_id,
                folded_at = now(),
                folded_by = EXCLUDED.folded_by;
    IF page.claimed_by IS NULL THEN
        UPDATE public.items AS i
            SET closed_at = now(),
                resolution = 'superseded',
                result = jsonb_build_object('cause', 'folded', 'into', fold_page.item)
            WHERE i.id = page.id;
        -- What was folded into the page's item goes on to the held one.
        UPDATE public.alert_folds AS f
            SET into_id = fold_page.item
            WHERE f.into_id = page.id;
    END IF;
    UPDATE public.items AS i
        SET timeline = i.timeline || jsonb_build_array(public.board_timeline_entry(
            actor,
            'fold',
            format('Page %s (item %s) is folded into this incident.', folded_key, page.id)
        ))
        WHERE i.id = fold_page.item;
    action := 'folded';
    page_item := page.id;
END
$$;

REVOKE ALL ON FUNCTION fold_page(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION fold_page(text, text) TO board_agent;

-- A firing notification for a folded page: when no item is open under the key and the
-- incident it was folded into is open, the board writes a `fold` entry there and returns that
-- item; the hook then writes no item. NULL otherwise, and the hook goes on as before. The
-- Alertmanager hook only.
CREATE FUNCTION alert_fold_firing(key text) RETURNS text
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

REVOKE ALL ON FUNCTION alert_fold_firing(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION alert_fold_firing(text) TO board_process;

-- ---- An incident run's `work` item ----

-- As in 0016, and a run that holds an open `incident` item with a live claim may also insert
-- a `work` item about an issue, held by nobody: one per issue in the run's life. Every other
-- stage's item stays refused.
DROP POLICY items_insert_no_run_stage_item ON items;

CREATE POLICY items_insert_no_run_stage_item ON items
    AS RESTRICTIVE
    FOR INSERT TO board_agent
    WITH CHECK (
        assignee = 'operator'
        OR current_setting('board.actor', true) !~ '^run:'
        OR (
            assignee = 'work'
            AND subject_type = 'issue'
            AND claimed_by IS NULL
            AND EXISTS (
                SELECT FROM items AS held
                WHERE held.closed_at IS NULL
                  AND held.kind = 'assess'
                  AND held.claimed_by = current_setting('board.actor', true)
                  AND held.claim_expires > now()
                  AND held.subject_type = 'issue'
                  AND held.subject_repo = items.subject_repo
                  AND held.subject_ref = items.subject_ref
            )
        )
        OR (
            assignee = 'work'
            AND subject_type = 'issue'
            AND claimed_by IS NULL
            AND EXISTS (
                SELECT FROM items AS held
                WHERE held.closed_at IS NULL
                  AND held.kind = 'incident'
                  AND held.claimed_by = current_setting('board.actor', true)
                  AND held.claim_expires > now()
            )
            -- An open one is returned by the uniqueness rule, which comes after this check;
            -- one that closed is the run's one.
            AND NOT EXISTS (
                SELECT FROM items AS written
                WHERE written.kind = 'work'
                  AND written.closed_at IS NOT NULL
                  AND written.created_by = current_setting('board.actor', true)
                  AND written.subject_type = 'issue'
                  AND written.subject_repo = items.subject_repo
                  AND written.subject_ref = items.subject_ref
            )
        )
    );

-- The fix-forward limit counts the `work` items an issue's assess runs and the board wrote
-- (0009, 0017), and not one an incident run wrote (homelab#3696: the work an incident writes
-- does not count toward an issue's limit). A run is an incident run when its claim is on an
-- `incident` item: the claim, and not a field the writer sets.
CREATE OR REPLACE VIEW fix_forward WITH (security_invoker = true) AS
    SELECT i.subject_repo,
           i.subject_ref,
           count(*) AS work_items,
           count(*) >= 3 AS at_limit
    FROM items AS i
    LEFT JOIN operator_acts AS a
        ON a.subject_repo = i.subject_repo AND a.subject_ref = i.subject_ref
    WHERE i.kind = 'work'
      AND i.subject_type = 'issue'
      AND (i.created_by ~ '^run:' OR i.created_by = 'process:board')
      AND NOT EXISTS (
          SELECT FROM claims AS c
          JOIN items AS h ON h.id = c.item_id
          WHERE i.created_by ~ '^run:'
            AND c.run = substr(i.created_by, 5)
            AND h.kind = 'incident'
      )
      AND (a.acted_at IS NULL OR i.created_at > a.acted_at)
    GROUP BY i.subject_repo, i.subject_ref;

-- As in 0009, and an incident run's `work` item is not held to the limit either: it is not
-- counted, so it is not a fourth.
CREATE OR REPLACE FUNCTION items_refuse_past_fix_forward_limit() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF EXISTS (
        SELECT FROM public.claims AS c
        JOIN public.items AS h ON h.id = c.item_id
        WHERE c.run = substr(NEW.created_by, 5)
          AND h.kind = 'incident'
    ) THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        SELECT FROM public.items AS i
        WHERE i.closed_at IS NULL
          AND i.assignee = 'work'
          AND i.subject_type = 'issue'
          AND i.subject_repo = NEW.subject_repo
          AND i.subject_ref = NEW.subject_ref
    ) THEN
        RETURN NEW;
    END IF;
    IF EXISTS (
        SELECT FROM public.fix_forward AS f
        WHERE f.subject_repo = NEW.subject_repo
          AND f.subject_ref = NEW.subject_ref
          AND f.at_limit
    ) THEN
        RAISE EXCEPTION
            'issue %#% has had three work items since the operator last acted on it: '
            'write a decision item with the evidence instead',
            NEW.subject_repo, NEW.subject_ref
            USING ERRCODE = 'BRD04';
    END IF;
    RETURN NEW;
END
$$;

-- ---- An incident run's item that does not hold the page ----

-- As in 0005, an operator's item on an issue may say it does not hold the issue; and so may
-- a `decision` or a `session` item with no ticket under a key of a page's, `alert:<ref>:<n>`.
-- COALESCE, so a missing key fails the check instead of passing it as null.
ALTER TABLE items
    DROP CONSTRAINT items_holds_false_on_operator_issue,
    ADD CONSTRAINT items_holds_false_on_operator_issue CHECK (
        holds
        OR (
            assignee = 'operator'
            AND (
                subject_type IS NOT DISTINCT FROM 'issue'
                OR COALESCE(
                    subject_type = 'finding'
                    AND kind IN ('decision', 'session')
                    AND key ~ '^alert:[0-9a-f]{16}:[1-9][0-9]{0,5}$'
                    AND subject_ref = key,
                    false
                )
            )
        )
    );

-- And only the run that holds the page's open `incident` item, with a live claim, writes
-- such an item. Restrictive, like the others: it narrows each tier's insert and grants
-- nothing. It leaves the rest to the check above, so a row the check refuses is refused by
-- the check, as before.
CREATE POLICY items_insert_holds_false_for_incident_run ON items
    AS RESTRICTIVE
    FOR INSERT TO board_operator, board_agent, board_process
    WITH CHECK (
        holds
        OR subject_type IS DISTINCT FROM 'finding'
        OR EXISTS (
            SELECT FROM items AS held
            WHERE held.closed_at IS NULL
              AND held.kind = 'incident'
              AND held.claimed_by = current_setting('board.actor', true)
              AND held.claim_expires > now()
              AND left(items.key, char_length(held.key) + 1) = held.key || ':'
        )
    );
