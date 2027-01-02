# factory-board

The board: an MCP server with Postgres that holds one table of items. An item is one thing
someone has to do. At first that someone is the operator (approve this PR, run this command,
pick an option); later the same table is the job queue of an agent pipeline.

It is built for one homelab's pipeline and is not a general to-do service.

## Status

Live in the homelab's cluster (homelab `kubernetes/factory-board/`): the operator uses it
through the claude.ai connector, the homelab's sessions and nightly write items for the
operator, and the factory's tick reconciles, dispatches and closes runs through it. The
overview page shows what needs the operator, what each stage works on, what holds up each parent
issue, the open decisions, the issues and the factory, and has every verb of the operator's
([The overview page](#the-overview-page), homelab#3090).

## Items

An item is one row of `items` (`migrations/0001_items.sql`):

- **Who and what.** `assignee` is `operator`, a stage (`assess`, `work`, `review`,
  `deploy-check`, `retro`, `health`, `digest`, `incident`, `plan`, `approver`, `postmortem`) or `merge`. The subject is an `issue` or a `pr`
  (a repo and a number), or an `alert` or a `finding` (a repo optional), or nothing for an item
  that has only a `key`. `kind` fixes the typed `fields`, checked by one model per kind
  (`kinds.py`).
- **The claim.** `claimed_by`, the one identity that may close the item, until
  `claim_expires`.
- **When.** `not_before` keeps the item out of every queue and list until then; `urgent`;
  `next_at`, when the operator marked a stage's item as the next of its queue
  ([Next in a stage's queue](#next-in-a-stages-queue)); a `key` allows at most one open item per
  key.
- **The close.** `result`, `closed_at` and `resolution`: `done`, `answered`, `replied`,
  `rejected` or `superseded`. `superseded` is the system's close: its fact went away, a
  cascade down `after`, a stale claim, an alert that resolved.
- **Provenance.** `created_by`, `created_run`, `operator_typed`, `created_at`, `closed_by`.
  IDs are eight random characters, never a sequence, so a restore never hands one out again.

The operator's kinds, each with an optional `ticket` and a one-line `summary`; the board
renders each one's command and picks its machine, except where the writer picks:

| Kind | Fields | Command | Machine |
|---|---|---|---|
| `pr-approve` | repo, number, head SHA | `gh pr review <n> --repo <r> --approve` | `browser` or `workstation`, the writer's choice |
| `pr-merge` | repo, number, head SHA | the PR's URL | `browser` |
| `terraform-apply` | module (`talos`, `backblaze`, `desec`, `cloudflare`, `tailscale`, `hetzner`, `uptimerobot`, `silhouette`), the PR, `expected_plan` | `just plan-<module>`, then `just apply-<module>`; for `silhouette`, `just infra/silhouette/tf plan`, then `just infra/silhouette/tf apply`, both from the root of a `sometimeskind/factory` checkout | `workstation` |
| `kubectl` | one of four actions: `rollout restart`, `create job` from a CronJob, `delete`, `annotate` (an Argo CD refresh), each with its namespace and names, checked against Kubernetes' name patterns | a bare `kubectl …` | `phone-vm`, or `workstation` with `break_glass` and its reason |
| `music-tool` | a tool and its arguments | the tool call | `browser` |
| `decision` | 2 to 10 distinct options; optionally the one its writer recommends, `recommended` and `recommended_reason`, and the facts that options ask for, `fact_labels` | none | none |
| `session` | a prompt, shown as free text | the prompt | `pilot` |
| `manual` | a machine, and exactly one of `command`, in free text, and `steps`, where the steps are written: `repo`, `path` and `heading` | the command; with `steps` none, and a link to the file | the writer's: `browser`, `phone-vm`, `workstation`, `pilot`, or `other` with a `place` |

**A step by hand has two forms** (homelab#4866), and a `manual` item with both or neither is
refused:

- **`command`**: the writer's own text, which nothing checks and which is shown as free text. A
  session, the nightly and the Alertmanager hook write it. A run never does: text it read in an
  issue or a log must not become a command the operator pastes into an admin shell.
- **`steps`**: where the step is written down, and no command. `repo` is the repository, `path` a
  file in it, from its root, with no `..` and no leading `/`, and `heading` a heading in that file,
  in at most 200 characters. Path and heading are one line each. `get_item`, `list_items` and the
  page show the three with a link to the file on the default branch (`url`, through GitHub's
  `HEAD`), and the confirmation names them. It is the form a run may write
  ([A run's tools](#a-runs-tools)). The board does not read GitHub, so it checks neither that the
  file or the heading exists nor whose repository it is: the page shows the repository in full.

Both close with the same verbs: `done`, `reply` and `reject`.

A `decision` may name the option its writer recommends (homelab#4742): `recommended` is the
option's number, counted from 1 as `answer` counts them, and `recommended_reason` says why, in
one sentence. They go together: one without the other is refused, and so is a number that is no
option's. It is advice only. Nothing is preselected, and the operator answers as before. A
decision without them has neither field.

**An option may ask for a fact** (homelab#4899): something only the operator knows, such as a
room's ID or what they saw, without which the option can't be acted on. `fact_labels` lists those
options, each as `{"option": <its number, from 1>, "label": <what the fact is>}`. A label is one
line of 1 to 100 characters. An option has one label at most, and a number that is no option's is
refused. `get_item`, `list_items` and the page show each label with its option. A decision in
which no option asks for a fact does not have the field.

**What an answer holds** (homelab#4865). `answer` takes an `option`, with the `fact` it asks for
and an optional `note`, or a `text` alone when no option fits, and closes the decision as
`answered` with one of these as its `result`:

| Given | `result` |
|---|---|
| `option` | `{"option": <its number, from 1>, "answer": <the option's text>}` |
| `option` and `fact` | the same, and `"fact": <the fact>` |
| `option` and `note` | the same as without the note, and `"note": <the note>` |
| `text` | `{"answer": <the text>}` |

- An option with a label is refused without a `fact`, and the message names the label. A fact with
  an option that asks for none, with a text or without an option is refused too. Each time the
  item stays open. A `text` needs no fact, whatever the options ask for.
- A note says something with the option, a condition for one, and changes nothing about which
  option was picked: whatever the number or the option's text decides (the decision after
  [two failed runs](#claims), an urgent incident's back-off, a close as not planned) is decided
  the same.
- `fact`, `note` and `text` are each 1 to 4000 characters. A note without an option, a note with a
  text, an option with a text, and none of them are refused, and the item stays open.
- The confirmation shows the fact and the note after the option, and every tool that shows the
  closed item has them in the `result`: `get_item`, and an assess or plan run's `my_issue_items`.

## Layout

| Path | Holds |
|---|---|
| `factory_board/config.py` | Settings, read from the environment |
| `factory_board/migrate.py` | The migration runner |
| `factory_board/store.py` | The store: items, their edges and replies, read and written as the caller's tier |
| `factory_board/listener.py` | The MCP's listener and how it stops ([Tools](#tools)) |
| `factory_board/hook.py` | The Alertmanager hook, on a port of its own ([The Alertmanager hook](#the-alertmanager-hook)) |
| `factory_board/web.py`, `factory_board/templates/` | The overview's pages, their stylesheet, Floor's script, the browser sign-in and the verbs' forms ([The overview page](#the-overview-page)) |
| `factory_board/overview.py` | What the pages show, read from the store ([What each page shows](#what-each-page-shows)) |
| `factory_board/decide.py` | What Decide's form holds, and the answers it makes ([Answering on Decide](#answering-on-decide)) |
| `factory_board/matrix.py` | A Matrix client that acts as the bot `@factory` ([Matrix](#matrix)) |
| `factory_board/rooms.py` | The sender of the Matrix outbox: incidents, decisions and the factory's stops ([Matrix](#matrix)) |
| `factory_board/answers.py` | The reader of the Operations room: the operator's answers to decisions, and their `yes` to a proposed one ([Matrix](#matrix)) |
| `migrations/` | Numbered SQL migrations, shipped in the image ([rules](migrations/README.md)) |
| `dev/roles.sql` | The five roles, for a throwaway database. Not a migration and not in the image |
| `docs/mockups/` | Mock-ups of the page, with invented data. Not in the image ([The next version of the page](#the-next-version-of-the-page)) |
| `tests/` | Tests against a real Postgres |

## Roles

Who may change an item is decided in Postgres, by role and row-level security, and not only
in the server's code.

| Role | Login | Is |
|---|---|---|
| `board_owner` | Yes | The owner of the database and the tables. The migrations run as it; the server never does |
| `board_app` | Yes | The server's login. `NOINHERIT`: it can read and write no item until it takes a tier. As itself it has one table, the login proxy's (`oauth_proxy_kv`) |
| `board_operator` | No | Tier: the operator |
| `board_agent` | No | Tier: interactive sessions, and later the pipeline's runs |
| `board_process` | No | Tier: the deterministic scripts |

The store starts every transaction with `SET LOCAL ROLE <tier>` and
`set_config('board.actor', '<identity>', true)`. Both end with the transaction, so a pooled
connection carries neither to the next caller. An identity is `human:<name>`,
`process:<name>`, `run:<id>` or `session:<id>`.

What each tier may do with a row (`migrations/0003_access.sql`):

| Tier | SELECT | INSERT | UPDATE | DELETE |
|---|---|---|---|---|
| `board_operator` | Every item, edge and reply | Items and replies, as itself | Any open item: close, defer, bump, wake, mark as next | No |
| `board_agent` | Every item, edge and reply | Items, as itself and in its own run | An open item it holds itself: close | No |
| `board_process` | Every item, edge and reply | Items, as itself, never `operator_typed` | An open item it holds itself: close | No |

- "As itself": `created_by`, or a reply's `author`, must equal `board.actor`. For an agent,
  `created_run` must be the ID in its identity. Whether the operator typed into the run
  (`operator_typed`) is the agent's word, as its session ID is.
- "Holds itself": `claimed_by` equals `board.actor`. An item nobody holds can be changed by
  the operator only; claiming comes with a later build step.
- A new item is open: no tier can insert a close, a result, a counted claim or a head SHA move.
- An item for the operator is always held by a `human:` or `process:` identity (a CHECK), so
  no agent can change it. A session hands a step over by creating an item the operator holds.
- The grants are by column. Every tier may write `closed_at`, `resolution` and `result`; the
  operator also `not_before`, `urgent` and `next_at`. Nothing else: not `fields`, not the claim, not what
  the item is. A later step that writes another column brings its own grant.
- A closed item is final: a trigger refuses every later change, except by the owner.
- One exception to the holder rule: `set_pr_head_sha(item, repo, pr, head_sha)` lets an agent
  or a process move the head SHA of an open `pr-approve` or `pr-merge` item that someone else
  holds. The caller names the PR, and it must be the item's. Each move is appended to the
  item's `head_sha_moves` (old SHA, new SHA, who, when), so the operator sees that the SHA
  changed after the item was written. It is the only `SECURITY DEFINER` function a tier can
  call and the only way to change anything in `fields`.
- An edge (`item_after`, `migrations/0005_after.sql`) is written with its item: a tier may
  insert one only for an item it created in the same transaction, and none may change or
  delete one. See [Waiting](#waiting).
- `holds` is written with the item and never changed. It says whether an operator's item
  holds its issue (the issue waits on the operator because of it), and may be false only on
  an operator's item about an issue, or on an incident run's `decision`, `session` or `manual`
  item with `steps`, with no ticket under a key `alert:<ref>:<n>` of the page it holds (a CHECK,
  `migrations/0059_run_step_items.sql`, and a restrictive insert policy for the second,
  `migrations/0030_incident_fold_and_run_writes.sql`). The
  board writes one such `decision` itself, about a page whose runs fail
  ([Claims](#claims)), and the report of a serious incident, a `session` under
  `alert:<ref>:report:<item>`, a key no one else may write under
  (`migrations/0052_incident_report.sql`, [The incident stage](#the-incident-stage)). An item that does not hold wakes nothing
  when it closes ([What the board does by itself](#what-the-board-does-by-itself)).
- `closes_on` is written with the item and never changed (an INSERT grant for the agent and
  process tiers, no UPDATE grant): the fact on GitHub that shows the step of an item a person
  holds is done. A second way past the holder rule, `close_for_fact` (a `SECURITY DEFINER`
  function, `migrations/0022_closes_on.sql`), lets `process:reconciler` alone close such an
  item, as done only, and only with the cause its fact names
  ([The fact an item closes on](#the-fact-an-item-closes-on)).
- A third way past the holder rule, `supersede_decision` (a `SECURITY DEFINER` function,
  `migrations/0039_supersede_reconciler_decisions.sql`), lets `process:reconciler` alone
  close one kind of item a person holds as superseded: a decision it wrote itself, under a
  key and with a cause from one table
  ([The decisions the reconciler takes back](#the-decisions-the-reconciler-takes-back)).
- What only the tick knows (`migrations/0025_tick_status_and_run_records.sql`) has two
  tables of its own, `tick_status` and `run_records`. The process tier writes both, and their
  policies hold the writer to `process:dispatcher`: `tick_status` by an INSERT and UPDATE
  grant on the snapshot's columns, `run_records` by an INSERT grant only, so a record is never
  changed or deleted. The operator's tier and the process tier read both; the agent tier has
  no grant on either ([What the tick reports](#what-the-tick-reports)).
- The issue snapshot (`migrations/0033_issue_snapshot.sql`) has two tables of its own,
  `issue_snapshots` (a row per repo, with when its snapshot was received) and
  `snapshot_issues` (a row per open issue). The process tier writes both, by an INSERT grant
  on the reported columns and a DELETE grant, and their policies hold the writer to
  `process:reconciler`: a report deletes a repo's rows and inserts the new ones, no tier
  updates a row, and none has a grant on `received_at`, which the database writes. The
  operator's tier reads both, for the page, and the process tier, for the metrics; the agent
  tier has no grant on either ([The issue snapshot](#the-issue-snapshot)).
- What the tool gateway refused a run (`migrations/0041_gateway_refusals.sql`) has a table of
  its own, `gateway_refusals`. Every tier reads it and none has a grant to write it:
  `record_gateway_refusal`, a `SECURITY DEFINER` function, inserts a row for
  `process:gateway` alone, and nothing changes or deletes one
  ([What the gateway refused](#what-the-gateway-refused)).
- What the tool gateway granted a run (`migrations/0042_gateway_grants.sql`) has one too,
  `gateway_grants`, a copy the gateway sends. Every tier reads it and none has a grant to write
  it. Two `SECURITY DEFINER` functions do: `record_gateway_grant`, for `process:gateway` alone,
  inserts a grant, marks it ended and writes its undo and the outcome, with the operator's item
  about a change that stays; and `revoke_gateway_grant`, for the operator alone, writes the
  revoke. Neither changes a grant's other facts, and nothing deletes one
  ([What the gateway granted](#what-the-gateway-granted)).
- An `approver` item (`migrations/0044_approver_kind.sql`) is written by no tier: restrictive
  policies refuse every tier's insert of one, every reply on one, and every update but its
  own run's, the operator's included. Two `SECURITY DEFINER` functions, for `process:gateway`
  alone, open one (`open_approver`) and withdraw one (`withdraw_approver`)
  ([The approver stage](#the-approver-stage)).
- A `postmortem` item (`migrations/0053_incident_postmortem.sql`) is the board's own: a trigger
  writes it, and a CHECK keeps its key, `postmortem:<incident item>`, to `process:board` on an
  item of any kind ([The postmortem stage](#the-postmortem-stage)).
- What an incident's run asked for and did not write itself
  (`migrations/0049_incident_pause_claims.sql`) has a table of its own, `incident_asks`: an item
  and the `incident` item it was asked for. The process tier reads it and no tier writes it. Two
  `SECURITY DEFINER` functions do: `open_approver`, for a request of a run that holds an
  `incident` item, and `ask_incident_work`, for that run alone, for the open `work` item
  `write_work_item` returned to it ([What an incident's pause lets through](#what-an-incidents-pause-lets-through)).
- What the lift of an incident's pause is checked against (`migrations/0051_incident_pause_lift.sql`)
  has two tables of its own, on which no tier has a grant: `alert_states`, whether each alert
  group last fired or resolved and since when, which the three functions of the Alertmanager hook
  write (`alert_resolved`, `alert_fold_firing` and, for a routine group, `alert_noted`), and
  `incident_folds`, every page folded into an incident. A `SECURITY DEFINER` function,
  `lift_incident_pause`, reads them for `process:reconciler` alone
  ([Who lifts an incident's pause](#who-lifts-an-incidents-pause)).
- `closed_by` (`migrations/0026_run_records_widened_and_history_gate.sql`) says who closed an
  item: a trigger writes `board.actor` into it on the close, the board's own closes (a
  cascade, a stale claim) included, and no tier has a grant on it. It is null on an item
  closed before 0026 ([The factory's history](#the-factorys-history)). A closed item shows
  it wherever a tool answers the item (`get_item`, `list_pipeline_items`, `list_assessments`,
  an assess or plan run's `my_issue_items`, the answer of a run's `close_my_item`), beside `held_by`, which a
  close leaves as it was: so the pipeline's invariant check can ask whether an item was closed
  by whoever held it (homelab#3107). It is an identity, as `created_by`, `held_by` and a
  reply's author are, and an open item has none.
- Postgres refuses an `UPDATE` under these policies silently: no row changes and nothing is
  raised. The store checks the row count and raises `NotClaimHolder`, `ItemClosed` or
  `ItemNotFound`.
- The database trusts `board.actor`, which the server sets. The server must take the caller,
  and with it `created_by`, `created_run` and `operator_typed`, from the authenticated token
  and never from a tool's input.

**The migrations create no role.** In a cluster the roles are declared in the cluster's own
configuration, where the database's owner can't create any. The first migration stops with
the missing role's name if one is not there. For a throwaway database, a superuser runs
[`dev/roles.sql`](dev/roles.sql) first: it creates the five roles with fixed passwords and
gives the database to `board_owner`.

## Waiting

An item may be created `after` up to 10 existing items. The edges are set then and never
changed, so there are no cycles.

- **Waiting is derived, not stored**, as "deferred" is from `not_before`: an open item is
  waiting while an item it is after is open. The store returns `after` (every edge) and
  `waiting_on` (the ones still open), and lists waiting items last.
- **Success is required.** An item closed as `done`, `answered` or `superseded` lets go of
  what waits on it. Closing one as `rejected` or `replied` closes every open item that waits
  on it, down the whole chain and in the same transaction, as `superseded` with the result
  `{"cause": "after", "item": <the item whose close started it>, "resolution": ...}`.
- **A waiting item can't be closed as `done` or `answered`**, by anyone (a trigger, SQLSTATE
  `BRD02`; the store raises `ItemWaiting`). It can be rejected, replied to or superseded.
- An item may be created after a closed item, unless that one closed as `rejected` or
  `replied`.
- The cascade is the second `SECURITY DEFINER` function, a trigger's: the items down the
  chain may be held by anyone, and closing them is the board's act, not the caller's.
- A new edge and a cascade take one advisory lock, so an item can't slip in behind a
  reject that is closing what it would wait on.

## Callers

The tier belongs to the token (`factory_board/auth.py`), and is checked on every tool call.

| Caller | Token | Identity | Tier |
|---|---|---|---|
| The operator, in claude.ai | A Pocket ID login in the operator group, through FastMCP's `OIDCProxy` | `human:<username>` | `board_operator` |
| The test operator, on a test board only | The test operator's token | `human:<operator>` | `board_operator` |
| An interactive session | The session token, with the session's ID in the `X-Factory-Board-Session` header | `session:<id>` | `board_agent` |
| The nightly | The nightly token | `process:nightly` | `board_process` |
| The reconciler | The reconciler token | `process:reconciler` | `board_process` |
| The dispatcher | The dispatcher token | `process:dispatcher` | `board_process` |
| The tool gateway | The gateway token | `process:gateway` | `board_process` |
| A stage's run | The token its claim returned, once | `run:<id>` | `board_agent` |
| Alertmanager | The Alertmanager token, on the hook's port only | `process:alertmanager` | `board_process` |

- A static token is accepted only when the route header is exactly `private`. The private
  route must set that header and the public route must set it to `public`; a route that
  passes the client's own value through gives every tier to whoever knows a token.
- The test operator's token gives the operator tier without a sign-in. It is for a second board
  on which a script plays the operator (homelab#3107). A board with that token set refuses to
  start unless `FACTORY_BOARD_OPERATOR` begins with `test-`, so never name a real operator so.
- Every session holds the same token, so a session's ID is asserted, not proven.
- The dispatcher's token is the tick's. Beside claiming, it reports what only the tick knows:
  `report_status` each pass and `report_run` for each run it collects
  ([What the tick reports](#what-the-tick-reports)). It also reads each stage's result
  schema for the run kits it builds (`result_schemas`,
  [What a run's result may hold](#what-a-runs-result-may-hold)).
- The reconciler's token also reports the open issues of the factory's repos with the state it
  computed for each: `report_issues` ([The issue snapshot](#the-issue-snapshot)).
- The gateway's token also reads the factory's history, for assess runs only: `factory_history`
  ([The factory's history](#the-factorys-history)).
- A run's token is not configured: the board mints it at the claim and keeps its SHA-256.
  It is looked up in the database (`run_of_token`) at the HTTP layer and again on every
  tool call, on the private route only, and says which run it is, which item the run holds
  and at which stage. It is dead once the item closes or the claim is released or runs
  out. It is a plain bearer token, so any coding harness can hold one. The runs' tokens are
  accepted only on a board that has a static token configured.
- A run's gateway token, minted with it, is no way in here: the board refuses it as an
  unknown token ([A run's gateway token](#a-runs-gateway-token)).
- `FACTORY_BOARD_DATABASE_URL` must be a URL (`postgresql://…`): the login proxy's store
  connects with asyncpg, which takes no conninfo string.

## The overview page

Pages for the operator's phone or browser, beside the MCP on the same port
(`factory_board/web.py`). Four are screens with a tab in the bar at the bottom of every page: You
(what needs the operator), Floor (what each stage works on and has queued), Streams (what holds up
each parent issue) and Decide (every open decision, by work stream, answered in one form). Links on You lead to the rest: where every open issue stands, and what the factory is doing ([What each page
shows](#what-each-page-shows)).

### The next version of the page

`docs/mockups/phone-screens.html` shows the page as it is to become on a phone (homelab#3090,
chunks 9 to 16): the screens You, Floor, Streams and Decide. You and Decide (homelab#4811),
Streams (homelab#4862, and its chunks with the count done, homelab#4908), the verbs on You and
answering on Decide (homelab#4907), and Floor with its replay (homelab#4909) are built. Open the
file in a browser. Every item in it is invented.

- **Take from it** which screens there are, what each shows and in what order, the wording, and
  how answering several decisions goes: choose, review, send, a result for each.
- **Don't take its code.** It is one file that draws itself with an inline script and loads its
  fonts from Google. The pages render on the server, and their `Content-Security-Policy` allows
  neither.
- Where it and homelab#3090 differ, the issue is right.

**The page paths**, all under `/board`:

| Path | Does |
|---|---|
| `GET /board` | You. Signed out, it starts the sign-in, as the five below do |
| `GET /board/floor` | Floor |
| `GET /board/streams` | Streams |
| `GET /board/decide` | Decide |
| `GET /board/issues` | The issues |
| `GET /board/factory` | The factory |
| `GET /board/board.css` | The pages' stylesheet (`templates/board.css`). It holds no board data and needs no sign-in |
| `GET /board/floor.js` | The script of [Floor's replay](#floors-replay) (`templates/floor.js`). It holds no board data and needs no sign-in |
| `GET /board/login` | Starts the sign-in |
| `GET /board/callback` | Where Pocket ID sends the browser back |
| `POST /board/verbs/<verb>` | One path for each verb the pages have ([The verbs on the pages](#the-verbs-on-the-pages)). Signed out, it changes nothing and starts no sign-in |
| `POST /board/decide/review` | Lists the answers filled in on Decide, and changes nothing ([Answering on Decide](#answering-on-decide)). Signed out, as above, like the two below |
| `POST /board/decide/send` | Sends those answers |
| `POST /board/decide` | Decide with its form as it was filled in, to change it. Changes nothing |

**Off until configured.** With `FACTORY_BOARD_SESSION_KEY` unset, every page path is 404, so
the image can ship before the cluster has the key. The MCP endpoint and its auth are the same
either way.

**Private route only.** On every page path, the stylesheet, the script, the login and the callback
included, a request whose route header (`FACTORY_BOARD_ROUTE_HEADER`) is not exactly one
`private` gets 404, before anything else: before a redirect to Pocket ID and before a cookie is
read.

**The sign-in** is an authorization-code flow against Pocket ID with the board's own client
(`FACTORY_BOARD_OIDC_CLIENT_ID` and `_SECRET`), not through the MCP's login proxy:

1. A signed-out request to one of the six pages, or any request to `/board/login`, is
   redirected to Pocket ID's authorization endpoint (from `FACTORY_BOARD_OIDC_CONFIG_URL`) with
   the scopes `openid profile groups`, a fresh `state` and `nonce`, and a PKCE challenge
   (`S256`). The three, with the PKCE verifier, are held in the pre-login cookie.
2. Pocket ID sends the browser to `/board/callback`. A `state` that is missing or is not the
   pre-login cookie's is refused (400) before the code goes anywhere. The pre-login cookie is
   cleared, whatever comes of the callback.
3. The code is exchanged at Pocket ID's token endpoint with the client secret (HTTP Basic) and
   the PKCE verifier. The ID token is checked: its signature against Pocket ID's key set
   (asymmetric algorithms only, each with a key of its own type), its issuer, its audience
   (the board's client), its expiry and its nonce. A token that fails is refused (401).
4. The user must be in `FACTORY_BOARD_OPERATOR_GROUP`, the group the MCP's operator tier
   checks, and have a usable `preferred_username`. Anyone else gets 403, no cookie and no
   board data.
5. A member gets the session cookie and is sent to `/board`, whichever page they came from.

**The callback URL the operator adds.** The board's client in Pocket ID needs a second
callback URL beside the login proxy's: `<FACTORY_BOARD_BASE_URL>/board/callback`.

**The cookies.** Both are signed with `FACTORY_BOARD_SESSION_KEY` (HMAC-SHA256, the purpose in
the MAC so neither passes for the other) and are `HttpOnly; Secure; SameSite=Lax;
Path=/board`.

| Cookie | Holds | Lasts |
|---|---|---|
| `board_login` | The sign-in's `state`, `nonce` and PKCE verifier | 10 minutes |
| `board_session` | The username and the expiry | 8 hours from the sign-in |

A session cookie that is tampered with, signed with another key, expired or absent counts as
signed out: the page starts the sign-in again. There is no logout yet.

**Every page response** carries a `Content-Security-Policy` that allows no script at all, but on Floor
(`default-src 'none'; script-src 'none'`, no `unsafe-inline`), `Cache-Control: no-store` and
`Referrer-Policy: no-referrer`. The one thing a page loads is the board's own stylesheet
(`style-src 'self'`): a `<style>` element, a `style` attribute and anything from another host
are refused, web fonts included.

**Floor alone has a script**, for its replay. Its policy has `script-src 'self'`, and its headers are
otherwise the same: a script the board serves itself runs, and an inline one or one from another host does not.
What the script plays is in the page, so it makes no request of its own. Floor has no form, so no
page that changes something runs a script.

### The verbs on the pages

The pages have every verb of the operator's that changes something (homelab#4907). Each form calls
the same code as the tool of that name (`server.Verbs`), as the signed-in member,
`human:<username>`, at the operator's tier, so the rules, the refusals and what is stored are the
tool's. Two verbs are on the pages alone, with no tool: `next` and `unmark`.

| Verb | On | Offered for |
|---|---|---|
| `answer` | Decide | A decision a person holds that waits on nothing ([below](#answering-on-decide)). On You it has a link there |
| `done` | You | An item a person holds that waits on nothing, but a decision |
| `reply`, `reject` | You, Factory | Every open item, a stage's included, but an `approver` item, which no tier changes |
| `next` | Factory | An item of the stages' queue that is not marked, unless it is urgent, an incident's or an `approver` one ([Next in a stage's queue](#next-in-a-stages-queue)) |
| `unmark` | Factory | A marked item that no run holds |
| `bump` | You, Factory | Every open item but an `approver` one, unless it is urgent already and not deferred |
| `wake` | You, Factory | An item deferred to a time still ahead |
| `defer` | You | An item a person holds. The time is typed in UTC |
| `run` | You | A `kubectl` item that the gateway can run and was not asked to yet, on a board with the gateway's token |
| `revoke` | Factory | A grant on the list that the operator has not revoked |
| `pause` | Factory | The factory while it is not paused, and an incident's pause, which becomes the operator's |
| `resume` | Factory | The factory while it is paused |

- **A step by hand** (every kind but `decision`, `session`, `pr-approve` and `pr-merge`) is shown
  as a step that ends in one of three ways: it worked (`done`), it didn't, with what was seen
  (`reply`), and not doing it, with why (`reject`).
- **The answer** is a page with what the tool answers: what came of it, and the confirmation, which
  names the item's subject and its command or where its steps are written; and the items that
  closed with it. Above its buttons the item shows the same subject and command, before the tap.
- **A refusal** is a 409 with the tool's reason, such as an item that was closed meanwhile. Nothing
  is changed.
- **What a form offers is no rule.** A form on a page that is out of date is sent all the same, and
  the verb decides.

**How a request is protected.** These are checked in this order, and a request that fails one
changes nothing:

1. The pages are configured and the route header is exactly one `private`, as on every page path:
   else 404.
2. The session cookie is a signed-in member's: else 403. Only a sign-in from the operator group
   gets one.
3. The body is a form (`application/x-www-form-urlencoded`) of at most 64 KiB and 10 fields, or 1 MiB
   and 2000 fields for Decide's, none twice: else 415, 413 or 400.
4. The form's `csrf` field is the session's CSRF token: else 403. The token is an HMAC-SHA256 of
   the session cookie's value under `FACTORY_BOARD_SESSION_KEY`, for a purpose of its own. So it
   goes with that one session and ends with it, nothing stores it, and a page of another site can
   neither read it nor work it out. Every form on the pages carries it.
5. The verb's input has the same bounds as the tool's, and then the verb's own rules decide.

Only a POST is taken, and the session cookie is `SameSite=Lax`, so a browser does not send it with
another site's form either. The `Origin` header is not checked: under the pages' `Referrer-Policy`
a browser sends it as `null`. When the database fails during a verb, the answer is a 503 that says
the change may not be stored.

#### Answering on Decide

Decide is one form with every open decision in it, and its answers go in three steps: fill in,
review, send. No step needs a script, and there is no "accept all".

- **Each decision has** its options, the recommended one marked; a field for the fact an option asks
  for, with its label; one note, which goes with the chosen option; "None of these" with a text; and
  "Leave it open", which takes back a tap on an option. Nothing is chosen beforehand.
- **What makes an answer** is an option, with its fact and the note, or a text alone. A decision left
  blank stays open and is not mentioned. What was written and makes no answer is named on the review
  as not to send, with why: a note or a fact with no option chosen, an option beside a text, a fact
  for another option than the chosen one, an option without the fact it asks for.
- **The review** lists each answer as it would be sent, and how many decisions stay open. It stores
  nothing. "Change" goes back to the form as it was filled in, and "Send" takes only the answers that
  the review listed to send.
- **Each answer is sent by itself**, in the form's order, so one that is refused holds no other back.
  The page after it names each: as sent, with the tool's confirmation and the items that closed with
  it, or as not sent, with the tool's reason (a decision closed meanwhile, for one) and what was
  written. It is a 200 when one or more was stored, and else a 409.
- **When the database fails during an answer**, that one is named as not known, the ones after it are
  not tried, and the page is a 503. The ones before it are stored.

### What each page shows

`factory_board/overview.py` reads the store for each request, as `human:<username>` at the
operator's tier, and only for a signed-in member on the private route. It reads the board's
own database and nothing else: not Prometheus, not GitHub.

| Page and part | Shows | From | Its age |
|---|---|---|---|
| You, the line on top | Whether the factory is running or paused, and each run that is going: its stage and its issue or PR (the stage alone for a run on neither). Why it is paused is on the factory's page | `pause_state`, `running_claims` | The time of the request |
| You, the items | The operator's open items, one line each, under headings: Urgent, Decisions, Sessions, By hand (`terraform-apply`, `kubectl`, `music-tool`, `manual`), Approvals (`pr-approve`, `pr-merge`), then Waiting on another item and Deferred, whatever their kind. Under each, urgent ones come first, then the oldest. The number on top counts what can be done now. A tap opens an item (a `<details>`, no script): its whole summary, kind, ID and subject, its marks (urgent, deferred until when, waiting on what), its command and where to run it as `get_item` renders them, or where its steps are written with a link to the file, and a decision's options, each with the label of the fact it asks for, the recommended one marked with its reason; the gateway's run of its command, with how it ended and its output; and [the verbs](#the-verbs-on-the-pages) that apply to it | `list_open` | The same |
| Floor, the stages | Every stage, as a machine: the item each of its runs works on, the run's minutes against the stage's cap (marked once the claim ran out), the title of the item's issue, and its queue, the items a run may be started on now, in the order they are taken, with `[next]` on a marked one. A stage with no run is idle. The line an issue goes down comes first (assess, plan, work, review, deploy-check), the other stages beside it | `running_claims`, `list_claimable`; the titles from `issue_snapshot` | The time of the request; for the titles, when each repo's snapshot was received |
| Floor, the tray | The operator's items that can be done now, as many as You counts, the urgent ones first and then the oldest. A tap leads to the item on You. Those deferred or waiting on another item are counted under it | `list_open` | The time of the request |
| Floor, the replay | The runs of the last 6 hours, played on the stages' machines ([below](#floors-replay)) | `claims_since`; the issues, streams and titles from `issues_of_prs` and `issue_snapshot` | The time of the request; for the streams and titles, when each repo's snapshot was received |
| Floor, the work streams | The streams of the items on the page and of the replay's, each with the letter and the colour its items have ([below](#a-work-streams-mark-on-floor)) | `issue_snapshot`, `issues_of_prs` | When each repo's snapshot was received |
| Streams | A line for each open issue with an open sub-issue or an Order list, and what holds it up ([below](#what-holds-a-stream-up)); with a list, also how many of its chunks are done and which comes next ([below](#how-far-a-stream-is)). A tap opens it (a `<details>`, no script) to its chunks and its other open sub-issues, each with its title or text, its number and what holds it. The number on top counts the lines that the operator holds. Other, the last line, has the open issues of no parent | `issue_snapshot`; `list_open`, `running_claims` and `list_claimable` for what holds them | When each repo's snapshot was received; for the items, claims and queue, the time of the request |
| Decide | Every open decision, deferred and waiting ones included, under its work stream ([below](#a-decisions-work-stream)), with its options, each with the label of the fact it asks for, the recommended one marked with its reason, and the fields to [answer it](#answering-on-decide) | `list_open`; the streams from `issue_snapshot` | The time of the request; for the streams, when each repo's snapshot was received |
| Factory, the stages' queue | The items a run may be started on now, in the order `list_claimable` gives the dispatcher ([Claims](#claims)), with `[next]` on a marked one. Held, deferred, waiting and `merge` items are not in it. A gate or the dispatcher's own rules may still pass one over | `list_claimable` | The time of the request |
| Factory, not ready for a run | The stages' other open items that no run holds: deferred, waiting and `merge` ones. Left out while there is none | `list_open` | The time of the request |
| Factory, the grants | What the tool gateway granted the runs: the grants that are live, or whose change can still be undone, each with its target, its reason and when it expires. Left out while there is none | `standing_grants` ([What the gateway granted](#what-the-gateway-granted)) | The time of the request |
| Issues | Every open issue in the reconciler's snapshot, oldest first, with its state and the state's reason, and a parent's open sub-issues under it | `issue_snapshot` ([The issue snapshot](#the-issue-snapshot)) | When each repo's snapshot was received |
| Factory, the pause and the seats | The pause with its reason, and an incident's with its incidents and the merges they blame. Each run that is going: its seat, stage, item, issue or PR, its minutes against the cap (marked once the claim ran out), and its turns, tool calls by tool name and last activity | `pause_state`, `running_claims`; the progress from `tick_status`, by the run's ID ([What the tick reports](#what-the-tick-reports)) | The time of the request; for the progress, the time of the tick's last pass (`at`) |
| Factory, usage windows | The points of the 5-hour and the weekly window, and when each resets | `tick_status` | The tick's last pass |
| Factory, queue and gates | What the dispatcher did on its last pass, the gate that held it and since when; the items ready for a run, by stage | `tick_status`; `list_claimable` | The tick's last pass; the time of the request |
| Factory, waiting on the operator | The operator's open items in counts, and how old the oldest is of those that can be done now | `list_open` | The time of the request |
| Factory, throughput and cost | The runs recorded over the last 24 hours and the last 7 days, in all and by stage: how they ended, their minutes, cost and weekly window points, and their models | `run_counts` | The time of the request, and since when runs are recorded (`first_run_record`): there is no backfill |

- **Not on any page**, since the board does not hold it: the gates' shares, a weekly forecast,
  and the model of a run that is going (a run's record names it, once the run is collected).
- **Usage, throughput and cost** are on the factory's page only, never on the four screens.
- **A run's points** are how far the weekly window rose while it went. Runs side by side count
  the same points twice, and a run over which the window was reset counts none.
- **Times** are in UTC, each with how long ago or ahead it is.
- **Showing a page changes nothing.** Only a verb's form does. A claim that ran out is counted by
  the dispatcher's `list_claimable`, not by a page.
- **Escaping.** Jinja2 escapes every value. Text an agent wrote (a summary, a command, a
  step's heading, an option, a fact's label, a recommendation's reason, an issue's title, a
  chunk's text) is shown as it is written, with no Markdown.
- **A decision's way to its working room** (homelab#4763). With `FACTORY_BOARD_LOBBY_URL` set, a
  decision that has a ticket shows, on You and on Decide, a "discuss" link to the lobby and the
  line to send there, `new <repo> <issue>`, as text to copy. The line makes the issue's working
  room; when there is one already, the lobby's answer names it. The page itself neither makes nor
  opens a room. A decision without a ticket and any other kind of item have neither, and with the
  setting unset nothing has.
- **An item whose fields no longer fit its kind** is listed with a line that says so, without
  its command. An empty list says that it is empty, and so does a tick status, a snapshot or a
  run record that was never reported.
- **When the database can't be read**, the answer is 503, with the reason in the log only.

#### A decision's work stream

It is told from the issue the decision is about, as [the issue snapshot](#the-issue-snapshot)
has it:

- the issue's parent, when it has one. A parent that is closed is not in the snapshot, so its
  number stands without a title;
- else the issue itself, when it has open sub-issues, in its own repo or elsewhere
  (`outside_sub_issues`);
- else Other, which comes last: an issue with neither, one the snapshot does not hold, and a
  decision about a PR or a finding.

The streams are in the order of their first decision, and a stream's decisions in the order You
would list them: what can be done now (urgent first, then the oldest), waiting, deferred.

#### A work stream's mark on Floor

Items of one work stream have one colour and one letter on Floor, and an item of no stream is grey
and has no letter. An item's stream is that of the first of these issues that has one, told as
above:

- for an item on a PR, the issue the PR was opened for: that of the last `work` item on an issue
  whose run closed on this PR (`issues_of_prs`);
- the issue the item is about, or the `ticket` of an operator's item;
- the issues a `deploy-check` lists.

An issue that has closed is not in the snapshot. Its stream is then the parent whose Order list names
it, if one does; its title is not known.

The streams on the page are in the order of their repo and number, and take the letters and the
seven colours in that order. So a stream may have another mark once the page holds other streams,
and when there are more streams than colours two share one and differ by the letter. `merge` items
are not on Floor: the merge script takes them, with no claim. Deferred items and ones that wait on
another item are in no queue.

#### Floor's replay

The button above the line plays the last 6 hours (`overview.REPLAY`) in 36 seconds, and the slider
goes to any minute of them. Meanwhile the machines show the runs of then in place of what they have
now. At the end of the slider, Now, the page is as it was loaded.

- **The data** is the claims that ran at any time in those hours, from the claims' history
  (`claims_since`): each with its stage, its start and end, its cap, and its issue with title and mark.
  A run that is going ends at the time of the page. It is in Floor's HTML, in escaped `data-`
  attributes, so the page's own sign-in and route check cover it. Nothing is stored for it.
- **A crate** stands for an issue, and all the runs on it and on its pull request move that one. A
  run on no issue has a crate of its own subject.
- **Where it lies**: in the machine while a run goes, and between two runs on the belt of the stage
  that takes it next. It is not there before its first run of those hours and after its last.
- **Not in it**: the queues of then and the operator's tray, since the claims don't hold them, and
  `merge` items, which have no claim. The tray and the line on top stay as they are now.
- With no run in those hours the page says so, and has no button. Without the script the button is
  hidden, and the rest of Floor works. To a browser set to reduced motion the crates jump and don't
  slide.

#### What holds a stream up

A line of Streams is worked out from the parent's open sub-issues and the items about them, not
from the parent's own `state` or a run on the parent itself. The operator's items about the
parent count too. The line names the first of these that applies, and the issue it is on when
that is not the parent:

| Shown under | Holder | From |
|---|---|---|
| Decision | A `decision` item | `list_open`. An operator's item is about an issue when its subject or its `ticket` names it. One with `holds` false is no holder, and a deferred one is a date |
| Session | A `session` item | The same |
| By hand | A `terraform-apply`, `kubectl`, `music-tool` or `manual` item | The same |
| Approval | A `pr-approve` or `pr-merge` item | The same |
| Agents | A run on the issue, with its stage and minutes | `running_claims` |
| Agents | An item on the issue that a run may be started on | `list_claimable` |
| Agents | The snapshot's state `pipeline`, with its reason: the open item is on the issue's PR, or not ready for a run | `issue_snapshot` |
| Date | A deferred item of the operator's, or the snapshot's state `waiting` with its reason | `list_open`, `issue_snapshot` |
| No word | The snapshot's `reason` of a sub-issue | `issue_snapshot` |

- **Of several items of one kind** the line names the one You would list first. An item that
  waits on another one still counts, and is marked `[waiting]`.
- **The order**: the lines the operator holds first, and of these the ones with an urgent item,
  marked `[urgent]` also when the line names another item. Then the rest, in the table's order.
- **A sub-issue that is itself a parent** has a line of its own, and shows under its parent what
  that line says.
- **`[incomplete]`** marks a parent with open sub-issues in repos the snapshot does not cover
  (`outside_sub_issues`): they are counted when the line is opened, and not listed.
- **A parent with an Order list and no open sub-issue** keeps its line, as between two chunks,
  when one has closed and the next is not filed. With no sub-issue to work it out from, what
  holds it up is then its own: the items about it, a run on it, or its state in the snapshot.
- **Other** has every open issue that has neither an open sub-issue nor an Order list, and whose
  parent, if it has one, is not in the snapshot. It is always last, whoever holds its issues.
- An item about no open issue of the snapshot is not on Streams. You has every item of the
  operator's.

#### How far a stream is

For a parent whose Order list the snapshot has (`order_list`, homelab#4908), the line also says
how many of its chunks are done out of how many, and the next one's number and text.

- **A chunk** is a line of the list that is not struck. A struck line is neither counted nor
  listed, and a list with only struck lines counts as none.
- **Done** is a chunk that the list says is closed. **Next** is the first in the list's order that
  is not, whether or not it is filed or held up.
- **A tap lists the chunks** in the list's order, each with its number, its text and its
  sub-issue's number: a closed one as done, one with no sub-issue as not filed yet, and an open one
  with what holds its sub-issue up, as above. An open chunk whose sub-issue the snapshot does not
  hold is marked so.
- **An open sub-issue that no listed chunk shows** comes after them, with its title and what
  holds it up: one on no line of the list, and one whose line is struck or says it is closed.
- A parent without a list shows its open sub-issues only, with no count.

## Tools

`python -m factory_board serve` serves the MCP at `/mcp`, `/healthz`, the metrics on a
port of their own, and the Alertmanager hook on a third ([The Alertmanager
hook](#the-alertmanager-hook)). A tool outside the caller's row is refused.

Told to stop, the server gives the MCP requests that are open 2 seconds to finish. Then it ends
them itself, a stream at the point it has reached and a call with no answer yet with a 503, and
logs how many at INFO (`factory_board/listener.py`): a rollout logs no error for a client that
held a stream open.

| Tier | Tools |
|---|---|
| Operator | `list_items`, `get_item`, `done`, `answer`, `reply`, `defer`, `reject`, `bump`, `wake`, `run`, `pause`, `resume`, `list_grants`, `revoke` ([What the gateway granted](#what-the-gateway-granted)) |
| Session | `create_item`, `list_items`, `get_item`, `update_pr_head`, `propose_answer` ([Matrix](#matrix), Proposed answers) |
| Nightly | `create_keyed_item`, `list_own_items`, `close_own_item` |
| Reconciler | `write_stage_item`, `write_operator_item`, `close_for_fact`, `record_lead`, `report_issues`, `heartbeat`, `pause`, `lift_incident_pause`, `list_items`, `get_item`, `list_pipeline_items`, `list_assessments` |
| Dispatcher | `list_claimable`, `claim`, `release`, `report_status`, `report_run`, `result_schemas`, `get_item`, `list_pipeline_items`, `list_assessments` |
| Run | `my_item`, `close_my_item`, `release_my_item`, `create_item`; an assess run also `my_issue_items`, `write_work_item`, `write_continuation_item`; an incident run also `add_timeline_entry`, `fold_page`, `pause_for_incident`, `write_work_item`; a plan run also `my_issue_items`; a postmortem run also `get_item`, for the incident item its own item names |
| Gateway | `list_runs`, `record_run` ([The gateway's runs](#the-gateways-runs)), `whose_token` ([A run's gateway token](#a-runs-gateway-token)), `record_refusal` ([What the gateway refused](#what-the-gateway-refused)), `record_grant`, `list_revokes` ([What the gateway granted](#what-the-gateway-granted)), `open_approver`, `withdraw_approver` ([The approver stage](#the-approver-stage)), `factory_history` ([The factory's history](#the-factorys-history)) |

The operator and a session also have `list_pipeline_items` and `list_assessments`: the
pipeline's queue can be read by every caller but the nightly, a run and the
gateway. The four processes share a tier and are told apart by identity; so do a
session and a run.
The reconciler also has `list_items`, for its orphaned sweep: an issue with an open item of
the operator's is not orphaned.

- `write_stage_item` writes an `assess`, `review`, `merge`, `deploy-check` or continuing
  `work` item, held by nobody. One is open per stage and subject. A second `assess` trigger
  merges into the open item unless a run holds it (`merge_assess_trigger`,
  `migrations/0007_reconciler.sql`): the earlier `not_before` wins and new reasons are
  appended. A `deploy-check` lists the issues its merged PR references (`issues`, at most
  10), and with `closed_as` it is written closed, as a record. `nothing-to-deploy` and
  `deploys-through-homelab` record a merge no run checks. A deploy outcome (`healthy`,
  `unhealthy` or `stuck`) records a merge that went live inside another PR's change, a
  satellite's image in homelab's digest PR (homelab#3477): it needs `carried_by`, the ID of
  that PR's `deploy-check`, which a run closed as done with the same outcome, and the
  result is `{"outcome": …, "carried_by": …}`. Anything else is refused: an outcome with no
  `carried_by`, a `carried_by` that is open, not a `deploy-check`, a record, or closed with
  another outcome, and a `carried_by` beside `nothing-to-deploy`, `deploys-through-homelab`
  or no `closed_as`. The record wakes assess as the run's close would (below): urgent when
  `unhealthy`, on the PR when it names no issue, and whatever the operator holds when
  `stuck`.
- A `review` and a `deploy-check` item may name in `carries` the PRs whose merges the item's own
  PR takes live (at most 50, each `{"repo", "number"}` once): a satellite's merge ships in
  homelab's digest PR. It is written with the item, pause or none, and never changed: a second
  write returns the open item as it is. Only an incident's pause reads it
  ([below](#what-an-incidents-pause-lets-through)). `carried_by` is another thing: the ID of an
  item, on a record that is written closed.
- **The day's items** (homelab#3975). The board has no clock, so the reconciler writes the
  daily `health` and `digest` items with `write_stage_item` too. They are about no issue and
  no PR, their fields hold only the kind, and `key` names the day: `health:<YYYY-MM-DD>` and
  `digest:<YYYY-MM-DD>`. The key is required on these two and refused on every other kind.
  One item is open per key and a second write returns it; one that closed does not stand in
  the way, so the reconciler looks for the day's in `list_pipeline_items`, which lists them
  open and, with `closed_since`, closed. A key another kind's open item has is refused.
- **A wait's facts** (homelab#4115). A dated `assess` item lists in `waits_on` the facts its
  wait named. When an `issue-closed`, a `pr-merged` or a `chunk-closed` one is true on
  GitHub, the reconciler wakes it with `write_stage_item`, the reason `waited-fact` and the
  fact in the item's `woken_by`: the item is due now, and `merge_assess_trigger` appends
  each fact to its `woken_by` once. The reason and `woken_by` go together. Refused: one
  without the other, an `item-closed` or `pr-live` fact in `woken_by` (the board's to see
  and wake, [below](#what-the-board-does-by-itself)), and any `waits_on` (the board's to
  write, from the close).
- `write_operator_item` writes any operator kind. The reconciler holds a `pr-approve` or
  `pr-merge` item it writes; the operator holds the rest.
  With `key` the item is about a finding and not an issue (the tripwire's, on a commit),
  one open item per key; with `urgent` it is written urgent. An item that was already
  open is returned as it is.
- `close_for_fact` closes a PR item the reconciler holds (done or superseded) or a stage
  item nobody holds (superseded only), with `{"cause": <name>}` as the result. The policy
  `items_update_reconciler` allows the second for `process:reconciler` alone. A `merge`
  item has no run to close it, so it also closes as done, with the cause `merged` only:
  the merge script merges, and the reconciler closes the item when GitHub shows the merge.
  It also closes an item a person holds that declared a `closes_on`, as done, when the
  cause is that fact's ([The fact an item closes on](#the-fact-an-item-closes-on)). The only
  items a person holds that it closes as superseded are decisions the reconciler wrote
  itself, when the key and the cause are in one table
  ([The decisions the reconciler takes back](#the-decisions-the-reconciler-takes-back)).
- `write_operator_item` and `create_item` take `closes_on`, for an item the operator holds.
- `record_lead` records a lead on an open `assess` or `incident` item about an alert: a PR
  that went live in the alert's namespace shortly before it paged, by a factory merge or by
  an operator's apply. The lead's `merged_at` is GitHub's merge time for the first and the
  apply item's close for the second (homelab#3697, [Leads on a page](#leads-on-a-page)).
- `report_issues` replaces the issue snapshot of the repos it names: every open issue with
  the state the reconciler computed ([The issue snapshot](#the-issue-snapshot)).
- `heartbeat` records that a pass finished, at the database's time (`record_heartbeat`,
  for `process:reconciler` alone). The metrics export it.
- `propose_answer` drafts the answer to one open decision: `option`, with a `note` or none, or
  `text`. It answers nothing and changes nothing on the item: the board posts the draft in the
  decision's thread in the Operations room, and only the operator's `yes` to that post records
  it ([Matrix](#matrix), Proposed answers). A run and a process can't call it.

### The fact an item closes on

An item a person holds stays open until the operator closes it, unless it names the fact
on GitHub that shows its step done (homelab#3687, `migrations/0022_closes_on.sql`). The
reconciler checks the fact and closes the item as done with the fact's cause. Which items
it checks, and the guards it adds (the PR references the item's issue; the fact came about
after the item was written), are the reconciler's. A decision the reconciler wrote itself is
the other exception ([below](#the-decisions-the-reconciler-takes-back)).

| `closes_on` | On | Holds when | Cause |
|---|---|---|---|
| `{"type": "pr-merged", "repo", "number"}` | Any kind but `decision` and `pr-approve` | The PR is merged | `merged` |
| `{"type": "pr-ready", "repo", "branch"}` | Any kind but `decision` and `pr-approve` | A PR from the branch is open and out of draft, or merged | `ready` |
| `{"type": "applied", "module", "pr": {"repo", "number"}}` | `terraform-apply`, naming its own module and PR | The module was applied by the operator's account on a trunk commit that contains the PR's merge | `applied` |
| `{"type": "pr-approved", "repo", "number"}` | `pr-approve`, its own PR | The operator approved the PR at the item's head, or it merged | `approved` or `merged` |
| `{"type": "comment-done"}` | `session`, with a ticket | A comment on the item's ticket says the item is done | `commented`, with the comment's link |

- **Never a decision** (`migrations/0024_closes_on_kinds.sql`, the operator's choice of
  2026-12-11): a merge can't stand in for an answer. A `decision` item takes no fact, and a
  `pr-approve` item only its own. The server refuses one at the write, a trigger refuses the
  insert, and `close_for_fact` refuses to close one.

- **Written with the item, never changed.** A session names it in `create_item`, the
  reconciler in `write_operator_item`; `get_item` and `list_items` show it. An item that
  was already open is returned as it is, with its own. A process's own item (the
  reconciler's PR items, the nightly's keyed items) takes none (a CHECK): its process
  closes it already.
- **`pr-approved` is the board's.** Every `pr-approve` item a person holds (one a session
  wrote) gets it, about its own PR, from a trigger; a writer that names any other fact on
  one is refused. The open ones from before 0022 got it in that migration.
- **`comment-done`** (homelab#4463, `migrations/0043_closes_on_comment_done.sql`) has no other
  field: the item's ID and ticket are all it needs. An item with only a key takes none. The
  board accepts it before the reconciler looks for such a comment (chunk 2 of homelab#4443):
  until then an item that declares it stays open for the operator.
- **The close.** `close_for_fact` with `superseded` false closes the item as done, with the
  result `{"cause": <cause>, "fact": <closes_on>}`, and answers with the fact. The cause
  `commented` needs `comment`, the link of a GitHub issue comment, and the result holds it
  under `comment`. Refused: an item with no `closes_on`, a cause its fact does not close on,
  `commented` with no link, a link with any other cause, `superseded` (but for the
  decisions below), and any caller but `process:reconciler`. The server checks first; the
  database function `close_for_fact(item, cause, link)` refuses the same (SQLSTATE `BRD07`, the
  store's `NotClosable`), and the update policies still give the process tier no other way
  to such an item. A waiting item is refused as `done` is (`BRD02`).
- **What follows** is what follows the operator's `done`: the items that wait on it go
  ahead (only `rejected` and `replied` cascade), and closing the last item that holds an
  issue wakes assess with `operator-items-closed`.

### The decisions the reconciler takes back

The reconciler asks the operator about a PR or an issue in a `decision` the operator holds,
under a key that names the question. When the fact it asked about goes away (the PR was
merged, the bot moved the head), nobody needs the answer. So `close_for_fact` with
`superseded` true closes such a decision, though the operator holds it, when its key and the
cause are in this table (homelab#4181, homelab#4376,
`migrations/0039_supersede_reconciler_decisions.sql`,
`migrations/0055_orphaned_pr_limit.sql`):

| Key | Causes |
|---|---|
| `dependency-block:<repo>:<pr>:<12 of the head>` | `head-moved`, `approved`, `merged`, `closed` |
| `continuation-limit:<repo>:<pr>` | `merged`, `closed` |
| `fixable-limit:<repo>:<pr>` | `merged`, `closed` |
| `closed-unmerged:<repo>:<pr>` | `reopened`, `merged` |
| `reverted-version:<repo>:<pr>:<revert PR>` | `approved`, `merged`, `closed` |
| `unverified-image:<repo>:<pr>:<12 of the head>` | `head-moved`, `approved`, `verified`, `merged`, `closed` |
| `chain-build:<repo>:<pr>` | `carried` |
| `chain-digest:<repo>:<pr>` | `carried` |
| `orphaned-limit:<repo>:<issue>` | `closed`, `assessed` |
| `orphaned-pr-limit:<repo>:<pr>:<12 of the head>` | `head-moved`, `merged`, `closed` |

- **`<repo>`** is the last part of the repo's name, with no owner.
- **The result** is `{"cause": <cause>}`. It answers nothing for the operator: it takes the
  question back. Whether the fact went away is the reconciler's to check.
- **Refused:** a decision another caller wrote, any other kind, any other key, a cause that is
  not in the key's row, `superseded` false, and any caller but `process:reconciler`. A
  decision the operator answered first is closed and keeps its answer.
- **Two guards.** The server checks first (`SUPERSEDE_CAUSES` in `factory_board/kinds.py`);
  the database function `supersede_decision(item, cause)` refuses the same (SQLSTATE `BRD07`,
  or `BRD01` for a closed item). A new key or cause goes in both, with a new migration.
- **What follows** is what follows any superseded close, as for a done one above: what waits
  on it goes ahead, and the last item that holds an issue wakes assess when it closes.

### The gateway's runs

The operator can have the tool gateway (homelab#3241, its code in
`sometimeskind/factory-gateway`) run a `kubectl` item's command on the cluster, instead of
pasting it into the phone's VM (`migrations/0021_item_runs.sql`). The gateway holds the
cluster credential; the board holds none.

- **`run`** (the operator) asks for it. It is refused (SQLSTATE `BRD06`, with the reason)
  unless the item is an open `kubectl` item a person holds, is not break-glass (its machine
  is the phone's VM), and its verb is `rollout restart`, `create job` or `annotate`. A
  `delete` stays a command for the phone's VM. While `FACTORY_BOARD_GATEWAY_TOKEN_SHA256` is
  unset, `run` is refused outright: nothing would take the run, and the item could never
  run again. A waiting item is refused as `done` is
  (`BRD02`), a closed one as any change is (`BRD01`). It counts as the operator acting on the
  item's issue. `done` keeps its meaning: the command was run, by hand. It runs nothing.
- **Once, ever.** An item has one run at most (the `item_runs` table, keyed by item): a
  second `run` is refused, whatever came of the first.
- **`list_runs`** (the gateway) hands out the runs asked for, oldest first, each with the
  item's fields, and marks each running in the same transaction: no run is handed out twice.
  A run whose item closed before the gateway took it is never taken. The gateway checks the
  fields itself before it acts.
- **`record_run`** (the gateway) records how a run it took ended: an exit status (0 is a
  success) and at most 20 lines of output, each one line of at most 300 characters. A success
  closes the item as `done`, with the result `{"cause": "run", "exit_status": 0}`, unless
  the operator closed it meanwhile. A failure leaves the item open with the error, and
  nothing runs it again.
- **A run that was taken and never recorded stays running.** Whether it ran is not known,
  and a second `create job` duplicates the work. Such an item, or one that failed, is the
  operator's to close (Done or Reject); a session writes a new item if the step is still
  wanted.
- `get_item` shows the run under `gateway_run`: its `state` (`requested`, `running`,
  `succeeded`, `failed`), who asked and when, and once recorded the exit status and output.
- In the database no tier writes `item_runs`. `request_run` is for the operator's tier and
  checks that the actor is a person; `take_runs` and `record_run` are for the process tier
  and check that the actor is `process:gateway`. All three run as the owner.
- `run`, `take` and `record-run` each log a `[BOARD]` line with the item's ID, as the
  other verbs do.

### A run's gateway token

A run calls the tool gateway as itself (homelab#3991, chunk 2 of homelab#3699), with a token
of its own for that: its board token never leaves for another service.

- **Minted at the claim.** `claim` answers with `gateway_token` beside `token`, once. The
  `claims` table keeps its SHA-256 in `gateway_token_sha256`, a column no tier can read,
  set by `set_gateway_token` in the claim's own transaction (the dispatcher only, once per
  claim). A claim that closes a stale item mints neither.
- **Good at the gateway only.** The board's sign-in looks a run up by its board token
  (`run_of_token`), so a gateway token sent here is an unknown token. A hash can't be in
  both columns of one claim.
- **`whose_token`** (the gateway) answers for a token a caller sent it:

  | The token | `status` | With |
  |---|---|---|
  | A run's gateway token, while its claim runs | `claimed` | `audience` `gateway`, `run`, `item`, `stage` |
  | A run's gateway token, after the item closed or the claim was released or ran out | `ended` | The same |
  | A run's board token, live or dead | `refused` | `audience` `board`, and nothing about the run |
  | Anything else | `unknown` | |

  "While its claim runs" is `run_of_token`'s test. The gateway serves a caller on `claimed`
  only and asks again for every call, or after a few seconds at most, so its trust in a run
  ends when the claim does.
- In the database `gateway_token_run` is for the process tier and checks that the actor is
  `process:gateway`; it runs as the owner. Neither tool logs a token.

### What the gateway refused

A run's request that the tool gateway refused is kept against that run, so refusals can be
counted (homelab#4451, chunk 1 of homelab#4421; `migrations/0041_gateway_refusals.sql`).
The gateway records a refused request with `record_refusal`.

- **`record_refusal(run, capability, reason, target)`** (the gateway) records one:

  | Field | Holds |
  |---|---|
  | `run` | The run that asked. One that was never claimed is refused; one whose claim has ended is not |
  | `capability` | What it asked for, by the gateway's own name: a lower-case letter, then up to 39 lower-case letters, digits, `-` or `_` (`delete`, `rollout-restart`). It is not a `Capability` of a result's `wanted`: the board does not know the gateway's actions |
  | `reason` | The reason the run gave: one line, at most 300 characters |
  | `target` | Optional: what the request was on, one line of at most 2,000 characters, so a URL or a search query is kept whole (`migrations/0046_gateway_target_length.sql`) |

  An unknown field, or a text past its bound, is refused and nothing is stored. The answer's
  `status` is `recorded`, or `full` when the run has 20 already: then nothing is stored.
- **Where it shows**: under `wanted`, each entry with `from` (`gateway`), `run`, `capability`,
  `target` (null when there was none), `reason` and `at`, oldest first. The key is absent
  when there is none.
  - On the run's claim, in `get_item` (and a run's own `my_item`).
  - On the item in `list_pipeline_items`, open or closed, for all its runs, the earlier
    claim's first.
  - On the claim in `factory_history`, whether or not the run has a record yet.
- **Apart from the run's own word.** What a run says it wanted stays in its result
  (`result.wanted`, [A run's tools](#a-runs-tools)) and its record (`record.wanted`). A
  refusal changes neither.
- No other caller can write one, and no tool edits or deletes one. Each logs a
  `[BOARD] verb=refusal` line with the run and the caller, and no text.

### What the gateway granted

A grant lets one run do one thing on the cluster for a time. The tool gateway makes it, holds
it and decides on it; the board, which claude.ai reaches, is not the authority for a write on
the cluster (homelab#3699). It holds a copy the gateway sends, shows it, and gives the operator
one verb, which only takes away (homelab#4471, chunk 3 of homelab#4421;
`migrations/0042_gateway_grants.sql`). The gateway sends each grant and its end with
`record_grant`, and reads the operator's revokes with `list_revokes`, so a revoke ends the grant
at the gateway.

A change made under a grant may have an undo (a scale to 0, a suspend, a paused sync). The
change outlives its grant, so the board also keeps what undoing it puts back and what became
of it, and the operator can take it back for as long as it stands (homelab#4539, chunk 1 of
homelab#4533; `migrations/0045_gateway_grant_undo.sql`). The gateway does the undoing.

- **`record_grant(grant, run, capability, target, justification, granted_by, expires, ended,
  undo, outcome)`** (the gateway) sends one:

  | Field | Holds |
  |---|---|
  | `grant` | Its ID, which the gateway chooses: a letter or digit, then up to 63 letters, digits, `.`, `_` or `-` |
  | `run` | The run it was made to. One that was never claimed is refused; one whose claim has ended is not |
  | `capability` | What the run may do, by the gateway's own name, spelled as a refused one's |
  | `target` | What it may do it on: one line, at most 2,000 characters, as a refused one's |
  | `justification` | Why it was granted: one line, at most 300 characters |
  | `granted_by` | What or who decided it, as the gateway names it: one line, at most 100 characters |
  | `expires` | When it ends by itself, with a UTC offset, at most 7 days from when the board first gets it (before or after) |
  | `ended` | Left out while it has not ended; then why: `expired`, `revoked` or `claim-ended` |
  | `undo` | Optional: what undoing the change puts back, one line, at most 300 characters. Left out for a change with no undo |
  | `outcome` | Optional: what became of the change: `undone` once it was taken back, `kept` when the run marked it to stay |

  An unknown field, or a value past its bound, is refused and nothing is stored. The answer
  has a `status` (`recorded`, `ended`, `updated` for a send that added an undo or an outcome
  and no end, or `unchanged`) and the grant's `state`.
- **A grant's facts are written once.** A second send of its ID can mark it ended, once, and
  add its undo and the outcome. The same send again changes nothing (`unchanged`). One with
  another value in any other field is refused, and so is one that would bring an ended grant
  back or end it for another reason.
- **The undo and the outcome.** The undo is written once, on the first send or a later one,
  also after the grant has ended; another one is refused. An outcome needs an undo. `kept` may
  become `undone`, and `undone` is final. A send that leaves one of the two out says nothing
  about it: what the board holds stays. An `undone` change does not end its grant: the end is
  sent as for any other.
- **A change that stays.** The first `kept` of a grant writes one `decision` item for the
  operator, by `process:board` and under the key `grant-kept:<grant>`, in the same
  transaction. It names the grant's ID, the capability, the target and the undo, and says that
  `revoke` on that ID undoes the change. A target of more than 200 characters is cut there and
  ends with `...`; `list_grants` shows it whole. The item has no ticket, so it holds no issue.
  Its answer only closes it: the undo is the revoke's. No later send of the grant writes a
  second one.
- **`revoke(grant)`** (the operator) takes one away: the board records who and when. An
  unknown ID is refused. A grant whose change has an undo and is not `undone` can be revoked
  though it has ended or was `kept`: the gateway then undoes the change. Revoking twice changes
  nothing (`already revoked`), and so does revoking one the gateway has marked ended that
  leaves nothing to undo (`already ended`). Nothing the gateway sends later undoes a revoke;
  the answer to its send says `revoked`.
- **`list_revokes()`** (the gateway) answers two lists of grant IDs:
  - `grants`: the ones the operator revoked, the earliest revoke first. One is listed until
    `record_grant` has sent its end and, when it has an undo, the outcome `undone`.
  - `closed`: the ones made to a run whose item has closed, however it closed, the earliest
    close first. One is listed until it is marked ended and, when it has an undo, has an
    outcome, `kept` or `undone`. A claim that ended or was released while its item stays open
    puts none here.
- **Where it shows**: under `grants`, each entry with `grant`, `run`, `state`, `capability`,
  `target`, `justification`, `granted_by`, `expires` and `recorded_at`; `ended` and `ended_at`
  once the gateway marked it ended; `revoked_by` and `revoked_at` once the operator revoked it;
  `undo` and `outcome` once the gateway sent them. The key is absent when there is none.
  - On the run's claim, in `get_item` (and a run's own `my_item`), oldest first.
  - On the item in `list_pipeline_items`, open or closed, for all its runs, the earlier
    claim's first.
  - In **`list_grants()`** (the operator): the live ones of every run, and every one with an
    undo whose change is not `undone` (ended, revoked and `kept` ones included), the one that
    expires first first.
- **`state`** is worked out when it is read: `revoked` once the operator revoked it, else the
  gateway's `ended`, else `expired` past its expiry, else `live`. A revoked grant with no
  `ended` is one the gateway has not confirmed. A live one whose claim has ended stays `live`
  until the gateway says otherwise, since the gateway is what honours it.
- No other caller, a run or a session included, can send, change or revoke one, and no tool
  makes, extends or deletes one. `record_grant` and `revoke` log a `[BOARD]` line
  (`verb=grant`, `grant-ended`, `grant-updated` or `revoke`) with the grant, the run and the
  caller, and no text.

### What the tick reports

Two things only the tick on pilot knows reach the board for the overview page (homelab#3672,
`migrations/0025_tick_status_and_run_records.sql`). The dispatcher alone sends them, and they
hold counts and names only: no text from a run's stream.

- **`report_status`** sends the tick's status on each pass: its time (`at`), the usage reading
  (the 5-hour and the weekly window, each in points with its reset time), the decision (what
  the dispatcher did, the gate that held it, the item it claimed) and, optionally, the seats
  whose runs are going (each seat's run, turns, tool calls by tool name, and the age of its
  last event). It replaces the one stored snapshot. The board keeps `gate_since`: a pass whose
  gate is the stored one keeps it, and any other pass sets it to its own time. A trigger
  writes it and `received_at`, which no tier has a grant on.
- **`report_run`** writes a collected run's record onto its claim: its outcome, its cost in
  dollars, the 5-hour and weekly window points at its start and end, its minutes and the model
  it started on. Since `migrations/0026_run_records_widened_and_history_gate.sql` (homelab#3677)
  it may also hold how the harness said the run ended (`harness_end`, a state name that may
  hold `_`), the run's calls through the Grafana gate and what the egress check did with its
  writes (`grafana` and `egress`, each at most 20 counts by name), and the capabilities its
  result said it wanted (`wanted`, as a stage's close carries it). Since
  `migrations/0056_run_record_variant.sql` (homelab#3107) it may hold the rest of the variant
  the run ran under beside its model: the effort (`effort`), the program that ran the model
  (`harness`) and the first 12 hex digits of a hash of the role's text (`role_sha`). Each is
  optional, and a record without them is stored as before. A run that was never claimed is
  refused. A claim takes one record: the same record sent again answers `already-recorded` and
  changes nothing (the tick retries after a failed call), and a different one is refused. The gateway's `record_run` is another tool
  ([The gateway's runs](#the-gateways-runs)).
- Every field is typed and bounded, and every state name (outcome, gate, action, model, tool
  name, seat, run) must match a pattern; an unknown field is refused, not stored. The
  migration's CHECKs hold the same patterns and bounds.
- The store reads them for the page: `tick_status` (the snapshot with `gate_since` and
  `received_at`), `run_counts(since)`, the records added up by stage, outcome and model, and
  `first_run_record`. `run_records(since, until)` gives each record with its claim's item,
  stage and seat. The one tool that reads the records is the gateway's `factory_history`
  ([The factory's history](#the-factorys-history)). Runs before the migration are not
  backfilled.
- The metrics export the stored snapshot as gauges (homelab#4144), so a session that has no
  grant on `tick_status` reads, through Prometheus, which gate holds the dispatcher, how much
  of each usage window is spent and which seats are busy. They are listed with the other
  metrics, further down.

### What a run's result may hold

A run writes its result to a file, and the factory checks the file against its stage's JSON
Schema before it submits it (homelab#4116). `result_schemas(stage)` serves that schema, built
from the running board's models at request time (`result_schema` in `factory_board/kinds.py`),
in the shape the factory's committed copies have (`factory/results/<stage>.json`, written by
its `refresh.py`). It is the dispatcher's, read-only.

- With `stage` it answers that stage's object; without, every stage's under `stages`. The
  stages are each one with a result model (`STAGE_RESULTS`), an operator kind its run may
  write (`RUN_CREATES`) or a reason it may release with (`RUN_RELEASES`). Any other stage is
  refused.
- `close` is the stage's result model's schema (null when it has none). `creates` holds the
  schema of each operator kind its run may write, by kind, and for `manual` the form a run may
  write: no `command`, and `steps` required. `work` is assess's alone: the
  issue's `work` item as an assess close carries it, `IssueWork` without `kind`, `issue`,
  `follows` and `done_when`, which the board and the runner fill. Those leave its
  `properties` and `required`, and every definition stays, as `refresh.py` keeps them.
  `continuation` is on assess's alone too: the item that sends the PR the run assesses back to
  work, `Work` without `kind`, `repo` and `number`, cut the same way.
  `releases` holds each reason its run may release with, and whether it needs `not_before`
  (only `not-live`). `format` says how the result file holds them.
- `board` names this repository, the commit the image was built from and Pydantic's version.
  The commit is the image's `FACTORY_BOARD_REVISION`, which the Dockerfile sets from its
  build argument of the same name; an image built without it reports `null`.
  `tests/results/` holds the factory's copies the tests compare the schemas with.

### The issue snapshot

The overview's issues page shows every open issue in the factory's repos, oldest first,
with its state (homelab#3090). An issue's state has one definition, the reconciler's, and the
board stores what the reconciler computes (homelab#4122, `migrations/0033_issue_snapshot.sql`).

- **`report_issues(repos, issues)`** (the reconciler) replaces the snapshot of the repos it
  names, each once and at most 20, with the issues it lists for them, at most 2000 in all and
  each in a named repo; a named repo with no issue listed has no open issue. The board keeps
  the latest only, and answers with when it received the report (`received_at`). The repos it
  does not name keep their snapshot and their time.
- **Each issue**: its `repo` and `number`, its `title` (at most 256 characters, one line),
  `created_at` (when it was opened, with its UTC offset), its `state` (`parked`, `operator`,
  `blocked`, `review`, `someone-else`, `queue`, as homelab's `scripts/backlog-queue.py` has
  them, `pipeline` while a stage's item is open on it, or `waiting` while its next assess is
  deferred to a date, homelab#3538), the state's `reason` (a short
  phrase, at most 200 characters), its `labels` (at most 20, each once and of at most 50
  characters), its `parent`'s number in the same repo, when it has one,
  `outside_sub_issues`, how many of its open sub-issues are in repos the snapshot does not
  cover (a whole number from 0 to 100, and 0 when left out; homelab#4795,
  `migrations/0057_snapshot_outside_sub_issues.sql`), and `order_list` (below). Decide reads that
  count to tell a work stream ([A decision's work stream](#a-decisions-work-stream)), and Streams
  marks such a parent incomplete ([What holds a stream up](#what-holds-a-stream-up)).
- **`order_list`** is the issue's Order list, the plan of a parent issue, for Streams
  ([How far a stream is](#how-far-a-stream-is); homelab#4908,
  `migrations/0062_snapshot_order_list.sql`). It may be left out, and is then empty. It has at most
  100 lines, in the list's order, no two with one `number`. Each line has its `number`, its `text`
  (at most 500 characters, one line), `sub_issue`, its sub-issue's number in the same repo (null or
  left out while none is filed), and `struck` and `closed`, true or false and always given.
- Every field is typed and bounded: an unknown field, a state outside the list, a string past
  its bound, with a control or format character or with a space at either end, a count
  outside its range or not a whole number, an issue in a repo not named or listed twice, an
  Order list past its bounds or with one number twice, and an issue that is its own parent are
  refused, and nothing is stored. The migrations' CHECKs hold the same bounds.
- **The page's read** is the store's `issue_snapshot`: the repos with when each was received,
  and their issues oldest first, each with its open sub-issues under it (`sub_issues`, oldest
  first too). An issue whose parent is not in the snapshot, closed or in another repo, stands
  alone. No tool reads it: the page renders on the server.
- Each report logs a `[BOARD] verb=report_issues` line with the counts of repos and issues
  and the caller, and no title.

### The factory's history

The tool gateway (`process:gateway`) serves the factory's history to assess runs
(homelab#3677, homelab#3540). It takes the run from the gateway token the run signed in with
([A run's gateway token](#a-runs-gateway-token)), and reads the board with one tool, read-only:

- **`factory_history(run, since, until, repo, issue, pr, stage, kind)`** answers, newest first,
  the claims made in the window, each with its run's record (null until the tick reports the
  run), its item's stage and subject, and what the gateway refused the run, under `wanted`
  ([What the gateway refused](#what-the-gateway-refused)); and the items closed in the window, each with its kind,
  subject, resolution, result (a stage's result, an answer, or the cause of a superseded
  close), who closed it (`closed_by`) and when.
- The window is `since` up to `until` (now when left out), at most 30 days. Each list holds at
  most 100 rows, the newest: `claims_more` and `items_more` say that older ones were left out.
- `repo`, `issue` and `pr` narrow both lists; an issue or a PR needs its repo. An item is
  about an issue when the issue is its subject, its ticket, or one a deploy-check lists; about
  a PR when the PR is its subject. `stage` narrows the claims to that stage's runs, `kind` the
  closed items to that kind.
- The board refuses it to every caller but `process:gateway` (the server, and the store
  again), and to that caller when `run` holds no live assess claim: a claim that has not ended
  or run out, on the open `assess` item the run holds. An assess run never calls it with its
  own token. Each read logs a `[BOARD] verb=history` line with the run and the caller.
- It reads at the process tier, which reads claims, records and items already: the migration
  grants no read.

### The pause flag

The operator stops the factory from starting work with `pause` (a reason of at most 500
characters) and lifts the stop with `resume`. The reconciler may `pause` too, for its
tripwire; it cannot `resume`, and lifts an incident's pause only
([below](#who-lifts-an-incidents-pause)). A page by itself never pauses the factory: its match to a recent
factory merge or operator's apply is a lead on the page's item ([Leads on a page](#leads-on-a-page)). The run that holds an
incident may pause it, after diagnosis ([below](#an-incidents-pause)). The flag is the one row of the `pause` table
(`migrations/0010_pause.sql`): there while the factory is paused, with since when, by whom
and why.

- `list_claimable` returns the flag as `paused` (`since`, `by`, `reason`, and `incidents` on
  an incident's pause only; or null), and the
  dispatcher then starts nothing but `health` and `digest`.
- The board refuses too (`migrations/0011_seats_and_pause.sql`): while the pause stands,
  `claim` is refused for every item but a `health` or a `digest` one, an urgent item
  included (SQLSTATE `BRD05`, the tool's error "the factory is paused"). A run that is going
  is not stopped, and it can still close or release its item.
- An incident's pause lets more through, in the claim and in `list_claimable`
  ([below](#what-an-incidents-pause-lets-through)). The operator's and the reconciler's lets
  through `health` and `digest` alone.
- A `pause` while one of the operator's or the reconciler's stands keeps the first, with its
  time and reason, and answers `already-paused`. A `resume` with none answers `not-paused`.
- A pause has no end date. Who lifts which:

  | Pause | Lifted by |
  |---|---|
  | The operator's, and the reconciler's, one that took over an incident's included | The operator, with `resume` |
  | An incident's | The operator, with `resume`, at any time; or the reconciler, with `lift_incident_pause`, once its checks hold ([below](#who-lifts-an-incidents-pause)) |

- Every tier can read the table. `set_pause` is for the operator's tier and the processes'
  and checks that the actor is a person or `process:reconciler`; `lift_pause` is for the
  operator's tier alone and checks that the actor is a person; `lift_incident_pause` is for the
  processes' tier and checks that the actor is `process:reconciler`.

#### An incident's pause

The run that holds an open `incident` item pauses the factory with
`pause_for_incident(repo, number, reason)`, once its diagnosis blames a factory merge, which it
names by repository and PR number (homelab#4587, chunk 1 of homelab#4566;
`migrations/0048_incident_pause.sql`). No role calls it yet.

- **The pause records whose it is.** `by` is the run, and `incidents` lists each incident with
  the merge it blames: `{"incident": <item>, "merge": {"repo", "number"}}`. A pause by the
  operator or the reconciler has no `incidents`.
- **What the call answers.** `paused` when none stood. `added` when another incident's pause
  stands: the incident and its merge join it, and it keeps its time, name and reason. `repeat`
  when this incident is in it already: nothing changes, also when it names another merge now.
  `already-paused` when the operator's or the reconciler's stands: nothing changes, and `by`
  says whose it is.
- **The operator's and the reconciler's win.** A `pause` of theirs over an incident's makes it
  theirs, with a new `since` and their reason, and no `incidents`; it answers `paused`. So a stop
  they asked for is never one that an incident's checks could lift.
- **`resume`** lifts an incident's pause as any other and names its incidents. A later pause has
  none of them.
- **Refused**: a run of another stage, and a run whose live claim is not on the item. In the
  database `pause_for_incident(item, repo, number, reason)` is for the agent tier, runs as the
  owner and checks the same, and a CHECK holds `incidents` to a pause a run set.

##### What an incident's pause lets through

The work that fixes the incident, so the fix gets out while everything else waits (homelab#4598,
chunk 2 of homelab#4566; `migrations/0049_incident_pause_claims.sql`). While an incident's pause
stands, `claim` takes these and refuses any other item as under any pause:

- `health` and `digest` items, as under any pause.
- Any `incident` item, of an incident in the pause or not.
- An `approver` item whose request was opened for a run that held an open `incident` item then.
- **The fix's `work` items**: the ones a run of an incident in the pause wrote with
  `write_work_item`, and the open one the tool returned to such a run instead of writing one.
  With them what continues them: the board's next `work` item on the same issue, once a PR is
  live and more follows, and a continuation item on one of the fix's PRs.
- **`review` and `deploy-check` items on the fix's PRs**: the PRs that the closes of the runs that
  held those `work` items name. The merge an incident blames is not one of them.
- **`review` and `deploy-check` items of a digest PR that carries one of the fix's merges**: the
  item's own `carries` names it. The board counts a name only when it is one of the fix's PRs, so
  the reconciler names every merge a PR carries and judges none.

Not an `assess` item: when the fix's deploy check is unhealthy, the pause stays and the incident
run or the operator goes on from there.

`list_claimable` lists the whole queue as it does with no pause, and `paused` keeps its fields.
Under an incident's pause, and only then, the answer also has `let_through`:

- `items`: the IDs, in the queue's order, of the listed items the pause lets through.
- `prs`: the fix's PRs (`{"repo", "number"}`), open or merged, with each digest PR whose newest
  `review` or `deploy-check` item names a merge of the fix. Before a run has closed naming a PR
  it is empty.

A dispatcher that does not read `let_through` starts `health` and `digest` only, as before.

The rule is one view, `pause_lets_through`, over `pause_fix_work`, `pause_fix_prs` and the
`incident_asks` table; `claim_item` and `list_claimable` both read it. It is worked out at each
read, so nothing has to be undone: once the pause is lifted, or the operator or the reconciler
takes it over, it lets through what that state does. A pause that an earlier incident's run set
lets nothing of that incident's through later, unless the incident is in the new one.

##### Who lifts an incident's pause

The operator, with `resume`, at any time. And the reconciler, with `lift_incident_pause`, on
checks and not on a run's word (homelab#4653, chunk 3 of homelab#4566;
`migrations/0051_incident_pause_lift.sql`): the operator's decision `5nsu35wm`, confirmed on
2026-12-10. A pause only delays the ordinary queue, while resuming on a base that is still broken
is the risk it exists for. No run lifts a pause. Nothing calls the tool until homelab#4566's
chunk 5.

The board judges the checks in the call, and all three must hold for every incident in the pause:

| Check | Holds when |
|---|---|
| `fix-live` | The incident's fix, followed as [above](#what-an-incidents-pause-lets-through) for that incident alone, has at least one PR, none of its `work` items is open, and the newest `deploy-check` item of each PR closed as `healthy`. A satellite's PR counts by the record that copies the outcome of the digest PR's check. No other outcome counts, `nothing-to-deploy` and `deploys-through-homelab` included |
| `pages-quiet` | The incident's own alert group, and every group folded into it, resolved at least 30 minutes ago and has not fired since |
| `closed-resolved` | A run closed the incident's item with the outcome `resolved` |

- **What the call answers.** `lifted`, with the pause that stood as `was`. `waiting` when a check
  does not hold: nothing changes, and `incidents` names for each incident the checks that fail
  (`{"incident": <item>, "failing": [<check>]}`). `not-an-incidents` for a pause of the
  operator's or the reconciler's, one that took over an incident's included: nothing changes, by
  the tool or by the function under it. `not-paused` when none stands.
- **Whether a group is quiet** is the board's own record, `alert_states`: the last word of the
  Alertmanager hook on each group, `firing` or `resolved`, and since when, whatever is open under
  its key. So a resolve that comes after the incident closed counts, and a later firing ends it.
  A repeat of the same word keeps the time. A group the board has not heard of since the
  migration is not quiet. A page that was folded into an incident stays one of its pages when a
  later incident folds it too (`incident_folds`).
- **What the operator is told**, by an urgent `session` item that does not hold the page, in the
  same transaction: at the reconciler's lift, with the incidents and the merges they blame; and
  when an incident in the pause closes in any other way than as `resolved` by a run
  (`handed-off`, `none`, or superseded), that the pause stands and why. A closed item stays
  closed, so that pause is theirs to lift.

### Claims

A stage's item is held by nobody until the dispatcher claims it for one run
(`migrations/0008_claims.sql`). The rules are functions in Postgres that run as the owner and
check the caller; no tier may write the claim columns or the counters.

- `list_claimable` first counts the claims that ran out, then lists the queue: every open
  item of a stage that nobody holds, whose `not_before` has come and that waits on no open
  item, without `merge` items. The order is the `claimable` view's rank (1 anything urgent,
  which every `approver` item is, and any `incident` item, then `health`, `digest`, `review`, `deploy-check`, `assess`,
  `plan`, `work`, `retro`, `postmortem`), then the items
  [the operator marked as next](#next-in-a-stages-queue), then the oldest. `last_claims` are
  the two claims made last, for the dispatcher's alternation rule. `running` are the claims that have not ended, oldest first, each with its seat and the
  seat's type.
- `claim` takes the item, a run ID (used once, ever), the stage's time cap in minutes, and
  the seat the run takes with its type.
  The run holds the item as `run:<id>` until ten minutes after the cap. The answer carries
  the run's token, once; the `claims` table keeps its SHA-256, in a column no tier can read.
  `run_of_token` says whose token it is while the claim runs: the token is dead when the
  item closes, or the claim is released or runs out. The run signs in with it
  ([A run's tools](#a-runs-tools)). The answer also carries `gateway_token`, the run's token
  for the tool gateway ([A run's gateway token](#a-runs-gateway-token)).
- **A seat** (`migrations/0011_seats_and_pause.sql`) is a capital city's name, unique
  across the factory (`lisbon`, `buenos-aires`), and has a type of its own, `normal`,
  `urgent` or `approver` (`seat_type`; the last from `migrations/0044_approver_kind.sql`). The board checks only the spelling: up to 40 lower-case letters,
  with single hyphens between words. Which seats there are, and at which stage each sits,
  is the dispatcher's to know (the factory definition); the board neither checks that a
  name is a real capital nor that the seat is at the item's stage. A seat is a name on the
  claim and nothing else: no token and no tier belongs to it. The board holds three rules: an
  urgent seat takes an urgent item only (a normal seat takes either), an approver seat takes
  an `approver` item and no other seat does, and one running claim
  sits in a seat at a time (a claim that ran out keeps its seat until `list_claimable`
  counts the expiry). A seat that is taken is refused like an item that is held. A claim
  made before the migration has neither a seat nor a type.
- `claim` takes the issue's current staleness hash for an `assess` item (it is stamped as
  `input_hash`) and for a `work` or a `plan` item that carries one: when they differ, the item closes as
  superseded (`{"cause": "stale"}`), the answer's status is `stale`, and nothing is claimed.
- `release` gives a claim back with a reason (`start-failed`, `infra-window`, `usage-limit`,
  `stopped`, `not-live`, `result-refused`, `usage-limit-repeat`). The item returns to the queue at once and
  `releases` goes up; a `deploy-check` may name a `not_before`, at most a day ahead. In the
  database a run may release its own claim too, but not an approver's run. An `approver` item
  does not return to the queue: whatever the reason, it closes
  ([The approver stage](#the-approver-stage)).
- `result-refused` is the runner's, for a run whose result can't be accepted: the board
  refused it on close, it failed the schema check, or what the run left could not be
  collected. It is still a release (`releases` goes up, `expiries` does not), and it counts
  toward the decision item below as an expiry does.
- `usage-limit-repeat` is the runner's too, for a usage-limit end it does not believe (a
  second one on the item within a day, or one past its daily maximum): it is released at
  once, so the seat is free, and it counts toward the decision item like `result-refused`.
  No other reason counts; `usage-limit`, the end the runner believes, among them.
- A claim that runs out leaves the item open and unclaimed, with `expiries` one up, but an
  `approver` item closes, with no decision item. A run
  whose claim has run out can no longer close its item, counted or not.
- **Two failed runs in a row** on one item, each an expiry, a `result-refused` or a
  `usage-limit-repeat` release
  (other releases in between are skipped), write a `decision` item for the operator, about
  the item's subject and always urgent, since the item it stops is out of the queue. Its summary says how each run failed (ran
  out of time, left no result that could be accepted, or ended on a usage limit again, which
  was not believed). The item waits on it (the one
  edge the board writes after an item exists), so it is in no queue. The decision's first
  option, "try again", lets the item go for two more runs. Any other close of the decision
  (its second option, the operator's own text, a reject, a reply) closes the item as
  superseded; `answer` names it under `also_closed`.
- **An urgent `incident` item is not held** (`migrations/0047_incident_retry_backoff.sql`,
  homelab#4568): a page never waits on the operator. After two failed runs in a row it comes
  back to the queue after a back-off, its `not_before`: 10 minutes, then twice as long after
  each further failed run, at most 2 hours, with no limit on the tries. `wake` and `bump` end
  a back-off.
  - The board writes one urgent decision that says so and does not hold the page: `holds`
    false, no ticket, keyed `<page>:<n>` with the highest free `n` (999999 first), since an
    incident run numbers its own items from 1. While it is open a further failed run writes no
    second one.
  - No answer is needed. The first option, "try again now", ends the back-off and lets the
    item go for two more runs before it waits again, with a new decision. Any other close by
    the operator closes the item, as above, also while a run holds it.
  - The decision closes with the item, however that closes, as `superseded` with
    `{"cause": "item-closed", "item": <the item>}`.
  - What counts is whether the item is urgent when the run fails. A non-urgent `incident` item
    is held as any other is.
- `get_item` shows a stage item's `claims`: each run, its seat and the seat's type, when it
  claimed, how the claim ended (`closed`, `released` with its reason, `expired`), and what
  the tool gateway refused the run ([What the gateway refused](#what-the-gateway-refused))
  and granted it ([What the gateway granted](#what-the-gateway-granted)).
- `list_assessments` and `list_pipeline_items` show a closed `assess` item's `claims` too, oldest
  first, without what the gateway refused and granted: the reconciler counts from the
  `claimed_at` of the last one, when the assessment began (homelab#4771). The key is absent on
  an item no run claimed, and on an open item or another stage's in these lists.

#### Next in a stage's queue

The operator can say "take this one next" of a stage's item on the factory's page, and take it
back (`migrations/0065_queue_next.sql`, homelab#4980). It is the operator's decision `hh9c4rbp`: one
mark, and no moving up and down one by one.

- **The order.** `list_claimable` gives a marked item before every unmarked one of its stage, and of
  two marked ones the one marked last. What is urgent and any `incident` item still come first, and
  the order of the stages is unchanged. The dispatcher takes the queue in that order, and its own
  rules and gates apply as before.
- **Not a bump.** The mark is `next_at`, the time it was set, and nothing else changes: the item is
  not urgent, so it gets no urgent seat and no other usage share, and `not_before` and what it waits
  on stay. It is not [the operator acting on the issue](#leads-on-a-page) either, so the count of the
  fix-forward limit does not start again.
- **It belongs to the item**, not to its issue or PR. It stays while the item is open, also when a
  claim is released or runs out. An item that replaces a closed one starts unmarked.
- **What can be marked**: an open item of a stage that is not urgent, but not an `incident` or an
  `approver` item, which come first as they are. A marked item that becomes urgent keeps the mark,
  which does not count while it is urgent.
- **Who**: the operator's tier alone, with the pages' verbs `next` and `unmark`. No tool sets or
  shows it.

### A run's tools

A stage's run has four tools, and none takes an item's ID: the token says which item the
run holds.

- `my_item` reads that item, as `get_item` shows it. A run reads no other item by its ID,
  with one exception: a `postmortem` run reads the `incident` item that its own item names, with
  `get_item` ([The postmortem stage](#the-postmortem-stage)).
- `add_timeline_entry(text, kind)`, an `incident` run's only, adds a `note`, an `action` or
  a `severity` to the timeline of the item it holds, `fold_page(group_key_ref)` folds
  another page into it ([The incident stage](#the-incident-stage)), and
  `pause_for_incident(repo, number, reason)` pauses the factory for it ([An incident's
  pause](#an-incidents-pause)).
- Every stage's result but an approver's takes an optional `wanted`: at most five entries, each a
  `capability` off a fixed list (`Capability` in `factory_board/kinds.py`: `metrics`,
  `library-docs`, `web`, `run-code`, `render`, `cluster`, `music`, `other-repos`,
  `subagents`, `github`, `other`), an `effect` (`blocked`: the result is worse for the lack;
  `slower`: the run found another way) and a one-line `why`. Roles start with few tools,
  and this is how a run says which one it needed. It grants nothing and the board does
  nothing with it: the orchestrator logs it per run, and the operator decides what a role
  gets.
- Every stage's result but an approver's also takes an optional `friction` (homelab#3579): at most five
  entries, each a `kind` (`slow`, `misleading`, `flaky`, `toil`, `bug-seen`), a `where`
  (a one-line pointer: a repo and path, a check, a script or a command, never a quote), a
  `cost` (`minutes`, `wrong-turn`) and a one-line `why`. It is what in the code or the
  tooling cost the run, not a capability it lacked (that is `wanted`). The board stores it,
  as `[]` when it is left out, and does nothing else with it yet.
- `close_my_item` closes it as done, with the stage's result fields as the item's `result`.
  It is the run's last act. The fields are a model per stage (`STAGE_RESULTS` in
  `factory_board/kinds.py`); a stage without one can't close yet. `deploy-check`,
  `review`, `assess`, `work`, `incident`, `plan`, `health`, `approver` and `postmortem` have one. A deploy-check's:

  | Field | Holds |
  |---|---|
  | `outcome` | `healthy`, `unhealthy` or `stuck` |
  | `live` | What the run took as live: `by` (`revision` for an Application's synced revision, a full commit SHA; `chart` for the chart version an Application sourced from a Helm repository is synced to; `image` for the image a workload runs), `on` (the Application, or `<namespace>/<name>`) and `value`. Left out for `stuck` |
  | `summary` | What was found, in a line |
  | `evidence` | 1 to 10 pointers, a line each: a log query, a pod, an Application, an alert |
  | `decision` | For `stuck` only: the `decision` item the run wrote for the operator. The board checks that this run wrote it |

  A review's. The run can't write a commit status: the orchestrator writes the PR's
  `pipeline/review` status from the closed item, on the item's `head_sha`.

  | Field | Holds |
  |---|---|
  | `verdict` | `pass` or `block` |
  | `block` | For a block only: `fixable` (work goes on, on the PR), `escalate` (the operator decides) or `operator` (a dependency PR: the reconciler asks the operator with a `decision` of three options, Fix first, Merge anyway or Close, and writes the `pr-approve` item only on Merge anyway; homelab#3458) |
  | `summary` | The reason, in a line |
  | `checks` | Every check once (`scope`, `done-when`, `test`, `quoted-data`), each with an `outcome` (`pass`, `fail`, `not-applicable`) and a `note`, which a `fail` needs. A pass has no failed check and a block has one |
  | `comment` | The ID of the PR comment the run wrote with the checklist result |
  | `decision` | For an `escalate` block only: the `decision` item the run wrote. The board checks that this run wrote it |

  An assess run's. The board checks that this run wrote every item the result names, but `not_planned`, which is the operator's answer. On a page (an item whose fields name `alert`) an item under the page's operator key, `<page>:operator` (then `-2`, …), counts as the run's own whoever wrote it: the board keeps one open item per key, so a retry on the page, or the group's next page while the first decision is open, is handed that item back by its create (homelab#3700).

  | Field | Holds |
  |---|---|
  | `outcome` | `work`, `operator`, `wait`, `close`, `plan` or `none` |
  | `summary` | The reason, in a line |
  | `done_when` | A row per done-when item of the issue: `item`, `state` (`met`, `unmet`, `cannot-judge`), `evidence`, a pointer, and how the item is verified: `kind` (`ci`, `probe` or `operator`; optional until the assess role writes it, homelab#3638) and `probe`, which the kind `probe` needs and no other kind takes ([Probes](#probes)). A `wait` has a row that can't be judged; a `close` has every row met, and at least one, unless it names `not_planned` |
  | `rubric` | Every check once (`verifiable`, `one-behaviour`, `prs-alone`, `located`), each with an `outcome` and a `note`, which a `fail` needs. `work` has no failed check |
  | `work` | For `work` only: the `work` item the run wrote with `write_work_item`, or on a PR with `write_continuation_item` |
  | `items` | The operator's items the run wrote. `operator` and `plan` need one that holds the issue (its ticket is the issue, `holds` true); a `plan` has a `session` item among them, unless it names `plan`; `none` has no item |
  | `plan` | For `plan` only, on an assess item about an issue (homelab#4046): `why` (`repositories`, `size` or `more-chunks`: the work gate failed on the repository count or the size alone), `repos` (1 to 10, each once) and an optional `note`. The board writes the issue's `plan` item from it, in the close's transaction (`migrations/0031_plan_kind.sql`), and the close then needs no item of the operator's. Left out of the result when not given |
  | `wait` | For `wait` only: `not_before` (ahead, at most 90 days), `note`, and optionally `on`, the facts the issue waits for (homelab#4115): 1 to 10, each once, each one of `{"fact": "issue-closed", "repo", "number"}`, `{"fact": "pr-merged", "repo", "number"}`, `{"fact": "pr-live", "repo", "number"}`, `{"fact": "item-closed", "id"}` and `{"fact": "chunk-closed", "repo", "number", "chunk"}`. The last (homelab#4662) is a chunk of a parent issue's `## Order` list, whose issue may not be filed yet: `repo` and `number` name the parent, `chunk` is the chunk's number in the list, from 1, and the fact is true once the chunk's issue is closed. The board writes the issue's next `assess` item from it, in the close's transaction (`migrations/0016_assess_run.sql`): reason `dated`, the note in its fields, and the facts as `waits_on` (`migrations/0032_waits_on.sql`), which `list_pipeline_items` shows the reconciler. `not_before` stays the fallback. A fact that comes true wakes the item before it, with the reason `waited-fact` and the fact in `woken_by`: the reconciler wakes `issue-closed`, `pr-merged` and `chunk-closed`, the board `item-closed` and `pr-live` ([What the board does by itself](#what-the-board-does-by-itself)). An `item-closed` or `pr-live` fact that is true already when the close is written wakes the item at once (`migrations/0034_wait_facts_wake.sql`): it is due now, with `["dated", "waited-fact"]` and those facts in `woken_by`. When a wake waited on the held item, the item that wake wrote takes the reason, the note and the facts and stays due now |
  | `comment` | For `close` only: the ID of the comment the issue was closed with |
  | `not_planned` | For `close` only, when the issue was closed as not planned (homelab#3643): the `decision` item on the issue that offered `Close as not planned` and that the operator answered with it. The board checks it is the last such item on the issue to close, so a later answer to the same question takes it back |

  A work run's, for an issue's `work` item and for a PR's continuation item.

  | Field | Holds |
  |---|---|
  | `outcome` | `ready` (the PR is marked ready, with green checks), `gave-up` or `fork` |
  | `summary` | What was done, or why not, in a line |
  | `pr` | The PR the run worked on. `ready` needs it |
  | `head_sha` | For `ready` only: the commit the run marked ready |
  | `more` | For `ready` only: the issue needs another PR once this one is live. The board then writes the issue's next `work` item itself ([The issue's next work item](#what-the-board-does-by-itself)) |
  | `decision` | For `fork` only: the `decision` item the run wrote. The board checks that this run wrote it |
  | `note` | Optional, one line of at most 300 characters: what the stage's next runs should know |

  An incident run's, for the `incident` item that owns a page ([The incident
  stage](#the-incident-stage)). It names no item, and the close pauses nothing and lifts no pause.
  While the incident's pause stands, `resolved` is one of the checks the reconciler lifts it on, and
  any other close leaves it to the operator ([Who lifts an incident's
  pause](#who-lifts-an-incidents-pause)).

  | Field | Holds |
  |---|---|
  | `outcome` | `resolved` (the cause is dealt with), `handed-off` (the operator takes it on) or `none` (the page needed nothing) |
  | `summary` | What was found and done, in a line |
  | `severity` | The severity the run set: `P0`, `P1`, `P2` or `P3` (homelab#3711's labels). Needed, so a close that leaves `kind` out fits this stage's result only |
  | `data_at_risk` | Whether the incident put data at risk, `false` when it is left out. With it, or at `P0` or `P1`, the board writes the operator a report ([The incident stage](#the-incident-stage)) |

  A plan run's, for an issue's `plan` item ([The plan stage](#the-plan-stage)).

  | Field | Holds |
  |---|---|
  | `outcome` | `planned` (the issue is cut into chunks: the board wakes assess on it with the reason `planned`) or `operator` (a choice the plan needs is the operator's) |
  | `summary` | What was planned, or why not, in a line |
  | `decision` | For `operator` only: the `decision` item the run wrote. The board checks that this run wrote it |

  A health run's, for the day's `health` item (homelab#4661). The board stores the findings and
  does nothing else with them.

  | Field | Holds |
  |---|---|
  | `summary` | What the run checked and found, in a line |
  | `findings` | At most 100, each `key` once, and `[]` when the run found nothing. Needed, so a close that leaves `kind` out fits this stage's result only. Each has a `key` (the nightly's finding key with each `/` written as `:`, at most 128 letters, digits, `.`, `_`, `:` or `-`), a `severity` (`info`, `warn` or `crit`, not an incident's `P0` to `P3`) and `evidence`, one line of at most 500 characters that points at where the finding shows |

  An approver run's, for an `approver` item ([The approver stage](#the-approver-stage)). It
  has no text of the run's own, and nothing in it says what the run decided.

  | Field | Holds |
  |---|---|
  | `outcome` | `finished`, always: the run gave its verdict to the tool gateway |

  A postmortem run's, for the `postmortem` item of an incident ([The postmortem
  stage](#the-postmortem-stage)).

  | Field | Holds |
  |---|---|
  | `summary` | What the run found, in a line |
  | `issue` | The issue the run filed: its `repo` and `number`. Needed, so a close that leaves `kind` out fits this stage's result only. The board posts its link in the incident's room |

- `release_my_item` gives the item back with a reason the stage may give (`RUN_RELEASES`).
  A `deploy-check` whose change is not live yet releases with `not-live` and a `not_before`,
  at most a day ahead. The other reasons are the dispatcher's. A release ends the run too.
- `create_item` writes an item for the operator, of the kinds the stage may write
  (`RUN_CREATES`): a `deploy-check` run a `decision`, for a change that is stuck, and a
  `review` run a `decision`, for a block it escalates, and an `assess` run a `decision`
  or a `session`: it reads issue text, so it writes no item whose command the operator
  would run. A `work` run writes a `decision`, for a fork, under the same rule, and an
  `incident` run a `decision` or a `session`, since it reads log lines and alert state. A
  `plan` run writes a `decision`, for a choice the plan needs. Each of these six may also write a `manual` item,
  for a step for the operator's hands, and only the form with `steps`, which names where the
  step is written (homelab#4866, [Items](#items)): one with a `command` is refused. Its ticket,
  its key and whether it holds follow the same rules as the stage's `decision`.
  An `approver`, a `health` or a `postmortem` run writes none. The item
  is the run's (`created_by`, `created_run`) and the operator holds it. It is urgent
  exactly when the item the run holds is urgent (homelab#3556), read from that item at the
  write, so a bump during the run counts; an open item returned in place of a new one keeps
  its own urgency. A session's `create_item` writes no urgent item.
- This is checked in the server. In the database a run is an agent like a session: it may
  close the item it holds while its claim runs, and insert items as itself, but only items
  for the operator (`migrations/0012_no_run_stage_items.sql`): no run inserts a stage's
  item, of any stage. The items the board writes itself after a run's close (the `assess`
  item a `deploy-check` wakes) are the board's and not the run's. Two exceptions: a run that
  holds an issue's open `assess` item may insert that issue's `work` item, held by nobody
  (`migrations/0016_assess_run.sql`), and a run that holds an open `incident` item may
  insert one `work` item per issue, held by nobody
  (`migrations/0030_incident_fold_and_run_writes.sql`).
- An assess run has three more tools. `my_issue_items` reads every item about its issue,
  open and closed, each with the operator's replies: the items whose subject is the issue,
  and the operator's PR and keyed items that name it as their ticket; the newest 50. A `plan`
  run has `my_issue_items` too, for the issue it plans.
  `write_work_item(repo, files, evidence, pull_requests, done_when)` writes the issue's `work` item
  (`IssueWork`: its PRs, one to three, in one repo), with the `input_hash` of the run's own item, so a claim under
  another hash closes it as stale. `done_when` holds the close's done-when rows without
  `state` and `evidence` (`DoneWhenCheck`: `item`, `kind`, `probe`), so the work run knows
  how each item is verified; the board copies them to the issue's next work item. The work
  item is urgent exactly when the run's `assess` item is (homelab#3556), so it is taken
  first without a bump. An open one is returned in its place, with its own urgency. The board refuses
  a fourth since the operator last acted on the issue (`BRD04`); the run then writes a
  `decision` item and closes as `operator`.
- On an assess item about a PR, `write_continuation_item(head_sha, cause)` sends that PR back to
  work (homelab#3662): it writes the PR's continuation item (`Work`), urgent exactly when the
  `assess` item is, and the close names it as `work`. The PR is the one the item is about; an
  open `work` item on it is returned in its place. The database holds the run to that PR
  (`migrations/0054_assess_continuation.sql`). The board doesn't know the PR's branch: that only
  the factory's own is worked is the assess role's rule.
- An incident run writes a `work` item with `write_work_item` too, naming the issue in
  `issue` (`{"repo", "number"}`, which an assess run leaves out): one per issue, urgent as
  the page is, with no `input_hash`. The fix-forward limit neither counts it nor refuses it
  (homelab#3696): `fix_forward` leaves out a `work` item whose writer's claim is on an
  `incident` item. Written or returned as already open, the item is the incident's fix, which
  the incident's pause [lets through](#what-an-incidents-pause-lets-through).
- An `unhealthy` close makes the `assess` item it wakes urgent, and one that names no issue
  wakes an urgent `assess` item on its PR ([What the board does by
  itself](#what-the-board-does-by-itself)).

### Probes

A probe checks a `probe` done-when item once the PR is live, run by a script without a
model (homelab#3638). Its fields are checked, so nothing a run writes reaches a command line
unchecked. By `source`:

| `source` | Fields | `expect` |
|---|---|---|
| `prometheus` | `query`: an instant PromQL query | `none`, `some`, `compare` |
| `loki` | `query`: a LogQL log query, over the time since the PR went live (the runner sets the window); `reason`, which the Grafana gate logs (homelab#3275) | `none`, `some`, `compare` |
| `kubectl` | `namespace`, `resource` (never a Secret), optional `name` and `jsonpath`: `kubectl get <resource> [<name>] -n <namespace>` with `-o name`, or `-o jsonpath=<jsonpath>` | without `jsonpath`: `none`, `some`, `compare`; with one: `compare`, `equals` |

`expect` is one of four, by `type`: `none` (no series, line or object), `some` (at least
one), `compare` with `op` (`==`, `!=`, `<`, `<=`, `>`, `>=`) and a number `value` (a
Prometheus query's only series, Loki's line count, kubectl's object count or its jsonpath
output read as a number), and `equals` with a string `value` (kubectl's jsonpath output).

### What the board does by itself

Three rules live in triggers (`migrations/0009_board_triggers.sql`) and act in the
transaction that makes their fact true. No tier can call or switch them off.

**Waking assess.** The board writes an issue's `assess` item, or merges into the open one:
the item is due now, and the reason is appended. The item is held by nobody and created by
`process:board`. It is ordinary, unless the wake is urgent (below): then a new item is
written urgent and an open one becomes urgent. No wake makes an urgent item ordinary.

| The fact | Reason | Detail |
|---|---|---|
| The operator's last open item that holds an issue closed | `operator-items-closed` | The item is about the issue and `holds`. However it closed (done, answered, replied, rejected, superseded, or down a reject's chain) and whoever closed it. A deferred or a waiting item is still open |
| A `pr-approve` or `pr-merge` item closed as rejected or replied | `operator-items-closed` | For the issue in its `ticket`, and only when no item of the operator's holds that issue. Closed as done or superseded it wakes nothing: the PR goes on by itself |
| The last open `deploy-check` that names an issue closed | `deploy-checks-closed` | For each issue in its `issues`, however it closed, also when it was written closed. Urgent when this check, or another that names the issue and closed after the issue's last `assess` run started, closed `unhealthy`. A wake that is not urgent, from a close other than `stuck`, is skipped while an open operator item holds the issue (homelab#3499), unless its `assess` item waits on an open decision of its own failed runs, which a merge doesn't start: the close of the last such item wakes assess with `operator-items-closed` instead. An urgent or `stuck` wake is written whatever the operator has open |
| A `deploy-check` that names no issue closed `unhealthy` | `deploy-checks-closed` | On its PR, urgent: assess files the issue. Healthy, stuck or closed for a fact, it wakes nothing |
| A stage's item closed as done with a `bug-seen` entry in its result's `friction` | `bug-seen` | One new `assess` item per entry, about the entry and not about an issue (below). Assess files the issue or closes `none` |
| An issue's `plan` item closed as done with the outcome `planned` | `planned` | On its issue, urgent when the plan item was (`migrations/0031_plan_kind.sql`). A close as `operator` wakes nothing: its `decision` holds the issue, and that item's close wakes assess. A stale or another close wakes nothing either ([The plan stage](#the-plan-stage)) |
| An item closed, of any kind, however it closed and whoever closed it | `waited-fact` | Every open `assess` item whose `waits_on` holds `{"fact": "item-closed", "id": <the item>}`, with that fact appended to its `woken_by` (`migrations/0034_wait_facts_wake.sql`, homelab#4115). Never urgent |
| The last open `deploy-check` of a PR closed as done with the outcome `healthy`: a run's close, or a record written closed with `carried_by` | `waited-fact` | Every open `assess` item whose `waits_on` holds `{"fact": "pr-live", "repo", "number"}` of that PR, with that fact appended to its `woken_by`. Closed `unhealthy`, `stuck`, for a fact or as a record such as `nothing-to-deploy`, it wakes no wait. Never urgent |

- **The `assess` item about a bug seen in passing** (`migrations/0027_bug_seen_wake.sql`,
  homelab#3987). When an item of any stage (not the operator's) closes as `done` and its
  result's `friction` holds an entry of kind `bug-seen`, the board writes, in that
  transaction, one `assess` item for each distinct `where` among those entries (the first
  entry in a place is the one written). The item has no subject and no ticket; its fields
  are `{"kind": "assess", "issue": null, "pr": null, "bug_seen": {…}, "note": null}`, where
  `bug_seen` holds `item` (the closed item's ID), `stage` (its stage), `subject` (its subject
  as the board labels it, such as `issue <repo>#<n>`, or null for an item with only a key)
  and the entry's own `kind`, `where`, `cost` and `why`. It is due now, ordinary, held by
  nobody, written by `process:board`, with the reasons `["bug-seen"]`, and keyed
  `bug-seen:<closed item's ID>:<the first 16 hex characters of the SHA-256 of where>`: the
  same close seen again writes nothing, open or closed as the first item may be, and two
  entries in different places write two. A close as anything but `done`, an entry of
  another kind, and an entry whose `where`, `cost` or `why` is not a string write nothing.
  Since it has no subject, it merges into no issue's, PR's or alert's `assess` item, and no
  wake merges into it. It is claimed with no hash, as an item on an alert is. The
  reconciler's `write_stage_item` refuses an `assess` item about a bug seen and the reason
  `bug-seen`: they are the board's.

- **A wait's facts** (`migrations/0034_wait_facts_wake.sql`, homelab#4115). The two
  `waited-fact` rows write no new item: they wake the open `assess` items that wait on the
  fact, on an issue or on a PR, each due now with the reason once and the fact appended to
  `woken_by` once. An `item-closed` or `pr-live` fact that is true already when a `wait` is
  written wakes its dated item at once (a `pr-live` one is true when no `deploy-check` of the
  PR is open and the last that closed closed as done and `healthy`). These wakes take no
  advisory lock (the close of an `assess` item writes the wait, and must not take one after
  its row), so a wait written in the very moment its fact comes true, in another
  transaction, can miss its wake: its `not_before` is the fallback. A wake is not the
  operator acting on the woken item's issue: when the operator's close wakes another
  issue's item, `operator_acts` takes the closed item's issue only, and the woken issue's
  fix-forward count goes on (`board.waking`; see **The operator acted** below).
- **The `assess` item on a PR** (`migrations/0013_urgent_assess.sql`) has `pr`
  (`{"repo", "number"}`) in its fields and `issue` null; an issue's has `issue` and `pr`
  null. It is one per PR like any stage's item, so a second unhealthy check on the PR takes
  the open one. It is not in `list_assessments`, which is per issue, and names no issue for
  `operator_acts`.
- An item with `holds` false wakes nothing and keeps nothing waiting.
- The decision written after two failed runs wakes nothing when it is answered with
  "try again", and nothing when its item is the issue's own `assess` item.
- A reject of a stage's item other than a `deploy-check` wakes nothing, and neither does a
  reply that leaves its item open.
- Two closes at the same moment take one advisory lock, so one of them sees the other's.

**A wake while a run holds the issue's `assess` item** is kept, not dropped: the staleness
hash covers the issue's text and not the board's items, so nothing else would notice it.

- The reason is recorded on the held item, in `pending_reasons`, once each. What the run
  was started on (`reasons`, `not_before`) does not change. No tier can write the column;
  `get_item` shows it.
- An urgent wake also sets `pending_urgent` (`get_item` shows it while it is true). Its
  urgency goes where the reasons go, so the next run is urgent.
- When the held item closes with reasons pending, however it closed, the board writes the
  issue's (or the PR's) next `assess` item in that transaction, due now and with those
  reasons, urgent if `pending_urgent` was set, and clears the record. The held item's own
  urgency is not carried: its run dealt with it.
- A `waited-fact` wake on a held item also appends its fact to the held item's `woken_by`.
  When the item closes with `waited-fact` pending, the next item takes that `woken_by` too.
- When the item goes back to the queue instead (its claim is released or runs out), the
  pending reasons move into its `reasons`, and a pending urgency makes it urgent.
- An item that waits on the decision after two failed runs is held by no run, so a wake
  merges into it as into any open item, and goes with it if the operator stops it.
- The reconciler's own trigger on a held item is still dropped (`merge_assess_trigger`):
  its facts are on GitHub, where the next pass reads them again.
- The reasons are `new`, `changed`, `reopened`, `closed-elsewhere` (accepted, but no longer
  written: a closed issue gets no assess run unless the wake is urgent, homelab#3750), `dated`, `orphaned`
  (an open issue with no open item of any kind, found by the reconciler's sweep) and
  `sub-issue-closed` (a sub-issue of a parent issue closed, written on the parent) from the
  reconciler, the board's two, `bug-seen` (the board's too, on an item about a bug seen in
  passing), `planned` (the board's, when an issue's `plan` item closes as planned; the
  reconciler's `write_stage_item` refuses it), `waited-fact` (a fact a dated item waits on
  came true, written with the fact in the item's `woken_by`; homelab#4115), and
  `alert` from the Alertmanager hook.

### The Alertmanager hook

A paging alert wakes the factory (`factory_board/hook.py`, `migrations/0019_alert_hook.sql`).
Alertmanager's webhook posts each notification group to `POST /alertmanager` on the hook's
own port, `FACTORY_BOARD_HOOK_PORT` (9091): a listener of its own that serves this one route,
never the gateway's port. On the MCP's port the path is 404.

- **The token** is a static bearer token, configured as a SHA-256 hash like the others
  (`FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256`; unset, every request is refused), and its
  caller is `process:alertmanager` at the process tier. The MCP does not know it. A missing
  or wrong token gets 401 and counts in
  `factory_board_static_token_refused_total{token="alertmanager"}`; a body that is not
  Alertmanager's version 4 payload (`version`, `groupKey`, `status`, `commonLabels`,
  `alerts`) gets 400; everything else gets 2xx, since Alertmanager retries anything else.
- **Firing.** The group's key is `alert:` and the first 16 hex characters of the SHA-256 of
  `groupKey`. With no open item under it, the hook writes an `assess` item about the alert
  (subject type `alert`, the 16 characters as its reference), due five minutes after
  the notification, with the reason `alert` and held by nobody, and urgent when the group's
  `severity` is `critical` or its alerts share none (factory-board#71: a `warning` that
  Alertmanager pushes was pushed once already, and an urgent item would page the operator
  again, as critical); or, when the board is set to
  (`FACTORY_BOARD_ALERT_STAGE=incident`), an `incident` item the same way, with no reason
  ([The incident stage](#the-incident-stage)). Its fields name the group
  only: `{"kind": "assess", "issue": null, "pr": null, "alert": {"group_key": …, "labels":
  {…}}, "note": null}`, where `labels` is `commonLabels` restricted to `alertname`,
  `namespace` and `severity` (one whose value is not one short line is left out). No
  annotation, no other label and no alert's own value: item text reaches claude.ai, and the
  run reads the rest through the Grafana gate.
- **A repeat while the item is open does nothing**, a change in the group's members
  included: the run reads the group's live state. The open item is the group's whichever
  stage it is, so a change of the setting leaves a page with the item it has. A firing
  notification after the item closed writes a new item, unless the group was folded into an
  `incident` item that is still open: then the board writes a `fold` entry there, and no
  item ([The incident stage](#the-incident-stage)).
- **Resolved.** An open item under the key, `assess` or `incident`, that no run holds is closed as `superseded` with
  the result `{"cause": "alert-resolved"}`. On an item a run holds nothing is closed: the
  time is recorded once in `alert_resolved_at`, which `my_item` and `get_item` show as
  `resolved_at` (on an `incident` item, with a timeline entry), and the run finishes.
  Both are `alert_resolved(key)`, a function that runs
  as the owner and checks that its caller is `process:alertmanager`.
- **A routine alert is a chore, not a page** (homelab#4657). When the group's `commonLabels`
  hold `routine="true"`, the hook writes a `manual` item for the operator, whatever
  `FACTORY_BOARD_ALERT_STAGE` says: keyed `routine:<ref>`, never urgent, due at once, naming
  the alert and the path in its `runbook` label, a `#section` included (or the alert's rule,
  when the label is missing or is no path of a `.md` file). One item stands for the whole group,
  and says that Alertmanager shows which alerts are in it. No run is started on it, and it has no incident
  room. A repeat while it is open does nothing. The hook holds the item, so the operator can't
  mark it done or defer it: the resolve closes it as `superseded` with `{"cause": "alert-resolved"}`.
  They can reject it; no new item comes then until Alertmanager notifies again.
- **Each group's state** is kept too, a routine one's included, whatever is open under its key:
  whether it last fired or resolved, and since when (`alert_states`,
  `migrations/0051_incident_pause_lift.sql`). An incident's pause is lifted on it ([Who lifts an
  incident's pause](#who-lifts-an-incidents-pause)).
- In the database, `items_insert_alertmanager_alert_only` holds `process:alertmanager` to
  inserting such an item: an `assess` or an `incident` item about an alert, under its own
  key, held by nobody, or a chore's `manual` item, held by the hook and not urgent
  (`migrations/0050_routine_items.sql`). The reconciler's
  `write_stage_item` refuses an `assess` item on an alert, and writes no `incident` item.
- `factory_board_alert_notifications_total{status, action}` counts the notifications:
  `status` is `firing` or `resolved`, and `action` is `written`, `repeat` (nothing changed:
  the item was open already, or a resolve found none open), `folded`, `closed` or `held`.
- An `assess` item names exactly one of `issue`, `pr` and `alert`, or `bug_seen` alone
  ([What the board does by itself](#what-the-board-does-by-itself)). An item on an issue or a
  PR has no `alert` or `bug_seen` key in its fields, as before.

### The incident stage

A page is owned by one `incident` item, worked by runs one after another (homelab#3696; the
board's side is homelab#4003). A page by itself never pauses the factory; the run that holds it
may, after diagnosis ([An incident's pause](#an-incidents-pause)).

- **Where pages go** is the board's setting `FACTORY_BOARD_ALERT_STAGE`: `assess` by
  default, so the hook writes the `assess` item it always has, or `incident`. The homelab's
  side of the stage flips it once its runs are ready to take a page.
- **The item** is about the alert group: subject type `alert` with no repo, the group's 16
  hex characters as its reference, keyed `alert:<ref>`, and urgent for a `critical` page as
  the hook writes an `assess` item; it ranks first in `claimable` either way. Its fields are `{"kind": "incident", "alert": {"group_key": …, "labels":
  {…}}}`, the group as an `assess` item names it and nothing else. In the database
  `items_incident_on_alert` holds every `incident` item to that subject and key
  (`migrations/0028_incident_kind.sql`), and the `claimable` view ranks it first.
- **The resolve** works on it as on an `assess` item: closed as `superseded` while no run
  holds it, `resolved_at` on `my_item` while one does.
- **Runs that fail** do not stop an urgent one: it is tried again after a back-off, and the
  operator gets a decision that does not hold it ([Claims](#claims)).
- **Leads** are recorded on it as on an `assess` item ([Leads on a page](#leads-on-a-page)).
- **The timeline** is the incident's record, so each run reads what the runs before it did
  (`migrations/0029_incident_timeline.sql`). It is an append-only list of entries, oldest
  first, each `{"at", "by", "kind", "text"}`: the time, the writer's identity (`run:<id>`
  or `process:<name>`), a kind and one line of at most 500 characters. `my_item`, `get_item`
  and `list_pipeline_items` show it as `timeline` on an `incident` item.
  - The run that holds the item adds a `note`, an `action` or a `severity` with
    `add_timeline_entry(text, kind)`, while its claim runs.
  - The board adds the rest itself: a `close` entry however the item closes (the run's
    outcome, severity and summary, or the cause of a `superseded` close, written by
    whoever closed it), and a `note` by `process:alertmanager` the first time the group
    resolves while a run holds the item. `fold` entries are the board's too: one when a
    page is folded into the incident (written by the run that folded it), and one by
    `process:alertmanager` for each later firing of a folded page.
  - In the database no tier has a grant on the column: `add_timeline_entry(item, kind,
    text)` writes it, as the owner, and checks that its caller is the run holding the open
    `incident` item. A trigger refuses any change that removes or rewrites an entry, the
    owner's included, and `items_timeline_list` keeps every other kind's timeline empty.
- **Folding.** A later page with the same cause folds into the open incident instead of
  starting a second one (`migrations/0030_incident_fold_and_run_writes.sql`). The run that
  holds the incident calls `fold_page(group_key_ref)` with the other page's key
  (`alert:<ref>`, or the ref alone), whose open item must be an `incident` item:
  - that item closes as `superseded` with `{"cause": "folded", "into": <incident>}` when
    nobody holds it; one another run holds stays with that run;
  - the board writes a `fold` entry on the incident, and the key is folded: while the
    incident is open, a later firing of the page writes a `fold` entry there and no item
    (the hook answers `folded`). What was folded into the page's item moves with it;
  - folding the same page again answers `repeat`. A page whose item closed, the
    incident's own page, a page whose item is of another kind and a key no item was
    written for are refused, with the reason.
  - In the database the folds are the `alert_folds` table, which no tier writes:
    `fold_page(item, key)` (the agent tier, checking that its caller is the run holding the
    open `incident` item) and `alert_fold_firing(key)` (the process tier, for
    `process:alertmanager` only) run as the owner.
- **A run** on it writes a `decision`, a `session` or a `manual` item with `steps` for the
  operator, urgent as the item is; one that does not hold the page says `holds` false with no
  ticket, under the key `<page>:<n>` (the incident's own key, a colon and a number from 1). The board refuses
  `holds` false without a ticket on any other item. It may write one urgent `work` item per
  issue ([A run's tools](#a-runs-tools)), which the fix-forward limit does not count. It
  closes with the incident result: `resolved`, `handed-off` or `none`, a `summary`, the
  `severity` it set and whether data was at risk (`data_at_risk`).
- **The report** tells the operator what was done and what is left after a serious page
  (homelab#4664, chunk 1 of homelab#4630; `migrations/0052_incident_report.sql`). It is
  information and needs no answer.
  - **When.** A run closes its `incident` item with the severity `P0` or `P1`, or with
    `data_at_risk` true, whatever the outcome. The board writes it in the close's transaction.
    An item that closes without a run's close (folded into another incident, resolved before
    any run, closed by the operator) has none, and neither has a claim that is released or
    runs out.
  - **What.** One urgent `session` item for the operator that does not hold the page, keyed
    `<page>:report:<incident item>`. Its summary has the severity, the outcome and the run's
    summary, cut to 500 characters. Its prompt names the incident item, whose timeline says
    what was done, and the items the run wrote, which are what is left. The person in
    `board.operator` holds it, as they do an item about an incident's pause.
  - **In the page's room**, one post in the board's own text, without the run's summary
    ([Matrix](#matrix)).
  - **Why one, and at the close**: the operator's decision `8qv6mmcs`, answered on 2026-12-27.
    The page's own post in the room stands as the start, so nothing more is sent when a run
    begins.
- **The postmortem.** The same close, whatever its outcome and severity, writes one `postmortem`
  item, for a run that looks back at the incident ([The postmortem
  stage](#the-postmortem-stage)).

### The postmortem stage

When a run has closed an incident, another run looks back at it and files an issue on GitHub
(homelab#4569). This is the board's half (homelab#4700, chunk 2 of homelab#4569;
`migrations/0053_incident_postmortem.sql`). The stage itself comes with a later chunk: until then
the items wait in the queue, unclaimed, and nothing on the board takes that for a fault.

- **When.** A run closes its `incident` item, whatever the outcome. The board writes the item in
  the close's transaction, one per incident, ever. An item that closes without a run's close
  (folded into another incident, resolved before any run, closed by the operator) gets none, and
  neither does a claim that is released or runs out. An item that can't be written is a warning
  in the database's log, and the run's close stands.
- **The item** has no subject. Its key is `postmortem:<incident item>` and its fields are
  `{"kind": "postmortem", "incident": <the incident item's ID>}` and no more (a CHECK). It is
  held by nobody, due now, not urgent whatever the page was, and last in the queue. The board
  alone writes one, and alone writes an item under such a key.
- **A run** on it reads the incident item with `get_item`: its timeline, its result, and on each
  claim what the tool gateway granted that run (`grants`) and refused it (`wanted`). It reads no
  other item so, writes no item and can't release its own. It closes with a `summary` and the
  `issue` it filed ([A run's tools](#a-runs-tools)).
- **In the incident's room** that close posts the issue's link, which the board builds from the
  issue's repository and number ([Matrix](#matrix)).

### The plan stage

An issue that fails the work gate only on its repository count or its size goes to a planning
run instead of a `session` item for the operator (homelab#4046, chunk 1 of homelab#4039;
`migrations/0031_plan_kind.sql`).

- **The item** is written by the board, never by a run or the reconciler: an assess run
  closes with the outcome `plan` and names `plan` (`why`, `repos`, `note`; [A run's
  tools](#a-runs-tools)), and the board writes the issue's `plan` item in that transaction,
  as a `wait` writes the dated `assess` item. It is about the issue (`items_plan_on_issue`
  holds every `plan` item to an issue), held by nobody, due now, written by `process:board`,
  urgent when the assess item was, and its fields are `{"kind": "plan", "issue": {"repo",
  "number"}, "why", "repos", "note"}` (`Plan` in `factory_board/kinds.py`). One is open per
  issue: while one is open, a second such close writes nothing. A close whose `plan` is not
  an object writes nothing and does not fail.
- **The hash.** The item carries the `input_hash` the assess item was claimed under. `claim`
  takes the issue's current hash for it, as for a `work` item: when they differ the item
  closes as superseded (`{"cause": "stale"}`), so a plan never starts on an issue that
  changed after assess.
- **The queue** ranks a `plan` item after the `assess` items and before `work`.
- **A run** on it reads the items about its issue with `my_issue_items`, may write a
  `decision` for the operator, and closes as `planned`, which wakes assess on the issue with
  the reason `planned`, or as `operator` with its decision, which wakes nothing until the
  operator closes that item. No run inserts a `plan` item: the insert policy
  `items_insert_no_run_stage_item` is unchanged.

### The approver stage

The tool gateway can leave a run's request to an agent with a fresh context: it opens an
`approver` item, the dispatcher starts a run on it, and that run gives its verdict to the
gateway (homelab#4538, chunk 1 of homelab#4532; `migrations/0044_approver_kind.sql`). The board
carries the request's ID and nothing else. It never sees what was asked for or the verdict, so
it can't make a grant.

- **`open_approver(request, run)`** (the gateway) opens the item for the request `run` made.
  `request` is the gateway's ID for it: a letter or digit, then up to 63 letters, digits, `.`,
  `_` or `-`. The item has no subject; its key is `approver:<request>`, it is urgent, held by
  nobody, and its fields are `{"kind": "approver", "request": <the ID>}` and no more (a CHECK).
  The asking run is not kept on it. When that run holds an open `incident` item, the board notes
  beside the item, in `incident_asks`, which incident it was asked for
  ([What an incident's pause lets through](#what-an-incidents-pause-lets-through)).
  - The answer has the item and `labels`: the `alertname`, `namespace` and `severity` of the
    `incident` item the asking run holds while its claim runs, or `{}` when it holds none.
  - **A request has one item, ever.** The `status` is `opened`; `already open` for the same
    call again; or `closed` when its item has closed, which opens nothing. A run that was never
    claimed is refused.
- **`withdraw_approver(item_id)`** (the gateway) closes the item as superseded
  (`{"cause": "withdrawn"}`), claimed or not. The close ends the claim, and with it the run's
  two tokens. A closed one is left as it is (`already closed`), and an item of another kind is
  refused.
- **Nobody else writes one.** No other caller opens one, withdraws one or takes a request's key
  for another item. The operator's `reject`, `bump`, `wake` and `reply` are refused on it too: a
  reply is text its run would read. The run that holds it closes it.
- **A seat of its own.** It is claimed from a seat of the type `approver`, which takes nothing
  else, so an approver starts while the runs that wait on it hold the normal and the urgent
  seats. It ranks with the urgent items. A pause holds it back like any other stage's item, but
  an incident's pause lets through one that an incident's run asked for.
  `whose_token` answers its run's gateway token with the stage `approver`.
- **A failed approver is not tried again.** When its claim runs out or is released, whatever the
  reason, the item closes as superseded (`{"cause": "expired"}` or `{"cause": "released"}`; the
  claim keeps the release's reason) and no `decision` item is written.
- **A run** on it writes no item and can't release its own. It closes with
  `{"kind": "approver", "outcome": "finished"}`, its stage's only result
  ([A run's tools](#a-runs-tools)). A CHECK holds the stored result to that text and the three
  causes above.

### Leads on a page

The reconciler matches a page to a PR that went live in the alert's namespace in the two
hours before it (`factory/orchestrator/selfstop.py` in `sometimeskind/factory`), in one of two
ways: by a factory merge, or by an operator's apply (homelab#4571), whose `terraform-apply`
item closed as done in those two hours, whoever merged the PR. The match is a lead
for the run working the page, not a cause: that run decides, after diagnosis, whether the
change caused the page. Nothing is paused for it (homelab#3697, which replaced the self-stop's
pause of homelab#3475).

- **`record_lead`** (the reconciler) appends a lead to an open `assess` or `incident` item about an alert:
  `{"repo", "number", "merged_at", "namespaces"}`, the PR, its time (with its UTC offset) and
  the namespaces it deployed to that the page shares (1 to 20). For a factory merge,
  `merged_at` is GitHub's merge time, not a go-live time; for an operator's apply it is when
  the apply item closed, which may be days after the merge. It answers
  `recorded`; `repeat` when the item has a lead on the same PR already (nothing changes),
  `closed` when the item has closed (a closed item is final, so nothing changes), and `full`
  when it has ten leads. An item that is not an `assess` or an `incident` item about an alert is refused, and
  an unknown ID is not found. Whether a run holds the item doesn't matter: the lead is for
  that run.
- The leads are kept in the `alert_leads` column (`migrations/0023_alert_leads.sql`), at
  most ten, and written only by `record_alert_lead(item, lead)`, a function that runs as the
  owner and checks that its caller is `process:reconciler`. No tier has a grant on the column.
- `my_item`, `get_item` and `list_pipeline_items` show them as `leads`, on an item that has
  any.

**The operator acted.** `operator_acts` keeps, per issue, when the operator last acted on
it: any change a `human:` caller makes to an item of the issue (done, answer, reject, a
closing reply, defer, bump, wake), a reply on one, and a `pr-approve` item that closes as done
(the reconciler closes it on the operator's approval). An item's issue is its subject, the
`ticket` of an operator's item about something else, or a `deploy-check`'s `issues`. A
change the board's wake of a wait makes, in the operator's close, is not one: that wake sets
`board.waking` to `waits` for its transaction while it writes, and the trigger skips the
rows it changes (`migrations/0034_wait_facts_wake.sql`). Nor is a
[mark as next](#next-in-a-stages-queue), set or taken away, which only orders the queue. Every
tier reads the table and none writes it.

**The fix-forward limit.** The board refuses a fourth `work` item that a run writes for an
issue since the operator last acted on it (SQLSTATE `BRD04`; the store raises
`FixForwardLimit`). The view `fix_forward` has the count per issue.

- Counted: a `work` item about the issue, created by a `run:` identity or by the board
  (the next item, below), however it closed.
- Not counted: a continuation item (about its PR, written by the reconciler or by an assess
  run on that PR) and a session's `work` item.
- Writing the `work` item that is still open again is not a fourth: the open one stands.

**The issue's next work item** (`migrations/0017_work_run.sql`). One agent takes an issue
from its first PR to its last; a PR stays the unit of review and of deploy. When the last
open `deploy-check` that names an issue closes healthy, and the last work run on that PR
closed as `ready` with `more`, the board writes the issue's next `work` item and does not
wake assess.

- The item is made from the issue's newest `work` item: its fields, with `follows` naming
  the PR that went live, and its `input_hash`, so a changed issue still closes it as stale
  at the claim. It is held by nobody and created by `process:board`.
- Assess is woken as before when the run did not say `more`, when a check of the round
  found the change unhealthy, when no work run closed on the PR, and at the limit of
  three: a fourth PR is a `decision` item, which only assess writes.
- An open `work` item on the issue is the next one: nothing is written beside it.

- `done`, `answer` and `defer` work on an item a person holds. `reply` closes such an item
  as replied; on an item someone else holds it attaches the reply and leaves it open.
  `reject`, `bump` and `wake` work on any open item but an `approver` one, which takes no
  reply either ([The approver stage](#the-approver-stage)). `bump` makes the item urgent and, when
  its `not_before` is still ahead, sets it to now in the same update: a deferred item, a
  stage's included, is due at once, and the status says until when it was deferred. An
  item with no `not_before`, or one already past, keeps it (homelab#4112).
- `wake` brings a deferred item forward without making it urgent (homelab#4199): on an open
  item whose `not_before` is still ahead it sets it to now and leaves `urgent` as it is, so
  an urgent item stays urgent and one that is not stays not. The status says until when it
  was deferred. It is refused on an item with no `not_before` or one already past, and on a
  closed item. A wake of a stage's item does not carry urgency into what its run writes, as
  a bump would (an assess run writes its work item urgent when its own item is).
- `create_item` and `create_keyed_item` take `after`, and `create_item` takes `holds`
  ([Waiting](#waiting)). An item shows `after` and `waiting_on` when it has any, and `holds`
  when it is false. `done` and `answer` are refused on a waiting item. `reject`, and a
  `reply` that closes, answer with `also_closed`: the items the close took with it.
- A session's item is held by `human:<operator>`; the nightly holds its keyed items.
- Every create and verb logs `[BOARD] item=… kind=… verb=… actor=…`, with no item text.
  An item closed by a cascade gets a line of its own, with the verb `cascade`.
- The metrics are read from the database every 30 seconds: `factory_board_open_items` and
  `factory_board_oldest_open_item_created_timestamp_seconds` (by assignee, urgent,
  deferred, waiting), `factory_board_closed_items` (by assignee, resolution),
  `factory_board_issue_open_items` (by repo and issue: the operator's open items that hold
  that issue, deferred and waiting ones included; an issue with none has no series),
  `factory_board_issue_done_when` (by repo, issue, outcome, state and kind: for each issue
  whose last closed `assess` item closed in the last 7 days, that close's done-when rows
  counted by state and kind, under its outcome; `kind` is empty, so no label, on a row
  without one; an issue whose last close is older, or has no rows, has no series) and
  `factory_board_tool_calls_total`.
- The queue's metrics, from the same reading:
  - `factory_board_claimable_items` (by stage, urgent): what a run may be started on now,
    as the `claimable` view has it. Every stage of the order has both series, at 0 when
    its queue is empty; `merge` items are not in it.
  - `factory_board_oldest_claimable_item_timestamp_seconds` (by stage, urgent): since when
    the item longest in that queue could have been claimed, which is the latest of its
    creation, its `not_before`, the end of its last claim and the close of the last item
    it waited on. No series for an empty queue.
  - `factory_board_claims` (by stage, ending, reason): claims, ever. `ending` is `closed`,
    `released`, `expired`, or `running` for one that has not ended; `reason` is a
    release's reason and empty otherwise.
  - `factory_board_issues_at_fix_forward_limit`: issues a fourth `work` item would be
    refused on.
  - `factory_board_reconciler_pass_timestamp_seconds`: the reconciler's last `heartbeat`;
    0 until the first one.
  - `factory_board_paused`: 1 while a pause stands, else 0.
- The issue snapshot's metrics, from the same reading ([The issue snapshot](#the-issue-snapshot)):
  - `factory_board_issue_state` (by repo, issue, state): 1 for each open issue in the
    reconciler's snapshot, in its state; an issue not in it has no series.
  - `factory_board_issue_snapshot_age_seconds` (by repo): how long before the reading each
    repo's snapshot was received. A repo never reported has no series. A rule that reads
    `factory_board_issue_state` reads this with it: a repo's series say what is open only
    while its snapshot is fresh.
- The tick's status, from the same reading ([What the tick reports](#what-the-tick-reports)).
  Before the first `report_status` none of these has a series, and a window or a seat the
  last snapshot does not hold has none either. No run, item or tool name is a label.
  - `factory_board_tick_status_timestamp_seconds`: the time (`at`) of the last reported
    pass; `factory_board_tick_status_received_timestamp_seconds`: when the board received it.
    A rule on the tick's silence reads the first against the clock.
  - `factory_board_dispatch_decision` (by action, gate): 1 for what the dispatcher did on
    that pass and the gate that held it, `gate` empty when none did.
  - `factory_board_dispatch_gate_since_timestamp_seconds`: the board's `gate_since`, since
    which pass the gate (or none) has been the same.
  - `factory_board_usage_points` and `factory_board_usage_resets_timestamp_seconds` (by
    window, `w5` or `w7`): each usage window's points and its reset time, as the tick read
    them.
  - `factory_board_seat_busy` (by seat): 1 for each seat whose run was going on that pass;
    `factory_board_seat_last_event_age_seconds` (by seat): how long before the pass its
    run's last event was.

## Settings

| Variable | Meaning |
|---|---|
| `FACTORY_BOARD_DATABASE_URL` | The board's Postgres as `board_app`: what the server and the store connect with |
| `FACTORY_BOARD_MIGRATE_DATABASE_URL` | The same database as `board_owner`: what `migrate` connects with. The server does not need it |
| `FACTORY_BOARD_MIGRATIONS_DIR` | Where the migrations are. Defaults to `migrations/` beside the package; the image sets `/app/migrations` |
| `FACTORY_BOARD_TEST_DATABASE_URL` | Tests only: a superuser on a Postgres server the tests may make and drop databases on |
| `FACTORY_BOARD_BASE_URL` | The server's public URL, as claude.ai reaches it |
| `FACTORY_BOARD_OIDC_CONFIG_URL` | Pocket ID's discovery document |
| `FACTORY_BOARD_OIDC_CLIENT_ID`, `FACTORY_BOARD_OIDC_CLIENT_SECRET` | The board's client in Pocket ID: the login proxy's and the overview page's |
| `FACTORY_BOARD_JWT_SIGNING_KEY` | Signs the tokens the login proxy issues |
| `FACTORY_BOARD_STORAGE_KEY` | A Fernet key: the login proxy's rows are encrypted with it |
| `FACTORY_BOARD_OPERATOR_GROUP` | The Pocket ID group that is the operator tier. Defaults to `factory-operators` |
| `FACTORY_BOARD_ALLOWED_REDIRECTS` | Redirect URIs a client may register, comma-separated. Defaults to claude.ai's |
| `FACTORY_BOARD_ROUTE_HEADER` | The header the routes set to `private` or `public`, overwriting the client's |
| `FACTORY_BOARD_OPERATOR` | The operator's Pocket ID username. A session's item for the operator is held by `human:<operator>` |
| `FACTORY_BOARD_PORT`, `FACTORY_BOARD_METRICS_PORT`, `FACTORY_BOARD_HOOK_PORT` | The MCP's port (8000), the metrics' (9090) and the Alertmanager hook's (9091). The three must differ |
| `FACTORY_BOARD_SESSION_TOKEN_SHA256` | The SHA-256 of the interactive sessions' token. Unset, that token is off |
| `FACTORY_BOARD_NIGHTLY_TOKEN_SHA256` | The SHA-256 of the nightly's token. Unset, that token is off |
| `FACTORY_BOARD_RECONCILER_TOKEN_SHA256` | The SHA-256 of the reconciler's token. Unset, that token is off |
| `FACTORY_BOARD_DISPATCHER_TOKEN_SHA256` | The SHA-256 of the dispatcher's token. Unset, that token is off |
| `FACTORY_BOARD_GATEWAY_TOKEN_SHA256` | The SHA-256 of the tool gateway's token. Unset, that token is off and no run is taken |
| `FACTORY_BOARD_ALERTMANAGER_TOKEN_SHA256` | The SHA-256 of Alertmanager's token, for the hook only. Unset, the hook refuses every request. The eight hashes must differ, and none may be the hash of an empty token |
| `FACTORY_BOARD_TEST_OPERATOR_TOKEN_SHA256` | Test boards only: the SHA-256 of the test operator's token ([Callers](#callers)). Unset, that token is off. Refused at start-up unless `FACTORY_BOARD_OPERATOR` begins with `test-` |
| `FACTORY_BOARD_ALERT_STAGE` | The stage an alert-born item goes to: `assess` (the default) or `incident` ([The incident stage](#the-incident-stage)). Anything else is refused at start-up |
| `FACTORY_BOARD_REVISION` | The full commit SHA the image was built from, which `result_schemas` reports. The Dockerfile sets it from the build argument `FACTORY_BOARD_REVISION`; empty or unset, the board reports none. Anything but 40 lower-case hex characters is refused at start-up |
| `FACTORY_BOARD_SESSION_KEY` | The HMAC key of the overview page's cookies, at least 32 characters. Unset, every page path is 404 ([The overview page](#the-overview-page)) |
| `FACTORY_BOARD_LOBBY_URL` | The link to the lobby, an `https` URL such as a `matrix.to` link with its fragment and query. With it, a decision that has a ticket shows a "discuss" link and the line to send there ([What each page shows](#what-each-page-shows)). Unset, the pages have neither. Anything but an `https` URL is refused at start-up |
| `FACTORY_BOARD_MATRIX_URL` | Synapse's base URL, `http` or `https` ([Matrix](#matrix)) |
| `FACTORY_BOARD_MATRIX_USER_ID` | The bot's Matrix ID, `@factory:<server>` |
| `FACTORY_BOARD_MATRIX_TOKEN_FILE` | A file that holds the bot's application-service token, read for each request. While it is missing, empty or unreadable the board runs, logs an error at start-up and keeps the posts for later. The three Matrix settings are all set or none: a partial set, or a malformed URL or user ID, is refused at start-up. Unset, the board has no Matrix client |
| `FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS`, `FACTORY_BOARD_MATRIX_OPERATIONS_MAKER` | The Operations room, which every incident, every decision and every stop of the factory is then posted to, and where the operator answers a decision: its alias (`#<name>:<server>`) and the Matrix ID of the bot that must have made it ([Matrix](#matrix)). Both are set or neither, and only with the three above; anything else, or a malformed one, is refused at start-up. Unset, each alert group has a room of its own |

`python -m factory_board migrate` applies the pending migrations and exits. A command asks
only for the URL it needs, and fails by name when that one is missing.

### Matrix

`factory_board/matrix.py` acts in Matrix as the board's bot, `@factory`, an application
service's user (homelab#4066, the first part of homelab#4063). Every request sends the
service's token as the bearer and `user_id=<the bot's ID>` in the query: there is no login
and no device.

- `create_room(name, key, space)`: a private room (`private_chat`) with that name that invites
  the operator, with its key in the `m.room.create` event, and with an `m.space.parent` state
  event in its initial state when a Space is given. `create_space(name, key)` makes a Space the
  same way.
- `add_to_space(space, room)`: the `m.space.child` state event on the Space.
- `send(room, txn_id, text, notice, thread, event)`: a plain message, a `PUT` under the caller's
  transaction ID, so a retried send stays one message. It is an `m.text`, or an `m.notice` with
  `notice`, goes in the thread under the event `thread` when one is given, and carries `event` as
  its content's `id.prins.event`.
- `room_of(alias)` and `maker_of(room)`: the room an alias names, if any, and the account that
  made a room.
- `joined_rooms()`, `key_of(room)` and `ensure_invited(room)`: which rooms the bot is in, the
  key a room it made carries, and an invite for the operator where they have none.
- `whoami()`: the user ID Synapse takes the calls for.
- `end_of(room)` and `read_on(room, position, sender)`: the place after a room's newest event, and
  the first text message one account wrote after a place, with the place after that. Synapse is
  asked for that account's messages only. A message says what it was written to: the root of its
  thread (`about`), and the message it is a real reply to (`replied_to`), which is none when its
  client only filled one in for clients without threads (`is_falling_back`).
- `told_in(room, event)`: the `id.prins.event` of a message the bot itself sent.

The operator it invites is `@<FACTORY_BOARD_OPERATOR>:<the bot's server>`: Synapse takes a
user's localpart from the Pocket ID username, so there is no setting for it. The calls sit
behind the `Matrix` protocol, so a caller's tests can hand it a double. The caller owns the
httpx client the calls go through. Messages are read in the Operations room only, for
the operator's answers (below). A failure is a `MatrixError` with a short `code` (Synapse's error
code, `http-<status>`, `timeout`, `unreachable`, `bad-answer`, or `no-token` while the token file
holds none: no request is made then).

**The incident rooms' outbox** (homelab#4063; `migrations/0036_matrix_outbox.sql`,
`factory_board/rooms.py`). What the board has to say in Matrix is a row in `matrix_outbox`,
and a task beside the server delivers it, so Matrix being down, slow or refusing costs a post
a delay and nothing else. With the Matrix settings unset the task is not started.

- **A room per alert group**, under the group's key in `matrix_rooms`, in a private Space named
  `Incidents`, which is made with the first room. The board records a room's ID before it posts
  in it, and never deletes a room.
- **One post at a time.** `matrix_take` leases one row for two minutes and hands out none while
  a lease runs, so two processes never make one room twice, and a room's posts go in the order
  they were queued. A process that stops in a try leaves its post to the next once the lease has
  run out.
- **Retries.** A failed post is tried again after 30 seconds, then twice as long each time to 30
  minutes (or as long as Synapse asks, to the same 30 minutes), and is given up a day after it
  was queued. It holds back the later posts of its room only. When Synapse is out (no answer, a
  5xx, 429 or 401), or the token file holds no token, the pass ends, so at most one try goes out
  every five seconds.
- **A token that comes later** needs no restart: the file is read again for each request. A post
  that failed for want of one (`reason="no-token"`) goes out at its next try, 30 minutes away at
  most.
- **The operator who left a room** is invited to it again before a new page is posted there, and
  by no other post. They get no second invite while they are in the room or have one. An invite
  that fails is a line in the log (`verb=invite-failed`), and the page is posted all the same.
- **No second room.** Creating a room has no transaction ID, so each room carries its key: before
  the board makes one it looks through the rooms the bot is in and the board has no record of,
  and takes the one that has the key and that the bot itself made.
- **No second message**, as far as Synapse can tell: it remembers an application service's
  transaction IDs in memory, for at least half an hour. A send whose answer was lost, retried after
  Synapse restarted, is a second message.
- **A room Synapse no longer serves** (purged, or the bot was put out of it) is made again, once
  per post. A room that was only refused is found again by its key, as above.
- **In the database** no tier writes either table: the steps are functions that run as the owner
  and take `process:matrix` only, and the process tier has no grant on a post's text.
- **Metrics**, read from the database while Matrix is configured:
  `factory_board_matrix_outbox_pending{reason}` (unsent posts, by why the last try failed; empty
  before one did), `factory_board_matrix_outbox_oldest_pending_timestamp_seconds` (0 with none),
  `factory_board_matrix_outbox_sent` and `factory_board_matrix_outbox_failed{reason}` (given up).
- **To stop it**, unset the three settings (and the Operations room's two, which need them).
  Nothing else reads the tables.

**The Operations room** (homelab#4822, chunk 2 of homelab#4820;
`migrations/0058_operations_room.sql`). With `FACTORY_BOARD_MATRIX_OPERATIONS_ALIAS` and
`FACTORY_BOARD_MATRIX_OPERATIONS_MAKER` set, every post goes to the one room the alias names, a
thread per page, in place of a room per group. The outbox and its rules are the same: one post at a
time, a page's posts in order, the same transaction ID on a retry, given up after a day.

- **The board never makes this room**, and makes no other while the settings are there. It invites
  nobody to it. The rooms that exist are left alone, and get no more posts.
- **The room is looked up for each post**, and has to be right: the alias names a room, the board is
  in it, and the maker in the setting made it. Until then the posts wait under the retries above,
  one try a pass, and the metric's `reason` says why: `operations-room-missing`,
  `operations-room-not-joined` or `operations-room-wrong-maker`.
- **Where a post goes** follows from what it tells the room, `event_kind` in the outbox:

  | Kind | Posts | Where | Type |
  |---|---|---|---|
  | `incident-start` | The page | The main timeline | `m.text` |
  | `incident-close` | A claim that ended with the close of the page's item | The main timeline | `m.text` |
  | `incident-postmortem` | The postmortem's issue | The main timeline | `m.text` |
  | `incident-update` | A repeat, a folded firing, the resolve, a claim that was released or ran out, the report | The page's thread | `m.notice` |
  | `decision` | A decision the operator can act on, or the count of those open at the start | The main timeline | `m.text` |
  | `decision-closed` | The close of a decision that was posted | The decision's thread | `m.notice` |
  | `answer-result` | What became of an answer the operator gave in the room | The decision's thread | `m.notice` |
  | `answer-proposal` | An answer that a session proposes | The decision's thread | `m.notice` |
  | `pause` | A pause, with its reason | The main timeline | `m.text` |
  | `resume` | The lift of a pause | The main timeline | `m.text` |
  | `gate` | A usage gate, or a start limit that has held for 15 minutes | The main timeline | `m.text` |
  | `gate-open` | The first run after a posted gate | The gate's thread | `m.notice` |

- **Each message says what it tells**, for the daemon that reads the room: its content has
  `id.prins.event`, `{"kind": …, "item": …, "cause": …}`, with the kind above and the ID of the
  decision or of the page's item (the incident's, for a firing folded into it, its report, its
  postmortem and its pause). The count of decisions, the other posts about a stop and a refused
  answer to an ID that is no item's have no `item`. Only a `pause` has a `cause`: `tripwire` (the
  reconciler's), `incident` or `operator`. This is the contract of homelab#4820 (decision
  `8ztaucx9`). A post queued before 0058 is an `incident-update` with no `item`. A message to a
  group's own room has no such field.
- **The page's thread** hangs on the message the page became, which the outbox keeps once it is
  sent. A group that pages again after its item closed has a new page, and so a new thread. A folded
  firing goes in its incident's thread, and a resolve in the thread of the page the group's last
  firing was told under. When the page was never sent to this room (it was given up, or went to its
  group's room before the settings were there), what follows it goes to the main timeline, still as
  notices.
- **The settings are read when a post is sent**, not when it is queued: posts that wait when they
  are set go to the Operations room, and ones that wait when they are unset to their group's. A
  post about a decision or a stop has no other room: it waits for the settings, and is given up
  after a day.

**Decisions in the Operations room** (homelab#4901, chunk 3 of homelab#4820;
`migrations/0060_operations_decisions.sql`). While the Operations room's settings are there, each
pass of the sender, every five seconds, first queues what the room is owed about the decisions.
Without them no decision is posted.

- **A decision is posted once it can be acted on**: it is open, a person holds it, it is not
  deferred to a time ahead, and nothing it waits on is open. The post has its ID, the issue, PR or
  key it is about, its summary and its options by number, with the recommended one marked and the
  reason. It is posted once, and again only when the post was given up and the decision is still
  open. One that is deferred after its post is not posted again when it is due.
- **The decisions open at the start get no post of their own.** The first pass with the settings
  counts the ones that can be acted on, and one post gives their number (none when there are none).
  A count that was given up, because the room came days after the settings, is taken again.
- **When a posted decision closes, its thread says so**, whichever way it closed: the option with
  its note or the operator's own text for an answer, the cause for one the board or its writer
  took back, and the resolution alone for a reject or a reply, whose text stays on the board. A
  decision that was never posted closes without a word.
- **They share one place in the outbox**, the key `room:operations`, so they go out in order and a
  page never waits for one. When they can't be queued the log has an error, and the pass goes on
  with the posts there are.

**Answers from the Operations room** (homelab#4901; `factory_board/answers.py`,
`migrations/0063_operations_answers.sql`). The operator answers a decision in the room, and the board
records it with the `answer` verb, as the operator: the same rules and refusals as the tool, and no
model in between. A task of its own reads the room every five seconds, and is started only with the
room's settings. Without them no message is read.

| Written | Where | Records |
|---|---|---|
| `1` | A reply to the decision's post, or in its thread | Option 1 |
| `1, but …`, `1 but …` | The same | Option 1, with the rest as its note, from `but` on |
| `1: …` | The same | Option 1, with what follows the colon as its note. A space follows the colon, so `10:30` is no answer |
| `answer <id> …` | Anywhere in the room | Any of the forms above, for the decision with that ID |
| `answer <id> <text>` | Anywhere in the room | The text alone, as the operator's own answer |
| `yes` | A reply to a proposal's post | The [proposed answer](#matrix), as it was posted (below) |

- **Only the operator's account counts**, `@<FACTORY_BOARD_OPERATOR>:<the bot's server>`, and only in
  this room, once it is right as for a post. Whoever can sign in to Matrix as the operator can
  answer a decision.
- **Any other text is conversation**: nothing is recorded, and the board says nothing. So is an
  edit of a message, a notice, a file, and a number that is about no decision's post. No other verb
  is taken.
- **The board says what came of each answer**, as an `answer-result` in the decision's thread: the
  option with its note, or the text, as it is recorded; or why nothing was, and the decision is then
  still as it was. A decision with no post in the room is told of in the main timeline. The
  `decision-closed` notice follows, as after an answer given elsewhere.
- **Two refusals are the room's own.** An option that [asks for a fact](#items) can't be picked here,
  since the room has no form for the fact. And `answer <id> …` with a text that starts with a number
  but is no form of an option is refused, since a slip in the form would close the decision with
  the wrong answer.
- **A message is done with once.** `matrix_read` keeps how far the room is read, as Synapse's token
  and with no message, and moves past a message in the transaction that queues its `answer-result`.
  When the board stops between recording an answer and that, it comes to the message again, finds
  the decision answered so by the operator, and confirms it. What was written before the board first
  read the room is not read.
- **While Synapse is out or the room is not right** nothing is read, the log has one line with the
  reason (`verb=read-failed`), and the board tries again every 30 seconds. The answers are read then.

**Proposed answers in the Operations room** (homelab#4969, chunk 8 of homelab#4820;
`migrations/0064_operations_proposals.sql`). After discussing a decision, a session may draft its
answer with the tool `propose_answer`. It still can't answer, defer, reject or close one: the board
posts the draft, and only the operator gives the answer.

- **The tool** takes the decision's ID and an `option`, an `option` with a `note`, or a `text`. It is
  on the session tier only, and the database refuses a run, which shares the tier's role. It answers
  with the text it posts.
- **The post** is an `answer-proposal` in the decision's thread, a notice that says it is a proposal
  and holds the whole draft: the option's number and text with the note, or the text. It is posted
  once, under the decisions' key in the outbox. The item is as it was.
- **What can't be recorded as posted is refused** by the tool, with the reason, and nothing is
  posted: a decision that is closed, that waits on an open item or that the operator doesn't hold;
  one with no post in the room, so no thread (one from before the room, or whose post is still on its
  way); an option that [asks for a fact](#items); a text that starts with a number, as with
  `answer <id> …`; and a text or a note of more than 4,000 characters, or a post of more than 12,000.
  A draft is never cut. Without the Operations room's settings the tool refuses every proposal.
- **The only yes is the text `yes`**, in any case, from the operator's account, sent as a reply to the
  proposal's own post. In a thread that is a message the operator chose to reply to: one only typed in
  the thread is no reply, whatever its client names for clients without threads. A reaction, a `yes`
  anywhere else and any other text record nothing, and the board says nothing.
- **The board records what it posted**: `matrix_proposals` keeps the option and note, or the text,
  beside the post, and a `yes` records that with the `answer` verb, as the operator. The `answer-result`
  in the thread repeats it.
- **A newer proposal replaces the older one** for the same decision, once it is queued. One that was
  given up, and so never seen, replaces none. A `yes` to a replaced proposal is refused in the thread
  with the reason, and so is one once the decision is closed, whatever closed it.
- **A `yes` is acted on once.** `matrix_proposals` keeps which message it was, so the same one seen
  again after a restart is confirmed and a second one is refused. While the board has sent a proposal
  and does not know yet which message it became, a `yes` that may be to it waits, and so does what
  was written after it. One to a proposal's post that the board never got to know of is refused.
- **The risk** is that the agent reads what others wrote, so a proposal can be steered. The operator
  sees the whole text before it counts.

**The factory's stops in the Operations room** (homelab#4902, chunk 4 of homelab#4820;
`migrations/0061_operations_stops.sql`). Triggers queue them, each in the transaction of what it
tells, and only while the Operations room's settings are there: the store then sets
`board.operations` to `on`.

- **A pause** is posted with its reason and whose it is: the operator's, the reconciler's or an
  incident's, which also names its item and the merge it blames. A pause by the operator or the
  reconciler over an incident's is a pause of its own. An incident that joins one is not posted.
- **The resume** is posted when the pause is lifted, by the operator or by the reconciler's checks.
- **A usage gate** (`usage-share`, `own-share`, `usage-backoff`) is posted on the first pass it
  holds, with the points and the reset time of each usage window that has one: the status does not
  say which window closed the gate. The three are one stretch, posted once.
- **The start limit** (`start-limit`) is posted once it has held for 15 minutes without a break, by
  `gate_since`. It is a stretch of its own. No other gate is posted, and a tick that has stopped
  can't be seen here.
- **A stretch ends when a run starts**, which is a claim of any stage: a pass that reports another
  gate or none does not end it, since a busy seat can hide the gate. The thread of its post then
  says which run it was. A stretch whose post was given up counts as not posted.
- **They go under the decisions' key**, `room:operations`, in order with them. One that can't be
  queued is a warning in the database's log, and never costs the pause, the report or the claim it
  tells of.
- A post holds the board's own text, IDs and names, and a pause's reason.

**What is posted** (`migrations/0037_incident_room_posts.sql`, `migrations/0052_incident_report.sql`
for the report and `migrations/0053_incident_postmortem.sql` for the postmortem's issue), each queued in the transaction of
what it reports, and only while Matrix is configured: the store then sets `board.matrix` to `on`
beside `board.actor`. The rooms are those without the Operations room's settings.

| Post | When | Room |
|---|---|---|
| The page | The hook writes an alert-born item | The group's, made with this post |
| A repeat | The group fires again while its item is open | The group's |
| A folded firing | The group fires again, folded into an open incident | That incident's |
| The resolve | The group resolves, however long ago its item closed; one for each time it fired | Where its last firing was posted |
| A run's close | A claim on the page's item ends: closed, released or expired | The group's, if it has one |
| The report | A run closes the page's `incident` item at `P0` or `P1`, or with data at risk ([The incident stage](#the-incident-stage)); after the post of that close | The group's, if it has one |
| The postmortem's issue | A run closes the `postmortem` item of the page's incident ([The postmortem stage](#the-postmortem-stage)) | The group's, if it has one |

- The hook queues the first four with `matrix_post(key, kind)`, which takes `process:alertmanager`
  only and reads the group from its item. A group that fires again after its item closed gets a
  new page in the room it has.
- A trigger on `claims` queues a run's close, with the run's outcome (and an incident's severity) or
  the release's reason, and the items the run wrote, each with its kind and the issue or PR it is
  about.
- The trigger that writes the report's item queues its post: the severity, whether data was at
  risk, the outcome, the item's ID and the items the run wrote, each with its kind.
- A trigger on the close of a `postmortem` item queues its post: the incident item's ID and the
  link of the issue. Like a run's close and the report, it is no notification of the group's, so
  a later resolve goes where it would have gone without it.
- A post is the board's own text, and points at the evidence: the group's `alertname`,
  `namespace` and `severity`, IDs and those names. It never holds a run's summary, a note, an
  annotation or a reply.
- A post that can't be queued is left out, with an error in the log (the hook) or a warning in
  the database's (a run's close, the report, the postmortem's issue). It never costs a page its
  item, a run its close or its result, or the operator the report's item.

## Development

The recipes run in the image's `dev` stage with podman, so they use the Python the image
ships, and the tests get a throwaway Postgres 17.

```
just lint           # ruff check and ruff format --check
just typecheck      # pyright, strict
just test           # pytest against a throwaway Postgres
just build          # the production image
just migrate-check  # the image's migrations on a fresh database, as board_owner, twice
just check          # all of the above
```

The tests need a real Postgres and fail without one; nothing is skipped or faked. To run them
outside `just`, point `FACTORY_BOARD_TEST_DATABASE_URL` at a superuser on a Postgres server that
holds nothing else and run `pytest`.

The fixtures (`tests/conftest.py`) use that superuser for three things only: to run
`dev/roles.sql` (it creates the roles), to make and drop databases, each owned by
`board_owner`, and to turn the server's `fsync` off while the tests run (`ALTER SYSTEM`, reset
at the end; a run that is killed leaves it off). The code under test never connects with it:
the migrations run as `board_owner` and the store as `board_app`, with the URLs the fixtures
derive from the one variable and the passwords in `dev/roles.sql`.

- **The tests run in parallel**, in one process per CPU (pytest-xdist, `-n auto` in
  `pyproject.toml`). `just test -n 0` runs them in one.
- **Every test has a database of its own**, dropped after it. Each process applies the shipped
  migrations once, to a template, and a test that asks for `migrated` (or for a fixture that
  does, such as `store`) gets a copy of it. Any other test gets an empty database, and the tests
  of the migrations apply them to that. So a new migration costs each process one run of it, and
  not each test.
- **The server is shared**, the roles above all: a test that changes a role asks for
  `roles_alone`, which keeps the other processes' tests off the server meanwhile, and one that
  reads a view of the whole server (`pg_locks`) keeps to its own database.

Tests and fixtures use made-up issue numbers, repos, commands and names. Nothing in this repo
comes from a real tracker or a real cluster; keep it that way.

## CI

`.github/workflows/ci.yml` runs ruff, pyright and the tests (against a Postgres service) in the
image's `dev` stage, so the `FROM` lines of the `Dockerfile` set their Python too. It also
builds the image, creates the roles on a fresh database with `dev/roles.sql` and applies the
image's migrations to it as `board_owner`, twice. A push to `main` also pushes
the image to `ghcr.io/sometimeskind/factory-board` (`latest` and `sha-<short>`) and attests
the pushed digest's provenance (`gh attestation verify`, homelab#3152).
