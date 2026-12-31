"""What the overview pages show, read from the store.

`read` reads as the signed-in operator, so a page sees what the operator's tier sees and no
more. It only reads: the claims that ran out are the dispatcher's to count, not the pages'.

What an item shows is `server.view`'s, the same command and options the operator's tools
return. The templates (`templates/*.html`) escape every value.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from factory_board.kinds import GITHUB_URL, OperatorKind, SeatStatus, SubjectType, TickStatus
from factory_board.server import view
from factory_board.store import (
    Caller,
    Claim,
    Claimable,
    IssueSnapshot,
    Item,
    Pause,
    RunCount,
    SnapshotIssue,
    Store,
    TickSnapshot,
)

# The path of a subject on GitHub, by its type. An alert or a finding has no page there.
_GITHUB_PATHS = {"issue": "issues", "pr": "pull"}

# A claim runs out this long after its run's cap (`claim_item`, migrations/0031).
_PAST_THE_CAP = timedelta(minutes=10)

# The periods the runs are added up over.
_PERIODS = (("Last 24 hours", timedelta(hours=24)), ("Last 7 days", timedelta(days=7)))

# You's headings, in its order: what can be done now, the urgent items before the others by
# kind, then what can't. Each with whether its items are of several kinds.
_URGENT = "Urgent"
_BY_HAND = "By hand"
_WAITING = "Waiting on another item"
_DEFERRED = "Deferred"
_HEADINGS = {
    _URGENT: True,
    "Decisions": False,
    "Sessions": False,
    _BY_HAND: True,
    "Approvals": True,
    _WAITING: True,
    _DEFERRED: True,
}
# A kind that is not here is a step by hand, so no item is ever left out.
_KIND_HEADINGS = {
    OperatorKind.DECISION.value: "Decisions",
    OperatorKind.SESSION.value: "Sessions",
    OperatorKind.PR_APPROVE.value: "Approvals",
    OperatorKind.PR_MERGE.value: "Approvals",
}


@dataclass(frozen=True)
class About:
    """What an item is about: its label, and its page on GitHub when it has one."""

    label: str
    url: str | None = None
    # `repo#101`, for what has a page on GitHub.
    short: str | None = None


@dataclass(frozen=True)
class OperatorEntry:
    """One of the operator's open items."""

    id: str
    kind: str
    about: About
    # The issue it is about, by its repo and number; None when it is about anything else.
    issue: tuple[str, int] | None
    created_at: datetime
    urgent: bool
    # Set while the item's `not_before` is ahead.
    deferred_until: datetime | None
    # The open items it waits on.
    waiting_on: tuple[str, ...]
    # False when the stored fields do not fit the item's kind any more: what follows is
    # then empty.
    fits: bool
    summary: str = ""
    # Where the step is done: the machine, or the place its writer named.
    where: str | None = None
    commands: tuple[str, ...] = ()
    # True when the command is its writer's own text, not built from checked fields.
    free_text: bool = False
    url: str | None = None
    options: tuple[str, ...] = ()
    # The number of the option a decision's writer recommends, from 1, and why.
    recommended: int | None = None
    recommended_reason: str | None = None


@dataclass(frozen=True)
class Group:
    """The operator's open items under one of You's headings."""

    title: str
    # True when they may be of several kinds, so each one's line names its own.
    mixed: bool
    items: tuple[OperatorEntry, ...]


@dataclass(frozen=True)
class Stream:
    """The open decisions of one work stream."""

    # The stream's issue; None for Other, the decisions of no stream.
    about: About | None
    # The issue's title; None when the snapshot does not hold the issue (it is closed).
    title: str | None
    decisions: tuple[OperatorEntry, ...]


@dataclass(frozen=True)
class QueueEntry:
    """An item of a stage that a run may be started on now."""

    id: str
    stage: str
    about: About
    created_at: datetime
    urgent: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Progress:
    """How far a run is, as the tick's last pass saw it. Counts and names only."""

    turns: int
    # The tool calls by the tool's name: `Bash 6, Read 3`. Empty for none.
    tools: str
    last_event_at: datetime | None


@dataclass(frozen=True)
class Seat:
    """A run that is going, by its claim."""

    # None on a claim made before claims carried a seat.
    seat: str | None
    stage: str
    item_id: str
    about: About
    urgent: bool
    minutes: int
    cap_minutes: int
    # The claim ran out, and the dispatcher has not counted it yet.
    ran_out: bool
    # None while the tick has reported nothing about this run.
    progress: Progress | None


@dataclass(frozen=True)
class Window:
    """A usage window, as the tick read it."""

    name: str
    points: float
    resets_at: datetime | None


@dataclass(frozen=True)
class Tick:
    """The tick's last pass."""

    at: datetime
    # The gate that held the dispatcher, if one did, and since which pass that is so.
    gate: str | None
    gate_since: datetime
    # What the dispatcher did, and the item it claimed. None when the stored status does not
    # read as one any more, and there is then no window either.
    action: str | None
    item_id: str | None
    windows: tuple[Window, ...]


@dataclass(frozen=True)
class Ready:
    """How many items of a stage a run may be started on now."""

    stage: str
    count: int
    urgent: int
    # When the oldest of them was written.
    oldest: datetime


@dataclass(frozen=True)
class Waiting:
    """The operator's open items in counts."""

    open: int
    # Neither deferred nor waiting on another item, and when the oldest of these was written.
    now: int
    oldest: datetime | None
    urgent: int
    deferred: int
    waiting: int


@dataclass(frozen=True)
class Spent:
    """Recorded runs, added up."""

    stage: str
    runs: int
    # `ready 2, gave-up 1`.
    outcomes: str
    minutes: float
    cost_usd: float
    uncosted: int
    w7_points: float


@dataclass(frozen=True)
class Period:
    """The runs recorded over a period: in all, by the model they started on, by stage."""

    name: str
    total: Spent
    models: str
    stages: tuple[Spent, ...]


@dataclass(frozen=True)
class Factory:
    """What the factory is doing, and its four metric groups."""

    pause: Pause | None
    seats: tuple[Seat, ...]
    # None before the tick's first report.
    tick: Tick | None
    # By stage, in the queue's order.
    ready: tuple[Ready, ...]
    waiting: Waiting
    # When the first run was recorded; None before one. No earlier run is counted.
    counted_since: datetime | None
    periods: tuple[Period, ...]


@dataclass(frozen=True)
class Overview:
    """The pages' data, and when it was read."""

    read_at: datetime
    # The operator's open items under You's headings, in its order. None is empty.
    groups: tuple[Group, ...]
    # Every open decision by its work stream, Other last. None is empty.
    streams: tuple[Stream, ...]
    # In the order the dispatcher takes them.
    queue: tuple[QueueEntry, ...]
    issues: IssueSnapshot
    factory: Factory

    @property
    def decisions(self) -> int:
        """How many decisions are open."""
        return sum(len(stream.decisions) for stream in self.streams)


def _short(repo: str, number: int | str) -> str:
    return f"{repo.rpartition('/')[2]}#{number}"


def _about(item: Item) -> About:
    subject = item.subject
    if subject is None:
        # The day's items and a bug seen in passing have a key only.
        return About(item.key or "nothing named")
    if subject.repo is None:
        return About(f"{subject.type} {subject.ref}")
    path = _GITHUB_PATHS.get(subject.type)
    if path is None:
        return About(f"{subject.type} {subject.repo} {subject.ref}")
    return About(
        f"{subject.type} {subject.repo}#{subject.ref}",
        f"{GITHUB_URL}/{subject.repo}/{path}/{subject.ref}",
        _short(subject.repo, subject.ref),
    )


def _issue(item: Item) -> tuple[str, int] | None:
    subject = item.subject
    if subject is None or subject.type != SubjectType.ISSUE.value or subject.repo is None:
        return None
    # A CHECK holds an issue's ref to a number.
    return subject.repo, int(subject.ref)


def _operator_entry(item: Item, now: datetime) -> OperatorEntry:
    deferred = item.not_before is not None and item.not_before > now
    entry = OperatorEntry(
        id=item.id,
        kind=item.kind,
        about=_about(item),
        issue=_issue(item),
        created_at=item.created_at,
        urgent=item.urgent,
        deferred_until=item.not_before if deferred else None,
        waiting_on=item.waiting_on,
        fits=False,
    )
    try:
        shown = view(item)
    except (ToolError, ValueError):
        # One item that can't be shown does not cost the operator the page.
        return entry
    if item.kind == OperatorKind.DECISION.value:
        fields = shown["fields"]
        entry = replace(
            entry,
            options=tuple(fields["options"]),
            recommended=fields.get("recommended"),
            recommended_reason=fields.get("recommended_reason"),
        )
    return replace(
        entry,
        fits=True,
        summary=shown["summary"],
        where=shown.get("place") or shown["machine"],
        commands=tuple(shown["commands"]),
        free_text=shown["free_text"],
        url=shown["url"],
    )


def _heading(entry: OperatorEntry) -> str:
    if entry.deferred_until is not None:
        return _DEFERRED
    if entry.waiting_on:
        return _WAITING
    if entry.urgent:
        return _URGENT
    return _KIND_HEADINGS.get(entry.kind, _BY_HAND)


def _groups(entries: Sequence[OperatorEntry]) -> tuple[Group, ...]:
    """The operator's open items under You's headings, each in the order of `entries`."""
    found: dict[str, list[OperatorEntry]] = {}
    for entry in entries:
        found.setdefault(_heading(entry), []).append(entry)
    return tuple(
        Group(title, mixed, tuple(found[title]))
        for title, mixed in _HEADINGS.items()
        if title in found
    )


def _flat(issues: Sequence[SnapshotIssue]) -> Iterator[SnapshotIssue]:
    for issue in issues:
        yield issue
        yield from _flat(issue.sub_issues)


def _stream_of(issue: SnapshotIssue | None) -> tuple[str, int] | None:
    """The work stream of an issue: its parent, or itself when it has open sub-issues, in its
    own repo or elsewhere. None for an issue with neither, or not in the snapshot."""
    if issue is None:
        return None
    if issue.parent is not None:
        return issue.repo, issue.parent
    if issue.sub_issues or issue.outside_sub_issues:
        return issue.repo, issue.number
    return None


def _streams(entries: Sequence[OperatorEntry], snapshot: IssueSnapshot) -> tuple[Stream, ...]:
    """The decisions among `entries` by work stream: the stream of the first one first, and
    Other last."""
    issues = {(issue.repo, issue.number): issue for issue in _flat(snapshot.issues)}
    found: dict[tuple[str, int], list[OperatorEntry]] = {}
    other: list[OperatorEntry] = []
    for entry in entries:
        if entry.kind != OperatorKind.DECISION.value:
            continue
        stream = None if entry.issue is None else _stream_of(issues.get(entry.issue))
        if stream is None:
            other.append(entry)
        else:
            found.setdefault(stream, []).append(entry)
    streams: list[Stream] = []
    for (repo, number), decisions in found.items():
        issue = issues.get((repo, number))
        about = About(
            f"{repo}#{number}", f"{GITHUB_URL}/{repo}/issues/{number}", _short(repo, number)
        )
        streams.append(Stream(about, None if issue is None else issue.title, tuple(decisions)))
    if other:
        streams.append(Stream(None, None, tuple(other)))
    return tuple(streams)


def _queue_entry(claimable: Claimable) -> QueueEntry:
    item = claimable.item
    return QueueEntry(
        id=item.id,
        stage=item.kind,
        about=_about(item),
        created_at=item.created_at,
        urgent=item.urgent,
        reasons=item.reasons,
    )


def _listed(counts: Mapping[str, int]) -> str:
    """Counts by name, the highest first: `Bash 6, Read 3`."""
    ranked = sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))
    return ", ".join(f"{name} {count}" for name, count in ranked)


def _status(snapshot: TickSnapshot) -> TickStatus | None:
    """The stored snapshot as the status it was reported as, or None when it is not one."""
    try:
        return TickStatus.model_validate_json(json.dumps(snapshot.snapshot))
    except ValidationError:
        return None


def _tick(snapshot: TickSnapshot, status: TickStatus | None) -> Tick:
    windows: list[Window] = []
    if status is not None and status.usage is not None:
        usage = status.usage
        for name, window in (("5-hour", usage.w5), ("Weekly", usage.w7)):
            if window is not None:
                windows.append(Window(name, window.points, window.resets_at))
    return Tick(
        at=snapshot.pass_at,
        gate=snapshot.gate,
        gate_since=snapshot.gate_since,
        action=None if status is None else status.decision.action,
        item_id=None if status is None else status.decision.item,
        windows=tuple(windows),
    )


def _progress(seat: SeatStatus, pass_at: datetime) -> Progress:
    age = seat.last_event_age_seconds
    return Progress(
        turns=seat.turns,
        tools=_listed(seat.tool_calls),
        # The age is the pass's: the time it stands for does not move with the page's.
        last_event_at=None if age is None else pass_at - timedelta(seconds=age),
    )


def _seat(claim: Claim, item: Item, progress: Progress | None, now: datetime) -> Seat:
    cap = claim.expires_at - claim.claimed_at - _PAST_THE_CAP
    return Seat(
        seat=claim.seat,
        stage=claim.stage,
        item_id=claim.item_id,
        about=_about(item),
        urgent=claim.urgent,
        minutes=max(0, int((now - claim.claimed_at).total_seconds() // 60)),
        cap_minutes=round(cap.total_seconds() / 60),
        ran_out=claim.expires_at <= now,
        progress=progress,
    )


def _ready(queue: Sequence[QueueEntry]) -> tuple[Ready, ...]:
    stages: dict[str, list[QueueEntry]] = {}
    for entry in queue:
        stages.setdefault(entry.stage, []).append(entry)
    return tuple(
        Ready(
            stage=stage,
            count=len(entries),
            urgent=sum(entry.urgent for entry in entries),
            oldest=min(entry.created_at for entry in entries),
        )
        for stage, entries in stages.items()
    )


def _waiting(items: Sequence[OperatorEntry]) -> Waiting:
    now = [item for item in items if item.deferred_until is None and not item.waiting_on]
    return Waiting(
        open=len(items),
        now=len(now),
        oldest=min((item.created_at for item in now), default=None),
        urgent=sum(item.urgent for item in items),
        deferred=sum(item.deferred_until is not None for item in items),
        waiting=sum(bool(item.waiting_on) for item in items),
    )


def _spent(stage: str, rows: Sequence[RunCount]) -> Spent:
    outcomes: Counter[str] = Counter()
    for row in rows:
        outcomes[row.outcome] += row.runs
    return Spent(
        stage=stage,
        runs=sum(row.runs for row in rows),
        outcomes=_listed(outcomes),
        minutes=sum(row.minutes for row in rows),
        cost_usd=sum(row.cost_usd for row in rows),
        uncosted=sum(row.uncosted for row in rows),
        w7_points=sum(row.w7_points for row in rows),
    )


def _period(name: str, rows: Sequence[RunCount]) -> Period:
    models: Counter[str] = Counter()
    for row in rows:
        models[row.model or "not named"] += row.runs
    stages = {row.stage: [other for other in rows if other.stage == row.stage] for row in rows}
    return Period(
        name=name,
        total=_spent("all", rows),
        models=_listed(models),
        stages=tuple(_spent(stage, stages[stage]) for stage in sorted(stages)),
    )


async def _factory(
    store: Store,
    caller: Caller,
    now: datetime,
    operator: Sequence[OperatorEntry],
    queue: Sequence[QueueEntry],
) -> Factory:
    snapshot = await store.tick_status(caller)
    status = None if snapshot is None else _status(snapshot)
    progress: dict[str, Progress] = {}
    if snapshot is not None and status is not None:
        # By the run, not the seat: the seat may have another run since the pass.
        progress = {seat.run: _progress(seat, snapshot.pass_at) for seat in status.seats or ()}
    seats: list[Seat] = []
    for claim in await store.running_claims(caller):
        # A few at most, one a seat.
        item = await store.get_item(caller, claim.item_id)
        seats.append(_seat(claim, item, progress.get(claim.run), now))
    return Factory(
        pause=await store.pause_state(caller),
        seats=tuple(seats),
        tick=None if snapshot is None else _tick(snapshot, status),
        ready=_ready(queue),
        waiting=_waiting(operator),
        counted_since=await store.first_run_record(caller),
        periods=tuple(
            [_period(name, await store.run_counts(caller, now - span)) for name, span in _PERIODS]
        ),
    )


async def read(store: Store, caller: Caller, now: datetime) -> Overview:
    """The pages' data at `now`, as the caller's tier reads it."""
    items = await store.list_open(caller, assignee="operator", include_deferred=True)
    entries = [_operator_entry(item, now) for item in items]
    # The store lists the waiting items last; the deferred ones go after them.
    entries.sort(key=lambda entry: entry.deferred_until is not None)
    queue = [_queue_entry(claimable) for claimable in await store.list_claimable(caller)]
    issues = await store.issue_snapshot(caller)
    return Overview(
        read_at=now,
        groups=_groups(entries),
        streams=_streams(entries, issues),
        queue=tuple(queue),
        issues=issues,
        factory=await _factory(store, caller, now, entries, queue),
    )


def relative(when: datetime, now: datetime) -> str:
    """`when` against `now`, in the largest whole unit: `3 h ago`, `in 2 d`."""
    seconds = (when - now).total_seconds()
    size = abs(seconds)
    if size < 60:
        return "just now" if seconds <= 0 else "in less than 1 min"
    if size < 3600:
        amount = f"{int(size // 60)} min"
    elif size < 86400:
        amount = f"{int(size // 3600)} h"
    else:
        amount = f"{int(size // 86400)} d"
    return f"{amount} ago" if seconds < 0 else f"in {amount}"


def stamp(when: datetime, now: datetime) -> str:
    """A time as the pages show it: in UTC, and relative to `now`."""
    return f"{when.astimezone(UTC):%Y-%m-%d %H:%M} UTC ({relative(when, now)})"
