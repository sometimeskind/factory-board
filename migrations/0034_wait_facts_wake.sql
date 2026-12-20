-- The board wakes a wait on the facts it sees itself (homelab#4115, chunk 1 of homelab#4111).
-- A dated `assess` item names in `waits_on` the facts its wait waits for (0032). Two of them
-- live in the board, and the board wakes the item when one comes true, in the transaction that
-- makes it true:
--   - `item-closed`: the item closed, however it closed and whoever closed it;
--   - `pr-live`: the last open `deploy-check` of the PR closed as done with the outcome
--     `healthy`, a run's close or a record written closed with `carried_by`.
-- A wait written when one of those facts is true already is woken at once. The other two
-- (`issue-closed`, `pr-merged`) are on GitHub: the reconciler wakes them (0032).
--
-- A wake is the reason `waited-fact` and the fact in the item's `woken_by`, once each:
--   - an item nobody holds is due now (`not_before` null) and takes the reason;
--   - an item a run holds keeps the reason in `pending_reasons`, as any wake does (0009), and
--     the fact in its `woken_by`; when it closes, the issue's next `assess` item takes the
--     reason (0013) and the closed item's `woken_by`.
-- It is never urgent and changes no item's urgency.
--
-- It is not the operator acting on the woken item's issue. The wake runs in the close's
-- transaction, under the closer's `board.actor`, so an operator's close would otherwise write
-- `operator_acts` (0009) for every issue whose item it wakes, and start their fix-forward
-- count again. While it writes, the wake sets `board.waking` to `waits` for its transaction,
-- and `items_operator_acted` skips the rows it changes. The close itself is still the
-- operator's act on its own issue, and so is any verb of the operator's on the woken item.
-- The server sets no `board.waking`, as it sets `board.actor`: no caller sends SQL.
--
-- It takes no advisory lock: an `assess` item's close writes the wait, and a lock taken there,
-- after that item's row, could never be given to a wake that waits for the row while it holds
-- the lock (0009). So a wait written in the very moment its item closes, in another
-- transaction, may miss the wake; its `not_before` is the fallback.

-- ---- What the board writes on a woken item ----

-- The item's fields with each of `facts` (a JSON array) appended to `woken_by` once, in order.
-- An empty array, or anything that is not an array, leaves the fields as they are.
CREATE FUNCTION board_woken_fields(fields jsonb, facts jsonb) RETURNS jsonb
    LANGUAGE plpgsql
    IMMUTABLE
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    had jsonb := CASE
        WHEN jsonb_typeof(fields -> 'woken_by') = 'array' THEN fields -> 'woken_by'
        ELSE '[]'::jsonb
    END;
    fact jsonb;
BEGIN
    IF jsonb_typeof(facts) IS DISTINCT FROM 'array' OR jsonb_array_length(facts) = 0 THEN
        RETURN fields;
    END IF;
    FOR fact IN
        SELECT f.value FROM jsonb_array_elements(facts) WITH ORDINALITY AS f (value, position)
        ORDER BY f.position
    LOOP
        IF NOT had @> jsonb_build_array(fact) THEN
            had := had || jsonb_build_array(fact);
        END IF;
    END LOOP;
    RETURN jsonb_set(fields, '{woken_by}', had);
END
$$;

REVOKE ALL ON FUNCTION board_woken_fields(jsonb, jsonb) FROM PUBLIC;

-- ---- Whether a PR is live ----

-- The PR's change is live and healthy: no `deploy-check` of the PR is open, and the last one
-- that closed closed as done with the outcome `healthy`. A PR with no `deploy-check` is not.
CREATE FUNCTION board_pr_live(repo text, pr text) RETURNS boolean
    LANGUAGE sql
    STABLE
    SET search_path = pg_catalog, pg_temp
AS $$
    SELECT NOT EXISTS (
            SELECT FROM public.items AS i
            WHERE i.closed_at IS NULL
              AND i.kind = 'deploy-check'
              AND i.subject_type = 'pr'
              AND i.subject_repo = board_pr_live.repo
              AND i.subject_ref = board_pr_live.pr
        )
        AND COALESCE(
            (
                SELECT d.resolution = 'done' AND d.result ->> 'outcome' = 'healthy'
                FROM public.items AS d
                WHERE d.closed_at IS NOT NULL
                  AND d.kind = 'deploy-check'
                  AND d.subject_type = 'pr'
                  AND d.subject_repo = board_pr_live.repo
                  AND d.subject_ref = board_pr_live.pr
                ORDER BY d.closed_at DESC, d.created_at DESC, d.id DESC
                LIMIT 1
            ),
            false
        )
$$;

REVOKE ALL ON FUNCTION board_pr_live(text, text) FROM PUBLIC;

-- ---- The wake ----

-- Wake every open `assess` item whose `waits_on` holds `fact`, as above. Only the triggers
-- below call it; no tier may. `board.waking` is `waits` while it writes, and back to what it
-- was after: the woken rows' AFTER triggers fire at the end of the UPDATE, inside that time.
CREATE FUNCTION board_wake_waits(fact jsonb) RETURNS void
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    was text := current_setting('board.waking', true);
BEGIN
    PERFORM set_config('board.waking', 'waits', true);
    UPDATE public.items AS i
        SET not_before = CASE WHEN i.claimed_by IS NULL THEN NULL ELSE i.not_before END,
            reasons = CASE
                WHEN i.claimed_by IS NOT NULL OR 'waited-fact' = ANY (i.reasons) THEN i.reasons
                ELSE i.reasons || ARRAY['waited-fact']
            END,
            pending_reasons = CASE
                WHEN i.claimed_by IS NULL OR 'waited-fact' = ANY (i.pending_reasons)
                    THEN i.pending_reasons
                ELSE i.pending_reasons || ARRAY['waited-fact']
            END,
            fields = public.board_woken_fields(i.fields, jsonb_build_array(board_wake_waits.fact))
        WHERE i.closed_at IS NULL
          AND i.kind = 'assess'
          AND jsonb_typeof(i.fields -> 'waits_on') = 'array'
          AND i.fields -> 'waits_on' @> jsonb_build_array(board_wake_waits.fact);
    PERFORM set_config('board.waking', COALESCE(was, ''), true);
END
$$;

REVOKE ALL ON FUNCTION board_wake_waits(jsonb) FROM PUBLIC;

-- As in 0009, and a row the wake of a wait changes (`board.waking` is `waits`) is not the
-- operator's act. The WHEN of an AFTER trigger is read when the row changes, so the close
-- that set off the wake is read before the wake and still counts.
DROP TRIGGER items_operator_acted ON items;

CREATE TRIGGER items_operator_acted
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        (
            current_setting('board.actor', true) ~ '^human:'
            AND current_setting('board.waking', true) IS DISTINCT FROM 'waits'
        )
        OR (OLD.closed_at IS NULL AND NEW.kind = 'pr-approve' AND NEW.resolution = 'done')
    )
    EXECUTE FUNCTION items_note_operator_act();

-- An item closed: the waits on `item-closed` of it wake. A `deploy-check` of a PR that closed
-- as done and `healthy`, with no other open on the PR, is the PR going live: the waits on its
-- `pr-live` wake too. It reads `result`, which the server validates and the database does
-- not, and never raises: a close must not fail on it.
CREATE FUNCTION items_wake_waits() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.board_wake_waits(jsonb_build_object('fact', 'item-closed', 'id', NEW.id));
    IF NEW.kind = 'deploy-check'
        AND NEW.subject_type = 'pr'
        AND NEW.subject_ref ~ '^[1-9][0-9]{0,17}$'
        AND NEW.resolution = 'done'
        AND NEW.result ->> 'outcome' = 'healthy'
        AND NOT EXISTS (
            SELECT FROM public.items AS i
            WHERE i.closed_at IS NULL
              AND i.kind = 'deploy-check'
              AND i.subject_type = 'pr'
              AND i.subject_repo = NEW.subject_repo
              AND i.subject_ref = NEW.subject_ref
        )
    THEN
        PERFORM public.board_wake_waits(
            jsonb_build_object(
                'fact', 'pr-live', 'repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint
            )
        );
    END IF;
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_wake_waits() FROM PUBLIC;

-- Every close, of any kind, a record written closed included (it is inserted, then closed).
CREATE TRIGGER items_close_wakes_waits
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL)
    EXECUTE FUNCTION items_wake_waits();

-- ---- A wait whose fact is true already ----

-- As in 0032, and the close's `wait.on` facts that are true already wake the item it writes
-- at once: it is due now, with the reason `waited-fact` after `dated` and those facts in
-- `woken_by`. An `item-closed` fact is true when the item exists and is closed; a `pr-live`
-- one when `board_pr_live` says so. A fact that is not an object of that shape is skipped.
CREATE OR REPLACE FUNCTION items_write_dated_assess() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    wake timestamptz;
    note text := NEW.result #>> '{wait,note}';
    facts jsonb := CASE
        WHEN jsonb_typeof(NEW.result #> '{wait,on}') = 'array' THEN NEW.result #> '{wait,on}'
    END;
    waits jsonb := CASE
        WHEN facts IS NOT NULL THEN jsonb_build_object('waits_on', facts)
        ELSE '{}'::jsonb
    END;
    fired jsonb;
    added text[];
    new_id text;
BEGIN
    BEGIN
        wake := (NEW.result #>> '{wait,not_before}')::timestamptz;
    EXCEPTION WHEN data_exception THEN
        RETURN NULL;
    END;
    IF wake IS NULL OR NOT isfinite(wake) THEN
        RETURN NULL;
    END IF;
    SELECT COALESCE(jsonb_agg(f.value ORDER BY f.position), '[]'::jsonb)
        INTO fired
        FROM jsonb_array_elements(COALESCE(facts, '[]'::jsonb))
            WITH ORDINALITY AS f (value, position)
        WHERE jsonb_typeof(f.value) = 'object'
          AND (
              (
                  f.value ->> 'fact' = 'item-closed'
                  AND EXISTS (
                      SELECT FROM public.items AS z
                      WHERE z.id = f.value ->> 'id' AND z.closed_at IS NOT NULL
                  )
              )
              OR (
                  f.value ->> 'fact' = 'pr-live'
                  AND jsonb_typeof(f.value -> 'repo') = 'string'
                  AND jsonb_typeof(f.value -> 'number') = 'number'
                  AND public.board_pr_live(f.value ->> 'repo', f.value ->> 'number')
              )
          );
    IF jsonb_array_length(fired) > 0 THEN
        wake := NULL;
        added := ARRAY['dated', 'waited-fact'];
    ELSE
        added := ARRAY['dated'];
    END IF;
    -- Again when the open item is closed or written by someone else at this very moment.
    FOR attempt IN 1..3 LOOP
        UPDATE public.items AS i
            SET not_before = CASE
                    WHEN i.not_before IS NULL OR wake IS NULL THEN NULL
                    ELSE LEAST(i.not_before, wake)
                END,
                reasons = i.reasons || ARRAY(
                    SELECT t.name
                    FROM unnest(added) WITH ORDINALITY AS t (name, position)
                    WHERE t.name <> ALL (i.reasons)
                    ORDER BY t.position
                ),
                fields = public.board_woken_fields(
                    jsonb_set(i.fields, '{note}', COALESCE(to_jsonb(note), 'null'::jsonb))
                        || waits,
                    fired
                )
            WHERE i.closed_at IS NULL
              AND i.assignee = 'assess'
              AND i.subject_type = NEW.subject_type
              AND i.subject_repo = NEW.subject_repo
              AND i.subject_ref = NEW.subject_ref;
        IF FOUND THEN
            RETURN NULL;
        END IF;
        LOOP
            new_id := public.board_new_item_id();
            EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
        END LOOP;
        INSERT INTO public.items (
            id, assignee, subject_repo, subject_type, subject_ref, kind, fields, reasons,
            not_before, created_by
        ) VALUES (
            new_id,
            'assess',
            NEW.subject_repo,
            NEW.subject_type,
            NEW.subject_ref,
            'assess',
            -- The fields as the `Assess` model writes them, as in `board_wake_assess`.
            public.board_woken_fields(
                jsonb_build_object(
                    'kind', 'assess',
                    'issue', CASE WHEN NEW.subject_type = 'issue' THEN
                        jsonb_build_object(
                            'repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint
                        )
                    END,
                    'pr', CASE WHEN NEW.subject_type = 'pr' THEN
                        jsonb_build_object(
                            'repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint
                        )
                    END,
                    'note', note
                ) || waits,
                fired
            ),
            added,
            wake,
            'process:board'
        )
        ON CONFLICT DO NOTHING;
        IF FOUND THEN
            RETURN NULL;
        END IF;
    END LOOP;
    RETURN NULL;
END
$$;

-- ---- A held item's close carries the facts that woke it ----

-- As in 0013, and when `waited-fact` was pending, the closed item's `woken_by` goes to the
-- issue's (or the PR's) next `assess` item, appended once each.
CREATE OR REPLACE FUNCTION items_carry_pending_wake() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    PERFORM public.board_wake_assess(
        NEW.subject_repo, NEW.subject_type, NEW.subject_ref, NEW.pending_reasons,
        NEW.pending_urgent
    );
    IF 'waited-fact' = ANY (NEW.pending_reasons)
        AND jsonb_typeof(NEW.fields -> 'woken_by') = 'array'
    THEN
        UPDATE public.items AS i
            SET fields = public.board_woken_fields(i.fields, NEW.fields -> 'woken_by')
            WHERE i.closed_at IS NULL
              AND i.assignee = 'assess'
              AND i.subject_type = NEW.subject_type
              AND i.subject_repo = NEW.subject_repo
              AND i.subject_ref = NEW.subject_ref;
    END IF;
    -- The owner may change a closed item: the reasons have moved on.
    UPDATE public.items AS i
        SET pending_reasons = '{}', pending_urgent = false
        WHERE i.id = NEW.id;
    RETURN NULL;
END
$$;
