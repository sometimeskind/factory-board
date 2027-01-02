"""The issue snapshot (homelab#4122, chunk 3a of homelab#3090): only the reconciler writes
it, a report replaces the snapshot of the repos it names, the tool refuses what is not typed
and bounded, the page reads it oldest first with sub-issues under their parent, and the
metrics carry one series per issue and each repo's snapshot age. Every repo, number, title
and label here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, LiteralString

import psycopg
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import DISPATCHER, NIGHTLY, OPERATOR, RECONCILER, REPO, RUN, SESSION, as_tier
from prometheus_client import REGISTRY
from psycopg import errors
from psycopg.types.json import Jsonb

from factory_board import metrics
from factory_board.auth import Identity
from factory_board.server import build_server
from factory_board.store import (
    Caller,
    NewSnapshotIssue,
    NotPermitted,
    RunToken,
    SnapshotIssue,
    SnapshotOrderLine,
    Store,
    Tier,
)

OTHER = "example/other"

AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_SESSION = Identity(SESSION, operator_typed=True)
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)
AS_GATEWAY = Identity(Caller(Tier.PROCESS, "process:gateway"), operator_typed=False)
AS_RUN = Identity(RUN, operator_typed=False, run=RunToken("20260101-work-01", "abcdefgh", "work"))
# Everyone but the reconciler, through the tool and through the store.
REFUSED = [
    AS_OPERATOR,
    AS_SESSION,
    AS_NIGHTLY,
    AS_DISPATCHER,
    AS_RUN,
    AS_GATEWAY,
]
REFUSED_CALLERS = [OPERATOR, SESSION, RUN, NIGHTLY, DISPATCHER]
METRICS = Caller(Tier.PROCESS, "process:metrics")

OPENED = datetime(2026, 1, 1, 8, 0, tzinfo=UTC)


def entry(number: int, *, repo: str = REPO, days: int = 0, **change: Any) -> dict[str, Any]:
    """An open issue as the reconciler reports it, opened `days` after OPENED."""
    plain: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "title": f"Widget press {number}",
        "created_at": (OPENED + timedelta(days=days)).isoformat(),
        "state": "queue",
        "reason": "ready for a run",
        "labels": ["bug"],
    }
    return plain | change


def chunk(number: int, **change: Any) -> dict[str, Any]:
    """A line of an Order list as the reconciler reports it, and as the column holds it."""
    plain: dict[str, Any] = {
        "number": number,
        "text": f"Cool press {number}",
        "sub_issue": None,
        "struck": False,
        "closed": False,
    }
    return plain | change


def without(line: dict[str, Any], name: str) -> dict[str, Any]:
    return {key: value for key, value in line.items() if key != name}


def new_issue(number: int, *, repo: str = REPO) -> NewSnapshotIssue:
    return NewSnapshotIssue(repo, number, f"Widget press {number}", OPENED, "queue", "ready")


class Board:
    """The server with a caller the test switches."""

    def __init__(self, store: Store) -> None:
        self.identity = AS_SESSION
        self.server = build_server(store, self.who, "operator")

    async def who(self) -> Identity:
        return self.identity

    async def call(self, identity: Identity, tool: str, **arguments: Any) -> dict[str, Any]:
        self.identity = identity
        async with Client(self.server) as client:
            return (await client.call_tool(tool, arguments)).data

    async def report(self, repos: list[str], issues: list[dict[str, Any]]) -> dict[str, Any]:
        return await self.call(AS_RECONCILER, "report_issues", repos=repos, issues=issues)


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Any:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def counts(owner: psycopg.Connection) -> tuple[Any, ...]:
    row = owner.execute(
        "SELECT (SELECT count(*) FROM issue_snapshots), (SELECT count(*) FROM snapshot_issues)"
    ).fetchone()
    assert row is not None
    return row


def stored(owner: psycopg.Connection) -> list[tuple[Any, ...]]:
    return owner.execute(
        "SELECT repo, number, state FROM snapshot_issues ORDER BY repo, number"
    ).fetchall()


def numbers(issues: tuple[SnapshotIssue, ...]) -> list[Any]:
    """The tree's shape: each issue's number, with its sub-issues' after it in a list."""
    shape: list[Any] = []
    for issue in issues:
        shape.append(issue.number)
        if issue.sub_issues:
            shape.append(numbers(issue.sub_issues))
    return shape


# ---- who writes and who reads ----


async def test_the_reconciler_writes_the_snapshot_and_the_operator_reads_it(
    board: Board, store: Store
) -> None:
    reported = await board.report(
        [REPO],
        [entry(101, labels=["bug", "music"], parent=100), entry(102, state="pipeline", days=1)],
    )
    assert reported["status"] == "stored"
    received = datetime.fromisoformat(reported["received_at"])
    assert datetime.now(UTC) - received < timedelta(minutes=1)

    snapshot = await store.issue_snapshot(OPERATOR)
    assert [(repo.repo, repo.received_at) for repo in snapshot.repos] == [(REPO, received)]
    first, second = snapshot.issues
    assert first == SnapshotIssue(
        repo=REPO,
        number=101,
        title="Widget press 101",
        created_at=OPENED,
        state="queue",
        reason="ready for a run",
        labels=("bug", "music"),
        parent=100,
    )
    assert (second.number, second.state, second.labels, second.parent) == (
        102,
        "pipeline",
        ("bug",),
        None,
    )


@pytest.mark.parametrize("identity", REFUSED, ids=lambda i: i.caller.identity)
async def test_no_other_caller_has_the_tool(
    board: Board, owner: psycopg.Connection, identity: Identity
) -> None:
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "report_issues", repos=[REPO], issues=[entry(101)])
    assert counts(owner) == (0, 0)


@pytest.mark.parametrize("caller", REFUSED_CALLERS, ids=lambda c: c.identity)
async def test_postgres_refuses_every_other_writer_too(
    store: Store, owner: psycopg.Connection, caller: Caller
) -> None:
    with pytest.raises(NotPermitted):
        await store.report_issues(caller, [REPO], [new_issue(101)])
    assert counts(owner) == (0, 0)
    # Nor may they replace what the reconciler wrote.
    await store.report_issues(RECONCILER, [REPO], [new_issue(101)])
    with pytest.raises(NotPermitted):
        await store.report_issues(caller, [REPO], [new_issue(102)])
    with pytest.raises(NotPermitted):
        await store.report_issues(caller, [REPO], [])
    assert stored(owner) == [(REPO, 101, "queue")]


@pytest.mark.parametrize(
    "caller", [*REFUSED_CALLERS, RECONCILER, METRICS], ids=lambda c: c.identity
)
def test_the_reconciler_alone_writes_and_the_agent_tier_reads_nothing(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    insert: LiteralString = "INSERT INTO issue_snapshots (repo) VALUES ('example/repo')"
    if caller is RECONCILER:
        with as_tier(app_url, caller) as conn:
            conn.execute(insert)
        assert counts(owner) == (1, 0)
    else:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(insert)
        assert counts(owner) == (0, 0)
    reads: list[LiteralString] = ["SELECT * FROM issue_snapshots", "SELECT * FROM snapshot_issues"]
    for read in reads:
        if caller.tier is Tier.AGENT:
            with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
                conn.execute(read)
        else:
            with as_tier(app_url, caller) as conn:
                conn.execute(read).fetchall()
    # No tier changes a row or writes the received time: a report deletes and inserts.
    writes: list[LiteralString] = [
        "UPDATE issue_snapshots SET received_at = now()",
        "UPDATE snapshot_issues SET state = 'queue'",
        "INSERT INTO issue_snapshots (repo, received_at) VALUES ('example/other', now())",
    ]
    for statement in writes:
        with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
            conn.execute(statement)


@pytest.mark.parametrize("caller", [*REFUSED_CALLERS, METRICS], ids=lambda c: c.identity)
def test_no_other_caller_deletes_a_row(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    owner.execute("INSERT INTO issue_snapshots (repo) VALUES ('example/repo')")
    owner.execute(
        "INSERT INTO snapshot_issues (repo, number, title, created_at, state, reason) "
        "VALUES ('example/repo', 101, 'Widget press', now(), 'queue', 'ready')"
    )
    deletes: list[LiteralString] = ["DELETE FROM snapshot_issues", "DELETE FROM issue_snapshots"]
    for statement in deletes:
        if caller.tier is Tier.PROCESS:
            # The process tier has the grant; its policy holds it to the reconciler.
            with as_tier(app_url, caller) as conn:
                assert conn.execute(statement).rowcount == 0
        else:
            with pytest.raises(errors.InsufficientPrivilege), as_tier(app_url, caller) as conn:
                conn.execute(statement)
    assert counts(owner) == (1, 1)


def test_the_two_tables_are_forced_under_row_security(owner: psycopg.Connection) -> None:
    rows = owner.execute(
        "SELECT relname, relrowsecurity, relforcerowsecurity, pg_get_userbyid(relowner) "
        "FROM pg_class WHERE relname IN ('issue_snapshots', 'snapshot_issues') ORDER BY relname"
    ).fetchall()
    assert rows == [
        ("issue_snapshots", True, True, "board_owner"),
        ("snapshot_issues", True, True, "board_owner"),
    ]


# ---- a report replaces the snapshot of its repos ----


async def test_a_report_replaces_the_snapshot_of_the_repos_it_names_only(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    first = await board.report(
        [REPO, OTHER], [entry(101), entry(102), entry(201, repo=OTHER, state="operator")]
    )
    assert stored(owner) == [(OTHER, 201, "operator"), (REPO, 101, "queue"), (REPO, 102, "queue")]

    second = await board.report([REPO], [entry(103, state="blocked")])
    assert stored(owner) == [(OTHER, 201, "operator"), (REPO, 103, "blocked")]
    snapshot = await store.issue_snapshot(OPERATOR)
    received = {repo.repo: repo.received_at for repo in snapshot.repos}
    # The other repo keeps its own snapshot and its own time.
    assert received[OTHER] == datetime.fromisoformat(first["received_at"])
    assert received[REPO] == datetime.fromisoformat(second["received_at"])
    assert received[REPO] >= received[OTHER]

    # A repo with no open issue keeps its row, and so its age.
    await board.report([REPO], [])
    assert stored(owner) == [(OTHER, 201, "operator")]
    snapshot = await store.issue_snapshot(OPERATOR)
    assert [repo.repo for repo in snapshot.repos] == [OTHER, REPO]
    assert [issue.number for issue in snapshot.issues] == [201]


async def test_there_is_no_snapshot_before_the_first_report(store: Store) -> None:
    snapshot = await store.issue_snapshot(OPERATOR)
    assert (snapshot.repos, snapshot.issues) == ((), ())


async def test_the_page_reads_it_oldest_first_with_sub_issues_under_their_parent(
    board: Board, store: Store
) -> None:
    await board.report(
        [REPO, OTHER],
        [
            entry(13, days=6, parent=11),
            entry(11, days=5, parent=10),
            entry(12, days=2, parent=10),
            entry(10, days=1),
            # Its parent is closed, or in another repo: it stands alone.
            entry(14, days=3, parent=99),
            # The same number as a parent in the first repo, but not in this one.
            entry(5, repo=OTHER, days=4, parent=10),
            entry(1, days=0),
        ],
    )
    snapshot = await store.issue_snapshot(OPERATOR)
    assert numbers(snapshot.issues) == [1, 10, [12, 11, [13]], 14, 5]


async def test_the_count_of_sub_issues_elsewhere_is_stored_and_read_back(
    board: Board, store: Store
) -> None:
    # homelab#4795. The two bounds, a sub-issue with a count of its own under its parent, and
    # an issue reported without the field.
    await board.report(
        [REPO],
        [
            entry(10, outside_sub_issues=100),
            entry(11, days=1, parent=10, outside_sub_issues=3),
            entry(12, days=2, outside_sub_issues=0),
            entry(13, days=3),
        ],
    )
    parent, zero, without = (await store.issue_snapshot(OPERATOR)).issues
    assert (parent.number, parent.outside_sub_issues) == (10, 100)
    assert [(sub.number, sub.outside_sub_issues) for sub in parent.sub_issues] == [(11, 3)]
    assert (zero.number, zero.outside_sub_issues) == (12, 0)
    assert (without.number, without.outside_sub_issues) == (13, 0)

    # The next report's count takes its place, as the rest of the issue does.
    await board.report([REPO], [entry(10)])
    (issue,) = (await store.issue_snapshot(OPERATOR)).issues
    assert issue.outside_sub_issues == 0


async def test_an_order_list_is_stored_and_read_back_in_its_order(
    board: Board, store: Store
) -> None:
    # homelab#4908. A closed chunk, a struck one, one that is not filed (with and without the
    # field), and a number out of turn; then an issue reported without a list, as before.
    lines = [
        chunk(1, sub_issue=11, closed=True),
        chunk(2, struck=True),
        chunk(4, text="Oil `press` **4**, after 1", sub_issue=12),
        without(chunk(3), "sub_issue"),
    ]
    await board.report([REPO], [entry(10, order_list=lines), entry(20, days=1)])
    listed, plain = (await store.issue_snapshot(OPERATOR)).issues
    assert listed.order_list == (
        SnapshotOrderLine(1, "Cool press 1", 11, struck=False, closed=True),
        SnapshotOrderLine(2, "Cool press 2", None, struck=True, closed=False),
        SnapshotOrderLine(4, "Oil `press` **4**, after 1", 12, struck=False, closed=False),
        SnapshotOrderLine(3, "Cool press 3", None, struck=False, closed=False),
    )
    assert plain.order_list == ()

    # The next report's list takes its place.
    await board.report([REPO], [entry(10, order_list=[]), entry(20, order_list=[chunk(1)])])
    first, second = (await store.issue_snapshot(OPERATOR)).issues
    assert (len(first.order_list), len(second.order_list)) == (0, 1)


async def test_a_loop_of_parents_loses_no_issue(store: Store) -> None:
    looped = [
        NewSnapshotIssue(REPO, 21, "Widget press 21", OPENED, "queue", "ready", parent=22),
        NewSnapshotIssue(
            REPO, 22, "Widget press 22", OPENED + timedelta(days=1), "queue", "ready", parent=21
        ),
    ]
    await store.report_issues(RECONCILER, [REPO], looped)
    snapshot = await store.issue_snapshot(OPERATOR)
    assert numbers(snapshot.issues) == [21, [22]]


# ---- typed and bounded ----


def report(repos: list[str], issues: list[dict[str, Any]]) -> dict[str, Any]:
    return {"repos": repos, "issues": issues}


# Order lists that the tool and the table both refuse.
BAD_ORDER_LISTS: dict[str, Any] = {
    "too many lines": [chunk(number) for number in range(1, 102)],
    "two lines with one number": [chunk(1), chunk(2), chunk(1, text="Oil the press")],
    "a line's number below 1": [chunk(0)],
    "a line's number as a string": [chunk(1) | {"number": "1"}],
    "a fraction of a line's number": [chunk(1) | {"number": 1.5}],
    "an over-long line": [chunk(1, text="x" * 501)],
    "an empty line": [chunk(1, text="")],
    "a line on two lines": [chunk(1, text="Cool\nthe press")],
    "a line's text as a number": [chunk(1, text=7)],
    "a sub-issue below 1": [chunk(1, sub_issue=0)],
    "a sub-issue as a string": [chunk(1, sub_issue="11")],
    "struck as a string": [chunk(1, struck="false")],
    "closed as a number": [chunk(1, closed=0)],
    "a line that does not say if it is struck": [without(chunk(1), "struck")],
    "a line that does not say if it is closed": [without(chunk(1), "closed")],
    "a line with no text": [without(chunk(1), "text")],
    "an unknown field of a line": [chunk(1, assignee="operator")],
    "a line that is a text": ["Cool the press"],
    "an Order list that is an object": {"1": "Cool the press"},
    "an Order list as null": None,
}

BAD_REPORTS: dict[str, dict[str, Any]] = {
    **{
        name: report([REPO], [entry(101, order_list=lines)])
        for name, lines in BAD_ORDER_LISTS.items()
    },
    "a line with a space at its end": report(
        [REPO], [entry(101, order_list=[chunk(1, text="Cool the press ")])]
    ),
    "unknown field": report([REPO], [entry(101, assignee="operator")]),
    "a bad state": report([REPO], [entry(101, state="later")]),
    "a state in capitals": report([REPO], [entry(101, state="Queue")]),
    "an over-long title": report([REPO], [entry(101, title="x" * 257)]),
    "a title on two lines": report([REPO], [entry(101, title="Widget\npress")]),
    "a title with a space at its end": report([REPO], [entry(101, title="Widget press ")]),
    "an empty title": report([REPO], [entry(101, title="")]),
    "an empty reason": report([REPO], [entry(101, reason="")]),
    "an over-long reason": report([REPO], [entry(101, reason="x" * 201)]),
    "too many labels": report([REPO], [entry(101, labels=[f"label-{i}" for i in range(21)])]),
    "an over-long label": report([REPO], [entry(101, labels=["x" * 51])]),
    "a label twice": report([REPO], [entry(101, labels=["bug", "bug"])]),
    "its own parent": report([REPO], [entry(101, parent=101)]),
    "a number below 1": report([REPO], [entry(0)]),
    "a number as a string": report([REPO], [entry(101) | {"number": "101"}]),
    "sub-issues elsewhere below 0": report([REPO], [entry(101, outside_sub_issues=-1)]),
    "sub-issues elsewhere above 100": report([REPO], [entry(101, outside_sub_issues=101)]),
    "a fraction of sub-issues elsewhere": report([REPO], [entry(101, outside_sub_issues=1.5)]),
    "sub-issues elsewhere as a string": report([REPO], [entry(101, outside_sub_issues="3")]),
    "sub-issues elsewhere as a boolean": report([REPO], [entry(101, outside_sub_issues=True)]),
    "sub-issues elsewhere as null": report([REPO], [entry(101, outside_sub_issues=None)]),
    "a time with no offset": report([REPO], [entry(101, created_at="2026-01-01T08:00:00")]),
    "no title": report([REPO], [{k: v for k, v in entry(101).items() if k != "title"}]),
    "a repo outside its pattern": report(["example repo"], [entry(101, repo="example repo")]),
    "an issue in a repo not named": report([REPO], [entry(101), entry(201, repo=OTHER)]),
    "an issue twice": report([REPO], [entry(101), entry(101, days=1)]),
    "a repo named twice": report([REPO, REPO], [entry(101)]),
    "no repo": report([], []),
    "too many repos": report([f"example/repo-{i}" for i in range(21)], []),
}


@pytest.mark.parametrize("bad", BAD_REPORTS.values(), ids=list(BAD_REPORTS))
async def test_report_issues_refuses_what_is_not_typed_and_bounded(
    board: Board, owner: psycopg.Connection, bad: dict[str, Any]
) -> None:
    with pytest.raises(ToolError):
        await board.call(AS_RECONCILER, "report_issues", **bad)
    assert counts(owner) == (0, 0)


async def test_a_refused_report_leaves_the_stored_snapshot_as_it_was(
    board: Board, owner: psycopg.Connection
) -> None:
    await board.report([REPO], [entry(101)])
    with pytest.raises(ToolError):
        await board.report([REPO], [entry(102, state="later")])
    with pytest.raises(ToolError):
        await board.call(AS_RECONCILER, "report_issues", repos=[REPO], issues=[], note="x")
    assert stored(owner) == [(REPO, 101, "queue")]


async def test_a_report_at_the_bounds_is_stored(board: Board, store: Store) -> None:
    widest = entry(
        101,
        title="x" * 256,
        reason="y" * 200,
        labels=[f"{i:02d}" + "z" * 48 for i in range(20)],
        order_list=[chunk(number, text="é" * 500) for number in range(1, 101)],
    )
    await board.report([REPO], [widest])
    (issue,) = (await store.issue_snapshot(OPERATOR)).issues
    assert (len(issue.title), len(issue.reason), len(issue.labels)) == (256, 200, 20)
    assert [len(line.text) for line in issue.order_list] == [500] * 100


@pytest.mark.parametrize(
    "column, value",
    [
        ("title", "x" * 257),
        ("title", "Widget\npress"),
        ("title", ""),
        ("state", "later"),
        ("reason", ""),
        ("reason", "x" * 201),
        ("labels", [f"label-{i}" for i in range(21)]),
        ("parent", 101),
        ("parent", 0),
        ("outside_sub_issues", -1),
        ("outside_sub_issues", 101),
        ("number", 0),
    ],
)
def test_the_table_holds_the_same_bounds(
    owner: psycopg.Connection, column: str, value: Any
) -> None:
    owner.execute("INSERT INTO issue_snapshots (repo) VALUES ('example/repo')")
    valid: dict[str, Any] = {
        "repo": REPO,
        "number": 101,
        "title": "Widget press",
        "created_at": OPENED,
        "state": "queue",
        "reason": "ready",
        "labels": ["bug"],
        "parent": None,
        "outside_sub_issues": 0,
    }
    row = valid | {column: value}
    with pytest.raises(errors.CheckViolation):
        owner.execute(
            "INSERT INTO snapshot_issues (repo, number, title, created_at, state, reason, "
            "labels, parent, outside_sub_issues) VALUES (%(repo)s, %(number)s, %(title)s, "
            "%(created_at)s, %(state)s, %(reason)s, %(labels)s, %(parent)s, "
            "%(outside_sub_issues)s)",
            row,
        )


@pytest.mark.parametrize("lines", BAD_ORDER_LISTS.values(), ids=list(BAD_ORDER_LISTS))
def test_the_table_refuses_the_same_order_lists(owner: psycopg.Connection, lines: Any) -> None:
    owner.execute("INSERT INTO issue_snapshots (repo) VALUES ('example/repo')")
    insert: LiteralString = (
        "INSERT INTO snapshot_issues (repo, number, title, created_at, state, reason, order_list) "
        "VALUES ('example/repo', %s, 'Widget press', now(), 'queue', 'ready', %s)"
    )
    with pytest.raises(errors.CheckViolation) as refused:
        owner.execute(insert, (101, Jsonb(lines)))
    assert refused.value.diag.constraint_name == "snapshot_issues_order_list_ok"
    # The same row with a list that fits.
    owner.execute(insert, (101, Jsonb([chunk(1, sub_issue=11), chunk(2)])))


def test_an_issue_needs_its_repo_s_snapshot(owner: psycopg.Connection) -> None:
    with pytest.raises(errors.ForeignKeyViolation):
        owner.execute(
            "INSERT INTO snapshot_issues (repo, number, title, created_at, state, reason) "
            "VALUES ('example/repo', 101, 'Widget press', now(), 'queue', 'ready')"
        )


# ---- the metrics ----


def state_series() -> set[tuple[str, str, str, float]]:
    (family,) = metrics.ISSUE_STATE.collect()
    return {
        (sample.labels["repo"], sample.labels["issue"], sample.labels["state"], sample.value)
        for sample in family.samples
    }


def age(repo: str) -> float | None:
    return REGISTRY.get_sample_value("factory_board_issue_snapshot_age_seconds", {"repo": repo})


async def test_the_gauge_carries_one_series_per_issue_and_the_snapshot_s_age(
    board: Board, store: Store
) -> None:
    metrics.show(await store.stats(METRICS))
    assert state_series() == set()
    assert age(REPO) is None

    await board.report(
        [REPO, OTHER],
        [entry(101), entry(102, state="operator"), entry(201, repo=OTHER, state="pipeline")],
    )
    metrics.show(await store.stats(METRICS))
    assert state_series() == {
        (REPO, "101", "queue", 1),
        (REPO, "102", "operator", 1),
        (OTHER, "201", "pipeline", 1),
    }
    for repo in (REPO, OTHER):
        seconds = age(repo)
        assert seconds is not None and 0 <= seconds < 60

    # The next report's issues replace the repo's series; the other repo keeps its own.
    await board.report([REPO], [entry(102, state="review")])
    metrics.show(await store.stats(METRICS))
    assert state_series() == {(REPO, "102", "review", 1), (OTHER, "201", "pipeline", 1)}

    # A repo with no open issue has no state series, and still its age.
    await board.report([REPO], [])
    metrics.show(await store.stats(METRICS))
    assert state_series() == {(OTHER, "201", "pipeline", 1)}
    assert age(REPO) is not None


async def test_an_issue_that_waits_for_a_date_is_stored_and_in_the_gauge(
    board: Board, store: Store
) -> None:
    # homelab#3538: the reconciler's state for an issue whose next assess is deferred to a date.
    waits = entry(101, state="waiting") | {"reason": "assess again on 2026-12-11"}
    await board.report([REPO], [waits, entry(102)])
    first = (await store.issue_snapshot(OPERATOR)).issues[0]
    assert (first.state, first.reason) == ("waiting", "assess again on 2026-12-11")
    metrics.show(await store.stats(METRICS))
    assert state_series() == {(REPO, "101", "waiting", 1), (REPO, "102", "queue", 1)}


async def test_the_age_grows_while_no_report_comes(
    board: Board, store: Store, owner: psycopg.Connection
) -> None:
    await board.report([REPO], [entry(101)])
    owner.execute("UPDATE issue_snapshots SET received_at = now() - interval '2 hours'")
    metrics.show(await store.stats(METRICS))
    seconds = age(REPO)
    assert seconds is not None and 7200 <= seconds < 7260
