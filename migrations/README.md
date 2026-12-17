# Migrations

Plain SQL, applied in order by `factory_board/migrate.py` and shipped in the image.

- Name a file `NNNN_<name>.sql`: four digits from `0001`, then lower-case letters, digits and `_`.
  No gaps and no duplicate numbers.
- Each file runs in one transaction with its `schema_migrations` row, so don't write
  `BEGIN`/`COMMIT`, and don't use statements that can't run in a transaction
  (`CREATE INDEX CONCURRENTLY`).
- Never edit, rename or delete a file that has been applied anywhere: the runner checks each
  applied file's SHA-256 and refuses to start. Fix a mistake with a new migration.

- A migration creates no role. It grants to the roles and writes policies for them, and
  `0001` stops with a clear message when one is missing ([Roles](../README.md#roles)).
- The migrations run as the tables' owner. `items`, `replies`, `item_after`, `claims`,
  `operator_acts`, `heartbeats`, `pause`, `item_runs`, `tick_status` and `run_records` are under
  `FORCE ROW LEVEL SECURITY`, so the owner reads and writes them through the `*_owner`
  policies; a new table under row security needs one too, or a later migration's `UPDATE` on
  it changes no row and says nothing.
- The tiers' grants on `items` are by column. A migration that adds a column, or a step that
  starts writing one, grants it to the tiers that need it and to no other.

| File | Holds |
|---|---|
| `0001_items.sql` | The role check; the `items` table with its checks, the three uniqueness rules, the list index, and the trigger that makes a closed item final |
| `0002_replies.sql` | The `replies` table |
| `0003_access.sql` | The column grants, row-level security and its policies, and `set_pr_head_sha` |
| `0004_oauth_proxy.sql` | The login proxy's key-value table, the one table `board_app` uses as itself |
| `0005_after.sql` | The `holds` column; the `item_after` table (which item waits on which) with its grants and policies; the triggers that keep a waiting item from closing as done and that close what waits on a rejected item |
| `0006_machine_other.sql` | The machine `other`, for a step done on none of the listed machines |
| `0007_reconciler.sql` | The reconciler's policy (it closes a stage item nobody holds) and `merge_assess_trigger` |
| `0008_claims.sql` | The `claims` table (one row per claim, with the run token's hash); the `claimable` view, which is the queue's order; `claim_item`, `release_claim` and `expire_claims` for the dispatcher, with the decision item after two expiries in a row; `run_of_token` |
| `0009_board_triggers.sql` | What the board does by itself: the trigger that wakes assess when the operator's last item or the last `deploy-check` on an issue closes, and `pending_reasons` for a wake that meets a held `assess` item; `operator_acts` (when the operator last acted on an issue) and the fix-forward limit that counts from it (`fix_forward`, SQLSTATE `BRD04`); the `heartbeats` table and `record_heartbeat` |
| `0010_pause.sql` | The pause flag: the one-row `pause` table, and `set_pause` and `lift_pause` for the operator |
| `0011_seats_and_pause.sql` | The `seat` (a city's name) and `seat_type` (`normal` or `urgent`) columns on `claims`, with one running claim per seat; `claim_item` takes the seat and its type (an urgent seat for an urgent item only) and refuses while the factory is paused, except a `health` or a `digest` item (SQLSTATE `BRD05`); `set_pause` accepts the reconciler |
| `0012_no_run_stage_items.sql` | `items_insert_no_run_stage_item`, a restrictive insert policy: a run inserts items for the operator only, never a stage's item (until assess gets its tools, which loosens it) |
| `0013_urgent_assess.sql` | An `unhealthy` deploy-check close wakes an urgent `assess` item, and one on the PR when the check names no issue: `board_wake_assess` takes the subject's type and `urgent`, the `pending_urgent` column keeps an urgent wake that meets a held item, and `items_wake_assess`, `items_take_pending_reasons` and `items_carry_pending_wake` are replaced |
| `0014_result_refused.sql` | The release reason `result-refused` counts toward the decision item like an expiry: the decision is written by `board_decide_after_failed_runs` for both `expire_claims` and `release_claim`, which takes the decision's `holder`; `claims_decision_on_failed_run` lets a `result-refused` release name its decision |
| `0015_urgent_failed_run_decision.sql` | The decision after two failed runs in a row is always urgent, not only when the item is: `board_decide_after_failed_runs` is replaced |
| `0016_assess_run.sql` | What an assess run needs: `items_insert_no_run_stage_item` is replaced, so a run may insert a `work` item about an issue while it holds that issue's open `assess` item; `items_write_dated_assess` and its trigger write the issue's next `assess` item, dated, when an `assess` item closes with the outcome `wait` |
| `0017_work_run.sql` | What a work run's close needs: when the last open `deploy-check` that names an issue closes healthy and the last work run on that PR closed as `ready` with `more`, `board_write_next_work` writes the issue's next `work` item from the one before (its fields with `follows`, and its hash) and assess is not woken; `items_wake_assess` is replaced to try it first; `fix_forward` counts the board's `work` items too, so the limit of three holds for them |
| `0018_usage_limit_repeat.sql` | The release reason `usage-limit-repeat`, for a usage-limit end the runner does not believe, counts toward the decision item like `result-refused`: `claims_decision_on_failed_run`, `board_decide_after_failed_runs` (with its own words, "ended on a usage limit again, which was not believed") and `release_claim` (which needs the decision's `holder` for it) are replaced (homelab#3272) |
| `0019_alert_hook.sql` | The Alertmanager hook (homelab#3472): `items_insert_alertmanager_alert_only`, a restrictive insert policy that holds `process:alertmanager` to an `assess` item about an alert under its key `alert:<ref>`, held by nobody; the `alert_resolved_at` column; and `alert_resolved(key)`, which closes the open item under the key as superseded (`{"cause": "alert-resolved"}`) while no run holds it and sets `alert_resolved_at` while one does |
| `0020_held_issue_no_deploy_wake.sql` | A healthy `deploy-check` close wakes no `assess` item on an issue an open operator item holds, unless it merges into an `assess` item waiting on its own failed-run decision (homelab#3499): `items_wake_assess` is replaced. Urgent and `stuck` wakes, and the next `work` item of a `more` round, are unchanged |
| `0021_item_runs.sql` | The `run` verb (homelab#3241): the `item_runs` table, one run per item at most, which no tier writes; `request_run` for the operator (an open `kubectl` item a person holds, not break-glass, a `rollout restart`, `create job` or `annotate`, not waiting; SQLSTATE `BRD06` otherwise), `take_runs` for `process:gateway` (marks each run it hands out as running) and `record_run` for `process:gateway` (exit status 0 closes the item as done) |
| `0022_closes_on.sql` | What closes an operator item (homelab#3687): the `closes_on` column, written with the item by the agent and process tiers and never changed, with the checks on its shape (`board_closes_on_well_formed`), on whose item it may be (one a person holds; `applied` on a `terraform-apply` item; `pr-approved` on a `pr-approve` item, about its own PR); the trigger that writes `pr-approved` on every `pr-approve` item a person holds, and the fill for the open ones; and `close_for_fact` for `process:reconciler`, which closes such an item as done only when the cause matches its fact (`board_closes_on_causes`), with `{"cause", "fact"}` as the result (SQLSTATE `BRD07` otherwise) |
| `0023_alert_leads.sql` | Leads on a page (homelab#3697): the `alert_leads` column (at most ten), which no tier writes, and `record_alert_lead(item, lead)` for `process:reconciler`, which appends a lead (a factory merge: its PR, merge time and namespaces) to an open `assess` item about an alert, once per PR, and answers `recorded`, `repeat`, `closed`, `full` or `none` |
| `0024_closes_on_kinds.sql` | Which kinds of item a fact may close (homelab#3687, the operator's choice of 2026-12-11): `pr-merged` and `pr-ready` on every kind a person holds but a `decision` (and a `pr-approve` item, which takes only its own fact), `applied` on a `terraform-apply` item, `pr-approved` on a `pr-approve` item. `board_closes_on_kinds`, a trigger that refuses the insert (not a CHECK, which would also bind the rows written since 0022), and `close_for_fact` replaced to refuse the close (SQLSTATE `BRD07`) |
| `0025_tick_status_and_run_records.sql` | What only the tick knows, for the overview page (homelab#3672): `tick_status`, the one-row snapshot of its last pass, whose trigger `tick_status_stamp` keeps `gate_since` while the gate stays the same and stamps `received_at`; and `run_records`, one record per claim, never changed. The process tier writes both, held to `process:dispatcher` by their policies; the operator's tier and the process tier read them, the agent tier neither |
| `0026_run_records_widened_and_history_gate.sql` | The factory's history for assess runs (homelab#3677): `run_records` takes `harness_end`, `grafana`, `egress` and `wanted`, inserted by the process tier with the rest and checked by `board_run_counts_ok` (counts by name) and the CHECKs; `items.closed_by`, which no tier writes and the trigger `items_stamp_closed_by` sets to `board.actor` on the close; and the index `items_by_close`. `factory_history`, the history gate's one tool, reads at the process tier, so nothing here grants a read |
| `0027_bug_seen_wake.sql` | A bug a run saw in passing wakes assess (homelab#3987): `items_wake_assess_on_bug_seen` and its trigger `items_close_wakes_assess_on_bug_seen`, which, when a stage's item closes as `done` with `bug-seen` entries in its result's `friction`, write one `assess` item per distinct `where`, with no subject, the fields' `bug_seen` and the reason `bug-seen`, keyed `bug-seen:<item>:<hash of where>` so a close writes it once |

The `schema_migrations` table is created by the runner itself.
