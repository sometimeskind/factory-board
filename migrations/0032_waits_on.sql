-- What a wait waits for (homelab#4115, chunk 1 of homelab#4111). An assess run's `wait` may
-- name the facts the issue waits for (`AssessResult.wait.on`: `issue-closed`, `pr-merged`,
-- `pr-live`, `item-closed`). The board keeps them on the dated `assess` item it writes from
-- the close, as `waits_on` in its fields, where the reconciler reads them
-- (`list_pipeline_items`). `not_before` stays the fallback.
--
-- A woken item says which facts woke it: `woken_by` in its fields, beside the reason
-- `waited-fact`. The reconciler wakes a wait on a fact GitHub shows through
-- `write_stage_item`, so `merge_assess_trigger` takes the facts too.

-- ---- The dated `assess` item of a `wait` ----

-- As in 0016, and the close's `wait.on` goes into the item's fields as `waits_on`: on the
-- item a wake that waited wrote in this transaction, and on a new one. A close whose
-- `wait.on` is not an array writes no `waits_on`, and the item's fields are as before.
CREATE OR REPLACE FUNCTION items_write_dated_assess() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    wake timestamptz;
    note text := NEW.result #>> '{wait,note}';
    waits jsonb := CASE
        WHEN jsonb_typeof(NEW.result #> '{wait,on}') = 'array'
            THEN jsonb_build_object('waits_on', NEW.result #> '{wait,on}')
        ELSE '{}'::jsonb
    END;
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
    -- Again when the open item is closed or written by someone else at this very moment.
    FOR attempt IN 1..3 LOOP
        UPDATE public.items AS i
            SET not_before = CASE
                    WHEN i.not_before IS NULL THEN NULL
                    ELSE LEAST(i.not_before, wake)
                END,
                reasons = CASE
                    WHEN 'dated' = ANY (i.reasons) THEN i.reasons
                    ELSE i.reasons || ARRAY['dated']
                END,
                fields = jsonb_set(i.fields, '{note}', COALESCE(to_jsonb(note), 'null'::jsonb))
                    || waits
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
            jsonb_build_object(
                'kind', 'assess',
                'issue', CASE WHEN NEW.subject_type = 'issue' THEN
                    jsonb_build_object('repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint)
                END,
                'pr', CASE WHEN NEW.subject_type = 'pr' THEN
                    jsonb_build_object('repo', NEW.subject_repo, 'number', NEW.subject_ref::bigint)
                END,
                'note', note
            ) || waits,
            ARRAY['dated'],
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

-- ---- The reconciler's wake of a wait ----

-- As in 0007, with `woken`: the facts that woke the item, a JSON array of at most 10, which
-- the server checks (`WaitFact`). Each one the item's `woken_by` does not hold yet is
-- appended to it. An empty array, the default, changes no field, so a call with three
-- arguments merges as before.
--
-- The argument list changed, so the old function goes.
DROP FUNCTION merge_assess_trigger(text, timestamptz, text[]);

CREATE FUNCTION merge_assess_trigger(
    item text, wake timestamptz, triggers text[], woken jsonb DEFAULT '[]'::jsonb
)
    RETURNS boolean
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    actor text := current_setting('board.actor', true);
    trigger_name text;
BEGIN
    IF actor IS DISTINCT FROM 'process:reconciler' THEN
        RAISE EXCEPTION 'only the reconciler merges a trigger into an assess item'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF triggers IS NULL OR cardinality(triggers) > 20 THEN
        RAISE EXCEPTION 'at most 20 reasons, and not null' USING ERRCODE = 'check_violation';
    END IF;
    FOREACH trigger_name IN ARRAY triggers LOOP
        IF trigger_name IS NULL OR trigger_name !~ '^[a-z][a-z0-9-]{0,39}$' THEN
            RAISE EXCEPTION 'a reason is a short lower-case name'
                USING ERRCODE = 'check_violation';
        END IF;
    END LOOP;
    IF woken IS NULL
        OR jsonb_typeof(woken) <> 'array'
        OR jsonb_array_length(woken) > 10
        OR EXISTS (
            SELECT FROM jsonb_array_elements(woken) AS f (value)
            WHERE jsonb_typeof(f.value) <> 'object'
        )
    THEN
        RAISE EXCEPTION 'woken is an array of at most 10 facts'
            USING ERRCODE = 'check_violation';
    END IF;
    UPDATE public.items AS i
        SET not_before = CASE
                WHEN i.not_before IS NULL OR merge_assess_trigger.wake IS NULL THEN NULL
                ELSE LEAST(i.not_before, merge_assess_trigger.wake)
            END,
            reasons = i.reasons || ARRAY(
                SELECT t.name
                FROM unnest(merge_assess_trigger.triggers) WITH ORDINALITY AS t (name, position)
                WHERE t.name <> ALL (i.reasons)
                GROUP BY t.name
                ORDER BY min(t.position)
            ),
            fields = CASE
                WHEN jsonb_array_length(merge_assess_trigger.woken) = 0 THEN i.fields
                ELSE jsonb_set(
                    i.fields,
                    '{woken_by}',
                    (
                        SELECT had.facts || COALESCE(
                            jsonb_agg(f.value ORDER BY f.position)
                                FILTER (WHERE NOT had.facts @> jsonb_build_array(f.value)),
                            '[]'::jsonb
                        )
                        FROM (
                            SELECT CASE
                                WHEN jsonb_typeof(i.fields -> 'woken_by') = 'array'
                                    THEN i.fields -> 'woken_by'
                                ELSE '[]'::jsonb
                            END AS facts
                        ) AS had,
                        jsonb_array_elements(merge_assess_trigger.woken)
                            WITH ORDINALITY AS f (value, position)
                        GROUP BY had.facts
                    )
                )
            END
        WHERE i.id = merge_assess_trigger.item
          AND i.closed_at IS NULL
          AND i.kind = 'assess'
          AND i.claimed_by IS NULL;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION merge_assess_trigger(text, timestamptz, text[], jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION merge_assess_trigger(text, timestamptz, text[], jsonb) TO board_process;
