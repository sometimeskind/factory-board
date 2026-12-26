-- A page never waits on the operator (homelab#4568, chunk 7 of homelab#3696). Two failed runs
-- in a row on an item write a decision that holds it (0008, 0014, 0018). An urgent `incident`
-- item is not held: it is tried again after a back-off, with no limit on the tries, and its
-- decision only tells the operator so.
--
-- The back-off is 10 minutes after the second failed run, twice as long after each further
-- one, and 2 hours at most. It is the item's `not_before`, so the `claimable` view leaves the
-- item out until then, and the operator's `wake` and `bump` end it.
--
-- The decision:
--   - is about the page and does not hold it: `holds` false, no ticket and no edge in
--     `item_after`, under a key `alert:<ref>:<n>` (0030). An incident run numbers its own items
--     from 1 up and the board takes the highest free number, so neither gets the other's;
--   - is written once: while it is open, a further failed run is counted on it (the claim's
--     `decision_id`), which is also what the back-off is computed from;
--   - stops the item when it is answered with anything but its first option, rejected or
--     replied to, as the holding one does. The first option ends the back-off now, and the two
--     failed runs in a row are counted afresh;
--   - closes as superseded, `{"cause": "item-closed", "item": <the item>}`, when the item
--     closes, however it closes.
--
-- An `incident` item that is not urgent, and every other kind, get the holding decision as
-- before. What counts is the item's urgency when the run fails.

-- ---- The decision ----

-- As in 0018, and an urgent `incident` item takes the way described above. It returns the
-- decision it wrote, so NULL for a further failed run. Its owner, arguments and grants (none)
-- are kept. Both callers hold the lock on the item's row, and have ended the claim.
CREATE OR REPLACE FUNCTION board_decide_after_failed_runs(failed public.items, holder text, actor text)
    RETURNS text
    LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    retried boolean := failed.kind = 'incident' AND failed.urgent;
    counted text[];
    told text[];
    failures integer;
    standing text;
    new_id text;
    keyed text;
BEGIN
    SELECT array_agg(c.run ORDER BY c.claimed_at, c.run),
           array_agg(
               format(
                   'run %s %s',
                   c.run,
                   CASE WHEN c.ending = 'expired' THEN 'ran out of time'
                        WHEN c.reason = 'usage-limit-repeat'
                            THEN 'ended on a usage limit again, which was not believed'
                        ELSE 'left no result that could be accepted'
                   END
               )
               ORDER BY c.claimed_at, c.run
           )
        INTO counted, told
        FROM public.claims AS c
        WHERE c.item_id = failed.id
          AND c.decision_id IS NULL
          AND (
              c.ending = 'expired'
              OR (c.ending = 'released' AND c.reason IN ('result-refused', 'usage-limit-repeat'))
          );
    IF retried THEN
        -- Read without a lock: an answer that closes it at this moment waits for the item.
        SELECT d.id INTO standing
            FROM public.items AS d
            WHERE d.closed_at IS NULL
              AND NOT d.holds
              AND d.id IN (SELECT c.decision_id FROM public.claims AS c WHERE c.item_id = failed.id)
            LIMIT 1;
    END IF;
    IF standing IS NULL AND COALESCE(cardinality(counted), 0) < 2 THEN
        RETURN NULL;
    END IF;

    IF standing IS NULL THEN
        LOOP
            new_id := public.board_new_item_id();
            EXIT WHEN NOT EXISTS (SELECT FROM public.items AS i WHERE i.id = new_id);
        END LOOP;
    END IF;

    IF retried THEN
        IF standing IS NULL THEN
            FOR slot IN REVERSE 999999..1 LOOP
                keyed := format('%s:%s', failed.key, slot);
                EXIT WHEN NOT EXISTS (
                    SELECT FROM public.items AS i WHERE i.key = keyed AND i.closed_at IS NULL
                );
            END LOOP;
            INSERT INTO public.items (
                id, assignee, subject_type, subject_ref, key, kind, holds, fields,
                claimed_by, urgent, created_by
            ) VALUES (
                new_id,
                'operator',
                'finding',
                keyed,
                keyed,
                'decision',
                false,
                jsonb_build_object(
                    'kind', 'decision',
                    'ticket', NULL,
                    'summary', format(
                        'The %s item %s failed twice in a row (%s). It goes on being retried '
                        'without an answer, after 10 minutes and then twice as long each time, '
                        'at most 2 hours. Any answer but the first option, a reply or a reject '
                        'closes it.',
                        failed.kind, failed.id, array_to_string(told, ', then ')
                    ),
                    'options', jsonb_build_array(
                        'Try again now: the item goes back in the queue, for two more runs '
                        'before it waits again',
                        'Stop: close the item as superseded'
                    )
                ),
                holder,
                true,
                actor
            );
        END IF;
        UPDATE public.claims AS c
            SET decision_id = COALESCE(standing, new_id)
            WHERE c.run = ANY (counted);
        SELECT count(*) INTO failures
            FROM public.claims AS c
            WHERE c.item_id = failed.id AND c.decision_id = COALESCE(standing, new_id);
        -- 10, 20, 40, 80, then 120 minutes.
        UPDATE public.items AS i
            SET not_before = now() + make_interval(
                mins => LEAST(120, 10 * (1 << LEAST(failures - 2, 4)))
            )
            WHERE i.id = failed.id;
        RETURN new_id;
    END IF;

    -- An item with no subject has only a key, and so does its decision.
    keyed := CASE WHEN failed.subject_type IS NULL THEN 'expired:' || failed.id END;
    INSERT INTO public.items (
        id, assignee, subject_repo, subject_type, subject_ref, key, kind, fields,
        claimed_by, urgent, created_by
    ) VALUES (
        new_id,
        'operator',
        failed.subject_repo,
        COALESCE(failed.subject_type, 'finding'),
        COALESCE(failed.subject_ref, keyed),
        keyed,
        'decision',
        jsonb_build_object(
            'kind', 'decision',
            'ticket', CASE WHEN failed.subject_type = 'issue' THEN
                jsonb_build_object(
                    'repo', failed.subject_repo, 'number', failed.subject_ref::bigint
                )
            END,
            'summary', format(
                'The %s item %s failed twice in a row (%s), so the pipeline does not start '
                'it again by itself. Only the first option starts it again; any other '
                'answer, a reply or a reject closes it.',
                failed.kind, failed.id, array_to_string(told, ', then ')
            ),
            'options', jsonb_build_array(
                'Try again: the item goes back in the queue, for two more runs',
                'Stop: close the item as superseded'
            )
        ),
        holder,
        true,
        actor
    );
    INSERT INTO public.item_after (item_id, after_id) VALUES (failed.id, new_id);
    UPDATE public.claims AS c
        SET decision_id = new_id
        WHERE c.run = ANY (counted);
    RETURN new_id;
END
$$;

-- ---- What an answer does ----

-- Any answer but the first option closes the item through items_expiry_decision_answered
-- (0008), which finds it by its claims. A reject or a reply closes a held item through the
-- edge in `item_after`; the retried one has none, so the same function closes it here. A run
-- that holds the item then loses its claim, as under an operator's reject. A decision an
-- incident run wrote itself is named by no claim, and closes nothing.
CREATE TRIGGER items_retry_decision_refused
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.kind = 'decision'
        AND NOT NEW.holds
        AND NEW.resolution IN ('rejected', 'replied')
    )
    EXECUTE FUNCTION items_stop_after_expiries();

-- The first option: the back-off ends now. An item a run holds has none.
CREATE FUNCTION items_retry_at_once() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE public.items AS i
        SET not_before = NULL
        WHERE i.closed_at IS NULL
          AND i.claimed_by IS NULL
          AND i.id IN (SELECT c.item_id FROM public.claims AS c WHERE c.decision_id = NEW.id);
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_retry_at_once() FROM PUBLIC;

CREATE TRIGGER items_retry_decision_try_again
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        OLD.closed_at IS NULL
        AND NEW.kind = 'decision'
        AND NOT NEW.holds
        AND NEW.resolution = 'answered'
        AND (NEW.result ->> 'option') IS NOT DISTINCT FROM '1'
    )
    EXECUTE FUNCTION items_retry_at_once();

-- ---- The item's close ----

-- However the `incident` item closes (its run, the alert's resolve, a fold, the operator),
-- the open decision that says it is being retried closes with it. When the decision's own
-- answer closed the item, it is closed already. The cause is not a cascade's `after`, so no
-- verb's `also_closed` takes the decision for an item that waited.
CREATE FUNCTION items_close_retry_decision() RETURNS trigger
    LANGUAGE plpgsql
    SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    UPDATE public.items AS d
        SET closed_at = now(),
            resolution = 'superseded',
            result = jsonb_build_object('cause', 'item-closed', 'item', NEW.id)
        WHERE d.closed_at IS NULL
          AND NOT d.holds
          AND d.id IN (SELECT c.decision_id FROM public.claims AS c WHERE c.item_id = NEW.id);
    RETURN NULL;
END
$$;

REVOKE ALL ON FUNCTION items_close_retry_decision() FROM PUBLIC;

CREATE TRIGGER items_incident_close_ends_retry_decision
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (OLD.closed_at IS NULL AND NEW.closed_at IS NOT NULL AND NEW.kind = 'incident')
    EXECUTE FUNCTION items_close_retry_decision();
