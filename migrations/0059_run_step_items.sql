-- A step by hand that a run writes (homelab#4866, chunk 20 of homelab#3090). A `manual` item may
-- name where its steps are written (`steps`: a repo, a path and a heading) in place of a
-- `command`, and every stage that may write a `decision` may write that form. The server keeps a
-- run to it (kinds.py, `run_item_refusal`); which kinds a run may write was never the
-- database's to check (0012).

-- As in 0052, and so may a `manual` item with no ticket under a key of a page's,
-- `alert:<ref>:<n>`, when it holds steps and no command: an incident run's step that does not
-- hold the page. That only the run holding the page writes one is 0030's policy
-- (`items_insert_holds_false_for_incident_run`), which names no kind.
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
                    AND subject_ref = key
                    AND (
                        (
                            (
                                kind IN ('decision', 'session')
                                OR (
                                    kind = 'manual'
                                    AND fields ? 'steps'
                                    AND NOT fields ? 'command'
                                )
                            )
                            AND key ~ '^alert:[0-9a-f]{16}:[1-9][0-9]{0,5}$'
                        )
                        OR (
                            kind = 'session'
                            AND key ~ '^alert:[0-9a-f]{16}:report:[a-hjkmnp-z2-9]{8}$'
                        )
                    ),
                    false
                )
            )
        )
    );
