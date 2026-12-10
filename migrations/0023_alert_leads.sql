-- A lead on a page (homelab#3697): the reconciler records, on an open `assess` item about an
-- alert, a factory merge that deployed to the alert's namespace shortly before it paged. The
-- run working the page reads it from its item and decides whether the merge caused the page;
-- nothing is paused for it. This replaces the self-stop's pause (homelab#3475).

-- ---- The leads ----

-- A list of leads, one per PR: `{"repo", "number", "merged_at", "namespaces"}`, at most
-- ten. Empty on every other item. Written by record_alert_lead below only; no tier has a
-- grant on it, and every tier reads it with the rest of the row.
ALTER TABLE items ADD COLUMN alert_leads jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE items ADD CONSTRAINT items_alert_leads_list CHECK (
    jsonb_typeof(alert_leads) = 'array' AND jsonb_array_length(alert_leads) <= 10
);

-- ---- Recording one ----

-- Appends `lead` to an open `assess` item about an alert, and returns what it did:
-- `recorded`; `repeat` when the item already has a lead on the same PR (nothing changes);
-- `closed` when the item has closed (nothing changes: a closed item is final); `full` when it
-- has ten already; `none` when there is no item with the ID. Any other item is refused.
-- Whether a run holds the item doesn't matter: the lead is for that run.
--
-- A function and not a policy, like alert_resolved: the reconciler holds no such item, and
-- the column is no tier's. It runs as the owner and checks its caller itself. The lead's
-- shape is checked by the tool (factory_board/kinds.py, AlertLead); here only what keeps one
-- lead per PR.
CREATE FUNCTION record_alert_lead(item text, lead jsonb, OUT action text)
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
    IF target.kind IS DISTINCT FROM 'assess' OR target.subject_type IS DISTINCT FROM 'alert' THEN
        RAISE EXCEPTION 'a lead is recorded on an assess item about an alert only'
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

REVOKE ALL ON FUNCTION record_alert_lead(text, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_alert_lead(text, jsonb) TO board_process;
