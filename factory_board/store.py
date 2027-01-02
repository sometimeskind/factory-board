"""The store: the items and their replies, read and written as the caller's tier.

Every method takes the caller and runs in one transaction that starts with
`SET LOCAL ROLE <tier>` and `set_config('board.actor', <identity>, true)`. The pool's
login (board_app) has no rights on these tables, so nothing here works outside such a
transaction, and both settings end with it: the next caller on the same pooled connection
starts with neither.

Who may change which row is decided by the policies in migrations/0003_access.sql, not
here. Postgres refuses such an UPDATE silently (no row changes, no error), so every write
checks that a row came back and raises a typed error if none did.

These are primitives. Which verb closes what, which fields a kind carries and who may
call what are the layers above.

The store believes its caller. The server must build the `Caller` from the authenticated
token, and take `created_by`, `created_run` and `operator_typed` from the token too, never
from a tool's input: the policies bind what is written to board.actor, and board.actor is
whatever the server sets.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, LiteralString
from uuid import UUID

import psycopg
from psycopg import errors, sql
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

# No 0, 1, i, l or o: an ID is read aloud and typed on a phone.
ID_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
ID_LENGTH = 8

PR_KINDS = ("pr-approve", "pr-merge")

# The SQLSTATE the items_closed_is_final trigger raises.
_CLOSED_SQLSTATE = "BRD01"
# And the items_waiting_is_not_done trigger's.
_WAITING_SQLSTATE = "BRD02"

# And what claim_item and release_claim raise for an item that can't be claimed or released.
_NOT_CLAIMABLE_SQLSTATE = "BRD03"

# And what the fix-forward trigger raises for a fourth `work` item on an issue.
_FIX_FORWARD_SQLSTATE = "BRD04"

# And what claim_item raises while the factory is paused.
_PAUSED_SQLSTATE = "BRD05"

# And what request_run and record_run raise for an item that can't run, or a run that is
# not the gateway's to record (migrations/0021_item_runs.sql).
_NOT_RUNNABLE_SQLSTATE = "BRD06"

# And what close_for_fact raises for an item it may not close for the cause given
# (migrations/0022_closes_on.sql), and supersede_decision for one it may not supersede for the
# cause given (migrations/0039_supersede_reconciler_decisions.sql).
_NOT_CLOSABLE_SQLSTATE = "BRD07"

# How many gateway runs take_runs hands out at once, at most.
MAX_TAKE_RUNS = 50

# How many items one item may wait on.
MAX_AFTER = 10

# Whose items can't be marked as next (the CHECK of migrations/0065_queue_next.sql): they are in
# no queue of a run's, or they come first as they are.
UNMARKED_ASSIGNEES = frozenset({"operator", "merge", "incident", "approver"})

# The one caller of the factory's history (homelab#3677): the tool gateway, which serves it
# to assess runs under the identity their gateway token proves (homelab#3540).
HISTORY_READER = "process:gateway"
# The longest window the history is read over, and how many claims and how many closed
# items one read returns at most: the newest.
MAX_HISTORY_DAYS = 30
MAX_HISTORY_ROWS = 100

# An item as the store reads it: its row, the items it is after, and the ones of those
# that are still open. Waiting is derived here and stored nowhere; a closed item waits on
# nothing.
_ITEM = sql.SQL(
    """
    items.*,
    ARRAY(
        SELECT a.after_id FROM item_after AS a WHERE a.item_id = items.id
    ) AS after,
    ARRAY(
        SELECT a.after_id
        FROM item_after AS a JOIN items AS before ON before.id = a.after_id
        WHERE a.item_id = items.id AND items.closed_at IS NULL AND before.closed_at IS NULL
    ) AS waiting_on,
    (SELECT to_jsonb(r) FROM item_runs AS r WHERE r.item_id = items.id) AS gateway_run
    """
)

_HEAD_SHA_RE = re.compile(r"^[0-9a-f]{40}$")

# A fresh ID collides about once in 10^11 items, and a conflicting item can close between
# the insert and the look for it. Either way one more try settles it.
_CREATE_ATTEMPTS = 5

type Connection = psycopg.AsyncConnection[tuple[Any, ...]]
type Pool = AsyncConnectionPool[Connection]


class Tier(StrEnum):
    """A tier is a Postgres role; the value is the role's name."""

    OPERATOR = "board_operator"
    AGENT = "board_agent"
    PROCESS = "board_process"


_TIER_PREFIXES: dict[Tier, tuple[str, ...]] = {
    Tier.OPERATOR: ("human:",),
    Tier.AGENT: ("session:", "run:"),
    Tier.PROCESS: ("process:",),
}


class Resolution(StrEnum):
    DONE = "done"
    ANSWERED = "answered"
    REPLIED = "replied"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class StoreError(Exception):
    """The store could not do what was asked."""


class ItemNotFound(StoreError):
    """There is no item with this ID."""


class ItemClosed(StoreError):
    """The item is closed. A closed item is never changed again."""


class NotPermitted(StoreError):
    """The caller's tier may not do this."""


class NotClaimHolder(NotPermitted):
    """The item is held by someone else, and the caller's tier may not change it."""


class InvalidItem(StoreError):
    """The database refused a value: a bad ID, assignee, kind, identity or the like."""


class NotDeferred(StoreError):
    """The item is not deferred to a time ahead, so there is nothing to wake."""


class MarkRefused(StoreError):
    """The item can't be marked as the next of its stage's queue, or has no mark to take away."""


class ItemWaiting(StoreError):
    """The item waits on an open item, and so can't be closed as done or answered."""


class NotClaimable(StoreError):
    """The item can't be claimed for a run, or its claim can't be released."""


class Paused(StoreError):
    """The factory is paused, and the item is not one that is claimed all the same."""


class NotRunnable(StoreError):
    """The gateway can't run this item, or the run is not the caller's to record."""


class NotClosable(StoreError):
    """The item is not one the reconciler may close for this fact: no person holds it, it
    declared no fact, or its fact does not close on the cause given. Or the cause does not
    supersede it: it is no decision of the reconciler's, or its key takes other causes."""


class FixForwardLimit(StoreError):
    """Assess has written three `work` items for the issue since the operator last acted on
    it. The board refuses a fourth: assess writes a `decision` item instead."""


class UnknownRun(StoreError):
    """No claim was made for this run, so it has nothing to write a record onto."""


class RecordConflict(StoreError):
    """The run's claim holds a record already, and it is not the one sent."""


class GrantConflict(StoreError):
    """The send does not fit the grant as the board holds it: its facts, its end, its undo and
    an `undone` outcome stay as they are, and an outcome needs an undo."""


class UnknownGrant(StoreError):
    """The gateway sent no grant with this ID, so there is nothing to revoke."""


class NoLiveAssessClaim(NotPermitted):
    """The run the history is asked for holds no live assess claim."""


@dataclass(frozen=True)
class Caller:
    """Who is asking: the tier their token carries, and their identity."""

    tier: Tier
    identity: str

    def __post_init__(self) -> None:
        prefixes = _TIER_PREFIXES[self.tier]
        if not self.identity.startswith(prefixes):
            raise ValueError(
                f"a {self.tier.name.lower()} caller's identity starts with "
                f"{' or '.join(prefixes)}, not {self.identity!r}"
            )


@dataclass(frozen=True)
class Subject:
    """What an item is about. An alert or a finding has no repo."""

    type: str
    ref: str
    repo: str | None = None


@dataclass(frozen=True)
class NewItem:
    """What a creator supplies. The ID, the creator and the times are the store's."""

    assignee: str
    kind: str
    subject: Subject | None = None
    key: str | None = None
    fields: dict[str, Any] = field(default_factory=dict[str, Any])
    machine: str | None = None
    claimed_by: str | None = None
    not_before: datetime | None = None
    urgent: bool = False
    reasons: tuple[str, ...] = ()
    input_hash: str | None = None
    created_run: str | None = None
    operator_typed: bool = False
    # The items this one waits on. Set here and never changed.
    after: tuple[str, ...] = ()
    # Whether an operator's item holds its issue. Only an item on an issue can say no, and an
    # incident run's decision, session or step under a key of its page's (migrations/0030, 0059).
    holds: bool = True
    # The fact that closes an item a person holds, as the reconciler sees it on GitHub
    # (migrations/0022_closes_on.sql). Set here and never changed.
    closes_on: dict[str, Any] | None = None


@dataclass(frozen=True)
class GatewayRun:
    """A `kubectl` item's run by the gateway (migrations/0021_item_runs.sql): asked for by
    the operator, taken by the gateway, recorded. An item has one at most, ever."""

    requested_at: datetime
    requested_by: str
    handed_at: datetime | None = None
    handed_to: str | None = None
    finished_at: datetime | None = None
    exit_status: int | None = None
    output: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        """`requested`, `running` (taken, not recorded), `succeeded` or `failed`."""
        if self.handed_at is None:
            return "requested"
        if self.finished_at is None:
            return "running"
        return "succeeded" if self.exit_status == 0 else "failed"


@dataclass(frozen=True)
class TakenRun:
    """A run the gateway took: the item and its fields, which the gateway checks itself."""

    item_id: str
    fields: dict[str, Any]
    requested_at: datetime
    requested_by: str


@dataclass(frozen=True)
class Item:
    id: str
    assignee: str
    subject: Subject | None
    kind: str
    fields: dict[str, Any]
    machine: str | None
    claimed_by: str | None
    claim_expires: datetime | None
    not_before: datetime | None
    urgent: bool
    key: str | None
    result: dict[str, Any] | None
    closed_at: datetime | None
    resolution: Resolution | None
    expiries: int
    releases: int
    reasons: tuple[str, ...]
    # On an `assess` item a run holds: the wakes that arrived meanwhile. The board moves
    # them to the next `assess` item when this one closes, or to `reasons` when it is
    # released or its claim runs out.
    pending_reasons: tuple[str, ...]
    # True when one of those wakes was urgent: the item the reasons move to becomes urgent.
    pending_urgent: bool
    input_hash: str | None
    head_sha_moves: tuple[dict[str, Any], ...]
    created_by: str
    created_run: str | None
    operator_typed: bool
    created_at: datetime
    holds: bool
    # Every item this one is after, and the ones of them that are still open. Both sorted.
    after: tuple[str, ...]
    waiting_on: tuple[str, ...]
    # On an `assess` or `incident` item about an alert that a run held: when its group
    # resolved (migrations/0019_alert_hook.sql, 0028). None otherwise.
    alert_resolved_at: datetime | None = None
    # On an `assess` or `incident` item about an alert: the factory merges and the operator's
    # applies the reconciler matched to it, one per PR (migrations/0023_alert_leads.sql,
    # 0028). Empty otherwise.
    alert_leads: tuple[dict[str, Any], ...] = ()
    # On an `incident` item: its timeline, oldest first, each entry `{"at", "by", "kind",
    # "text"}` (migrations/0029_incident_timeline.sql). Empty on every other item.
    timeline: tuple[dict[str, Any], ...] = ()
    # On a `kubectl` item the operator ran with the gateway: the run. None otherwise.
    gateway_run: GatewayRun | None = None
    # The fact the item closes on, for the reconciler's close_for_fact. None for most.
    closes_on: dict[str, Any] | None = None
    # Who closed it, as the board saw the caller (migrations/0026). None while it is open,
    # and on an item closed before the board kept it.
    closed_by: str | None = None
    # When the operator marked it as the next of its stage's queue (migrations/0065_queue_next.sql).
    # None while it is not marked.
    next_at: datetime | None = None

    @property
    def is_open(self) -> bool:
        return self.closed_at is None


@dataclass(frozen=True)
class Created:
    """The outcome of a create: the new item, or the open item that was already there."""

    item: Item
    existing: bool


@dataclass(frozen=True)
class Claimable:
    """An item a run may be started on, and its place in the order (1 is first)."""

    item: Item
    rank: int


@dataclass(frozen=True)
class Refusal:
    """A request of a run that the tool gateway refused (migrations/0041_gateway_refusals.sql):
    what the run asked for, on what, and the reason it gave."""

    run: str
    capability: str
    target: str | None
    reason: str
    refused_at: datetime


@dataclass(frozen=True)
class NewGrant:
    """A grant as the tool gateway sends it. `ended` says why it ended, once it has; `undo`
    what undoing its change puts back and `outcome` what became of the change (`undone` or
    `kept`), each None when the send does not say."""

    id: str
    run: str
    capability: str
    target: str
    justification: str
    granted_by: str
    expires_at: datetime
    ended: str | None = None
    undo: str | None = None
    outcome: str | None = None


@dataclass(frozen=True)
class Grant:
    """The board's copy of a grant (migrations/0042_gateway_grants.sql). `state` is derived
    when it is read: `revoked` once the operator or the gateway took it away, else why the
    gateway says it ended, else `expired` past its expiry, else `live`."""

    id: str
    run: str
    capability: str
    target: str
    justification: str
    granted_by: str
    expires_at: datetime
    recorded_at: datetime
    state: str
    # What the gateway said, and what the operator did: a grant may have both.
    ended: str | None
    ended_at: datetime | None
    revoked_by: str | None
    revoked_at: datetime | None
    # What undoing its change puts back, and what became of the change: `undone` or `kept`
    # (migrations/0045_gateway_grant_undo.sql). Apart from `state`: a grant ends, and its
    # change stands until it is undone.
    undo: str | None
    outcome: str | None


@dataclass(frozen=True)
class Claim:
    """One claim of an item for a run. `ending` is None while it runs."""

    run: str
    item_id: str
    # The item's kind, which is the run's stage, and whether the item is urgent.
    stage: str
    urgent: bool
    claimed_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    ending: str | None
    reason: str | None
    decision_id: str | None
    # The seat the run took, a city (`lisbon`), and its type, `normal` or `urgent`. Both
    # None on a claim made before claims carried a seat.
    seat: str | None
    seat_type: str | None
    # The run's requests the tool gateway refused, oldest first.
    refusals: tuple[Refusal, ...] = ()
    # What the tool gateway granted the run, oldest first.
    grants: tuple[Grant, ...] = ()


@dataclass(frozen=True)
class PastClaim:
    """A claim with its item, for what the factory did over the last hours. `ended_at` is None
    while it runs."""

    item: Item
    claimed_at: datetime
    expires_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True)
class Claimed:
    """The outcome of a claim. `token` is the run's token, returned here and stored nowhere;
    it is None when the item was a stale `work` item, which the claim closed instead.
    `gateway_token` is the run's token for the tool gateway (homelab#3991), minted with it
    and None with it: the board refuses it, and the gateway refuses `token`."""

    item: Item
    token: str | None
    gateway_token: str | None = None

    @property
    def stale(self) -> bool:
        return self.token is None


@dataclass(frozen=True)
class Expired:
    """A claim that ran out, and the decision item written for it, if one was."""

    item_id: str
    run: str
    decision_id: str | None


@dataclass(frozen=True)
class RunToken:
    """Whose token this is: the run, its item and its stage."""

    run: str
    item_id: str
    stage: str


@dataclass(frozen=True)
class GatewayToken:
    """What the board tells the tool gateway about a token it was handed (homelab#3991).
    `audience` is `gateway` for a run's gateway token, with the run, its item, its stage and
    whether the claim still runs; `board` for a run's board token, with nothing else."""

    audience: str
    run: str | None
    item_id: str | None
    stage: str | None
    claimed: bool | None


@dataclass(frozen=True)
class Reply:
    id: UUID
    item_id: str
    author: str
    created_at: datetime
    body: str


@dataclass(frozen=True)
class OpenCount:
    assignee: str
    urgent: bool
    deferred: bool
    waiting: bool
    count: int
    # When the oldest of them was created, in seconds since the epoch.
    oldest_created: float


@dataclass(frozen=True)
class ClosedCount:
    assignee: str
    resolution: str
    count: int


@dataclass(frozen=True)
class IssueCount:
    """The operator's open items on one issue that hold it, deferred and waiting ones included."""

    repo: str
    issue: str
    count: int


@dataclass(frozen=True)
class QueueCount:
    """The items of one stage that a run may be started on now."""

    stage: str
    urgent: bool
    count: int
    # Since when the one longest in the queue could have been claimed, in seconds since the
    # epoch: the latest of its creation, its `not_before`, the end of its last claim and
    # the close of the last item it waited on.
    oldest_since: float


@dataclass(frozen=True)
class ClaimCount:
    """Claims, ever, by the item's stage and how they ended. `ending` is `running` for a
    claim that has not ended; `reason` is the release's, and empty otherwise."""

    stage: str
    ending: str
    reason: str
    count: int


@dataclass(frozen=True)
class IssueStateRow:
    """An issue in the reconciler's snapshot and its state, for the gauge."""

    repo: str
    issue: str
    state: str


@dataclass(frozen=True)
class SnapshotAge:
    """How long ago a repo's issue snapshot was received, in seconds."""

    repo: str
    age_seconds: float


@dataclass(frozen=True)
class DoneWhenCount:
    """The done-when rows of an issue's last assess close, of one state and kind, with the
    close's outcome. `kind` is empty on a row that has none."""

    repo: str
    issue: str
    outcome: str
    state: str
    kind: str
    count: int


# How long after its last assess close an issue's done-when rows stay in the stats.
DONE_WHEN_DAYS = 7


@dataclass(frozen=True)
class Stats:
    open: tuple[OpenCount, ...]
    closed: tuple[ClosedCount, ...]
    issues: tuple[IssueCount, ...]
    queue: tuple[QueueCount, ...]
    claims: tuple[ClaimCount, ...]
    # How many issues are at the fix-forward limit: a fourth `work` item would be refused.
    at_fix_forward_limit: int
    # When the reconciler last recorded a pass, in seconds since the epoch; None before the
    # first.
    reconciler_pass: float | None
    # Whether the factory is paused.
    paused: bool
    # Each issue in the reconciler's snapshot with its state, and each repo's snapshot age
    # (migrations/0033_issue_snapshot.sql).
    issue_states: tuple[IssueStateRow, ...] = ()
    snapshot_ages: tuple[SnapshotAge, ...] = ()
    # The tick's last status (migrations/0025), or None before its first report.
    tick: TickSnapshot | None = None
    # Each issue's last assess close of the last DONE_WHEN_DAYS days, its done-when rows
    # counted by state and kind (homelab#3783).
    done_when: tuple[DoneWhenCount, ...] = ()


@dataclass(frozen=True)
class Pause:
    """The pause that stands: since when, who set it and why; and, for one an incident run set
    (migrations/0048_incident_pause.sql), its incidents, each with the merge it blames. The
    operator's and the reconciler's have none."""

    paused_at: datetime
    paused_by: str
    reason: str
    # In the order they were added: `incident` (the item), `repo`, `number`, `by`, `at`.
    incidents: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class LetThrough:
    """What the pause that stands lets through: the IDs of the open items, whether or not a
    run may be started on them now, and the PRs of its incidents' fix, each as its repo and
    number, in order. The operator's and the reconciler's pause has none of the PRs."""

    items: frozenset[str]
    prs: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class TickSnapshot:
    """The tick's last status, as the board keeps it (migrations/0025): the snapshot it
    sent, the time of its pass, its gate, since which pass the gate holds, and when the
    board received it."""

    snapshot: dict[str, Any]
    pass_at: datetime
    gate: str | None
    gate_since: datetime
    received_at: datetime


@dataclass(frozen=True)
class NewRunRecord:
    """A collected run's record, as the tick sends it."""

    run: str
    outcome: str
    minutes: float
    cost_usd: float | None = None
    w5_start: float | None = None
    w5_end: float | None = None
    w7_start: float | None = None
    w7_end: float | None = None
    model: str | None = None
    # Since migrations/0026: how the harness said the run ended, the run's gate calls and
    # egress checks counted by name, and the capabilities it wanted, as JSON.
    harness_end: str | None = None
    grafana: dict[str, int] | None = None
    egress: dict[str, int] | None = None
    wanted: list[dict[str, Any]] | None = None
    # Since migrations/0056: the rest of the variant beside `model`.
    effort: str | None = None
    harness: str | None = None
    role_sha: str | None = None


@dataclass(frozen=True)
class RecordedRun:
    """A run's record with its claim: the item, its stage, the seat, and when the run was
    claimed and the record received."""

    record: NewRunRecord
    item_id: str
    stage: str
    seat: str | None
    claimed_at: datetime
    recorded_at: datetime


@dataclass(frozen=True)
class RunCount:
    """The recorded runs of one stage that ended with one outcome on one model, added up."""

    stage: str
    outcome: str
    # None for the runs whose record names no model.
    model: str | None
    runs: int
    minutes: float
    cost_usd: float
    # How many of them have no cost, and so are not in `cost_usd`.
    uncosted: int
    # How far the weekly window rose while each ran, added up. A run over which the window
    # was reset, or with a reading missing, adds nothing.
    w7_points: float


_RUN_RECORD_COLUMNS = (
    "run",
    "outcome",
    "minutes",
    "cost_usd",
    "w5_start",
    "w5_end",
    "w7_start",
    "w7_end",
    "model",
    "harness_end",
    "grafana",
    "egress",
    "wanted",
    "effort",
    "harness",
    "role_sha",
)
# The record's columns that hold JSON.
_RUN_RECORD_JSON = frozenset({"grafana", "egress", "wanted"})

_RECORDED_RUN = sql.SQL(
    """
    SELECT {}, c.item_id, i.kind AS stage, c.seat, c.claimed_at, r.recorded_at
    FROM run_records AS r
    JOIN claims AS c ON c.run = r.run
    JOIN items AS i ON i.id = c.item_id
    """
).format(sql.SQL(", ").join(sql.Identifier("r", column) for column in _RUN_RECORD_COLUMNS))


@dataclass(frozen=True)
class HistoryQuery:
    """What the factory's history is read for: a window of at most MAX_HISTORY_DAYS, and
    the filters. `stage` narrows the claims to that stage's runs, `kind` the closed items to
    that kind; `repo`, `issue` and `pr` narrow both, and an issue or a PR needs its repo."""

    since: datetime
    until: datetime
    repo: str | None = None
    issue: int | None = None
    pr: int | None = None
    stage: str | None = None
    kind: str | None = None


@dataclass(frozen=True)
class HistoryClaim:
    """A claim in the history: the claim, its item's subject, and its run's record with
    when the board received it, or None for a run the tick has not reported."""

    claim: Claim
    subject: Subject | None
    record: NewRunRecord | None
    recorded_at: datetime | None


@dataclass(frozen=True)
class History:
    """The factory's history over a window, newest first. `more` says that a list was cut
    at the cap and older rows were left out."""

    claims: tuple[HistoryClaim, ...]
    claims_more: bool
    items: tuple[Item, ...]
    items_more: bool


@dataclass(frozen=True)
class SnapshotOrderLine:
    """A line of a parent issue's Order list (migrations/0062_snapshot_order_list.sql), a chunk
    of its plan. `sub_issue` is its sub-issue's number in the parent's repo, or None while none
    is filed. The column's JSON has these names."""

    number: int
    text: str
    sub_issue: int | None
    struck: bool
    closed: bool


@dataclass(frozen=True)
class NewSnapshotIssue:
    """An open issue as the reconciler reports it (migrations/0033_issue_snapshot.sql): its
    state is the reconciler's, and `parent` is its parent issue's number in the same repo.
    `outside_sub_issues` is how many of its open sub-issues are in repos the snapshot does not
    cover (migrations/0057_snapshot_outside_sub_issues.sql), and `order_list` its Order list, in
    the list's order, empty when it has none."""

    repo: str
    number: int
    title: str
    created_at: datetime
    state: str
    reason: str
    labels: tuple[str, ...] = ()
    parent: int | None = None
    outside_sub_issues: int = 0
    order_list: tuple[SnapshotOrderLine, ...] = ()


@dataclass(frozen=True)
class SnapshotIssue(NewSnapshotIssue):
    """An issue in the snapshot as the page reads it, with its parent's open sub-issues
    under it, oldest first."""

    sub_issues: tuple[SnapshotIssue, ...] = ()


@dataclass(frozen=True)
class SnapshotRepo:
    """A repo the snapshot covers, and when the board received its issues."""

    repo: str
    received_at: datetime


@dataclass(frozen=True)
class IssueSnapshot:
    """The reconciler's issue snapshot: the repos it covers, each with when it was received,
    and their open issues, oldest first, each parent's sub-issues under it."""

    repos: tuple[SnapshotRepo, ...]
    issues: tuple[SnapshotIssue, ...]


@dataclass(frozen=True)
class RoomPost:
    """A post the Matrix sender took from the outbox, and the room it goes to
    (migrations/0036_matrix_outbox.sql). `room_id` is None until there is one."""

    id: int
    attempt: int
    room_key: str
    room_name: str
    room_id: str | None
    txn_id: str
    body: str
    # What it tells of, such as `page`, `decision` or `pause` (the outbox's CHECK lists them).
    kind: str
    # The keys whose room was made again for this post.
    remade: tuple[str, ...] = ()


@dataclass(frozen=True)
class TakenYes:
    """What a `yes` to a proposed answer is worth (migrations/0064_operations_proposals.sql says
    what each `state` means), with what was posted: an option, with its note, or a text. Neither
    when the board does not know the post."""

    state: str
    option: int | None
    note: str | None
    text: str | None


@dataclass(frozen=True)
class OutboxStats:
    """The Matrix outbox in counts: the unsent posts by why their last try failed (empty for
    none), and the ones given up by the same."""

    pending: tuple[tuple[str, int], ...]
    sent: int
    failed: tuple[tuple[str, int], ...]
    # When the oldest unsent post was queued, in seconds since the epoch; None with none.
    oldest_pending: float | None


def _nest(issues: list[SnapshotIssue]) -> tuple[SnapshotIssue, ...]:
    """`issues`, oldest first, with each one's open sub-issues under it, oldest first too.
    An issue whose parent is not in the snapshot (closed, or in another repo) stands alone,
    and so does each of a loop of parents, which GitHub does not allow, so none is lost."""
    present = {(issue.repo, issue.number) for issue in issues}
    children: dict[tuple[str, int], list[SnapshotIssue]] = {}
    roots: list[SnapshotIssue] = []
    for issue in issues:
        parent = (issue.repo, issue.parent) if issue.parent is not None else None
        if parent is not None and parent in present:
            children.setdefault(parent, []).append(issue)
        else:
            roots.append(issue)
    placed: set[tuple[str, int]] = set()

    def under(issue: SnapshotIssue) -> SnapshotIssue:
        key = (issue.repo, issue.number)
        placed.add(key)
        subs: list[SnapshotIssue] = []
        for child in children.get(key, []):
            if (child.repo, child.number) not in placed:
                subs.append(under(child))
        return replace(issue, sub_issues=tuple(subs))

    tree = [under(issue) for issue in roots]
    tree += [under(issue) for issue in issues if (issue.repo, issue.number) not in placed]
    return tuple(sorted(tree, key=lambda issue: (issue.created_at, issue.repo, issue.number)))


def _about(table: str) -> sql.Composed:
    """The history's repo, issue and PR filters on the items row `table`. An item is about
    an issue when the issue is its subject, its ticket, or one a deploy-check lists; about a
    PR when the PR is its subject."""
    return sql.SQL(
        """
        (%(repo)s::text IS NULL
            OR {t}.subject_repo = %(repo)s::text
            OR {t}.fields #>> '{{ticket,repo}}' = %(repo)s::text)
        AND (%(issue)s::text IS NULL
            OR ({t}.subject_type = 'issue' AND {t}.subject_repo = %(repo)s::text
                AND {t}.subject_ref = %(issue)s::text)
            OR ({t}.fields #>> '{{ticket,repo}}' = %(repo)s::text
                AND {t}.fields #>> '{{ticket,number}}' = %(issue)s::text)
            OR {t}.fields -> 'issues' @> jsonb_build_array(
                jsonb_build_object('repo', %(repo)s::text, 'number', %(issue_number)s::bigint)))
        AND (%(pr)s::text IS NULL
            OR ({t}.subject_type = 'pr' AND {t}.subject_repo = %(repo)s::text
                AND {t}.subject_ref = %(pr)s::text))
        """
    ).format(t=sql.Identifier(table))


_CLAIM_FIELDS = (
    "run",
    "item_id",
    "stage",
    "urgent",
    "claimed_at",
    "expires_at",
    "ended_at",
    "ending",
    "reason",
    "decision_id",
    "seat",
    "seat_type",
)


def _history_claim(row: DictRow) -> HistoryClaim:
    subject = None
    if row["subject_type"] is not None:
        subject = Subject(row["subject_type"], row["subject_ref"], row["subject_repo"])
    record = None
    if row["record_run"] is not None:
        values = {column: row[column] for column in _RUN_RECORD_COLUMNS if column != "run"}
        record = NewRunRecord(run=row["record_run"], **values)
    return HistoryClaim(
        claim=_claim(row),
        subject=subject,
        record=record,
        recorded_at=row["recorded_at"],
    )


def _recorded_run(row: DictRow) -> RecordedRun:
    return RecordedRun(
        record=NewRunRecord(**{column: row[column] for column in _RUN_RECORD_COLUMNS}),
        item_id=row["item_id"],
        stage=row["stage"],
        seat=row["seat"],
        claimed_at=row["claimed_at"],
        recorded_at=row["recorded_at"],
    )


def new_item_id() -> str:
    return "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))


def make_pool(database_url: str, *, min_size: int = 1, max_size: int = 4) -> Pool:
    """A pool for the store, not yet open: `await pool.open()`, or use it as a context."""
    return AsyncConnectionPool(database_url, min_size=min_size, max_size=max_size, open=False)


def _item(row: DictRow) -> Item:
    subject = None
    if row["subject_type"] is not None:
        subject = Subject(row["subject_type"], row["subject_ref"], row["subject_repo"])
    resolution = row["resolution"]
    return Item(
        id=row["id"],
        assignee=row["assignee"],
        subject=subject,
        kind=row["kind"],
        fields=row["fields"],
        machine=row["machine"],
        claimed_by=row["claimed_by"],
        claim_expires=row["claim_expires"],
        not_before=row["not_before"],
        urgent=row["urgent"],
        key=row["key"],
        result=row["result"],
        closed_at=row["closed_at"],
        resolution=None if resolution is None else Resolution(resolution),
        expiries=row["expiries"],
        releases=row["releases"],
        reasons=tuple(row["reasons"]),
        pending_reasons=tuple(row["pending_reasons"]),
        pending_urgent=row["pending_urgent"],
        input_hash=row["input_hash"],
        head_sha_moves=tuple(row["head_sha_moves"]),
        created_by=row["created_by"],
        created_run=row["created_run"],
        operator_typed=row["operator_typed"],
        created_at=row["created_at"],
        holds=row["holds"],
        after=tuple(sorted(row["after"])),
        waiting_on=tuple(sorted(row["waiting_on"])),
        alert_resolved_at=row["alert_resolved_at"],
        alert_leads=tuple(row["alert_leads"]),
        timeline=tuple(row["timeline"]),
        gateway_run=_gateway_run(row.get("gateway_run")),
        closes_on=row["closes_on"],
        closed_by=row.get("closed_by"),
        next_at=row["next_at"],
    )


def _when(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _gateway_run(data: dict[str, Any] | None) -> GatewayRun | None:
    """The run as to_jsonb gives it, or None for an item with none."""
    if data is None:
        return None
    requested_at = _when(data["requested_at"])
    assert requested_at is not None
    return GatewayRun(
        requested_at=requested_at,
        requested_by=data["requested_by"],
        handed_at=_when(data["handed_at"]),
        handed_to=data["handed_to"],
        finished_at=_when(data["finished_at"]),
        exit_status=data["exit_status"],
        output=tuple(data["output"]),
    )


# The gateway_grants row `g` as one JSON object, with its state (`Grant`).
_GRANT = sql.SQL(
    """
    to_jsonb(g) || jsonb_build_object('state', CASE
        WHEN g.revoked_at IS NOT NULL THEN 'revoked'
        WHEN g.ended IS NOT NULL THEN g.ended
        WHEN g.expires_at <= now() THEN 'expired'
        ELSE 'live'
    END)
    """
)

_CLAIM = sql.SQL(
    """
    c.run, c.item_id, i.kind AS stage, i.urgent, c.claimed_at, c.expires_at, c.ended_at,
    c.ending, c.reason, c.decision_id, c.seat, c.seat_type,
    ARRAY(
        SELECT to_jsonb(g) - 'n' FROM gateway_refusals AS g WHERE g.run = c.run ORDER BY g.n
    ) AS refusals,
    ARRAY(
        SELECT {grant} FROM gateway_grants AS g WHERE g.run = c.run ORDER BY g.recorded_at, g.id
    ) AS grants
    """
).format(grant=_GRANT)


def _grant(data: dict[str, Any]) -> Grant:
    """A grant as `_GRANT` gives it."""
    names = ("expires_at", "recorded_at", "ended_at", "revoked_at")
    times: dict[str, Any] = {name: _when(data[name]) for name in names}
    return Grant(**data | times)


def _claim(row: DictRow) -> Claim:
    refusals = tuple(
        Refusal(**entry | {"refused_at": datetime.fromisoformat(entry["refused_at"])})
        for entry in row["refusals"]
    )
    return Claim(
        **{name: row[name] for name in _CLAIM_FIELDS},
        refusals=refusals,
        grants=tuple(_grant(entry) for entry in row["grants"]),
    )


def new_run_token() -> str:
    return secrets.token_urlsafe(32)


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _reply(row: DictRow) -> Reply:
    return Reply(row["id"], row["item_id"], row["author"], row["created_at"], row["body"])


def _pause(row: tuple[Any, ...]) -> Pause:
    """A pause from its four columns: `paused_at`, `paused_by`, `reason`, `incidents`."""
    paused_at, paused_by, reason, incidents = row
    return Pause(paused_at, paused_by, reason, tuple(incidents))


def _translate(exc: psycopg.Error) -> StoreError | None:
    """The store's error for a database error, or None for one it does not know."""
    if exc.sqlstate == _CLOSED_SQLSTATE:
        return ItemClosed(exc.diag.message_primary or "the item is closed")
    if exc.sqlstate == _WAITING_SQLSTATE:
        return ItemWaiting(exc.diag.message_primary or "the item is waiting")
    if exc.sqlstate == _NOT_CLAIMABLE_SQLSTATE:
        return NotClaimable(exc.diag.message_primary or "the item is not claimable")
    if exc.sqlstate == _PAUSED_SQLSTATE:
        return Paused(exc.diag.message_primary or "the factory is paused")
    if exc.sqlstate == _NOT_RUNNABLE_SQLSTATE:
        return NotRunnable(exc.diag.message_primary or "the item can't run")
    if exc.sqlstate == _NOT_CLOSABLE_SQLSTATE:
        return NotClosable(exc.diag.message_primary or "the item is not closed for that fact")
    if exc.sqlstate == _FIX_FORWARD_SQLSTATE:
        return FixForwardLimit(exc.diag.message_primary or "the fix-forward limit is reached")
    if isinstance(exc, errors.InsufficientPrivilege):
        return NotPermitted(exc.diag.message_primary or "not permitted")
    if isinstance(exc, errors.CheckViolation):
        return InvalidItem(
            f"refused by {exc.diag.constraint_name}"
            if exc.diag.constraint_name
            else exc.diag.message_primary or "refused by a check"
        )
    return None


class Store:
    def __init__(
        self,
        pool: Pool,
        *,
        new_id: Callable[[], str] = new_item_id,
        matrix: bool = False,
        operations: bool = False,
        operator: str = "",
    ) -> None:
        self._pool = pool
        self._new_id = new_id
        # Whether Matrix is configured: only then is a post for an incident room queued
        # (migrations/0037_incident_room_posts.sql), here or by the database.
        self._matrix = matrix
        # Whether the Operations room is configured too: only then does the database queue a post
        # about a pause or a gate (migrations/0061_operations_stops.sql).
        self._operations = operations
        # The operator's identity, `human:<name>`: who holds the item the database writes about
        # an incident's pause (migrations/0051_incident_pause_lift.sql) and the report of a
        # serious incident (migrations/0052_incident_report.sql). Without one they are held by
        # `process:board`.
        self._operator = operator

    @asynccontextmanager
    async def _as(self, caller: Caller) -> AsyncGenerator[Connection]:
        """One transaction as the caller's tier, with board.actor set to their identity,
        board.matrix to whether Matrix is configured, board.operations to whether the Operations
        room is, and board.operator to the operator's identity."""
        try:
            async with self._pool.connection() as conn, conn.transaction():
                await conn.execute(
                    sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(caller.tier.value))
                )
                await conn.execute(
                    "SELECT set_config('board.actor', %s, true), "
                    "set_config('board.matrix', %s, true), "
                    "set_config('board.operations', %s, true), "
                    "set_config('board.operator', %s, true)",
                    (
                        caller.identity,
                        "on" if self._matrix else "off",
                        "on" if self._operations else "off",
                        self._operator,
                    ),
                )
                yield conn
        except psycopg.Error as exc:
            translated = _translate(exc)
            if translated is None:
                raise
            raise translated from exc

    @staticmethod
    def _run_of(caller: Caller) -> str | None:
        """An agent's run or session ID, which is the part of its identity after the colon."""
        if caller.tier is Tier.AGENT:
            return caller.identity.partition(":")[2]
        return None

    @staticmethod
    async def _fetch(conn: Connection, item_id: str) -> Item | None:
        cur = await conn.cursor(row_factory=dict_row).execute(
            sql.SQL("SELECT {} FROM items WHERE id = %s").format(_ITEM), (item_id,)
        )
        row = await cur.fetchone()
        return None if row is None else _item(row)

    async def _refusal(self, conn: Connection, item_id: str) -> StoreError:
        """Why an UPDATE of an open item changed no row."""
        item = await self._fetch(conn, item_id)
        if item is None:
            return ItemNotFound(f"no item {item_id}")
        if not item.is_open:
            return ItemClosed(f"item {item_id} is closed")
        return NotClaimHolder(
            f"item {item_id} is held by {item.claimed_by or 'nobody'}; this tier may not change it"
        )

    async def _update_open(
        self, conn: Connection, item_id: str, assignments: sql.Composable, params: dict[str, Any]
    ) -> Item:
        """Change one open item, or raise the reason no row changed."""
        query = sql.SQL(
            "UPDATE items SET {} WHERE id = %(id)s AND closed_at IS NULL RETURNING {}"
        ).format(assignments, _ITEM)
        cur = await conn.cursor(row_factory=dict_row).execute(query, {**params, "id": item_id})
        row = await cur.fetchone()
        if row is None:
            raise await self._refusal(conn, item_id)
        return _item(row)

    async def create_item(
        self,
        caller: Caller,
        new: NewItem,
        *,
        close_as: tuple[Resolution, dict[str, Any]] | None = None,
        notify: bool = False,
        for_incident: bool = False,
    ) -> Created:
        """Insert an item, or return the open item that already stands in its place.

        With `close_as` a new item is closed in the transaction that writes it, for a fact
        that needs a record and no work. An item that was already open is left open.

        With `notify`, the Alertmanager hook's, the same transaction queues the post about the
        notification to the group's room: a new page, or a repeat for an open item.

        With `for_incident`, a `work` item's from the run that holds an `incident` item, the
        same transaction records that an existing item is the incident's fix too, since the
        item's own row names another writer (migrations/0049_incident_pause_claims.sql).

        The existing item is returned as it is, with one exception: a new head SHA on a
        PR item is written to the existing item, since that is what a second push means
        (not for the operator tier, which does not push). What the new item was to wait on
        is not added to the existing one: an item's edges are written with it and never
        after.
        """
        if len(new.after) > MAX_AFTER:
            raise InvalidItem(f"an item waits on at most {MAX_AFTER} items, not {len(new.after)}")
        if len(set(new.after)) != len(new.after):
            raise InvalidItem("an item it is to wait on is named twice")
        subject = new.subject
        params: dict[str, Any] = {
            "assignee": new.assignee,
            "subject_repo": None if subject is None else subject.repo,
            "subject_type": None if subject is None else subject.type,
            "subject_ref": None if subject is None else subject.ref,
            "kind": new.kind,
            "fields": Jsonb(new.fields),
            "machine": new.machine,
            "claimed_by": new.claimed_by,
            "not_before": new.not_before,
            "urgent": new.urgent,
            "key": new.key,
            "reasons": list(new.reasons),
            "input_hash": new.input_hash,
            "created_by": caller.identity,
            "created_run": new.created_run or self._run_of(caller),
            "operator_typed": new.operator_typed,
            "holds": new.holds,
        }
        if new.closes_on is not None:
            # Named only when set: the operator tier has no grant on the column.
            params["closes_on"] = Jsonb(new.closes_on)
        insert = sql.SQL(
            "INSERT INTO items ({}) VALUES ({}) ON CONFLICT DO NOTHING RETURNING id"
        ).format(
            sql.SQL(", ").join(sql.Identifier(column) for column in ("id", *params)),
            sql.SQL(", ").join(sql.Placeholder(column) for column in ("id", *params)),
        )
        for _ in range(_CREATE_ATTEMPTS):
            async with self._as(caller) as conn:
                cur = await conn.cursor(row_factory=dict_row).execute(
                    insert,
                    {**params, "id": self._new_id()},
                )
                row = await cur.fetchone()
                if row is not None:
                    await self._add_after(conn, row["id"], new.after)
                    if close_as is not None:
                        item = await self._update_open(
                            conn,
                            row["id"],
                            sql.SQL(
                                "closed_at = now(), resolution = %(resolution)s, "
                                "result = %(result)s"
                            ),
                            {"resolution": close_as[0].value, "result": Jsonb(close_as[1])},
                        )
                        return Created(item, existing=False)
                    if notify:
                        await self._queue_post(conn, new.key, "page")
                    item = await self._fetch(conn, row["id"])
                    assert item is not None
                    return Created(item, existing=False)
                existing = await self._find_open_twin(conn, new)
                if existing is None:
                    continue
                if for_incident:
                    cur = await conn.execute("SELECT ask_incident_work(%s)", (existing.id,))
                    if await cur.fetchone() != (True,):
                        # It closed meanwhile, so nothing stands in the new one's way.
                        continue
                head_sha = new.fields.get("head_sha")
                if (
                    caller.tier is not Tier.OPERATOR
                    and existing.kind in PR_KINDS
                    and new.kind in PR_KINDS
                    and isinstance(head_sha, str)
                    and existing.fields.get("head_sha") != head_sha
                ):
                    assert new.subject is not None
                    existing = await self._set_head_sha(conn, existing.id, new.subject, head_sha)
                if notify:
                    await self._queue_post(conn, new.key, "repeat")
                return Created(existing, existing=True)
        raise StoreError(f"no free item ID after {_CREATE_ATTEMPTS} tries")

    @staticmethod
    async def _add_after(conn: Connection, item_id: str, after: tuple[str, ...]) -> None:
        """Write the edges of the item this transaction has just inserted.

        The policy allows them for no other item. Raising here takes the item back too. An
        item closed as rejected or replied is refused by the database, as an InvalidItem.
        """
        if not after:
            return
        cur = await conn.execute("SELECT id FROM items WHERE id = ANY(%s)", (list(after),))
        known = {row[0] for row in await cur.fetchall()}
        missing = [after_id for after_id in after if after_id not in known]
        if missing:
            raise ItemNotFound(f"no item {', '.join(missing)} to wait on")
        await conn.execute(
            "INSERT INTO item_after (item_id, after_id) SELECT %s, unnest(%s::text[])",
            (item_id, list(after)),
        )

    @staticmethod
    async def _find_open_twin(conn: Connection, new: NewItem) -> Item | None:
        """The open item that one of the three uniqueness rules puts in the new one's way."""
        subject = new.subject
        cur = await conn.cursor(row_factory=dict_row).execute(
            sql.SQL(
                """
            SELECT {} FROM items
            WHERE closed_at IS NULL AND (
                key = %(key)s::text
                OR (
                    kind IN ('pr-approve', 'pr-merge')
                    AND %(kind)s::text IN ('pr-approve', 'pr-merge')
                    AND subject_repo = %(repo)s::text
                    AND subject_ref = %(ref)s::text
                )
                OR (
                    assignee <> 'operator'
                    AND assignee = %(assignee)s::text
                    AND subject_type = %(type)s::text
                    AND subject_ref = %(ref)s::text
                    AND subject_repo IS NOT DISTINCT FROM %(repo)s::text
                )
            )
            ORDER BY created_at
            LIMIT 1
            """
            ).format(_ITEM),
            {
                "key": new.key,
                "kind": new.kind,
                "assignee": new.assignee,
                "type": None if subject is None else subject.type,
                "ref": None if subject is None else subject.ref,
                "repo": None if subject is None else subject.repo,
            },
        )
        row = await cur.fetchone()
        return None if row is None else _item(row)

    async def get_item(self, caller: Caller, item_id: str) -> Item:
        async with self._as(caller) as conn:
            item = await self._fetch(conn, item_id)
        if item is None:
            raise ItemNotFound(f"no item {item_id}")
        return item

    async def list_open(
        self, caller: Caller, *, assignee: str | None = None, include_deferred: bool = False
    ) -> list[Item]:
        """The open items: what can be done now before what waits, then urgent ones first,
        then the oldest.

        An item whose `not_before` is still ahead is deferred: it is open, but left out
        unless `include_deferred` is set. A waiting item is not left out: the operator may
        still reject it, and sees what it waits on.
        """
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT * FROM (
                    SELECT {} FROM items
                    WHERE closed_at IS NULL
                      AND (%(assignee)s::text IS NULL OR assignee = %(assignee)s::text)
                      AND (%(include_deferred)s OR not_before IS NULL OR not_before <= now())
                ) AS listed
                ORDER BY cardinality(waiting_on) > 0, urgent DESC, created_at, id
                """
                ).format(_ITEM),
                {"assignee": assignee, "include_deferred": include_deferred},
            )
            return [_item(row) for row in await cur.fetchall()]

    async def merge_assess_trigger(
        self,
        caller: Caller,
        item_id: str,
        not_before: datetime | None,
        reasons: tuple[str, ...],
        *,
        woken_by: tuple[dict[str, Any], ...] = (),
    ) -> Item:
        """Merge a new trigger into an open `assess` item: the earlier date wins, and no
        date is the earliest; the reasons it does not have yet are appended, and so are the
        facts in `woken_by` it does not have yet (the reason `waited-fact`, homelab#4115).

        The reconciler only. An item a run holds is returned as it is: a trigger while a
        run is on the issue does nothing.
        """
        async with self._as(caller) as conn:
            await conn.execute(
                "SELECT merge_assess_trigger(%s, %s, %s, %s)",
                (item_id, not_before, list(reasons), Jsonb(list(woken_by))),
            )
            item = await self._fetch(conn, item_id)
        if item is None:
            raise ItemNotFound(f"no item {item_id}")
        return item

    async def list_pipeline(
        self, caller: Caller, *, repo: str | None = None, closed_since: datetime | None = None
    ) -> list[Item]:
        """The pipeline's items, oldest first: every stage's, every pr-approve and pr-merge
        item, and the operator's items the caller wrote itself.

        The open ones, deferred ones included, and with `closed_since` also the ones closed
        from that time on. `repo` leaves out other repos' items, and those with no repo.
        """
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {} FROM items
                WHERE (
                        assignee <> 'operator'
                        OR kind IN ('pr-approve', 'pr-merge')
                        OR created_by = current_setting('board.actor', true)
                      )
                  AND (closed_at IS NULL OR closed_at >= %(closed_since)s::timestamptz)
                  AND (%(repo)s::text IS NULL OR subject_repo = %(repo)s::text)
                ORDER BY created_at, id
                """
                ).format(_ITEM),
                {"repo": repo, "closed_since": closed_since},
            )
            return [_item(row) for row in await cur.fetchall()]

    async def last_assessments(self, caller: Caller, repo: str) -> list[Item]:
        """For each issue of the repo that was ever assessed: its last closed `assess` item."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT * FROM (
                    SELECT DISTINCT ON (subject_ref) {} FROM items
                    WHERE kind = 'assess' AND closed_at IS NOT NULL
                      AND subject_type = 'issue' AND subject_repo = %(repo)s
                    ORDER BY subject_ref, closed_at DESC, id
                ) AS last
                ORDER BY subject_ref::bigint
                """
                ).format(_ITEM),
                {"repo": repo},
            )
            return [_item(row) for row in await cur.fetchall()]

    async def issues_of_prs(
        self, caller: Caller, prs: Sequence[tuple[str, int]]
    ) -> dict[tuple[str, int], tuple[str, int]]:
        """The issue each of these PRs was opened for, each by its repo and number: that of
        the issue's `work` item whose run closed on the PR, the last one when there are
        several. A PR that no such run closed on is left out."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT DISTINCT ON (pr.repo, pr.number)
                       pr.repo, pr.number, i.subject_repo, i.subject_ref::bigint
                FROM unnest(%s::text[], %s::bigint[]) AS pr (repo, number)
                JOIN items AS i
                    ON i.result #>> '{pr,repo}' = pr.repo
                   AND i.result #>> '{pr,number}' = pr.number::text
                WHERE i.kind = 'work' AND i.subject_type = 'issue' AND i.closed_at IS NOT NULL
                ORDER BY pr.repo, pr.number, i.closed_at DESC, i.id DESC
                """,
                ([repo for repo, _ in prs], [number for _, number in prs]),
            )
            return {(row[0], row[1]): (row[2], row[3]) for row in await cur.fetchall()}

    async def close_item(
        self,
        caller: Caller,
        item_id: str,
        resolution: Resolution,
        result: dict[str, Any] | None = None,
    ) -> Item:
        """Close an open item. Raises NotClaimHolder when the policy refuses the caller.

        A waiting item is not closed as done or answered (ItemWaiting). Closing as rejected
        or replied also closes, in the database, every open item down the chain that waits
        on this one: `list_cascaded` names them.
        """
        async with self._as(caller) as conn:
            return await self._update_open(
                conn,
                item_id,
                sql.SQL("closed_at = now(), resolution = %(resolution)s, result = %(result)s"),
                {
                    "resolution": resolution.value,
                    "result": None if result is None else Jsonb(result),
                },
            )

    async def close_for_fact(
        self, caller: Caller, item_id: str, cause: str, comment: str | None = None
    ) -> Item:
        """Close an item a person holds as done, because the fact it declared came about.
        `comment` is the link of the comment that says so, for the cause `commented` only.
        The reconciler only; the rules are close_for_fact's
        (migrations/0043_closes_on_comment_done.sql): NotClosable says which one refused,
        ItemWaiting and ItemClosed as for done."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT close_for_fact(%s, %s, %s)", (item_id, cause, comment))
            item = await self._fetch(conn, item_id)
        assert item is not None
        return item

    async def supersede_decision(self, caller: Caller, item_id: str, cause: str) -> Item:
        """Close a decision a person holds as superseded, because the fact it asked about went
        away. The reconciler only, on a decision it wrote itself; the rules are
        supersede_decision's (migrations/0039_supersede_reconciler_decisions.sql): NotClosable
        for any other item and for a cause that is not its key's, ItemClosed for one the
        operator answered first."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT supersede_decision(%s, %s)", (item_id, cause))
            item = await self._fetch(conn, item_id)
        assert item is not None
        return item

    async def list_cascaded(self, caller: Caller, item_id: str) -> list[Item]:
        """The items that closed because this one was rejected or replied to, or because a
        decision written after two failed runs was answered with anything but "try again";
        oldest first.

        A closer writes its own result, so the result alone proves nothing: the cascade's
        items also closed in the transaction that closed this one, at the same moment.
        """
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {} FROM items
                WHERE resolution = 'superseded'
                  AND result @> %(cause)s
                  AND closed_at = (SELECT closed_at FROM items AS first WHERE first.id = %(id)s)
                ORDER BY created_at, id
                """
                ).format(_ITEM),
                {"cause": Jsonb({"cause": "after", "item": item_id}), "id": item_id},
            )
            return [_item(row) for row in await cur.fetchall()]

    async def set_not_before(self, caller: Caller, item_id: str, when: datetime | None) -> Item:
        """Defer an open item, or with None end the deferral. The operator tier only."""
        async with self._as(caller) as conn:
            return await self._update_open(
                conn, item_id, sql.SQL("not_before = %(when)s"), {"when": when}
            )

    async def set_urgent(self, caller: Caller, item_id: str, urgent: bool) -> Item:
        """Bump an open item, or take the bump back. The operator tier only."""
        async with self._as(caller) as conn:
            return await self._update_open(
                conn, item_id, sql.SQL("urgent = %(urgent)s"), {"urgent": urgent}
            )

    async def bump(self, caller: Caller, item_id: str) -> tuple[Item, datetime | None]:
        """Make an open item urgent and, when its `not_before` is still ahead, due now, in one
        update. Returns the item and the `not_before` it was woken from: None when it was not
        deferred ahead. The operator tier only."""
        async with self._as(caller) as conn:
            # The lock keeps a defer from landing between this read and the update.
            cur = await conn.execute(
                "SELECT CASE WHEN not_before > now() THEN not_before END FROM items "
                "WHERE id = %s AND closed_at IS NULL FOR UPDATE",
                (item_id,),
            )
            row = await cur.fetchone()
            item = await self._update_open(
                conn,
                item_id,
                sql.SQL(
                    "urgent = true, "
                    "not_before = CASE WHEN not_before > now() THEN now() ELSE not_before END"
                ),
                {},
            )
            return item, None if row is None else row[0]

    async def wake(self, caller: Caller, item_id: str) -> tuple[Item, datetime]:
        """Make an open item whose `not_before` is still ahead due now, and leave `urgent` as
        it is. Returns the item and the `not_before` it was woken from. NotDeferred when the
        item has no `not_before`, or one already past. The operator tier only (homelab#4199).
        """
        async with self._as(caller) as conn:
            # The lock keeps a defer from landing between this read and the update.
            cur = await conn.execute(
                "SELECT not_before, not_before > now() FROM items "
                "WHERE id = %s AND closed_at IS NULL FOR UPDATE",
                (item_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise await self._refusal(conn, item_id)
            until, ahead = row
            if until is None or not ahead:
                raise NotDeferred(f"item {item_id} is not deferred to a time ahead")
            item = await self._update_open(conn, item_id, sql.SQL("not_before = now()"), {})
            return item, until

    async def mark_next(self, caller: Caller, item_id: str) -> Item:
        """Mark a stage's open item as the next of its queue: it comes before the stage's other
        items, and before those marked earlier (`list_claimable`). Nothing else of it changes.
        MarkRefused for an item that a mark would not move: an urgent one, an incident's, and
        one that is in no stage's queue. The operator tier only (homelab#4980)."""
        async with self._as(caller) as conn:
            # The lock keeps a bump from landing between this read and the update.
            cur = await conn.execute(
                "SELECT assignee, urgent FROM items WHERE id = %s AND closed_at IS NULL FOR UPDATE",
                (item_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise await self._refusal(conn, item_id)
            assignee, urgent = row
            if assignee in UNMARKED_ASSIGNEES:
                raise MarkRefused(f"a mark does not move item {item_id}: it is for {assignee}")
            if urgent:
                raise MarkRefused(f"item {item_id} is urgent, so it comes first already")
            return await self._update_open(conn, item_id, sql.SQL("next_at = now()"), {})

    async def unmark_next(self, caller: Caller, item_id: str) -> Item:
        """Take the mark of `mark_next` away: the item is back in its place by its age.
        MarkRefused when it has none. The operator tier only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT next_at IS NOT NULL FROM items "
                "WHERE id = %s AND closed_at IS NULL FOR UPDATE",
                (item_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise await self._refusal(conn, item_id)
            if not row[0]:
                raise MarkRefused(f"item {item_id} is not marked as next")
            return await self._update_open(conn, item_id, sql.SQL("next_at = NULL"), {})

    async def set_head_sha(self, caller: Caller, item_id: str, pr: Subject, head_sha: str) -> Item:
        """Move the head SHA of an open pr-approve or pr-merge item, whoever holds it.

        For the agent and process tiers: whoever pushes again. The caller names the PR as
        well as the item, and the two must agree. The move is recorded on the item
        (`head_sha_moves`). No tier may update `fields` itself, and the database function
        behind this is not granted to the operator.
        """
        async with self._as(caller) as conn:
            return await self._set_head_sha(conn, item_id, pr, head_sha)

    async def _set_head_sha(
        self, conn: Connection, item_id: str, pr: Subject, head_sha: str
    ) -> Item:
        if not _HEAD_SHA_RE.match(head_sha):
            raise InvalidItem("a head SHA is 40 lower-case hex characters")
        cur = await conn.execute(
            "SELECT set_pr_head_sha(%s, %s, %s, %s)", (item_id, pr.repo, pr.ref, head_sha)
        )
        if await cur.fetchone() == (True,):
            item = await self._fetch(conn, item_id)
            if item is not None:
                return item
        refusal = await self._refusal(conn, item_id)
        if isinstance(refusal, NotClaimHolder):
            # Open and found, so it is not a PR item, or not that PR's.
            raise InvalidItem(
                f"item {item_id} is not a pr-approve or pr-merge item on {pr.repo}#{pr.ref}"
            )
        raise refusal

    async def add_reply(self, caller: Caller, item_id: str, body: str) -> Reply:
        """Add a reply to an item. Only the operator tier may."""
        try:
            async with self._as(caller) as conn:
                cur = await conn.cursor(row_factory=dict_row).execute(
                    "INSERT INTO replies (item_id, author, body) VALUES (%s, %s, %s) RETURNING *",
                    (item_id, caller.identity, body),
                )
                row = await cur.fetchone()
        except errors.ForeignKeyViolation as exc:
            raise ItemNotFound(f"no item {item_id}") from exc
        assert row is not None
        return _reply(row)

    async def reply_and_close(self, caller: Caller, item_id: str, body: str) -> tuple[Reply, Item]:
        """Add a reply and close the item as replied, in one transaction: both or neither.

        What waits on the item closes with it, as after a reject (`list_cascaded`).
        """
        try:
            async with self._as(caller) as conn:
                cur = await conn.cursor(row_factory=dict_row).execute(
                    "INSERT INTO replies (item_id, author, body) VALUES (%s, %s, %s) RETURNING *",
                    (item_id, caller.identity, body),
                )
                row = await cur.fetchone()
                assert row is not None
                item = await self._update_open(
                    conn,
                    item_id,
                    sql.SQL("closed_at = now(), resolution = %(resolution)s"),
                    {"resolution": Resolution.REPLIED.value},
                )
        except errors.ForeignKeyViolation as exc:
            raise ItemNotFound(f"no item {item_id}") from exc
        return _reply(row), item

    # ---- claims ----

    async def list_claimable(self, caller: Caller) -> list[Claimable]:
        """The items a run may be started on, in the order to take them: the rank, then the ones
        the operator marked as next, the one marked last before the others, then the oldest.
        The rule is the `claimable` view (migrations/0065_queue_next.sql)."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {}, claimable.rank AS claim_rank
                FROM items JOIN claimable ON claimable.id = items.id
                ORDER BY claimable.rank, claimable.next_at DESC NULLS LAST,
                         items.created_at, items.id
                """
                ).format(_ITEM)
            )
            return [Claimable(_item(row), row["claim_rank"]) for row in await cur.fetchall()]

    async def let_through(self, caller: Caller) -> LetThrough:
        """What the pause that stands lets a run be started on, and the PRs of the fix of its
        incidents. The rule is the `pause_lets_through` view
        (migrations/0049_incident_pause_claims.sql), which a claim is refused by. Nothing
        while no pause stands. The process tier."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT id FROM pause_lets_through")
            items = frozenset(row[0] for row in await cur.fetchall())
            cur = await conn.execute(
                "SELECT repo, ref FROM pause_fix_prs UNION SELECT repo, ref FROM pause_fix_carriers"
            )
            prs = sorted((row[0], int(row[1])) for row in await cur.fetchall())
        return LetThrough(items, tuple(prs))

    async def last_claims(self, caller: Caller, limit: int = 2) -> list[Claim]:
        """The claims made last, newest first, whatever became of them."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    "SELECT {} FROM claims AS c JOIN items AS i ON i.id = c.item_id "
                    "ORDER BY c.claimed_at DESC, c.run DESC LIMIT %s"
                ).format(_CLAIM),
                (limit,),
            )
            return [_claim(row) for row in await cur.fetchall()]

    async def list_claims(self, caller: Caller, item_id: str) -> list[Claim]:
        """An item's claims, oldest first."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    "SELECT {} FROM claims AS c JOIN items AS i ON i.id = c.item_id "
                    "WHERE c.item_id = %s ORDER BY c.claimed_at, c.run"
                ).format(_CLAIM),
                (item_id,),
            )
            return [_claim(row) for row in await cur.fetchall()]

    async def claims_by_item(
        self, caller: Caller, item_ids: Sequence[str]
    ) -> dict[str, tuple[Claim, ...]]:
        """These items' claims, by item, oldest first. An item with none is left out."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    "SELECT {} FROM claims AS c JOIN items AS i ON i.id = c.item_id "
                    "WHERE c.item_id = ANY(%s) ORDER BY c.claimed_at, c.run"
                ).format(_CLAIM),
                (list(item_ids),),
            )
            found: dict[str, tuple[Claim, ...]] = {}
            for row in await cur.fetchall():
                found[row["item_id"]] = (*found.get(row["item_id"], ()), _claim(row))
        return found

    async def running_claims(self, caller: Caller) -> list[Claim]:
        """The claims that have not ended, oldest first: the seats that are taken."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    "SELECT {} FROM claims AS c JOIN items AS i ON i.id = c.item_id "
                    "WHERE c.ended_at IS NULL ORDER BY c.claimed_at, c.run"
                ).format(_CLAIM)
            )
            return [_claim(row) for row in await cur.fetchall()]

    async def claims_since(self, caller: Caller, since: datetime) -> list[PastClaim]:
        """The claims that ran at any time from `since` on, each with its item, in the order
        they were made."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {}, c.claimed_at AS run_claimed_at, c.expires_at AS run_expires_at,
                       c.ended_at AS run_ended_at
                FROM claims AS c JOIN items ON items.id = c.item_id
                WHERE c.ended_at IS NULL OR c.ended_at > %s
                ORDER BY c.claimed_at, c.run
                """
                ).format(_ITEM),
                (since,),
            )
            return [
                PastClaim(
                    item=_item(row),
                    claimed_at=row["run_claimed_at"],
                    expires_at=row["run_expires_at"],
                    ended_at=row["run_ended_at"],
                )
                for row in await cur.fetchall()
            ]

    async def claim_item(
        self,
        caller: Caller,
        item_id: str,
        run: str,
        cap_minutes: int,
        input_hash: str | None = None,
        *,
        seat: str,
        seat_type: str,
    ) -> Claimed:
        """Claim an item for one run, from a seat, and mint the run's token. The
        dispatcher only.

        The claim runs out ten minutes after `cap_minutes`. `seat` is a seat no run sits
        in, and `seat_type` its type: an urgent seat takes an urgent item only, and an
        approver seat, and no other, an `approver` item. `input_hash`
        is the issue's current staleness hash: an `assess` item is stamped with it, and a
        `work` item assessed under another one is closed as superseded instead
        (`Claimed.stale`). Raises NotClaimable for an item that is held, deferred, waiting
        or no stage's, and for a seat that is taken; Paused while the factory is paused,
        for any item the pause does not let through (`let_through`).
        """
        token = new_run_token()
        gateway_token = new_run_token()
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT claim_item(%s, %s, %s, %s, %s, %s, %s)",
                (item_id, run, cap_minutes, token_sha256(token), input_hash, seat, seat_type),
            )
            claimed = await cur.fetchone() == ("claimed",)
            if claimed:
                # In the claim's own transaction: no claim is ever seen without it.
                await conn.execute(
                    "SELECT set_gateway_token(%s, %s)", (run, token_sha256(gateway_token))
                )
            item = await self._fetch(conn, item_id)
        assert item is not None
        return Claimed(item, token, gateway_token) if claimed else Claimed(item, None)

    async def release_claim(
        self,
        caller: Caller,
        item_id: str,
        reason: str,
        not_before: datetime | None = None,
        holder: str | None = None,
    ) -> Item:
        """Give a run's claim back: the item returns to the queue, with one more release.

        The dispatcher, for any run; a run, for its own claim. `not_before` is for a
        `deploy-check` only: the time it returns to the queue. A `result-refused` or
        `usage-limit-repeat` release counts toward the decision item as an expiry does, and
        needs `holder`, the person
        the decision is for: the second failed run in a row writes it, and the item then
        waits on it, except an urgent `incident` item, which returns after a back-off
        (migrations/0047_incident_retry_backoff.sql). An `approver` item closes instead,
        whatever the reason, and only the dispatcher releases it.
        """
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT release_claim(%s, %s, %s, %s)", (item_id, reason, not_before, holder)
            )
            if await cur.fetchone() != (True,):
                raise ItemNotFound(f"no item {item_id}")
            item = await self._fetch(conn, item_id)
        assert item is not None
        return item

    async def expire_claims(self, caller: Caller, holder: str) -> list[Expired]:
        """Count the claims that ran out: each item is open and unclaimed again. The
        dispatcher only. Two failed runs in a row on one item (an expiry, a `result-refused`
        or a `usage-limit-repeat` release each) write a decision item, held by `holder`,
        which the item waits on; an urgent `incident` item returns after a back-off instead,
        and its further failed runs write no second decision while the first is open. An
        `approver` item closes at its first, with no decision."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT * FROM expire_claims(%s)", (holder,))
            return [Expired(*row) for row in await cur.fetchall()]

    async def run_for_token(self, token: str) -> RunToken | None:
        """Whose run token this is, or None for one that is unknown or dead. Asked as the
        pool's own login, before any caller is known."""
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM run_of_token(%s)", (token_sha256(token),))
            row = await cur.fetchone()
        return None if row is None else RunToken(*row)

    async def gateway_token_run(self, caller: Caller, token: str) -> GatewayToken | None:
        """Whose token the tool gateway was handed: a run's gateway token (and whether its
        claim still runs), a run's board token, or None for any other. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT * FROM gateway_token_run(%s)", (token_sha256(token),))
            row = await cur.fetchone()
        return None if row is None else GatewayToken(*row)

    async def resolve_alert(self, caller: Caller, key: str) -> tuple[str, str | None]:
        """An alert group resolved: close its open `assess` or `incident` item while no run
        holds it (`closed`), or record the resolve on it while one does (`held`); `none` when
        no item is open under the key. Returns that and the item's ID. The board keeps that the
        group resolved, and since when, in each case
        (migrations/0051_incident_pause_lift.sql). The Alertmanager hook only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT action, item FROM alert_resolved(%s)", (key,))
            row = await cur.fetchone()
            # Whatever was open: the group may resolve long after its item closed.
            await self._queue_post(conn, key, "resolved")
        assert row is not None
        return row[0], row[1]

    async def record_lead(
        self, caller: Caller, item_id: str, lead: dict[str, Any]
    ) -> tuple[str, Item]:
        """Record a lead on an open `assess` or `incident` item about an alert: `recorded`,
        `repeat` (a lead on the same PR is there), `closed` or `full`, and the item as it is
        now. Any other item is refused. The reconciler only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT action FROM record_alert_lead(%s, %s)", (item_id, Jsonb(lead))
            )
            row = await cur.fetchone()
            assert row is not None
            if row[0] == "none":
                raise ItemNotFound(f"no item {item_id}")
            item = await self._fetch(conn, item_id)
        assert item is not None
        return row[0], item

    async def add_timeline_entry(self, caller: Caller, item_id: str, kind: str, text: str) -> Item:
        """Append an entry to the timeline of the open `incident` item the calling run holds,
        and return the item as it is now. A run only, and only a `note`, an `action` or a
        `severity` (migrations/0029_incident_timeline.sql)."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT add_timeline_entry(%s, %s, %s)", (item_id, kind, text))
            item = await self._fetch(conn, item_id)
        assert item is not None
        return item

    async def fold_page(self, caller: Caller, item_id: str, key: str) -> tuple[str, Item, Item]:
        """Fold the page under `key` (`alert:<ref>`) into the open `incident` item the calling
        run holds: `folded`, or `repeat` when it is folded there already; the held item and the
        page's item, as they are now. The page's item closes as superseded when nobody holds
        it (migrations/0030_incident_fold_and_run_writes.sql). A run only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT action, page_item FROM fold_page(%s, %s)", (item_id, key)
            )
            row = await cur.fetchone()
            assert row is not None
            item = await self._fetch(conn, item_id)
            page = await self._fetch(conn, row[1])
        assert item is not None and page is not None
        return row[0], item, page

    async def fold_firing(self, caller: Caller, key: str) -> str | None:
        """A firing notification for the group under `key`: when the group was folded into an
        incident that is open and no item is open under the key, the board writes a `fold`
        entry there and this returns that incident's ID; None otherwise. The board keeps that
        the group fires, and since when, in each case, so the hook calls this for every firing
        notification of a page (migrations/0051_incident_pause_lift.sql). The Alertmanager hook
        only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT alert_fold_firing(%s)", (key,))
            row = await cur.fetchone()
            assert row is not None
            if row[0] is not None:
                await self._queue_post(conn, key, "folded")
        return row[0]

    async def note_alert(self, caller: Caller, key: str, state: str) -> None:
        """Keep that the group under `key` is `firing` or `resolved`, and since when, and act
        on nothing: for a routine group, whose notifications come through neither
        `fold_firing` nor `resolve_alert` (migrations/0051_incident_pause_lift.sql). The
        Alertmanager hook only."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT alert_noted(%s, %s)", (key, state))

    # ---- the incident rooms' outbox (migrations/0036_matrix_outbox.sql, 0037) ----

    async def _queue_post(self, conn: Connection, key: str | None, kind: str) -> None:
        """Queue what the hook did with a notification for the group's room, in the
        transaction that did it. A post that can't be queued is logged and left out: it never
        costs the page its item."""
        if not self._matrix:
            return
        try:
            async with conn.transaction():
                await conn.execute("SELECT matrix_post(%s, %s)", (key, kind))
        except psycopg.Error:
            log.exception("the %s post for %s could not be queued", kind, key)

    async def queue_decisions(self, caller: Caller) -> int:
        """Queue the posts the Operations room is owed about the decisions: one for each that can
        be acted on and has none, and one for each posted one that closed. Answers how many. The
        Matrix sender only, and only with that room (migrations/0060_operations_decisions.sql)."""
        async with self._as(caller) as conn:
            row = await (await conn.execute("SELECT matrix_queue_decisions()")).fetchone()
        assert row is not None
        return row[0]

    async def take_post(
        self, caller: Caller, lease_seconds: int, *, operations: bool = False
    ) -> RoomPost | None:
        """The next post to try, leased, or None: none is due, or one is out already. A post for
        the Operations room is handed out only with `operations`. The Matrix sender only, as for
        the five below."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT post, attempt, room_key, room_name, room_id, txn_id, body, "
                "(SELECT o.kind FROM matrix_outbox AS o WHERE o.id = post), remade "
                "FROM matrix_take(%s, %s)",
                (lease_seconds, operations),
            )
            row = await cur.fetchone()
        return None if row is None else RoomPost(*row[:-1], remade=tuple(row[-1]))

    async def post_place(
        self, caller: Caller, post: RoomPost, room_id: str
    ) -> tuple[dict[str, str], str | None]:
        """What a taken post tells the Operations room, as its event: the `kind`, with the `item`
        and a pause's `cause` where it has them (no item on a post about no one item and on one
        from before migrations/0058_operations_room.sql). And the event that the head of its
        thread, its page's, decision's or gate's own post, became in the room `room_id`, or None
        when it was never sent there."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT o.event_kind, o.page_item, o.cause, COALESCE((
                    SELECT head.event_id FROM matrix_outbox AS head
                    WHERE head.id = o.head AND head.event_room = %(room)s
                ), (
                    SELECT page.event_id FROM matrix_outbox AS page
                    WHERE page.page_item = o.page_item
                      AND page.kind IN ('page', 'decision')
                      AND page.id < o.id
                      AND page.event_room = %(room)s
                    ORDER BY page.id
                    LIMIT 1
                ))
                FROM matrix_outbox AS o
                WHERE o.id = %(post)s
                """,
                {"room": room_id, "post": post.id},
            )
            row = await cur.fetchone()
        assert row is not None
        kind, item, cause, head = row
        event = {"kind": kind, "item": item, "cause": cause}
        return {name: value for name, value in event.items() if value is not None}, head

    async def post_sent(
        self,
        caller: Caller,
        post: RoomPost,
        event_id: str | None = None,
        room_id: str | None = None,
    ) -> bool:
        """Mark a post sent, with the event it became and the room that is in. False when its
        lease ran out and another try has begun."""
        return await self._mark(
            caller,
            "SELECT matrix_sent(%s, %s, %s, %s)",
            (post.id, post.attempt, event_id, room_id),
        )

    async def post_failed(
        self, caller: Caller, post: RoomPost, error: str, wait: float | None = None
    ) -> bool:
        """Mark a try failed, for a next one after a back-off, or after `wait` seconds when
        that is longer. False as for `post_sent`."""
        return await self._mark(
            caller,
            "SELECT matrix_failed(%s, %s, %s, %s)",
            (post.id, post.attempt, error, wait),
        )

    async def read_position(self, caller: Caller, room_id: str) -> str | None:
        """How far the Operations room `room_id` is read, or None before its first read. The
        Matrix reader only, as is the next (migrations/0063_operations_answers.sql)."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT position FROM matrix_read WHERE room_id = %s", (room_id,)
            )
            row = await cur.fetchone()
        return None if row is None else row[0]

    async def read_to(
        self,
        caller: Caller,
        room_id: str,
        was: str | None,
        now_at: str,
        item_id: str | None = None,
        said: str | None = None,
    ) -> bool:
        """Move the position in the room from `was` (None for its first read) to `now_at`, and
        with `said` queue that as what became of an answer to `item_id`: both or neither. False
        when the position is not `was` any more, and nothing was done."""
        return await self._mark(
            caller,
            "SELECT matrix_read_to(%s, %s, %s, %s, %s)",
            (room_id, was, now_at, item_id, said),
        )

    async def propose_answer(
        self,
        caller: Caller,
        item_id: str,
        option: int | None = None,
        text: str | None = None,
        note: str | None = None,
    ) -> str:
        """Queue the post that proposes an answer to an open decision, in its thread in the
        Operations room, and return the post's text. The item stays as it is. A session only, and
        refused when there is no such room or thread, or when the text is too long for one post
        (migrations/0064_operations_proposals.sql). That the answer fits the decision is the
        layer above's to check."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT propose_answer(%s, %s::integer, %s, %s)", (item_id, option, text, note)
            )
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    async def take_yes(
        self, caller: Caller, room_id: str, proposal: str, item_id: str, yes: str
    ) -> TakenYes:
        """What the message `yes` is worth, a reply to the message `proposal`, which proposes an
        answer to the decision. Records nothing on the item. The Matrix reader only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT state, option, note, answer FROM matrix_take_yes(%s, %s, %s, %s)",
                (room_id, proposal, item_id, yes),
            )
            row = await cur.fetchone()
        assert row is not None
        return TakenYes(*row)

    async def room_made(self, caller: Caller, key: str, room_id: str) -> None:
        """Record the room Synapse made for a key that has none."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT matrix_room_made(%s, %s)", (key, room_id))

    async def room_gone(self, caller: Caller, post: RoomPost, key: str, room_id: str) -> bool:
        """Forget a room Synapse no longer serves. False when this post had the key's room
        made again before."""
        return await self._mark(
            caller,
            "SELECT matrix_room_gone(%s, %s, %s, %s)",
            (post.id, post.attempt, key, room_id),
        )

    async def _mark(self, caller: Caller, query: LiteralString, params: tuple[Any, ...]) -> bool:
        async with self._as(caller) as conn:
            row = await (await conn.execute(query, params)).fetchone()
        assert row is not None
        return row[0]

    async def rooms(self, caller: Caller) -> dict[str, str]:
        """Each key that has a room, with the room's ID. The Matrix sender only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT key, room_id FROM matrix_rooms WHERE room_id IS NOT NULL"
            )
            return {row[0]: row[1] for row in await cur.fetchall()}

    async def outbox_stats(self, caller: Caller) -> OutboxStats:
        """The outbox in counts, for the metrics."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT CASE WHEN sent_at IS NOT NULL THEN 'sent'
                            WHEN gave_up_at IS NOT NULL THEN 'failed'
                            ELSE 'pending' END,
                       CASE WHEN sent_at IS NULL THEN COALESCE(last_error, '') ELSE '' END,
                       count(*), min(extract(epoch FROM created_at))::float8
                FROM matrix_outbox
                GROUP BY 1, 2
                """
            )
            rows = await cur.fetchall()
        return OutboxStats(
            pending=tuple((row[1], row[2]) for row in rows if row[0] == "pending"),
            sent=sum(row[2] for row in rows if row[0] == "sent"),
            failed=tuple((row[1], row[2]) for row in rows if row[0] == "failed"),
            oldest_pending=min((row[3] for row in rows if row[0] == "pending"), default=None),
        )

    # ---- the gateway's runs ----

    async def request_run(self, caller: Caller, item_id: str) -> Item:
        """Ask the gateway to run a `kubectl` item, once. The operator tier only; the rules
        are request_run's (migrations/0021_item_runs.sql): NotRunnable says which one
        refused, ItemWaiting and ItemClosed as for done."""
        async with self._as(caller) as conn:
            await conn.execute("SELECT request_run(%s)", (item_id,))
            item = await self._fetch(conn, item_id)
        assert item is not None
        return item

    async def take_runs(self, caller: Caller, most: int = MAX_TAKE_RUNS) -> list[TakenRun]:
        """The runs asked for, oldest first, each marked running as it is taken and never
        handed out again. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT item_id, fields, requested_at, requested_by FROM take_runs(%s)", (most,)
            )
            rows = await cur.fetchall()
        return [TakenRun(*row) for row in rows]

    async def record_run(
        self, caller: Caller, item_id: str, exit_status: int, output: tuple[str, ...]
    ) -> tuple[Item, bool]:
        """Record how a run the gateway took ended. Exit status 0 closes the item as done,
        unless the operator closed it meanwhile; returns the item and whether this closed
        it. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT record_run(%s, %s, %s)", (item_id, exit_status, list(output))
            )
            row = await cur.fetchone()
            item = await self._fetch(conn, item_id)
        assert row is not None and item is not None
        return item, bool(row[0])

    async def record_refusal(
        self, caller: Caller, run: str, capability: str, target: str | None, reason: str
    ) -> bool:
        """Keep a request of `run` that the tool gateway refused. False when the run has as
        many as are kept already, and nothing was stored. Raises UnknownRun for a run that
        was never claimed. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT record_gateway_refusal(%s, %s, %s, %s)", (run, capability, target, reason)
            )
            row = await cur.fetchone()
        assert row is not None
        if row[0] == "none":
            raise UnknownRun(f"no claim was made for run {run}")
        return row[0] == "recorded"

    async def list_refusals(
        self, caller: Caller, item_ids: Sequence[str]
    ) -> dict[str, tuple[Refusal, ...]]:
        """What the tool gateway refused the runs that claimed these items, by item: the
        earlier claim's first, then in order. An item with none is left out."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT c.item_id, g.run, g.capability, g.target, g.reason, g.refused_at
                FROM gateway_refusals AS g JOIN claims AS c ON c.run = g.run
                WHERE c.item_id = ANY(%s)
                ORDER BY c.claimed_at, c.run, g.n
                """,
                (list(item_ids),),
            )
            found: dict[str, tuple[Refusal, ...]] = {}
            for row in await cur.fetchall():
                found[row[0]] = (*found.get(row[0], ()), Refusal(*row[1:]))
        return found

    # ---- the gateway's grants (migrations/0042_gateway_grants.sql, 0045) ----

    @staticmethod
    async def _fetch_grant(conn: Connection, grant_id: str) -> Grant:
        cur = await conn.execute(
            sql.SQL("SELECT {} FROM gateway_grants AS g WHERE g.id = %s").format(_GRANT),
            (grant_id,),
        )
        row = await cur.fetchone()
        assert row is not None
        return _grant(row[0])

    async def record_grant(self, caller: Caller, new: NewGrant, holder: str) -> tuple[str, Grant]:
        """Keep the board's copy of a grant the tool gateway made, or add to one it sent
        before: `recorded`; `ended` when this marked it ended; `updated` when this wrote its
        undo or its outcome alone; or `unchanged`; and the grant as it is now. Its first
        `kept` writes the operator's item about the change, held by `holder`. Raises
        UnknownRun for a run that was never claimed, and GrantConflict for a send that does
        not fit the grant as it is held. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT record_gateway_grant(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    new.id,
                    new.run,
                    new.capability,
                    new.target,
                    new.justification,
                    new.granted_by,
                    new.expires_at,
                    new.ended,
                    new.undo,
                    new.outcome,
                    holder,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            if row[0] == "none":
                raise UnknownRun(f"no claim was made for run {new.run}")
            refused = {
                "differs": f"grant {new.id} is recorded with other facts, which stay",
                "over": f"grant {new.id} has ended, and that stays as it is",
                "undo-differs": f"grant {new.id} is recorded with another undo, which stays",
                "no-undo": f"grant {new.id} has no undo, and an outcome needs one",
                "undone": f"the change of grant {new.id} is undone, and that stays as it is",
            }.get(row[0])
            if refused is not None:
                raise GrantConflict(refused)
            return row[0], await self._fetch_grant(conn, new.id)

    async def revoke_grant(self, caller: Caller, grant_id: str) -> tuple[str, Grant]:
        """Take a grant away, and have its change undone when it has an undo: `revoked`; or
        `repeat` for one revoked before and `ended` for one the gateway marked ended with no
        change left to undo, which change nothing; and the grant as it is now. Raises
        UnknownGrant when the gateway sent no such grant. The operator only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT revoke_gateway_grant(%s)", (grant_id,))
            row = await cur.fetchone()
            assert row is not None
            if row[0] == "none":
                raise UnknownGrant(f"no grant {grant_id}")
            return row[0], await self._fetch_grant(conn, grant_id)

    async def open_revokes(self, caller: Caller) -> list[str]:
        """The IDs of the grants the operator revoked that the gateway has not marked ended,
        or whose change has an undo and is not marked undone, the earliest revoke first."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT id FROM gateway_grants
                WHERE revoked_at IS NOT NULL
                  AND (
                      ended IS NULL
                      OR (undo IS NOT NULL AND outcome IS DISTINCT FROM 'undone')
                  )
                ORDER BY revoked_at, id
                """
            )
            return [row[0] for row in await cur.fetchall()]

    async def closed_item_grants(self, caller: Caller) -> list[str]:
        """The IDs of the grants whose run's item has closed and that the gateway still has
        to settle: not marked ended, or with an undo and no outcome. The earliest close
        first. A claim that ended while its item is open puts none here."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT g.id
                FROM gateway_grants AS g
                JOIN claims AS c ON c.run = g.run
                JOIN items AS i ON i.id = c.item_id
                WHERE i.closed_at IS NOT NULL
                  AND (g.ended IS NULL OR (g.undo IS NOT NULL AND g.outcome IS NULL))
                ORDER BY i.closed_at, g.id
                """
            )
            return [row[0] for row in await cur.fetchall()]

    async def standing_grants(self, caller: Caller) -> list[Grant]:
        """Every run's grants that are live (not ended, not revoked and not past their
        expiry) or whose change can still be undone (an undo, and not `undone`). The one that
        expires first comes first."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                sql.SQL(
                    """
                    SELECT {} FROM gateway_grants AS g
                    WHERE (g.ended IS NULL AND g.revoked_at IS NULL AND g.expires_at > now())
                       OR (g.undo IS NOT NULL AND g.outcome IS DISTINCT FROM 'undone')
                    ORDER BY g.expires_at, g.id
                    """
                ).format(_GRANT)
            )
            return [_grant(row[0]) for row in await cur.fetchall()]

    async def list_grants(
        self, caller: Caller, item_ids: Sequence[str]
    ) -> dict[str, tuple[Grant, ...]]:
        """What the tool gateway granted the runs that claimed these items, by item: the
        earlier claim's first, then oldest first. An item with none is left out."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                sql.SQL(
                    """
                SELECT c.item_id, {}
                FROM gateway_grants AS g JOIN claims AS c ON c.run = g.run
                WHERE c.item_id = ANY(%s)
                ORDER BY c.claimed_at, c.run, g.recorded_at, g.id
                """
                ).format(_GRANT),
                (list(item_ids),),
            )
            found: dict[str, tuple[Grant, ...]] = {}
            for row in await cur.fetchall():
                found[row[0]] = (*found.get(row[0], ()), _grant(row[1]))
        return found

    # ---- the gateway's approver items (migrations/0044_approver_kind.sql) ----

    async def open_approver(
        self, caller: Caller, request: str, run: str
    ) -> tuple[str, Item, dict[str, str]]:
        """Open the `approver` item of a request `run` made: `opened`; or `repeat` when it is
        open already and `closed` when it was open once, which open nothing. With it the item
        as it is now, and the alert labels of the `incident` item `run` holds, or none.
        Raises UnknownRun for a run that was never claimed. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT action, item, labels FROM open_approver(%s, %s)", (request, run)
            )
            row = await cur.fetchone()
            assert row is not None
            if row[0] == "none":
                raise UnknownRun(f"no claim was made for run {run}")
            item = await self._fetch(conn, row[1])
        assert item is not None
        return row[0], item, row[2]

    async def withdraw_approver(self, caller: Caller, item_id: str) -> tuple[bool, Item]:
        """Close an `approver` item as superseded, whether or not a run holds it: whether this
        closed it (False when it was closed before), and the item as it is now. Raises
        NotClosable for an item of another kind. The gateway only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT withdraw_approver(%s)", (item_id,))
            row = await cur.fetchone()
            assert row is not None
            if row[0] == "none":
                raise ItemNotFound(f"no item {item_id}")
            item = await self._fetch(conn, item_id)
        assert item is not None
        return row[0] == "withdrawn", item

    async def record_heartbeat(self, caller: Caller) -> datetime:
        """Record that the reconciler finished a pass, at the database's time. The
        reconciler only."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT record_heartbeat()")
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    # ---- the pause flag ----

    async def pause_state(self, caller: Caller) -> Pause | None:
        """The pause that stands, or None while the factory is not paused. Every tier."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT paused_at, paused_by, reason, incidents FROM pause")
            row = await cur.fetchone()
        return None if row is None else _pause(row)

    async def set_pause(self, caller: Caller, reason: str) -> tuple[Pause, bool]:
        """Pause the factory, at the database's time. The operator, or the reconciler. A
        pause of either that already stands is kept and returned with False; an incident's
        becomes the caller's, and names no incident any more."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT * FROM set_pause(%s)", (reason,))
            row = await cur.fetchone()
        assert row is not None
        return Pause(*row[:3]), row[3]

    async def pause_for_incident(
        self, caller: Caller, item_id: str, repo: str, number: int, reason: str
    ) -> tuple[str, Pause]:
        """Pause the factory for the open `incident` item the calling run holds, naming the
        merge it blames: `paused`; `added` to an incident's pause that stands; `repeat` when
        this incident is in it; or `kept` when the operator's or the reconciler's stands,
        which nothing changes. The pause is the one that stands now
        (migrations/0048_incident_pause.sql). A run only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT paused_at, paused_by, reason, incidents, action "
                "FROM pause_for_incident(%s, %s, %s, %s)",
                (item_id, repo, number, reason),
            )
            row = await cur.fetchone()
        assert row is not None
        return row[4], _pause(row[:4])

    async def lift_pause(self, caller: Caller) -> Pause | None:
        """Lift the pause, whoever set it, and return it, or None when the factory was not
        paused. The operator only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT paused_at, paused_by, reason, incidents FROM lift_pause()"
            )
            row = await cur.fetchone()
        return None if row is None else _pause(row)

    async def lift_incident_pause(
        self, caller: Caller
    ) -> tuple[str, Pause | None, tuple[dict[str, Any], ...]]:
        """Lift an incident's pause when the three checks hold for each of its incidents:
        `lifted`, with the item that tells the operator; `waiting` when one does not hold;
        `kept` for the operator's or the reconciler's pause; or `none` when none stands. With it
        the pause that was lifted or stands, and for an incident's its checks: per incident,
        `incident` and `failing`, the names of the checks that do not hold
        (migrations/0051_incident_pause_lift.sql). The reconciler only."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT paused_at, paused_by, reason, incidents, action, checks "
                "FROM lift_incident_pause()"
            )
            row = await cur.fetchone()
        assert row is not None
        return row[4], None if row[4] == "none" else _pause(row[:4]), tuple(row[5] or ())

    # ---- what the tick reports (migrations/0025_tick_status_and_run_records.sql) ----

    async def report_status(
        self, caller: Caller, pass_at: datetime, gate: str | None, snapshot: dict[str, Any]
    ) -> TickSnapshot:
        """Replace the tick's status with this pass's. The dispatcher only. The database
        keeps `gate_since` while the gate stays the stored one, sets it to `pass_at` when
        the gate changes, and stamps `received_at`."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                """
                INSERT INTO tick_status AS t (pass_at, gate, snapshot) VALUES (%s, %s, %s)
                ON CONFLICT (only_row) DO UPDATE
                    SET pass_at = EXCLUDED.pass_at,
                        gate = EXCLUDED.gate,
                        snapshot = EXCLUDED.snapshot
                RETURNING t.snapshot, t.pass_at, t.gate, t.gate_since, t.received_at
                """,
                (pass_at, gate, Jsonb(snapshot)),
            )
            row = await cur.fetchone()
        assert row is not None
        return TickSnapshot(**row)

    async def tick_status(self, caller: Caller) -> TickSnapshot | None:
        """The tick's last status, or None before its first report. The operator and the
        process tier."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                "SELECT snapshot, pass_at, gate, gate_since, received_at FROM tick_status"
            )
            row = await cur.fetchone()
        return None if row is None else TickSnapshot(**row)

    async def report_run(self, caller: Caller, record: NewRunRecord) -> tuple[RecordedRun, bool]:
        """Write a collected run's record onto its claim. The dispatcher only. Returns the
        stored record, and True when this call wrote it. The same record sent again changes
        nothing and returns False; raises UnknownRun for a run that was never claimed, and
        RecordConflict when the claim holds another record."""
        values = {column: getattr(record, column) for column in _RUN_RECORD_COLUMNS}
        for column in _RUN_RECORD_JSON:
            if values[column] is not None:
                values[column] = Jsonb(values[column])
        async with self._as(caller) as conn:
            cur = await conn.execute(
                "SELECT EXISTS (SELECT FROM claims WHERE run = %s)", (record.run,)
            )
            if await cur.fetchone() != (True,):
                raise UnknownRun(f"no claim was made for run {record.run}")
            cur = await conn.execute(
                sql.SQL(
                    "INSERT INTO run_records ({}) VALUES ({}) ON CONFLICT (run) DO NOTHING "
                    "RETURNING run"
                ).format(
                    sql.SQL(", ").join(sql.Identifier(column) for column in values),
                    sql.SQL(", ").join(sql.Placeholder(column) for column in values),
                ),
                values,
            )
            written = await cur.fetchone() is not None
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL("{} WHERE r.run = %s").format(_RECORDED_RUN), (record.run,)
            )
            row = await cur.fetchone()
        assert row is not None
        stored = _recorded_run(row)
        if not written and stored.record != record:
            raise RecordConflict(
                f"run {record.run} has a record already, and it differs from this one"
            )
        return stored, written

    async def run_records(
        self, caller: Caller, since: datetime, until: datetime
    ) -> list[RecordedRun]:
        """The runs' records the board received from `since` up to `until`, oldest first.
        The operator and the process tier."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    "{} WHERE r.recorded_at >= %s AND r.recorded_at < %s "
                    "ORDER BY r.recorded_at, r.run"
                ).format(_RECORDED_RUN),
                (since, until),
            )
            return [_recorded_run(row) for row in await cur.fetchall()]

    async def run_counts(self, caller: Caller, since: datetime) -> list[RunCount]:
        """The runs whose records the board received from `since` on, added up by stage,
        outcome and model. The operator and the process tier."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT i.kind, r.outcome, r.model, count(*), sum(r.minutes),
                       COALESCE(sum(r.cost_usd), 0),
                       count(*) FILTER (WHERE r.cost_usd IS NULL),
                       COALESCE(sum(GREATEST(r.w7_end - r.w7_start, 0)), 0)
                FROM run_records AS r
                JOIN claims AS c ON c.run = r.run
                JOIN items AS i ON i.id = c.item_id
                WHERE r.recorded_at >= %s
                GROUP BY 1, 2, 3
                ORDER BY 1, 2, 3
                """,
                (since,),
            )
            return [RunCount(*row) for row in await cur.fetchall()]

    async def first_run_record(self, caller: Caller) -> datetime | None:
        """When the board received its first run record, or None before one. Runs before it
        were never recorded. The operator and the process tier."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT min(recorded_at) FROM run_records")
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    # ---- the issue snapshot (migrations/0033_issue_snapshot.sql) ----

    async def report_issues(
        self, caller: Caller, repos: Sequence[str], issues: Sequence[NewSnapshotIssue]
    ) -> datetime:
        """Replace the snapshot of `repos` with `issues`: each repo's issues go, and these
        take their place, in one transaction. The reconciler only. Returns when the board
        received it, at the database's time. Raises InvalidItem for no repo, or an issue in
        a repo that is not named."""
        named = list(dict.fromkeys(repos))
        if not named:
            raise InvalidItem("a report names at least one repo")
        stray = next((issue for issue in issues if issue.repo not in named), None)
        if stray is not None:
            raise InvalidItem(f"issue {stray.repo}#{stray.number} is in a repo not named")
        async with self._as(caller) as conn:
            await conn.execute("DELETE FROM snapshot_issues WHERE repo = ANY(%s)", (named,))
            await conn.execute("DELETE FROM issue_snapshots WHERE repo = ANY(%s)", (named,))
            cur = await conn.execute(
                "INSERT INTO issue_snapshots (repo) SELECT unnest(%s::text[]) "
                "RETURNING received_at",
                (named,),
            )
            received = await cur.fetchall()
            if issues:
                await cur.executemany(
                    "INSERT INTO snapshot_issues "
                    "(repo, number, title, created_at, state, reason, labels, parent, "
                    "outside_sub_issues, order_list) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    [
                        (
                            issue.repo,
                            issue.number,
                            issue.title,
                            issue.created_at,
                            issue.state,
                            issue.reason,
                            list(issue.labels),
                            issue.parent,
                            issue.outside_sub_issues,
                            Jsonb([asdict(line) for line in issue.order_list]),
                        )
                        for issue in issues
                    ],
                )
        return received[0][0]

    async def issue_snapshot(self, caller: Caller) -> IssueSnapshot:
        """The reconciler's issue snapshot, for the page: the repos it covers with when each
        was received, and their open issues oldest first, each parent's open sub-issues
        under it. Empty before the first report. The operator and the process tier."""
        async with self._as(caller) as conn:
            cur = await conn.execute("SELECT repo, received_at FROM issue_snapshots ORDER BY repo")
            repos = tuple(SnapshotRepo(*row) for row in await cur.fetchall())
            cur = await conn.execute(
                "SELECT repo, number, title, created_at, state, reason, labels, parent, "
                "outside_sub_issues, order_list FROM snapshot_issues "
                "ORDER BY created_at, repo, number"
            )
            rows = await cur.fetchall()
        issues = [
            SnapshotIssue(
                repo=row[0],
                number=row[1],
                title=row[2],
                created_at=row[3],
                state=row[4],
                reason=row[5],
                labels=tuple(row[6]),
                parent=row[7],
                outside_sub_issues=row[8],
                order_list=tuple(SnapshotOrderLine(**line) for line in row[9]),
            )
            for row in rows
        ]
        return IssueSnapshot(repos, _nest(issues))

    # ---- the factory's history (homelab#3677) ----

    async def factory_history(
        self, caller: Caller, run: str, query: HistoryQuery, *, limit: int = MAX_HISTORY_ROWS
    ) -> History:
        """The claims made in the window, each with its run's record, and the items closed in
        it, with who closed them; newest first, at most `limit` of each. Read-only.

        For `process:gateway` only (NotPermitted for any other caller), and only for a
        `run` that holds a live assess claim (NoLiveAssessClaim): a claim that has not ended
        or run out, on an open assess item the run holds. Raises InvalidItem for a window that
        is empty, longer than MAX_HISTORY_DAYS or has no UTC offset, and for an issue or a PR
        with no repo."""
        if caller.identity != HISTORY_READER:
            raise NotPermitted(f"the factory's history is read by {HISTORY_READER} only")
        if query.since.tzinfo is None or query.until.tzinfo is None:
            raise InvalidItem("since and until need a UTC offset")
        if query.until <= query.since:
            raise InvalidItem("until is not after since")
        if query.until - query.since > timedelta(days=MAX_HISTORY_DAYS):
            raise InvalidItem(f"the window is at most {MAX_HISTORY_DAYS} days")
        if (query.issue is not None or query.pr is not None) and query.repo is None:
            raise InvalidItem("an issue or a PR needs its repo")
        about = {
            "repo": query.repo,
            "issue": None if query.issue is None else str(query.issue),
            "issue_number": query.issue,
            "pr": None if query.pr is None else str(query.pr),
            "since": query.since,
            "until": query.until,
            # One more than the cap, to tell whether rows were left out.
            "limit": limit + 1,
        }
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT EXISTS (
                    SELECT FROM claims AS c JOIN items AS i ON i.id = c.item_id
                    WHERE c.run = %s
                      AND c.ended_at IS NULL
                      AND c.expires_at > now()
                      AND i.kind = 'assess'
                      AND i.closed_at IS NULL
                      AND i.claimed_by = 'run:' || c.run
                )
                """,
                (run,),
            )
            if await cur.fetchone() != (True,):
                raise NoLiveAssessClaim(f"run {run} holds no live assess claim")
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {claim}, i.subject_type, i.subject_ref, i.subject_repo,
                       r.run AS record_run, {record}, r.recorded_at
                FROM claims AS c
                JOIN items AS i ON i.id = c.item_id
                LEFT JOIN run_records AS r ON r.run = c.run
                WHERE c.claimed_at >= %(since)s AND c.claimed_at < %(until)s
                  AND (%(stage)s::text IS NULL OR i.kind = %(stage)s::text)
                  AND {about}
                ORDER BY c.claimed_at DESC, c.run DESC
                LIMIT %(limit)s
                """
                ).format(
                    claim=_CLAIM,
                    record=sql.SQL(", ").join(
                        sql.Identifier("r", column) for column in _RUN_RECORD_COLUMNS[1:]
                    ),
                    about=_about("i"),
                ),
                about | {"stage": query.stage},
            )
            claims = [_history_claim(row) for row in await cur.fetchall()]
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {item} FROM items
                WHERE closed_at >= %(since)s AND closed_at < %(until)s
                  AND (%(kind)s::text IS NULL OR kind = %(kind)s::text)
                  AND {about}
                ORDER BY closed_at DESC, id DESC
                LIMIT %(limit)s
                """
                ).format(item=_ITEM, about=_about("items")),
                about | {"kind": query.kind},
            )
            items = [_item(row) for row in await cur.fetchall()]
        return History(
            claims=tuple(claims[:limit]),
            claims_more=len(claims) > limit,
            items=tuple(items[:limit]),
            items_more=len(items) > limit,
        )

    async def stats(self, caller: Caller) -> Stats:
        """Counts for the metrics: open items, closed ones, per issue, the queue and the
        claims, and no item's text."""
        async with self._as(caller) as conn:
            cur = await conn.execute(
                """
                SELECT assignee, urgent, deferred, waiting,
                       count(*), min(extract(epoch FROM created_at))::float8
                FROM (
                    SELECT assignee, urgent, created_at,
                           (not_before > now()) IS TRUE AS deferred,
                           EXISTS (
                               SELECT FROM item_after AS a
                               JOIN items AS before ON before.id = a.after_id
                               WHERE a.item_id = items.id AND before.closed_at IS NULL
                           ) AS waiting
                    FROM items WHERE closed_at IS NULL
                ) AS open_items
                GROUP BY 1, 2, 3, 4
                """
            )
            open_items = [OpenCount(*row) for row in await cur.fetchall()]
            cur = await conn.execute(
                """
                SELECT assignee, resolution, count(*)
                FROM items WHERE closed_at IS NOT NULL
                GROUP BY 1, 2
                """
            )
            closed_items = [ClosedCount(*row) for row in await cur.fetchall()]
            # An issue waits on the operator while one of these is open. A deferred or a
            # waiting item still counts: the issue is the operator's either way.
            cur = await conn.execute(
                """
                SELECT subject_repo, subject_ref, count(*)
                FROM items
                WHERE closed_at IS NULL AND assignee = 'operator'
                      AND subject_type = 'issue' AND holds
                GROUP BY 1, 2
                """
            )
            issues = [IssueCount(*row) for row in await cur.fetchall()]
            # The queue as the dispatcher reads it. An item's age in it is not its age: a
            # dated item, a released one and one that waited entered the queue later.
            cur = await conn.execute(
                """
                SELECT i.kind, i.urgent, count(*),
                       min(extract(epoch FROM GREATEST(
                           i.created_at,
                           i.not_before,
                           (SELECT max(c.ended_at) FROM claims AS c WHERE c.item_id = i.id),
                           (
                               SELECT max(before.closed_at)
                               FROM item_after AS a JOIN items AS before ON before.id = a.after_id
                               WHERE a.item_id = i.id
                           )
                       )))::float8
                FROM claimable AS q JOIN items AS i ON i.id = q.id
                GROUP BY 1, 2
                """
            )
            queue = [QueueCount(*row) for row in await cur.fetchall()]
            cur = await conn.execute(
                """
                SELECT i.kind, COALESCE(c.ending, 'running'), COALESCE(c.reason, ''), count(*)
                FROM claims AS c JOIN items AS i ON i.id = c.item_id
                GROUP BY 1, 2, 3
                """
            )
            claims = [ClaimCount(*row) for row in await cur.fetchall()]
            cur = await conn.execute("SELECT count(*) FROM fix_forward WHERE at_limit")
            at_limit = await cur.fetchone()
            assert at_limit is not None
            cur = await conn.execute(
                "SELECT extract(epoch FROM beat_at)::float8 FROM heartbeats "
                "WHERE process = 'reconciler'"
            )
            beat = await cur.fetchone()
            cur = await conn.execute("SELECT EXISTS (SELECT FROM pause)")
            paused = await cur.fetchone()
            assert paused is not None
            cur = await conn.execute("SELECT repo, number::text, state FROM snapshot_issues")
            issue_states = [IssueStateRow(*row) for row in await cur.fetchall()]
            # Against the clock, not the transaction's start: a report that committed after
            # this transaction began is seen here, and its age is never below 0.
            cur = await conn.execute(
                "SELECT repo, GREATEST(extract(epoch FROM clock_timestamp() - received_at), 0)"
                "::float8 FROM issue_snapshots"
            )
            ages = [SnapshotAge(*row) for row in await cur.fetchall()]
            # The tick's last status, for its gauges (homelab#4144).
            status = await conn.cursor(row_factory=dict_row).execute(
                "SELECT snapshot, pass_at, gate, gate_since, received_at FROM tick_status"
            )
            tick = await status.fetchone()
            # Each issue's last assess close, as last_assessments picks it, when it closed in
            # the window: its done-when rows counted by state and kind (homelab#3783). The
            # window is the same before or after the pick: an issue whose last close is
            # older has no close in it. A result with no rows, or none, gives no row here.
            cur = await conn.execute(
                """
                SELECT last.subject_repo, last.subject_ref,
                       COALESCE(last.result ->> 'outcome', ''),
                       entry.value ->> 'state', COALESCE(entry.value ->> 'kind', ''),
                       count(*)
                FROM (
                    SELECT DISTINCT ON (subject_repo, subject_ref)
                           subject_repo, subject_ref, result
                    FROM items
                    WHERE kind = 'assess' AND closed_at IS NOT NULL
                      AND subject_type = 'issue'
                      AND closed_at >= now() - make_interval(days => %s)
                    ORDER BY subject_repo, subject_ref, closed_at DESC, id
                ) AS last
                CROSS JOIN LATERAL jsonb_array_elements(
                    CASE WHEN jsonb_typeof(last.result -> 'done_when') = 'array'
                         THEN last.result -> 'done_when' END
                ) AS entry (value)
                WHERE jsonb_typeof(entry.value) = 'object'
                  AND entry.value ->> 'state' IS NOT NULL
                GROUP BY 1, 2, 3, 4, 5
                """,
                (DONE_WHEN_DAYS,),
            )
            done_when = [DoneWhenCount(*row) for row in await cur.fetchall()]
        return Stats(
            tuple(open_items),
            tuple(closed_items),
            tuple(issues),
            tuple(queue),
            tuple(claims),
            at_limit[0],
            None if beat is None else beat[0],
            paused[0],
            tuple(issue_states),
            tuple(ages),
            None if tick is None else TickSnapshot(**tick),
            tuple(done_when),
        )

    async def list_replies(self, caller: Caller, item_id: str) -> list[Reply]:
        """An item's replies, oldest first."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                "SELECT * FROM replies WHERE item_id = %s ORDER BY created_at, id", (item_id,)
            )
            return [_reply(row) for row in await cur.fetchall()]

    async def last_closed_offering(
        self, caller: Caller, subject: Subject, kind: str, option: str
    ) -> Item | None:
        """The item of the kind whose subject this is and whose `options` offered the
        option, that closed last; None when none has closed. With no limit, unlike
        `list_about`: a check that the operator's last word on a question is the one named
        must see every answer to it (homelab#3643)."""
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT {} FROM items
                WHERE subject_type = %(type)s::text
                  AND subject_ref = %(ref)s::text
                  AND subject_repo IS NOT DISTINCT FROM %(repo)s::text
                  AND kind = %(kind)s::text
                  AND closed_at IS NOT NULL
                  AND fields -> 'options' @> jsonb_build_array(%(option)s::text)
                ORDER BY closed_at DESC, id DESC
                LIMIT 1
                """
                ).format(_ITEM),
                {
                    "type": subject.type,
                    "ref": subject.ref,
                    "repo": subject.repo,
                    "kind": kind,
                    "option": option,
                },
            )
            row = await cur.fetchone()
        return None if row is None else _item(row)

    async def list_about(
        self, caller: Caller, subject: Subject, *, limit: int = 50
    ) -> list[tuple[Item, list[Reply]]]:
        """Every item about the subject, open and closed, each with its replies; oldest
        first, and the newest `limit` when there are more.

        About an issue is an item whose subject it is, of any assignee, and an operator's
        item about something else that names it as its ticket (a `pr-approve` or `pr-merge`
        item, a keyed item). A `deploy-check` that lists the issue is not included: it is
        about its PR. Written out here, as `item_issues()` is no tier's to call.
        """
        async with self._as(caller) as conn:
            cur = await conn.cursor(row_factory=dict_row).execute(
                sql.SQL(
                    """
                SELECT * FROM (
                    SELECT {} FROM items
                    WHERE (
                            subject_type = %(type)s::text
                            AND subject_ref = %(ref)s::text
                            AND subject_repo IS NOT DISTINCT FROM %(repo)s::text
                          )
                       OR (
                            %(type)s::text = 'issue'
                            AND assignee = 'operator'
                            AND subject_type IS DISTINCT FROM 'issue'
                            AND fields #>> '{{ticket,repo}}' = %(repo)s::text
                            AND fields #>> '{{ticket,number}}' = %(ref)s::text
                          )
                    ORDER BY created_at DESC, id DESC
                    LIMIT %(limit)s
                ) AS about
                ORDER BY created_at, id
                """
                ).format(_ITEM),
                {"type": subject.type, "ref": subject.ref, "repo": subject.repo, "limit": limit},
            )
            items = [_item(row) for row in await cur.fetchall()]
            cur = await conn.cursor(row_factory=dict_row).execute(
                "SELECT * FROM replies WHERE item_id = ANY(%s) ORDER BY created_at, id",
                ([item.id for item in items],),
            )
            replies: dict[str, list[Reply]] = {item.id: [] for item in items}
            for row in await cur.fetchall():
                replies[row["item_id"]].append(_reply(row))
        return [(item, replies[item.id]) for item in items]
