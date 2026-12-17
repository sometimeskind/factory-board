-- An incident's timeline (homelab#4003, chunk 3 of homelab#3696): each run on a page reads
-- what the runs before it did and adds to it. Chunk 18 posts the entries to the incident's
-- Matrix room; this only records them. A page never pauses the factory: nothing here does.

-- ---- The column ----

-- An append-only list of entries, on an `incident` item only: `{"at", "by", "kind",
-- "text"}`, the time, the writer's identity (`run:<id>`, `process:<name>`, or whoever closed
-- the item), a kind (`note`, `action`, `severity`, `fold`, `close`) and one line of prose of
-- at most 500 characters. Every tier reads it with the rest of the row; no tier has a grant
-- to insert or update it, so only the functions below write it, as the owner.
ALTER TABLE items ADD COLUMN timeline jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE items ADD CONSTRAINT items_timeline_list CHECK (
    jsonb_typeof(timeline) = 'array' AND (kind = 'incident' OR timeline = '[]'::jsonb)
);

-- One entry. The time is the clock's, so two entries of one transaction keep their order in
-- time as they do in the list.
CREATE FUNCTION board_timeline_entry(writer text, entry_kind text, entry text) RETURNS jsonb
    LANGUAGE sql
    VOLATILE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT jsonb_build_object(
        'at', clock_timestamp(),
        'by', writer,
        'kind', entry_kind,
        'text', entry
    )
$$;

REVOKE ALL ON FUNCTION board_timeline_entry(text, text, text) FROM PUBLIC;

-- ---- Append only ----

-- An entry, once written, is never changed or taken away, by any role: a change to the
-- column keeps every entry it had, in its place, and only adds after them. This fires after
-- the triggers below that append (the name sorts later).
CREATE FUNCTION items_timeline_append_only() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    kept jsonb;
BEGIN
    SELECT COALESCE(jsonb_agg(t.entry ORDER BY t.n), '[]'::jsonb) INTO kept
        FROM jsonb_array_elements(NEW.timeline) WITH ORDINALITY AS t(entry, n)
        WHERE t.n <= jsonb_array_length(OLD.timeline);
    IF jsonb_array_length(NEW.timeline) < jsonb_array_length(OLD.timeline)
       OR kept IS DISTINCT FROM OLD.timeline THEN
        RAISE EXCEPTION 'item %''s timeline is append-only: an entry is never changed or removed',
            OLD.id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END
$$;

REVOKE ALL ON FUNCTION items_timeline_append_only() FROM PUBLIC;

CREATE TRIGGER items_timeline_append_only
    BEFORE UPDATE ON items
    FOR EACH ROW
    WHEN (NEW.timeline IS DISTINCT FROM OLD.timeline)
    EXECUTE FUNCTION items_timeline_append_only();

-- ---- A run's entry ----

-- A run adds a `note`, an `action` or a `severity` to the open `incident` item it holds,
-- while its claim runs. The `fold` and `close` entries are the board's. The text is one line
-- of 1 to 500 characters with no control character and no space at either end; the tool
-- checks it further (factory_board/kinds.py, Prose). Returns how many entries the item has.
--
-- A function and not a grant, like alert_resolved: the column is no tier's. It runs as the
-- owner and checks its caller itself.
CREATE FUNCTION add_timeline_entry(item text, entry_kind text, entry text) RETURNS integer
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    target public.items%ROWTYPE;
    written jsonb;
BEGIN
    IF actor IS NULL OR actor !~ '^run:[A-Za-z0-9][A-Za-z0-9._-]{0,99}$' THEN
        RAISE EXCEPTION 'only the run that holds an incident item adds to its timeline'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF entry_kind IS NULL OR entry_kind NOT IN ('note', 'action', 'severity') THEN
        RAISE EXCEPTION 'a run''s entry is a note, an action or a severity, not a %', entry_kind
            USING ERRCODE = 'check_violation';
    END IF;
    IF entry IS NULL
       OR char_length(entry) NOT BETWEEN 1 AND 500
       OR entry ~ '[[:cntrl:]]'
       OR entry <> btrim(entry) THEN
        RAISE EXCEPTION 'an entry is one line of 1 to 500 characters, with no space at either end'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO target
        FROM public.items AS i
        WHERE i.id = add_timeline_entry.item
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
        RAISE EXCEPTION 'a timeline is an incident item''s, and item % is a % item',
            item, target.kind
            USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.items AS i
        SET timeline = i.timeline || jsonb_build_array(
            public.board_timeline_entry(actor, entry_kind, entry)
        )
        WHERE i.id = add_timeline_entry.item
        RETURNING i.timeline INTO written;
    RETURN jsonb_array_length(written);
END
$$;

REVOKE ALL ON FUNCTION add_timeline_entry(text, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION add_timeline_entry(text, text, text) TO board_agent;

-- ---- The board's `close` entry ----

-- However an `incident` item closes, the board appends a `close` entry in that transaction,
-- written by whoever closed it (board.actor; `process:board` when none is set). Its text is
-- the run's outcome, severity and summary for a run's close, the cause for a superseded
-- close (`alert-resolved`, and later `folded`), or the resolution otherwise. It is cut to 500
-- characters, with any control character made a space, so the close never fails on it.
CREATE FUNCTION items_incident_timeline_close() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    writer text := COALESCE(NULLIF(current_setting('board.actor', true), ''), 'process:board');
    said text;
BEGIN
    IF NEW.resolution = 'done' AND NEW.result ? 'outcome' THEN
        said := concat_ws(
            ': ',
            concat_ws(', ', NEW.result ->> 'outcome', NEW.result ->> 'severity'),
            NEW.result ->> 'summary'
        );
    ELSIF NEW.result ? 'cause' THEN
        said := concat_ws(': ', NEW.resolution::text, NEW.result ->> 'cause');
    END IF;
    said := btrim(regexp_replace(COALESCE(said, ''), '[[:cntrl:]]', ' ', 'g'));
    IF said = '' THEN
        said := COALESCE(NEW.resolution::text, 'closed');
    END IF;
    NEW.timeline := NEW.timeline || jsonb_build_array(
        public.board_timeline_entry(writer, 'close', left(said, 500))
    );
    RETURN NEW;
END
$$;

REVOKE ALL ON FUNCTION items_incident_timeline_close() FROM PUBLIC;

CREATE TRIGGER items_incident_timeline_close
    BEFORE UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL AND NEW.kind = 'incident')
    EXECUTE FUNCTION items_incident_timeline_close();

-- ---- The resolve ----

-- As in 0028, and on a held `incident` item the first resolve is also a `note` entry,
-- written by the hook. An item no run holds closes, and its `close` entry says
-- `superseded: alert-resolved`.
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
