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
from enum import IntEnum
from typing import Any, cast

from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from factory_board.kinds import (
    GITHUB_URL,
    IssueState,
    KubectlVerb,
    Machine,
    OperatorKind,
    SeatStatus,
    StageKind,
    Steps,
    SubjectType,
    Ticket,
    TickStatus,
)
from factory_board.server import held_by_a_person, view
from factory_board.store import (
    UNMARKED_ASSIGNEES,
    Caller,
    Claim,
    GatewayRun,
    Grant,
    IssueSnapshot,
    Item,
    PastClaim,
    Pause,
    RunCount,
    SnapshotIssue,
    SnapshotOrderLine,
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

# What the gateway runs of a `kubectl` item (`request_run`, migrations/0021).
_GATEWAY_RUNS = (KubectlVerb.ROLLOUT_RESTART, KubectlVerb.CREATE_JOB, KubectlVerb.ANNOTATE)


class Holder(IntEnum):
    """What can hold an issue's work up. Of several, Streams names the lowest."""

    # The operator's.
    DECISION = 1
    SESSION = 2
    BY_HAND = 3
    APPROVAL = 4
    # The agents'.
    RUNNING = 5
    QUEUED = 6
    # A stage's item is open by the snapshot, and none on the issue is running or queued: it is
    # on the issue's pull request, or not ready for a run.
    PIPELINE = 7
    DATE = 8
    # None of the above: the snapshot's reason stands for it.
    REASON = 9
    # Nothing is known: the open sub-issues are in repos the snapshot does not cover.
    OUTSIDE = 10

    @property
    def operators(self) -> bool:
        """Whether the work waits on the operator."""
        return self <= Holder.APPROVAL


# A kind that is not here is a step by hand, as on You.
_KIND_HOLDERS = {
    OperatorKind.DECISION.value: Holder.DECISION,
    OperatorKind.SESSION.value: Holder.SESSION,
    OperatorKind.PR_APPROVE.value: Holder.APPROVAL,
    OperatorKind.PR_MERGE.value: Holder.APPROVAL,
}
# An issue in any other state has its reason shown.
_STATE_HOLDERS = {
    IssueState.PIPELINE.value: Holder.PIPELINE,
    IssueState.WAITING.value: Holder.DATE,
}
# The word a holder is shown under. REASON and OUTSIDE have none.
_HOLDER_TAGS = {
    Holder.DECISION: "Decision",
    Holder.SESSION: "Session",
    Holder.BY_HAND: "By hand",
    Holder.APPROVAL: "Approval",
    Holder.RUNNING: "Agents",
    Holder.QUEUED: "Agents",
    Holder.PIPELINE: "Agents",
    Holder.DATE: "Date",
}

# Floor's machines: the line an issue goes down, and every other stage beside it, so none is
# ever left out. `merge` is no stage: the merge script takes its items, with no claim.
_LINE = (
    StageKind.ASSESS,
    StageKind.PLAN,
    StageKind.WORK,
    StageKind.REVIEW,
    StageKind.DEPLOY_CHECK,
)
_BESIDE = tuple(kind for kind in StageKind if kind not in (*_LINE, StageKind.MERGE))
# How many stream colours the stylesheet has (`.c1` and on).
STREAM_COLOURS = 7
# How far back Floor's replay goes, in whole hours.
REPLAY = timedelta(hours=6)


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
    # Every issue it names: that one, and its ticket's when that is another.
    issues: tuple[tuple[str, int], ...]
    # False when its issue can go on without it.
    holds: bool
    created_at: datetime
    urgent: bool
    # Set while the item's `not_before` is ahead.
    deferred_until: datetime | None
    # The open items it waits on.
    waiting_on: tuple[str, ...]
    # Who holds it, when that is a process: it closes the item itself, and reads the replies.
    process: str | None
    # The verbs that apply to it now, by name.
    verbs: frozenset[str]
    # The gateway's run of its command, once the operator asked for one.
    run: GatewayRun | None
    # False when the stored fields do not fit the item's kind any more: what follows is
    # then empty.
    fits: bool
    summary: str = ""
    # Where the step is done: the machine, or the place its writer named.
    where: str | None = None
    commands: tuple[str, ...] = ()
    # True when the command is its writer's own text, not built from checked fields.
    free_text: bool = False
    # Where the steps are written, of an item with no command; `url` links to the file.
    steps: Steps | None = None
    url: str | None = None
    options: tuple[str, ...] = ()
    # The number of the option a decision's writer recommends, from 1, and why.
    recommended: int | None = None
    recommended_reason: str | None = None
    # For each option, in their order, the label of the fact it asks for; None for no fact.
    fact_labels: tuple[str | None, ...] = ()

    @property
    def by_hand(self) -> bool:
        """Whether it is a step by hand, which ends in one of three ways."""
        return self.kind not in _KIND_HEADINGS

    @property
    def doable(self) -> bool:
        """Whether it can be done now: it is neither deferred nor waiting on another item."""
        return self.deferred_until is None and not self.waiting_on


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
class Hold:
    """One thing that holds an issue's work up."""

    holder: Holder
    # Its place among those with the same holder: the lowest is named.
    place: int
    text: str
    # The issue it is found on.
    about: About
    # Of an operator's item that is not deferred: whether it is urgent, and whether it waits on
    # another item.
    urgent: bool = False
    waiting: bool = False
    # When the item was written.
    since: datetime | None = None
    # The date of a deferred item.
    until: datetime | None = None

    @property
    def tag(self) -> str | None:
        return _HOLDER_TAGS.get(self.holder)


@dataclass(frozen=True)
class StreamRow:
    """An open issue on Streams, and what holds it up."""

    # None for Other.
    about: About | None
    title: str
    hold: Hold
    # Whether an urgent item of the operator's holds it, the one that `hold` names or not.
    urgent: bool
    # How many of its open sub-issues are in repos the snapshot does not cover.
    outside: int


@dataclass(frozen=True)
class Chunk:
    """A line of a parent issue's Order list that is not struck."""

    number: int
    text: str
    closed: bool
    # Its sub-issue; None while none is filed.
    about: About | None
    # That sub-issue and what holds it up; None for a closed chunk, and for a sub-issue that the
    # snapshot does not hold.
    row: StreamRow | None


@dataclass(frozen=True)
class StreamLine:
    """A line of Streams: a parent issue, or Other, and what is listed under it."""

    row: StreamRow
    # The open issues under it, but those that one of `chunks` shows.
    issues: tuple[StreamRow, ...]
    # The chunks of the parent's Order list, in its order. None is empty.
    chunks: tuple[Chunk, ...] = ()

    @property
    def done(self) -> int:
        """How many of its chunks are closed."""
        return sum(chunk.closed for chunk in self.chunks)

    @property
    def next_chunk(self) -> Chunk | None:
        """The first chunk in the list's order that is not closed."""
        return next((chunk for chunk in self.chunks if not chunk.closed), None)


@dataclass(frozen=True)
class QueueEntry:
    """An open item of a stage that no run holds."""

    id: str
    stage: str
    about: About
    # As an operator's entry has these.
    issue: tuple[str, int] | None
    created_at: datetime
    urgent: bool
    # Whether the operator marked it as the next of its stage's queue.
    next: bool
    deferred_until: datetime | None
    waiting_on: tuple[str, ...]
    verbs: frozenset[str]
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
    # As an operator's entry has it, and the verbs that apply to the item.
    issue: tuple[str, int] | None
    verbs: frozenset[str]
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
class Mark:
    """How Floor tells the items of one work stream from the others."""

    # No two streams on the page share a letter. They may share a colour, when there are more
    # of them than colours.
    letter: str
    # From 1 to STREAM_COLOURS.
    colour: int
    # The stream's issue, and its title; None when the snapshot does not hold it.
    about: About
    title: str | None


@dataclass(frozen=True)
class Crate:
    """An item as Floor shows it."""

    id: str
    about: About
    # The title of the issue it is for; None when that is not known or not in the snapshot.
    title: str | None
    # None for an item of no work stream.
    mark: Mark | None
    urgent: bool
    # As a queue's entry has it. False once a run holds the item: it is in no queue then.
    next: bool


@dataclass(frozen=True)
class Job:
    """A run on Floor: its item, and its claim as the factory's page has it."""

    crate: Crate
    seat: Seat


@dataclass(frozen=True)
class Station:
    """A stage on Floor. With no job it is idle."""

    stage: str
    # One a run: a normal and an urgent one may go side by side.
    jobs: tuple[Job, ...]
    # The items a run may be started on now, in the order the dispatcher takes them.
    queue: tuple[Crate, ...]


@dataclass(frozen=True)
class PastRun:
    """A run in Floor's replay, by its claim."""

    stage: str
    # What its crate is, the same one for every run on an issue: the issue the item is for, or
    # what the item is about when it is for none.
    about: About
    # As a crate on the page has these.
    title: str | None
    mark: Mark | None
    urgent: bool
    started: datetime
    # The time of the page for a run that is going.
    ended: datetime
    cap_minutes: int


@dataclass(frozen=True)
class Replay:
    """The runs of the last hours, which Floor's script (`templates/floor.js`) plays."""

    since: datetime
    until: datetime
    # In the order they started. One that was going at `since` is among them.
    runs: tuple[PastRun, ...]

    @property
    def hours(self) -> int:
        return int((self.until - self.since).total_seconds() // 3600)


@dataclass(frozen=True)
class Floor:
    """What each stage works on and has queued, what waits on the operator, and the runs of the
    last hours."""

    line: tuple[Station, ...]
    beside: tuple[Station, ...]
    # The operator's items that can be done now, in You's order but for the kinds.
    tray: tuple[Crate, ...]
    replay: Replay
    # The work streams of all these items, by their letters.
    marks: tuple[Mark, ...]


@dataclass(frozen=True)
class Overview:
    """The pages' data, and when it was read."""

    read_at: datetime
    # The operator's open items under You's headings, in its order. None is empty.
    groups: tuple[Group, ...]
    # Every open decision by its work stream, Other last. None is empty.
    streams: tuple[Stream, ...]
    # Every parent issue with an open sub-issue or an Order list, the operator's to move first,
    # and Other last. None is empty.
    lines: tuple[StreamLine, ...]
    # The items a run may be started on now, in the order the dispatcher takes them.
    queue: tuple[QueueEntry, ...]
    # The stages' other open items that no run holds: deferred, waiting, or a merge.
    resting: tuple[QueueEntry, ...]
    # The grants that are live or whose change can still be undone, the first to expire first.
    grants: tuple[Grant, ...]
    issues: IssueSnapshot
    factory: Factory
    floor: Floor

    @property
    def decisions(self) -> int:
        """How many decisions are open."""
        return sum(len(stream.decisions) for stream in self.streams)

    @property
    def answerable(self) -> int:
        """How many of them can be answered now."""
        return sum("answer" in item.verbs for stream in self.streams for item in stream.decisions)

    @property
    def parents(self) -> tuple[StreamLine, ...]:
        """The lines of Streams but Other."""
        return tuple(line for line in self.lines if line.row.about is not None)

    @property
    def on_operator(self) -> int:
        """How many parent issues the operator holds up."""
        return sum(line.row.hold.holder.operators for line in self.parents)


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


def _issues(item: Item) -> tuple[tuple[str, int], ...]:
    """The issues an item names: its subject's, its ticket's when it is an operator's, and the
    ones a `deploy-check` lists, each once."""
    named = [_issue(item)]
    listed = item.fields.get("issues")
    entries = cast(list[Any], listed) if isinstance(listed, list) else []
    for entry in (item.fields.get("ticket"), *entries):
        try:
            ticket = Ticket.model_validate(entry)
        except ValidationError:
            # None, or fields that do not fit the item's kind any more.
            continue
        named.append((ticket.repo, ticket.number))
    return tuple(dict.fromkeys(issue for issue in named if issue is not None))


def _pr(item: Item) -> tuple[str, int] | None:
    """The pull request an item is about, by its repo and number."""
    subject = item.subject
    if subject is None or subject.type != SubjectType.PR.value or subject.repo is None:
        return None
    return subject.repo, int(subject.ref)


def _issue_about(repo: str, number: int) -> About:
    return About(f"{repo}#{number}", f"{GITHUB_URL}/{repo}/issues/{number}", _short(repo, number))


def _deferred_until(item: Item, now: datetime) -> datetime | None:
    return item.not_before if item.not_before is not None and item.not_before > now else None


def _verbs(item: Item, now: datetime) -> frozenset[str]:
    """The verbs that apply to an open item, but `run` and `answer`, which need fields that fit
    its kind. It says what a page offers: whether a verb is allowed is the verb's own to decide
    (`server.Verbs`)."""
    if item.kind == StageKind.APPROVER.value:
        # The gateway's alone: no tier changes one.
        return frozenset()
    found = {"reply", "reject"}
    deferred = _deferred_until(item, now) is not None
    if item.claimed_by is None:
        # A mark orders a queue, so it is offered on what is in one, and taken away wherever the
        # page shows it.
        if item.next_at is not None:
            found.add("unmark")
        elif not (
            item.urgent or deferred or item.waiting_on or item.assignee in UNMARKED_ASSIGNEES
        ):
            found.add("next")
    if deferred:
        found.add("wake")
    if deferred or not item.urgent:
        found.add("bump")
    if item.assignee == "operator" and held_by_a_person(item):
        found.add("defer")
        # A decision is closed with an answer.
        if not item.waiting_on and item.kind != OperatorKind.DECISION.value:
            found.add("done")
    return frozenset(found)


def _operator_entry(item: Item, now: datetime) -> OperatorEntry:
    verbs = _verbs(item, now)
    entry = OperatorEntry(
        id=item.id,
        kind=item.kind,
        about=_about(item),
        issue=_issue(item),
        issues=_issues(item),
        holds=item.holds,
        created_at=item.created_at,
        urgent=item.urgent,
        deferred_until=_deferred_until(item, now),
        waiting_on=item.waiting_on,
        process=None if held_by_a_person(item) else item.claimed_by,
        verbs=verbs,
        run=item.gateway_run,
        fits=False,
    )
    try:
        shown = view(item)
    except (ToolError, ValueError):
        # One item that can't be shown does not cost the operator the page.
        return entry
    if item.kind == OperatorKind.DECISION.value:
        fields = shown["fields"]
        options = tuple(fields["options"])
        labels = {asked["option"]: asked["label"] for asked in fields.get("fact_labels", ())}
        entry = replace(
            entry,
            options=options,
            recommended=fields.get("recommended"),
            recommended_reason=fields.get("recommended_reason"),
            fact_labels=tuple(labels.get(number) for number in range(1, len(options) + 1)),
        )
        if held_by_a_person(item) and not item.waiting_on:
            entry = replace(entry, verbs=verbs | {"answer"})
    if (
        item.kind == OperatorKind.KUBECTL.value
        and "done" in verbs
        and item.gateway_run is None
        # A break-glass item is the workstation's.
        and item.machine == Machine.PHONE_VM.value
        and shown["fields"]["action"]["verb"] in _GATEWAY_RUNS
    ):
        entry = replace(entry, verbs=verbs | {"run"})
    return replace(
        entry,
        fits=True,
        summary=shown["summary"],
        where=shown.get("place") or shown["machine"],
        commands=tuple(shown["commands"]),
        free_text=shown["free_text"],
        steps=Steps.model_validate(shown["steps"]) if "steps" in shown else None,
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


def _is_parent(issue: SnapshotIssue) -> bool:
    """Whether it has an open sub-issue, in its own repo or elsewhere."""
    return bool(issue.sub_issues or issue.outside_sub_issues)


def _chunks(issue: SnapshotIssue) -> tuple[SnapshotOrderLine, ...]:
    """The lines of its Order list that count: a struck one is no part of the plan any more."""
    return tuple(line for line in issue.order_list if not line.struck)


def _has_line(issue: SnapshotIssue) -> bool:
    """Whether it has a line of its own on Streams. One with chunks keeps it between two of
    them, when the last sub-issue has closed and the next is not filed yet."""
    return _is_parent(issue) or bool(_chunks(issue))


def _stream_of(issue: SnapshotIssue | None) -> tuple[str, int] | None:
    """The work stream of an issue: its parent, or itself when it has open sub-issues, in its
    own repo or elsewhere. None for an issue with neither, or not in the snapshot."""
    if issue is None:
        return None
    if issue.parent is not None:
        return issue.repo, issue.parent
    if _is_parent(issue):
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
        title = None if issue is None else issue.title
        streams.append(Stream(_issue_about(repo, number), title, tuple(decisions)))
    if other:
        streams.append(Stream(None, None, tuple(other)))
    return tuple(streams)


def _operator_hold(entry: OperatorEntry, place: int, about: About) -> Hold:
    text = entry.summary if entry.fits else entry.about.label
    if entry.deferred_until is not None:
        # Until its date it is the date that holds the issue, not the operator.
        return Hold(Holder.DATE, place, text, about, until=entry.deferred_until)
    return Hold(
        _KIND_HOLDERS.get(entry.kind, Holder.BY_HAND),
        place,
        text,
        about,
        urgent=entry.urgent,
        waiting=bool(entry.waiting_on),
        since=entry.created_at,
    )


def _row(about: About | None, title: str, holds: Sequence[Hold], outside: int = 0) -> StreamRow:
    return StreamRow(
        about=about,
        title=title,
        hold=min(holds, key=lambda hold: (hold.holder, hold.place)),
        urgent=any(hold.urgent for hold in holds),
        outside=outside,
    )


def _lines(
    snapshot: IssueSnapshot,
    entries: Sequence[OperatorEntry],
    seats: Sequence[Seat],
    queue: Sequence[QueueEntry],
) -> tuple[StreamLine, ...]:
    """Streams: a line for each parent issue, what holds it up worked out from its open
    sub-issues and the operator's items about it, with the chunks of its Order list, and Other
    for the issues of no parent."""
    present = {(issue.repo, issue.number): issue for issue in _flat(snapshot.issues)}
    operator: dict[tuple[str, int], list[Hold]] = {}
    agents: dict[tuple[str, int], list[Hold]] = {}
    for place, entry in enumerate(entries):
        for key in entry.issues if entry.holds else ():
            hold = _operator_hold(entry, place, _issue_about(*key))
            operator.setdefault(key, []).append(hold)
    for place, seat in enumerate(seats):
        if seat.issue is not None:
            text = f"{seat.stage} running for {seat.minutes} min"
            if seat.ran_out:
                text += " (ran out)"
            hold = Hold(Holder.RUNNING, place, text, _issue_about(*seat.issue))
            agents.setdefault(seat.issue, []).append(hold)
    for place, queued in enumerate(queue):
        if queued.issue is not None:
            text = f"queued for {queued.stage}"
            about = _issue_about(*queued.issue)
            hold = Hold(Holder.QUEUED, place, text, about, since=queued.created_at)
            agents.setdefault(queued.issue, []).append(hold)

    def holds(issue: SnapshotIssue) -> list[Hold]:
        """All that holds it up; never empty."""
        key = (issue.repo, issue.number)
        about = _issue_about(*key)
        found = list(operator.get(key, ()))
        if not _is_parent(issue):
            state = _STATE_HOLDERS.get(issue.state, Holder.REASON)
            return [*found, *agents.get(key, ()), Hold(state, 0, issue.reason, about)]
        # A parent's own state, and its own runs, say nothing about its sub-issues.
        for sub_issue in issue.sub_issues:
            found += holds(sub_issue)
        if issue.outside_sub_issues:
            text = "Open sub-issues only in repositories the snapshot does not cover"
            found.append(Hold(Holder.OUTSIDE, 0, text, about))
        return found

    def row(issue: SnapshotIssue) -> StreamRow:
        about = _issue_about(issue.repo, issue.number)
        return _row(about, issue.title, holds(issue), issue.outside_sub_issues)

    def chunk(repo: str, line: SnapshotOrderLine) -> Chunk:
        about = None if line.sub_issue is None else _issue_about(repo, line.sub_issue)
        sub_issue = None
        if line.sub_issue is not None and not line.closed:
            sub_issue = present.get((repo, line.sub_issue))
        return Chunk(
            number=line.number,
            text=line.text,
            closed=line.closed,
            about=about,
            row=None if sub_issue is None else row(sub_issue),
        )

    def stream(issue: SnapshotIssue) -> StreamLine:
        chunks = tuple(chunk(issue.repo, line) for line in _chunks(issue))
        # An open sub-issue that no chunk shows is listed by itself, so none is ever left out.
        shown = {found.row.about for found in chunks if found.row is not None}
        rows = [row(sub_issue) for sub_issue in issue.sub_issues]
        return StreamLine(
            row(issue), tuple(found for found in rows if found.about not in shown), chunks
        )

    lines = [stream(issue) for issue in present.values() if _has_line(issue)]
    # Only the operator's holders make a line urgent, and they come before every other.
    lines.sort(key=lambda line: (not line.row.urgent, line.row.hold.holder))
    others = [issue for issue in snapshot.issues if not _has_line(issue)]
    if others:
        other = _row(None, "Other", [hold for issue in others for hold in holds(issue)])
        lines.append(StreamLine(other, tuple(row(issue) for issue in others)))
    return tuple(lines)


def _letter(place: int) -> str:
    """The letter of the stream at this place, from 0: A to Z, then A2 and on."""
    turn, letter = divmod(place, 26)
    return chr(ord("A") + letter) + (str(turn + 1) if turn else "")


def _cap_minutes(claimed_at: datetime, expires_at: datetime) -> int:
    """The cap of a claim's run."""
    return round((expires_at - claimed_at - _PAST_THE_CAP).total_seconds() / 60)


def _floor(
    snapshot: IssueSnapshot,
    running: Sequence[tuple[Seat, Item]],
    queue: Sequence[Item],
    tray: Sequence[Item],
    past: Sequence[PastClaim],
    opened_for: Mapping[tuple[str, int], tuple[str, int]],
    now: datetime,
) -> Floor:
    """Floor, with the items of one work stream marked alike. `past` are the claims of the
    replay, and `opened_for` has the issue that a pull request was opened for."""
    issues = {(issue.repo, issue.number): issue for issue in _flat(snapshot.issues)}
    # The snapshot has open issues only. One that has closed since, as most of the replay's have,
    # is still told from the Order list of its parent.
    planned = {
        (issue.repo, line.sub_issue): (issue.repo, issue.number)
        for issue in issues.values()
        for line in _chunks(issue)
        if line.sub_issue is not None
    }

    def named(item: Item) -> tuple[tuple[str, int], ...]:
        """The issues it is for, the one its pull request was opened for first."""
        pr = _pr(item)
        opened = None if pr is None else opened_for.get(pr)
        return _issues(item) if opened is None else (opened, *_issues(item))

    def stream_of(item: Item) -> tuple[str, int] | None:
        streams = (
            _stream_of(issues[key]) if key in issues else planned.get(key) for key in named(item)
        )
        return next((stream for stream in streams if stream is not None), None)

    items = [*(item for _, item in running), *queue, *tray, *(claim.item for claim in past)]
    marks: dict[tuple[str, int], Mark] = {}
    for key in sorted({stream for stream in map(stream_of, items) if stream is not None}):
        issue = issues.get(key)
        marks[key] = Mark(
            letter=_letter(len(marks)),
            colour=len(marks) % STREAM_COLOURS + 1,
            about=_issue_about(*key),
            title=None if issue is None else issue.title,
        )

    def crate(item: Item) -> Crate:
        stream = stream_of(item)
        return Crate(
            id=item.id,
            about=_about(item),
            title=next((issues[key].title for key in named(item) if key in issues), None),
            mark=None if stream is None else marks[stream],
            urgent=item.urgent,
            next=item.next_at is not None and item.claimed_by is None,
        )

    def past_run(claim: PastClaim) -> PastRun:
        shown = crate(claim.item)
        issue = next(iter(named(claim.item)), None)
        return PastRun(
            stage=claim.item.kind,
            about=shown.about if issue is None else _issue_about(*issue),
            title=shown.title,
            mark=shown.mark,
            urgent=shown.urgent,
            started=claim.claimed_at,
            ended=now if claim.ended_at is None else claim.ended_at,
            cap_minutes=_cap_minutes(claim.claimed_at, claim.expires_at),
        )

    def station(stage: str) -> Station:
        return Station(
            stage=stage,
            jobs=tuple(Job(crate(item), seat) for seat, item in running if seat.stage == stage),
            queue=tuple(crate(item) for item in queue if item.kind == stage),
        )

    return Floor(
        line=tuple(station(kind.value) for kind in _LINE),
        beside=tuple(station(kind.value) for kind in _BESIDE),
        tray=tuple(crate(item) for item in tray),
        replay=Replay(now - REPLAY, now, tuple(past_run(claim) for claim in past)),
        marks=tuple(marks.values()),
    )


def _queue_entry(item: Item, now: datetime) -> QueueEntry:
    return QueueEntry(
        id=item.id,
        stage=item.kind,
        about=_about(item),
        issue=_issue(item),
        created_at=item.created_at,
        urgent=item.urgent,
        next=item.next_at is not None,
        deferred_until=_deferred_until(item, now),
        waiting_on=item.waiting_on,
        verbs=_verbs(item, now),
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
    return Seat(
        seat=claim.seat,
        stage=claim.stage,
        item_id=claim.item_id,
        about=_about(item),
        issue=_issue(item),
        verbs=_verbs(item, now),
        urgent=claim.urgent,
        minutes=max(0, int((now - claim.claimed_at).total_seconds() // 60)),
        cap_minutes=_cap_minutes(claim.claimed_at, claim.expires_at),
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
    now = [item for item in items if item.doable]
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
    running: Sequence[tuple[Claim, Item]],
    queue: Sequence[QueueEntry],
) -> Factory:
    snapshot = await store.tick_status(caller)
    status = None if snapshot is None else _status(snapshot)
    progress: dict[str, Progress] = {}
    if snapshot is not None and status is not None:
        # By the run, not the seat: the seat may have another run since the pass.
        progress = {seat.run: _progress(seat, snapshot.pass_at) for seat in status.seats or ()}
    return Factory(
        pause=await store.pause_state(caller),
        seats=tuple(_seat(claim, item, progress.get(claim.run), now) for claim, item in running),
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
    items = await store.list_open(caller, include_deferred=True)
    entries = [_operator_entry(item, now) for item in items if item.assignee == "operator"]
    # The store lists the waiting items last; the deferred ones go after them.
    entries.sort(key=lambda entry: entry.deferred_until is not None)
    queued = [entry.item for entry in await store.list_claimable(caller)]
    queue = [_queue_entry(item, now) for item in queued]
    # A few at most, one a seat.
    running = [
        (claim, await store.get_item(caller, claim.item_id))
        for claim in await store.running_claims(caller)
    ]
    issues = await store.issue_snapshot(caller)
    factory = await _factory(store, caller, now, entries, running, queue)
    elsewhere = {entry.id for entry in queue} | {seat.item_id for seat in factory.seats}
    resting = [
        _queue_entry(item, now)
        for item in items
        if item.assignee != "operator" and item.id not in elsewhere
    ]

    going = [item for _, item in running]
    doable = {entry.id for entry in entries if entry.doable}
    tray = [item for item in items if item.id in doable]
    past = await store.claims_since(caller, now - REPLAY)
    worked_on = [claim.item for claim in past]
    prs = {pr for pr in map(_pr, [*going, *queued, *tray, *worked_on]) if pr is not None}
    opened_for = await store.issues_of_prs(caller, sorted(prs))
    return Overview(
        read_at=now,
        groups=_groups(entries),
        streams=_streams(entries, issues),
        lines=_lines(issues, entries, factory.seats, queue),
        queue=tuple(queue),
        resting=tuple(resting),
        grants=tuple(await store.standing_grants(caller)),
        issues=issues,
        factory=factory,
        floor=_floor(
            issues,
            list(zip(factory.seats, going, strict=True)),
            queued,
            tray,
            past,
            opened_for,
            now,
        ),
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
