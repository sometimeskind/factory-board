-- A bug a run saw in passing wakes assess (homelab#3987, chunk 5 of homelab#3579).
--
-- A stage's close carries `friction`, and an entry of kind `bug-seen` is a bug outside the
-- run's task. Read by nobody, it was lost. Now, when a stage's item closes as done with a
-- result that holds such an entry, the board writes an `assess` item about it in the same
-- transaction, and the assess role files the issue or closes `none`.
--
-- The item (the shape the factory's assess role takes, sometimeskind/factory#20):
--   - no subject, and the key `bug-seen:<closed item's ID>:<16 hex characters of the
--     SHA-256 of the entry's where>`, so one close writes one item per distinct `where`,
--     and the same close seen again writes none: an item under the key, open or closed,
--     stops it;
--   - fields `{"kind": "assess", "issue": null, "pr": null, "bug_seen": {...}, "note": null}`,
--     as the `Assess` model writes them, with `bug_seen` holding `item` (the closed item),
--     `stage` (its kind), `subject` (its subject as the board labels it, or null) and the
--     entry's `kind`, `where`, `cost` and `why`;
--   - reasons `{bug-seen}`, not urgent, held by nobody, due now, written by `process:board`.
--
-- A close that is not `done`, an operator's item, and an entry that is not `bug-seen` write
-- nothing. An entry whose `where`, `cost` or `why` is not a string is skipped: the server
-- has checked the result, and a close must not fail on what it holds. The wakes for an
-- issue, a PR and an alert are not touched: this item has no subject, so it merges into
-- none of theirs.

-- ---- The wake ----

CREATE FUNCTION items_wake_assess_on_bug_seen() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    entry record;
    entry_key text;
    new_id text;
    closed_subject text;
BEGIN
    -- The closed item's subject, as `Subject.label` spells it (factory_board/kinds.py).
    closed_subject := CASE
        WHEN NEW.subject_type IS NULL THEN NULL
        WHEN NEW.subject_type IN ('issue', 'pr')
            THEN NEW.subject_type || ' ' || NEW.subject_repo || '#' || NEW.subject_ref
        WHEN NEW.subject_repo IS NULL THEN NEW.subject_type || ' ' || NEW.subject_ref
        ELSE NEW.subject_type || ' ' || NEW.subject_repo || ' ' || NEW.subject_ref
    END;
    -- Each distinct `where` once, with its first entry, in the order the close names them.
    FOR entry IN
        SELECT seen.place, seen.cost, seen.why
        FROM (
            SELECT DISTINCT ON (e.value ->> 'where')
                   e.value ->> 'where' AS place,
                   e.value ->> 'cost' AS cost,
                   e.value ->> 'why' AS why,
                   e.position
            FROM jsonb_array_elements(NEW.result -> 'friction')
                WITH ORDINALITY AS e (value, position)
            WHERE jsonb_typeof(e.value) = 'object'
              AND e.value ->> 'kind' = 'bug-seen'
              AND jsonb_typeof(e.value -> 'where') = 'string'
              AND jsonb_typeof(e.value -> 'cost') = 'string'
              AND jsonb_typeof(e.value -> 'why') = 'string'
              AND e.value ->> 'where' <> ''
            ORDER BY e.value ->> 'where', e.position
        ) AS seen
        ORDER BY seen.position
    LOOP
        entry_key := 'bug-seen:' || NEW.id || ':'
            || left(encode(sha256(convert_to(entry.place, 'UTF8')), 'hex'), 16);
        CONTINUE WHEN EXISTS (SELECT FROM public.items AS i WHERE i.key = entry_key);
        LOOP
            new_id := public.board_new_item_id();
            EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
        END LOOP;
        INSERT INTO public.items (
            id, assignee, key, kind, fields, reasons, urgent, created_by
        ) VALUES (
            new_id,
            'assess',
            entry_key,
            'assess',
            jsonb_build_object(
                'kind', 'assess',
                'issue', 'null'::jsonb,
                'pr', 'null'::jsonb,
                'bug_seen', jsonb_build_object(
                    'item', NEW.id,
                    'stage', NEW.kind,
                    'subject', closed_subject,
                    'kind', 'bug-seen',
                    'where', entry.place,
                    'cost', entry.cost,
                    'why', entry.why
                ),
                'note', 'null'::jsonb
            ),
            ARRAY['bug-seen'],
            false,
            'process:board'
        )
        ON CONFLICT DO NOTHING;
    END LOOP;
    RETURN NULL;
END
$$;

-- Only the trigger below calls it, as the owner; no tier may.
REVOKE ALL ON FUNCTION items_wake_assess_on_bug_seen() FROM PUBLIC;

CREATE TRIGGER items_close_wakes_assess_on_bug_seen
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.closed_at IS NOT NULL
        AND NEW.resolution = 'done'
        AND NEW.assignee <> 'operator'
        AND jsonb_typeof(NEW.result -> 'friction') = 'array'
    )
    EXECUTE FUNCTION items_wake_assess_on_bug_seen();
