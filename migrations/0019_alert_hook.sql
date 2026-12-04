-- The Alertmanager hook (`factory_board/hook.py`): a paging alert group wakes the factory.
-- The hook is `process:alertmanager` at the process tier. A firing notification writes one
-- urgent `assess` item per group, about the alert (`subject_type` `alert`, the reference the
-- first 16 hex characters of the SHA-256 of the group's key) and keyed `alert:<reference>`,
-- so at most one is open per group (items_open_key). A resolved notification closes that
-- item while no run holds it, and records the resolve on it while one does.

-- ---- What the hook may write ----

-- Restrictive, like items_insert_no_run_stage_item: it narrows items_insert_process for the
-- hook's identity and grants nothing. The hook writes an `assess` item about an alert,
-- under the alert's key, and nothing else.
CREATE POLICY items_insert_alertmanager_alert_only ON items
    AS RESTRICTIVE
    FOR INSERT TO board_process
    WITH CHECK (
        current_setting('board.actor', true) IS DISTINCT FROM 'process:alertmanager'
        OR (
            assignee = 'assess'
            AND kind = 'assess'
            AND subject_type = 'alert'
            AND key = 'alert:' || subject_ref
            AND subject_ref ~ '^[0-9a-f]{16}$'
            AND claimed_by IS NULL
        )
    );

-- ---- The resolve on a held item ----

-- When the group resolved while a run held its item: the run's `my_item` shows it, and the
-- run finishes. Set once, by alert_resolved below; no tier has a grant on it.
ALTER TABLE items ADD COLUMN alert_resolved_at timestamptz;

-- ---- A resolved notification ----

-- The open `assess` item under the key, if there is one: closed as superseded with
-- `{"cause": "alert-resolved"}` while no run holds it, and only marked resolved while one
-- does. Returns what it did (`closed`, `held`, or `none` when no item is open under the
-- key) and the item's ID, or null.
--
-- A function and not a policy: the hook holds no item, and the column above is no tier's.
-- It runs as the owner and checks its caller itself.
CREATE FUNCTION alert_resolved(key text, OUT action text, OUT item text)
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
          AND i.kind = 'assess'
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

REVOKE ALL ON FUNCTION alert_resolved(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION alert_resolved(text) TO board_process;
