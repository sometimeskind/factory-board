-- The incident stage's kind (homelab#4003, chunk 3 of homelab#3696). A page is owned by one
-- `incident` item, worked by runs one after another. The Alertmanager hook writes it in place
-- of the `assess` item about the alert when the board's setting names the stage
-- (FACTORY_BOARD_ALERT_STAGE, `assess` by default, so this migration alone changes nothing
-- the hook does). The item stays under the key `alert:<ref>` and urgent, its resolve works as
-- an `assess` item's does, and the reconciler records leads on it the same way. A page never
-- pauses the factory: nothing here does.

-- ---- The kind, and what it is about ----

-- The lists of 0001, with `incident` added. A stage's item has the stage as its kind
-- (items_kind_fits_assignee), which holds for this one unchanged.
ALTER TABLE items
    DROP CONSTRAINT items_assignee_allowed,
    ADD CONSTRAINT items_assignee_allowed CHECK (assignee IN (
        'operator',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident'
    )),
    DROP CONSTRAINT items_kind_allowed,
    ADD CONSTRAINT items_kind_allowed CHECK (kind IN (
        'pr-approve', 'pr-merge', 'terraform-apply', 'kubectl', 'music-tool',
        'decision', 'session', 'manual',
        'assess', 'work', 'review', 'deploy-check', 'retro', 'health', 'digest', 'merge',
        'incident'
    )),
    -- An incident item is about an alert group, and nothing else: the subject type `alert`
    -- with no repo, its reference the group's 16 hex characters, under the key
    -- `alert:<reference>`. COALESCE, so a missing subject or key fails the check instead of
    -- passing it as null.
    ADD CONSTRAINT items_incident_on_alert CHECK (
        kind <> 'incident'
        OR COALESCE(
            subject_type = 'alert'
            AND subject_repo IS NULL
            AND subject_ref ~ '^[0-9a-f]{16}$'
            AND key = 'alert:' || subject_ref,
            false
        )
    );

-- ---- What the hook may write ----

-- As in 0019, with the incident kind beside the assess kind: the hook writes an item of one
-- of the two about an alert, under the alert's key, held by nobody, and nothing else.
DROP POLICY items_insert_alertmanager_alert_only ON items;

CREATE POLICY items_insert_alertmanager_alert_only ON items
    AS RESTRICTIVE
    FOR INSERT TO board_process
    WITH CHECK (
        current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager'
        OR (
            assignee IN ('assess', 'incident')
            AND kind = assignee
            AND subject_type = 'alert'
            AND key = 'alert:' || subject_ref
            AND subject_ref ~ '^[0-9a-f]{16}$'
            AND claimed_by IS NULL
        )
    );

-- ---- A resolved notification ----

-- As in 0019, on either kind: the open `assess` or `incident` item under the key is closed
-- as superseded (`{"cause": "alert-resolved"}`) while no run holds it, and only marked
-- resolved while one does. At most one item is open per key, so it finds one at most.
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
        SET alert_resolved_at = COALESCE(i.alert_resolved_at, now())
        WHERE i.id = alert_resolved.item;
    action := 'held';
END
$$;

-- ---- Leads ----

-- As in 0023, on an open `assess` or `incident` item about an alert. Its answers are
-- unchanged: `recorded`, `repeat`, `closed`, `full`, or `none` for an unknown ID; any other
-- item is refused.
CREATE OR REPLACE FUNCTION record_alert_lead(item text, lead jsonb, OUT action text)
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    target public.items%ROWTYPE;
BEGIN
    IF current_setting('board.actor', true) IS DISTINCT FROM 'process:reconciler' THEN
        RAISE EXCEPTION 'only the reconciler records a lead'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF jsonb_typeof(record_alert_lead.lead) IS DISTINCT FROM 'object'
       OR jsonb_typeof(record_alert_lead.lead -> 'repo') IS DISTINCT FROM 'string'
       OR jsonb_typeof(record_alert_lead.lead -> 'number') IS DISTINCT FROM 'number' THEN
        RAISE EXCEPTION 'a lead is an object that names its PR by repo and number'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO target
        FROM public.items AS i
        WHERE i.id = record_alert_lead.item
        FOR UPDATE;
    IF NOT FOUND THEN
        action := 'none';
        RETURN;
    END IF;
    IF target.kind NOT IN ('assess', 'incident')
       OR target.subject_type IS DISTINCT FROM 'alert' THEN
        RAISE EXCEPTION 'a lead is recorded on an assess or an incident item about an alert only'
            USING ERRCODE = 'check_violation';
    END IF;
    IF target.closed_at IS NOT NULL THEN
        action := 'closed';
        RETURN;
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_array_elements(target.alert_leads) AS l(one)
        WHERE l.one -> 'repo' = record_alert_lead.lead -> 'repo'
          AND l.one -> 'number' = record_alert_lead.lead -> 'number'
    ) THEN
        action := 'repeat';
        RETURN;
    END IF;
    IF jsonb_array_length(target.alert_leads) >= 10 THEN
        action := 'full';
        RETURN;
    END IF;
    UPDATE public.items AS i
        SET alert_leads = i.alert_leads || jsonb_build_array(record_alert_lead.lead)
        WHERE i.id = record_alert_lead.item;
    action := 'recorded';
END
$$;

-- ---- The queue ----

-- As in 0008, with an `incident` item first whether or not it is urgent: the hook writes it
-- urgent, and a page goes before every other item.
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
                   WHEN 'work' THEN 7
                   WHEN 'retro' THEN 8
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
