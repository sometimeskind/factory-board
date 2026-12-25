"""The fact an operator item closes on (homelab#3687), through the tools: a writer declares
`closes_on`, the reconciler closes the item as done on that fact's cause and on nothing
else. The database's own guard is in test_closes_on_sql.py.

Every repo, number, branch and command here is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import (
    COMMENT,
    DISPATCHER,
    NIGHTLY,
    NOT_COMMENTS,
    NOT_SUPERSEDED_KEYS,
    NOT_SUPERSEDED_ON,
    OPERATOR,
    RECONCILER,
    REPO,
    SESSION,
    SHA_A,
    SUPERSEDED_ON,
    SUPERSEDING,
)
from psycopg.types.json import Jsonb

from factory_board.auth import Identity
from factory_board.config import DEFAULT_MIGRATIONS_DIR
from factory_board.server import build_server
from factory_board.store import Store

AS_OPERATOR = Identity(OPERATOR, operator_typed=True)
AS_SESSION = Identity(SESSION, operator_typed=True)
AS_RECONCILER = Identity(RECONCILER, operator_typed=False)
AS_NIGHTLY = Identity(NIGHTLY, operator_typed=False)
AS_DISPATCHER = Identity(DISPATCHER, operator_typed=False)

TICKET = {"repo": REPO, "number": 101}
POST_MERGE: dict[str, Any] = {
    "kind": "session",
    "ticket": TICKET,
    "summary": "Run the post-merge steps for the widget press.",
    "prompt": "/post-merge 303",
}
SESSION_ITEM: dict[str, Any] = {
    "kind": "session",
    "ticket": TICKET,
    "summary": "Start PR 2 of the widget press.",
    "prompt": "Build PR 2 of the widget press on feat/101-press-two.",
}
PR_APPROVE: dict[str, Any] = {
    "kind": "pr-approve",
    "summary": "Touches the widget press.",
    "repo": REPO,
    "number": 202,
    "head_sha": SHA_A,
    "machine": "browser",
}
TERRAFORM_APPLY: dict[str, Any] = {
    "kind": "terraform-apply",
    "ticket": TICKET,
    "summary": "The press's DNS record moved.",
    "module": "desec",
    "pr": {"repo": REPO, "number": 304},
    "expected_plan": "One record changes.",
}
MANUAL: dict[str, Any] = {
    "kind": "manual",
    "ticket": TICKET,
    "summary": "Run the post-merge steps for the widget press.",
    "command": "/post-merge 303",
    "machine": "pilot",
}
DECISION: dict[str, Any] = {
    "kind": "decision",
    "ticket": TICKET,
    "summary": "Keep the widget press after the merge?",
    "options": ["keep it", "drop it"],
}
KUBECTL: dict[str, Any] = {
    "kind": "kubectl",
    "ticket": TICKET,
    "summary": "Restart the widget press after the merge.",
    "action": {
        "verb": "rollout restart",
        "namespace": "widgets",
        "resource": "deployment",
        "name": "press",
    },
}
MUSIC_TOOL: dict[str, Any] = {
    "kind": "music-tool",
    "ticket": TICKET,
    "summary": "Rescan after the merge.",
    "tool": "trigger_scan",
}
PR_MERGE: dict[str, Any] = {
    "kind": "pr-merge",
    "summary": "Merge the widget press.",
    "repo": REPO,
    "number": 303,
    "head_sha": SHA_A,
}
MERGED = {"type": "pr-merged", "repo": REPO, "number": 303}
READY = {"type": "pr-ready", "repo": REPO, "branch": "feat/101-press-two"}
APPLIED = {"type": "applied", "module": "desec", "pr": {"repo": REPO, "number": 304}}
APPROVED = {"type": "pr-approved", "repo": REPO, "number": 202}
COMMENT_DONE = {"type": "comment-done"}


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

    async def create(self, item: dict[str, Any], **arguments: Any) -> dict[str, Any]:
        created = await self.call(AS_SESSION, "create_item", item=item, **arguments)
        assert created["status"] == "created", created
        return created["item"]

    async def close(self, item_id: str, cause: str, **arguments: Any) -> dict[str, Any]:
        return await self.call(
            AS_RECONCILER,
            "close_for_fact",
            item_id=item_id,
            cause=cause,
            **({"superseded": False} | arguments),
        )

    async def shown(self, item_id: str) -> dict[str, Any]:
        return await self.call(AS_OPERATOR, "get_item", item_id=item_id)


@pytest.fixture
def board(store: Store) -> Board:
    return Board(store)


async def test_an_item_that_declares_pr_merged_closes_on_merged(board: Board) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    assert item["closes_on"] == MERGED
    listed = (await board.call(AS_OPERATOR, "list_items"))["items"]
    assert [(entry["id"], entry["closes_on"]) for entry in listed] == [(item["id"], MERGED)]
    closed = await board.close(item["id"], "merged")
    assert (closed["status"], closed["fact"]) == ("done", MERGED)
    assert closed["confirmation"] == f"session for issue {REPO}#101: free text: /post-merge 303"
    shown = await board.shown(item["id"])
    assert (shown["resolution"], shown["result"]) == (
        "done",
        {"cause": "merged", "fact": MERGED},
    )


async def test_an_item_that_declares_pr_ready_closes_on_ready(board: Board) -> None:
    item = await board.create(SESSION_ITEM, closes_on=READY)
    with pytest.raises(ToolError, match="closes on pr-ready, with the cause ready, not merged"):
        await board.close(item["id"], "merged")
    await board.close(item["id"], "ready")
    shown = await board.shown(item["id"])
    assert shown["result"] == {"cause": "ready", "fact": READY}


async def test_an_item_with_no_closes_on_stays_the_operator_s(board: Board) -> None:
    item = await board.create(POST_MERGE)
    assert "closes_on" not in item
    for cause in ("merged", "ready", "approved", "applied"):
        with pytest.raises(ToolError, match="declared no closes_on: only the operator closes it"):
            await board.close(item["id"], cause)
    assert (await board.shown(item["id"]))["open"] is True


async def test_a_mismatched_cause_is_refused(board: Board) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    for cause in ("ready", "approved", "applied", "head-moved"):
        with pytest.raises(
            ToolError, match=f"closes on pr-merged, with the cause merged, not {cause}"
        ):
            await board.close(item["id"], cause)
    assert (await board.shown(item["id"]))["open"] is True


async def test_a_superseded_close_of_a_person_s_item_is_refused(board: Board) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    with pytest.raises(ToolError, match="as done, never as superseded"):
        await board.close(item["id"], "merged", superseded=True)
    assert (await board.shown(item["id"]))["open"] is True


@pytest.mark.parametrize(
    "identity",
    [AS_SESSION, AS_NIGHTLY, AS_DISPATCHER, AS_OPERATOR],
    ids=["session", "nightly", "dispatcher", "operator"],
)
async def test_no_other_caller_closes_for_a_fact(board: Board, identity: Identity) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(
            identity, "close_for_fact", item_id=item["id"], cause="merged", superseded=False
        )
    assert (await board.shown(item["id"]))["open"] is True


async def test_a_closed_item_is_refused(board: Board) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    await board.call(AS_OPERATOR, "done", item_id=item["id"])
    with pytest.raises(ToolError, match="is closed"):
        await board.close(item["id"], "merged")
    assert (await board.shown(item["id"]))["result"] is None


# ---- a session's pr-approve item ----


async def test_a_session_s_pr_approve_item_closes_on_its_approval(board: Board) -> None:
    item = await board.create(PR_APPROVE)
    assert (item["held_by"], item["closes_on"]) == (OPERATOR.identity, APPROVED)
    with pytest.raises(ToolError, match="with the cause approved or merged, not ready"):
        await board.close(item["id"], "ready")
    closed = await board.close(item["id"], "approved")
    assert closed["fact"] == APPROVED
    shown = await board.shown(item["id"])
    assert shown["result"] == {"cause": "approved", "fact": APPROVED}


async def test_a_session_s_pr_approve_item_closes_on_its_merge(board: Board) -> None:
    item = await board.create(PR_APPROVE)
    await board.close(item["id"], "merged")
    shown = await board.shown(item["id"])
    assert (shown["resolution"], shown["result"]) == (
        "done",
        {"cause": "merged", "fact": APPROVED},
    )


@pytest.mark.parametrize(
    "fact",
    [
        MERGED,
        {"type": "pr-merged", "repo": REPO, "number": 202},
        READY,
        {"type": "pr-approved", "repo": REPO, "number": 202},
    ],
)
async def test_a_session_declares_no_closes_on_on_a_pr_approve_item(
    board: Board, fact: dict[str, Any]
) -> None:
    with pytest.raises(ToolError):
        await board.call(AS_SESSION, "create_item", item=PR_APPROVE, closes_on=fact)
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


async def test_the_reconciler_s_pr_items_close_as_before(board: Board) -> None:
    created = await board.call(AS_RECONCILER, "write_operator_item", item=PR_APPROVE)
    item = created["item"]
    assert (item["held_by"], "closes_on" in item) == (RECONCILER.identity, False)
    pr_merge = {
        "kind": "pr-merge",
        "summary": "Merge the widget press.",
        "repo": REPO,
        "number": 203,
        "head_sha": SHA_A,
    }
    with pytest.raises(ToolError, match="for an item a person holds"):
        await board.call(
            AS_RECONCILER,
            "write_operator_item",
            item=pr_merge,
            closes_on={"type": "pr-merged", "repo": REPO, "number": 203},
        )
    await board.close(item["id"], "head-moved", superseded=True)
    shown = await board.shown(item["id"])
    assert (shown["resolution"], shown["result"]) == ("superseded", {"cause": "head-moved"})


# ---- applied, on a terraform-apply item only ----


async def test_applied_closes_a_terraform_apply_item(board: Board) -> None:
    created = await board.call(
        AS_RECONCILER, "write_operator_item", item=TERRAFORM_APPLY, closes_on=APPLIED
    )
    item = created["item"]
    assert (item["held_by"], item["closes_on"]) == (OPERATOR.identity, APPLIED)
    with pytest.raises(ToolError, match="not merged"):
        await board.close(item["id"], "merged")
    await board.close(item["id"], "applied")
    shown = await board.shown(item["id"])
    assert shown["result"] == {"cause": "applied", "fact": APPLIED}


@pytest.mark.parametrize("item", [MANUAL, SESSION_ITEM], ids=["manual", "session"])
async def test_applied_is_refused_on_any_other_kind(board: Board, item: dict[str, Any]) -> None:
    with pytest.raises(ToolError, match="applied is a terraform-apply item's fact"):
        await board.call(AS_SESSION, "create_item", item=item, closes_on=APPLIED)
    with pytest.raises(ToolError, match="applied is a terraform-apply item's fact"):
        await board.call(AS_RECONCILER, "write_operator_item", item=item, closes_on=APPLIED)
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


@pytest.mark.parametrize("fact", [MERGED, READY], ids=["pr-merged", "pr-ready"])
async def test_a_pr_fact_never_closes_a_decision(board: Board, fact: dict[str, Any]) -> None:
    """A merge can't stand in for the operator's answer (the operator's choice, 2026-12-11)."""
    for identity, tool in ((AS_SESSION, "create_item"), (AS_RECONCILER, "write_operator_item")):
        with pytest.raises(ToolError, match=f"a decision item takes no {fact['type']} fact"):
            await board.call(identity, tool, item=DECISION, closes_on=fact)
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


@pytest.mark.parametrize(
    "item",
    [POST_MERGE, MANUAL, KUBECTL, MUSIC_TOOL, PR_MERGE, TERRAFORM_APPLY],
    ids=["session", "manual", "kubectl", "music-tool", "pr-merge", "terraform-apply"],
)
async def test_a_pr_fact_closes_every_other_kind_a_person_holds(
    board: Board, item: dict[str, Any]
) -> None:
    created = await board.create(item, closes_on=MERGED)
    assert (created["held_by"], created["closes_on"]) == (OPERATOR.identity, MERGED)
    await board.close(created["id"], "merged")
    shown = await board.shown(created["id"])
    assert (shown["resolution"], shown["result"]) == ("done", {"cause": "merged", "fact": MERGED})


async def test_applied_names_the_item_s_own_module_and_pr(board: Board) -> None:
    for fact in (APPLIED | {"module": "talos"}, APPLIED | {"pr": {"repo": REPO, "number": 305}}):
        with pytest.raises(ToolError, match="names the item's own module and PR"):
            await board.call(
                AS_RECONCILER, "write_operator_item", item=TERRAFORM_APPLY, closes_on=fact
            )


@pytest.mark.parametrize(
    "fact",
    [
        {"type": "pr-opened", "repo": REPO, "branch": "feat/101-x"},
        {"type": "pr-merged", "repo": REPO},
        {"type": "pr-merged", "repo": REPO, "number": 0},
        {"type": "pr-merged", "repo": "not a repo", "number": 303},
        {"type": "pr-merged", "repo": REPO, "number": 303, "extra": 1},
        {"type": "pr-ready", "repo": REPO, "branch": "feat/../main"},
        {"type": "pr-ready", "repo": REPO, "branch": "feat/x/"},
        {"type": "pr-ready", "repo": REPO, "branch": "-x"},
        {"type": "comment-done", "repo": REPO, "number": 101},
    ],
)
async def test_a_malformed_fact_is_refused(board: Board, fact: dict[str, Any]) -> None:
    with pytest.raises(ToolError):
        await board.call(AS_SESSION, "create_item", item=POST_MERGE, closes_on=fact)
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


async def test_an_open_item_returned_in_place_keeps_its_own_fact(board: Board) -> None:
    keyed = POST_MERGE | {"ticket": None}
    first = await board.call(AS_SESSION, "create_item", item=keyed, key="finding:press")
    again = await board.call(
        AS_SESSION, "create_item", item=keyed, key="finding:press", closes_on=MERGED
    )
    assert (again["status"], again["item"]["id"]) == ("already open", first["item"]["id"])
    assert "closes_on" not in again["item"]


# ---- comment-done, on a session item with a ticket only (homelab#4463) ----


async def test_comment_done_closes_a_session_item_with_the_comment_s_link(board: Board) -> None:
    item = await board.create(SESSION_ITEM, closes_on=COMMENT_DONE)
    assert (item["held_by"], item["closes_on"]) == (OPERATOR.identity, COMMENT_DONE)
    closed = await board.close(item["id"], "commented", comment=COMMENT)
    assert (closed["status"], closed["fact"]) == ("done", COMMENT_DONE)
    shown = await board.shown(item["id"])
    assert (shown["resolution"], shown["result"], shown["closed_by"]) == (
        "done",
        {"cause": "commented", "fact": COMMENT_DONE, "comment": COMMENT},
        RECONCILER.identity,
    )


@pytest.mark.parametrize(
    ("item", "refusal"),
    [
        (MANUAL, "comment-done is a session item's fact, not a manual item's"),
        (KUBECTL, "comment-done is a session item's fact, not a kubectl item's"),
        (MUSIC_TOOL, "comment-done is a session item's fact, not a music-tool item's"),
        (PR_MERGE, "comment-done is a session item's fact, not a pr-merge item's"),
        (TERRAFORM_APPLY, "comment-done is a session item's fact, not a terraform-apply item's"),
        (DECISION, "a decision item takes no comment-done fact"),
        (PR_APPROVE, "which the board names itself"),
    ],
    ids=["manual", "kubectl", "music-tool", "pr-merge", "terraform-apply", "decision", "approve"],
)
async def test_comment_done_is_refused_on_any_other_kind(
    board: Board, item: dict[str, Any], refusal: str
) -> None:
    for identity, tool in ((AS_SESSION, "create_item"), (AS_RECONCILER, "write_operator_item")):
        with pytest.raises(ToolError, match=refusal):
            await board.call(identity, tool, item=item, closes_on=COMMENT_DONE)
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


async def test_comment_done_is_refused_on_a_session_item_with_no_ticket(board: Board) -> None:
    keyed = SESSION_ITEM | {"ticket": None}
    for identity, tool in ((AS_SESSION, "create_item"), (AS_RECONCILER, "write_operator_item")):
        with pytest.raises(ToolError, match="needs an item with a ticket"):
            await board.call(
                identity, tool, item=keyed, key="finding:press", closes_on=COMMENT_DONE
            )
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []


async def test_comment_done_refuses_any_other_cause_and_a_close_with_no_link(board: Board) -> None:
    item = await board.create(SESSION_ITEM, closes_on=COMMENT_DONE)
    for cause in ("merged", "ready", "approved", "applied", "head-moved"):
        with pytest.raises(
            ToolError, match=f"closes on comment-done, with the cause commented, not {cause}"
        ):
            await board.close(item["id"], cause)
    with pytest.raises(ToolError, match="with the comment's link only"):
        await board.close(item["id"], "commented")
    with pytest.raises(ToolError, match="as done, never as superseded"):
        await board.close(item["id"], "commented", comment=COMMENT, superseded=True)
    assert (await board.shown(item["id"]))["open"] is True


@pytest.mark.parametrize("link", NOT_COMMENTS)
async def test_a_link_that_is_no_issue_comment_is_refused(board: Board, link: str) -> None:
    item = await board.create(SESSION_ITEM, closes_on=COMMENT_DONE)
    with pytest.raises(ToolError):
        await board.close(item["id"], "commented", comment=link)
    assert (await board.shown(item["id"]))["open"] is True


async def test_commented_closes_no_item_that_did_not_declare_comment_done(board: Board) -> None:
    merged = await board.create(POST_MERGE, closes_on=MERGED)
    with pytest.raises(ToolError, match="with the cause merged, not commented"):
        await board.close(merged["id"], "commented", comment=COMMENT)
    undeclared = await board.create(SESSION_ITEM)
    with pytest.raises(ToolError, match="declared no closes_on"):
        await board.close(undeclared["id"], "commented", comment=COMMENT)
    # Nor one the reconciler holds, nor a stage's, which close on any other cause it names.
    own = await board.call(AS_RECONCILER, "write_operator_item", item=PR_APPROVE)
    stage = await board.call(
        AS_RECONCILER,
        "write_stage_item",
        item={"kind": "assess", "issue": {"repo": REPO, "number": 102}},
    )
    for item in (own["item"], stage["item"]):
        for superseded in (True, False):
            with pytest.raises(ToolError, match="declared no comment-done"):
                await board.close(item["id"], "commented", comment=COMMENT, superseded=superseded)
    for item in (merged, undeclared, own["item"], stage["item"]):
        assert (await board.shown(item["id"]))["open"] is True


@pytest.mark.parametrize(
    ("item", "fact", "cause"),
    [
        (POST_MERGE, MERGED, "merged"),
        (SESSION_ITEM, READY, "ready"),
        (TERRAFORM_APPLY, APPLIED, "applied"),
        (PR_APPROVE, None, "approved"),
    ],
    ids=["pr-merged", "pr-ready", "applied", "pr-approved"],
)
async def test_the_other_facts_refuse_a_link_and_close_as_before(
    board: Board, item: dict[str, Any], fact: dict[str, Any] | None, cause: str
) -> None:
    created = await board.create(item, closes_on=fact)
    with pytest.raises(ToolError, match=f"goes with the cause commented only, not {cause}"):
        await board.close(created["id"], cause, comment=COMMENT)
    assert (await board.shown(created["id"]))["open"] is True
    await board.close(created["id"], cause)
    shown = await board.shown(created["id"])
    assert (shown["resolution"], shown["result"]) == (
        "done",
        {"cause": cause, "fact": fact or APPROVED},
    )


async def test_the_tools_and_the_migrations_name_comment_done(board: Board) -> None:
    async with Client(board.server) as client:
        listed = [tool.model_dump(by_alias=True) for tool in await client.list_tools()]
    tools: dict[str, dict[str, Any]] = {tool["name"]: tool for tool in listed}
    for name in ("create_item", "write_operator_item"):
        arguments = tools[name]["inputSchema"]["properties"]
        assert "comment-done" in arguments["closes_on"]["description"]
    assert "`comment-done`" in tools["create_item"]["description"]
    close = tools["close_for_fact"]
    assert "`commented` for comment-done" in close["description"]
    arguments = close["inputSchema"]["properties"]
    assert "commented" in arguments["cause"]["description"]
    assert "the cause commented" in arguments["comment"]["description"]
    rows = (DEFAULT_MIGRATIONS_DIR / "README.md").read_text().splitlines()
    row = next(line for line in rows if line.startswith("| `0042_closes_on_comment_done.sql`"))
    for name in ("`comment-done`", "`commented`", "link"):
        assert name in row


# ---- what a done close lets go ----


async def test_a_done_close_lets_the_waiting_items_go_ahead(board: Board) -> None:
    first = await board.create(POST_MERGE, closes_on=MERGED)
    after = await board.create(POST_MERGE | {"prompt": "check the press"}, after=[first["id"]])
    assert after["waiting_on"] == [first["id"]]
    await board.close(first["id"], "merged")
    shown = await board.shown(after["id"])
    assert (shown["open"], "waiting_on" in shown) == (True, False)
    listed = (await board.call(AS_OPERATOR, "list_items"))["items"]
    assert [(entry["id"], "waiting_on" in entry) for entry in listed] == [(after["id"], False)]
    # And the operator may now close it as done.
    await board.call(AS_OPERATOR, "done", item_id=after["id"])


async def test_a_reject_still_closes_the_waiting_items(board: Board) -> None:
    first = await board.create(POST_MERGE, closes_on=MERGED)
    after = await board.create(POST_MERGE | {"prompt": "check the press"}, after=[first["id"]])
    rejected = await board.call(AS_OPERATOR, "reject", item_id=first["id"], reason="not now")
    assert [entry["id"] for entry in rejected["also_closed"]] == [after["id"]]
    shown = await board.shown(after["id"])
    assert (shown["resolution"], shown["result"]["cause"]) == ("superseded", "after")
    with pytest.raises(ToolError, match="is closed"):
        await board.close(first["id"], "merged")


async def test_a_waiting_item_is_not_closed_for_its_fact(board: Board) -> None:
    first = await board.create(POST_MERGE)
    waiting = await board.create(
        POST_MERGE | {"prompt": "/post-merge 304"}, after=[first["id"]], closes_on=MERGED
    )
    with pytest.raises(ToolError, match="waits on"):
        await board.close(waiting["id"], "merged")
    assert (await board.shown(waiting["id"]))["open"] is True


async def test_closing_the_last_item_that_holds_the_issue_wakes_assess(board: Board) -> None:
    item = await board.create(POST_MERGE, closes_on=MERGED)
    await board.close(item["id"], "merged")
    pipeline = (await board.call(AS_RECONCILER, "list_pipeline_items"))["items"]
    assert [(entry["kind"], entry["subject"], entry["reasons"]) for entry in pipeline] == [
        ("assess", f"issue {REPO}#101", ["operator-items-closed"])
    ]


async def test_the_server_refuses_to_close_a_kind_no_fact_closes(board: Board, conn: Any) -> None:
    """A decision written with a fact before 0024 refused it, past the database's trigger:
    the server refuses its close before the database does."""
    conn.execute("SET session_replication_role = replica")
    conn.execute(
        "INSERT INTO items (id, assignee, subject_repo, subject_type, subject_ref, kind, "
        "fields, claimed_by, created_by, closes_on) VALUES ('aaaaaaaa', 'operator', %s, "
        "'issue', '101', 'decision', %s, %s, %s, %s)",
        (REPO, Jsonb(DECISION), OPERATOR.identity, SESSION.identity, Jsonb(MERGED)),
    )
    conn.execute("SET session_replication_role = DEFAULT")
    with pytest.raises(ToolError, match="is a decision item, which no fact closes"):
        await board.close("aaaaaaaa", "merged")
    assert (await board.shown("aaaaaaaa"))["open"] is True


# ---- the reconciler's own decisions, superseded when their fact goes away (homelab#4181,
# homelab#4376) ----

BLOCK: dict[str, Any] = {
    "kind": "decision",
    "summary": "The review blocked the widget press's bump.",
    "options": ["Fix first: the factory fixes it", "Merge anyway: as it is", "Close: no bump"],
}
BLOCK_KEY = "dependency-block:repo:202:aaaaaaaaaaaa"
NEXT_BLOCK_KEY = "dependency-block:repo:202:bbbbbbbbbbbb"


async def reconciler_writes(
    board: Board, key: str = BLOCK_KEY, item: dict[str, Any] = BLOCK
) -> dict[str, Any]:
    created = await board.call(AS_RECONCILER, "write_operator_item", item=item, key=key)
    assert created["status"] == "created", created
    assert created["item"]["held_by"] == OPERATOR.identity
    return created["item"]


@pytest.mark.parametrize("ticket", [None, TICKET], ids=["no-ticket", "ticket"])
async def test_a_moved_head_supersedes_the_operator_s_block_decision(
    board: Board, ticket: dict[str, Any] | None
) -> None:
    asked = await reconciler_writes(board, item=BLOCK | {"ticket": ticket})
    closed = await board.close(asked["id"], "head-moved", superseded=True)
    assert closed["status"] == "superseded"
    shown = await board.shown(asked["id"])
    assert (shown["resolution"], shown["result"], shown["closed_by"]) == (
        "superseded",
        {"cause": "head-moved"},
        RECONCILER.identity,
    )
    # The new head's block writes the one open decision.
    after = await reconciler_writes(board, NEXT_BLOCK_KEY, BLOCK | {"ticket": ticket})
    listed = (await board.call(AS_OPERATOR, "list_items"))["items"]
    assert [entry["id"] for entry in listed] == [after["id"]]


@pytest.mark.parametrize(("key", "cause"), SUPERSEDING)
async def test_each_cause_in_the_key_s_row_supersedes_the_decision(
    board: Board, key: str, cause: str
) -> None:
    asked = await reconciler_writes(board, key)
    closed = await board.close(asked["id"], cause, superseded=True)
    assert closed["status"] == "superseded"
    shown = await board.shown(asked["id"])
    assert (shown["resolution"], shown["result"], shown["closed_by"]) == (
        "superseded",
        {"cause": cause},
        RECONCILER.identity,
    )


@pytest.mark.parametrize("key", SUPERSEDED_ON)
async def test_a_cause_outside_the_key_s_row_is_refused(board: Board, key: str) -> None:
    asked = await reconciler_writes(board, key)
    causes = " or ".join(SUPERSEDED_ON[key])
    for cause in NOT_SUPERSEDED_ON[key]:
        with pytest.raises(ToolError, match=f"superseded with the cause {causes}, not {cause}"):
            await board.close(asked["id"], cause, superseded=True)
    assert (await board.shown(asked["id"]))["open"] is True


async def test_the_reconciler_s_decision_is_never_closed_as_done(board: Board) -> None:
    for key, causes in SUPERSEDED_ON.items():
        asked = await reconciler_writes(board, key)
        for cause in causes:
            with pytest.raises(ToolError, match="declared no closes_on: only the operator"):
                await board.close(asked["id"], cause)
        assert (await board.shown(asked["id"]))["open"] is True


async def test_a_decision_under_another_key_is_not_superseded(board: Board) -> None:
    for key in NOT_SUPERSEDED_KEYS:
        asked = await reconciler_writes(board, key)
        for cause in ("head-moved", "merged", "closed", "carried"):
            with pytest.raises(ToolError, match="as done, never as superseded"):
                await board.close(asked["id"], cause, superseded=True)
        assert (await board.shown(asked["id"]))["open"] is True


async def test_another_kind_under_the_key_is_not_superseded(board: Board) -> None:
    for key, causes in SUPERSEDED_ON.items():
        item = await reconciler_writes(board, key, SESSION_ITEM | {"ticket": None})
        with pytest.raises(ToolError, match="as done, never as superseded"):
            await board.close(item["id"], causes[0], superseded=True)
        assert (await board.shown(item["id"]))["open"] is True


async def test_a_session_s_decision_under_the_key_stays_the_operator_s(board: Board) -> None:
    for key, causes in SUPERSEDED_ON.items():
        item = await board.create(BLOCK, key=key)
        with pytest.raises(ToolError, match="as done, never as superseded"):
            await board.close(item["id"], causes[0], superseded=True)
        assert (await board.shown(item["id"]))["open"] is True


async def test_an_answered_decision_keeps_its_answer(board: Board) -> None:
    for key, causes in SUPERSEDED_ON.items():
        asked = await reconciler_writes(board, key)
        await board.call(AS_OPERATOR, "answer", item_id=asked["id"], option=1)
        with pytest.raises(ToolError, match="is closed"):
            await board.close(asked["id"], causes[0], superseded=True)
        shown = await board.shown(asked["id"])
        assert (shown["resolution"], shown["result"]["option"]) == ("answered", 1)


@pytest.mark.parametrize(
    "identity",
    [AS_SESSION, AS_NIGHTLY, AS_DISPATCHER, AS_OPERATOR],
    ids=["session", "nightly", "dispatcher", "operator"],
)
async def test_no_other_caller_supersedes_the_decision(board: Board, identity: Identity) -> None:
    asked = await reconciler_writes(board)
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(
            identity, "close_for_fact", item_id=asked["id"], cause="head-moved", superseded=True
        )
    assert (await board.shown(asked["id"]))["open"] is True
