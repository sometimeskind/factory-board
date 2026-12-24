"""What the overview page shows, read from the store.

`read` reads as the signed-in operator, so the page sees what the operator's tier sees and no
more. It only reads: the claims that ran out are the dispatcher's to count, not the page's.

What an item shows is `server.view`'s, the same command and options the operator's tools
return. The template (`templates/page.html`) escapes every value.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime

from fastmcp.exceptions import ToolError

from factory_board.kinds import GITHUB_URL, OperatorKind
from factory_board.server import view
from factory_board.store import Caller, Claimable, IssueSnapshot, Item, Store

# The path of a subject on GitHub, by its type. An alert or a finding has no page there.
_GITHUB_PATHS = {"issue": "issues", "pr": "pull"}


@dataclass(frozen=True)
class About:
    """What an item is about: its label, and its page on GitHub when it has one."""

    label: str
    url: str | None = None


@dataclass(frozen=True)
class OperatorEntry:
    """One of the operator's open items."""

    id: str
    kind: str
    about: About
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
class Overview:
    """The page's data, and when it was read."""

    read_at: datetime
    # What can be done now first, then the waiting items, then the deferred ones.
    operator: tuple[OperatorEntry, ...]
    # In the order the dispatcher takes them.
    queue: tuple[QueueEntry, ...]
    issues: IssueSnapshot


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
    )


def _operator_entry(item: Item, now: datetime) -> OperatorEntry:
    deferred = item.not_before is not None and item.not_before > now
    entry = OperatorEntry(
        id=item.id,
        kind=item.kind,
        about=_about(item),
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
    options: tuple[str, ...] = ()
    if item.kind == OperatorKind.DECISION.value:
        options = tuple(shown["fields"]["options"])
    return replace(
        entry,
        fits=True,
        summary=shown["summary"],
        where=shown.get("place") or shown["machine"],
        commands=tuple(shown["commands"]),
        free_text=shown["free_text"],
        url=shown["url"],
        options=options,
    )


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


async def read(store: Store, caller: Caller, now: datetime) -> Overview:
    """The page's data at `now`, as the caller's tier reads it."""
    items = await store.list_open(caller, assignee="operator", include_deferred=True)
    entries = [_operator_entry(item, now) for item in items]
    # The store lists the waiting items last; the deferred ones go after them.
    entries.sort(key=lambda entry: entry.deferred_until is not None)
    queue = await store.list_claimable(caller)
    return Overview(
        read_at=now,
        operator=tuple(entries),
        queue=tuple(_queue_entry(claimable) for claimable in queue),
        issues=await store.issue_snapshot(caller),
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
    """A time as the page shows it: in UTC, and relative to `now`."""
    return f"{when.astimezone(UTC):%Y-%m-%d %H:%M} UTC ({relative(when, now)})"
