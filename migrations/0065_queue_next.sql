-- "Take this one next" (homelab#4980, chunk 7 of homelab#3090; the operator's decision
-- `hh9c4rbp`). The operator marks a stage's open item, and it comes before the unmarked items of
-- its stage. Unlike a bump it changes nothing else: not the item's urgency, nor when it is due,
-- nor the seat or the usage share it gets.

-- When the operator marked it, and null for an item that is not marked. The row keeps it while a
-- run holds the item, so an item that returns to the queue is still marked. No INSERT grant and
-- no trigger writes it, so a new item starts unmarked.
ALTER TABLE items
    ADD COLUMN next_at timestamptz,
    -- Only where it can count: an operator's item and a `merge` item are in no queue of a run's,
    -- and an `incident` or an `approver` item comes first as it is. Whether the item is urgent is
    -- the store's to check: one that is marked may become urgent later.
    ADD CONSTRAINT items_next_in_a_stage_s_queue CHECK (
        next_at IS NULL OR assignee NOT IN ('operator', 'merge', 'incident', 'approver')
    );

GRANT UPDATE (next_at) ON items TO board_operator;

-- As in 0053, with the mark beside the rank: within a rank the item marked last comes first, and
-- those with no mark after it, the oldest first. The first rank holds several stages, so a mark
-- does not count there: an item that is bumped after it was marked takes its place by its age.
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
                   WHEN 'plan' THEN 7
                   WHEN 'work' THEN 8
                   WHEN 'retro' THEN 9
                   WHEN 'postmortem' THEN 10
               END
           END AS rank,
           CASE WHEN NOT i.urgent THEN i.next_at END AS next_at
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

-- As in 0034, and a mark set or taken away is not the operator acting on the issue: it only
-- orders the queue, and the count of the fix-forward limit must not start again for it.
DROP TRIGGER items_operator_acted ON items;

CREATE TRIGGER items_operator_acted
    AFTER UPDATE ON items
    FOR EACH ROW
    WHEN (
        (
            current_setting('board.actor', true) ~ '^human:'
            AND current_setting('board.waking', true) IS DISTINCT FROM 'waits'
            AND NEW.next_at IS NOT DISTINCT FROM OLD.next_at
        )
        OR (OLD.closed_at IS NULL AND NEW.kind = 'pr-approve' AND NEW.resolution = 'done')
    )
    EXECUTE FUNCTION items_note_operator_act();
