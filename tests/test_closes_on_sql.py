"""The fact an operator item closes on, in Postgres with plain SQL past the server
(migrations/0022_closes_on.sql): the column's checks, the fact the board writes on a
pr-approve item, and close_for_fact, which closes an item a person holds for the reconciler
only, as done only, and only on the cause its fact names. And the decisions a person holds
that the reconciler supersedes (migrations/0039_supersede_reconciler_decisions.sql).

Every repo, number and branch here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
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
    SUPERSEDED_ON,
    SUPERSEDING,
    as_tier,
    insert_row,
)
from psycopg import errors
from psycopg.types.json import Jsonb

from factory_board.config import DEFAULT_MIGRATIONS_DIR
from factory_board.migrate import apply_migrations
from factory_board.store import Caller

ITEM = "aaaaaaaa"
OTHER = "bbbbbbbb"
MERGED: dict[str, Any] = {"type": "pr-merged", "repo": REPO, "number": 303}
READY: dict[str, Any] = {"type": "pr-ready", "repo": REPO, "branch": "feat/101-press"}
APPLIED: dict[str, Any] = {
    "type": "applied",
    "module": "desec",
    "pr": {"repo": REPO, "number": 304},
}
APPROVED: dict[str, Any] = {"type": "pr-approved", "repo": REPO, "number": 202}
COMMENT_DONE: dict[str, Any] = {"type": "comment-done"}
CLOSE = "SELECT close_for_fact(%s, %s, %s)"


@pytest.fixture
def owner(migrated: None, owner_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(owner_url, autocommit=True) as connection:
        yield connection


def write(app_url: str, item_id: str = ITEM, caller: Caller = SESSION, **row: Any) -> None:
    """The caller writes an item the operator holds, as itself."""
    tier, _, run = caller.identity.partition(":")
    with as_tier(app_url, caller) as conn:
        insert_row(
            conn,
            **{
                "id": item_id,
                # The kind a pr-merged or pr-ready fact closes (0024).
                "kind": "session",
                "created_by": caller.identity,
                "created_run": None if tier == "process" else run,
            }
            | row,
        )


def state(owner: psycopg.Connection, item_id: str = ITEM) -> tuple[Any, ...]:
    found = owner.execute(
        "SELECT closed_at IS NULL, resolution, result FROM items WHERE id = %s", (item_id,)
    ).fetchone()
    assert found is not None
    return found


def close(
    app_url: str,
    cause: str,
    item_id: str = ITEM,
    caller: Caller = RECONCILER,
    link: str | None = None,
) -> Any:
    with as_tier(app_url, caller) as conn:
        found = conn.execute(CLOSE, (item_id, cause, link)).fetchone()
    assert found is not None
    return found[0]


def refused(exc: pytest.ExceptionInfo[psycopg.Error]) -> str:
    assert exc.value.sqlstate == "BRD07", exc.value
    return exc.value.diag.message_primary or ""


# ---- the close ----


def test_the_reconciler_closes_on_the_declared_fact(
    app_url: str, owner: psycopg.Connection
) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    assert close(app_url, "merged") == MERGED
    assert state(owner) == (False, "done", {"cause": "merged", "fact": MERGED})


@pytest.mark.parametrize(
    ("fact", "cause"),
    [(READY, "ready"), (MERGED, "merged")],
)
def test_each_fact_closes_on_its_own_cause(
    app_url: str, owner: psycopg.Connection, fact: dict[str, Any], cause: str
) -> None:
    write(app_url, closes_on=Jsonb(fact))
    close(app_url, cause)
    assert state(owner) == (False, "done", {"cause": cause, "fact": fact})


def test_no_closes_on_is_refused(app_url: str, owner: psycopg.Connection) -> None:
    write(app_url)
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "merged")
    assert "declared no closes_on" in refused(exc)
    assert state(owner) == (True, None, None)


@pytest.mark.parametrize(
    ("fact", "cause"),
    [
        (MERGED, "ready"),
        (MERGED, "approved"),
        (READY, "merged"),
        (APPLIED, "merged"),
        (MERGED, "head-moved"),
    ],
)
def test_a_mismatched_cause_is_refused(
    app_url: str, owner: psycopg.Connection, fact: dict[str, Any], cause: str
) -> None:
    kind = "terraform-apply" if fact is APPLIED else "session"
    write(app_url, kind=kind, closes_on=Jsonb(fact))
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, cause)
    assert f"not {cause}" in refused(exc)
    assert state(owner) == (True, None, None)


@pytest.mark.parametrize("caller", [NIGHTLY, DISPATCHER], ids=lambda c: c.identity)
def test_another_process_is_refused(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    with pytest.raises(errors.InsufficientPrivilege, match="only the reconciler"):
        close(app_url, "merged", caller=caller)
    assert state(owner) == (True, None, None)


@pytest.mark.parametrize("caller", [SESSION, OPERATOR], ids=lambda c: c.identity)
def test_a_session_and_the_operator_may_not_call_it(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    with pytest.raises(errors.InsufficientPrivilege, match="permission denied for function"):
        close(app_url, "merged", caller=caller)
    assert state(owner) == (True, None, None)


def test_the_function_runs_as_the_owner_for_the_process_tier_only(
    owner: psycopg.Connection,
) -> None:
    row = owner.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname = 'close_for_fact'"
    ).fetchone()
    assert row is not None
    security_definer, config, function_owner, acl = row
    assert security_definer is True
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert function_owner == "board_owner"
    assert "board_process=X" in acl
    assert "board_agent" not in acl and "board_operator" not in acl
    assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC


def test_a_reconciler_update_of_a_person_s_item_changes_nothing(
    app_url: str, owner: psycopg.Connection
) -> None:
    """No policy was loosened: past the function, the holder rule stands. A superseded
    close, or a done one, by plain UPDATE changes no row."""
    write(app_url, closes_on=Jsonb(MERGED))
    for resolution in ("superseded", "done"):
        with as_tier(app_url, RECONCILER) as conn:
            changed = conn.execute(
                "UPDATE items SET closed_at = now(), resolution = %s, result = %s WHERE id = %s",
                (resolution, Jsonb({"cause": "merged"}), ITEM),
            )
            assert changed.rowcount == 0
    assert state(owner) == (True, None, None)


def test_an_item_a_process_holds_is_refused(app_url: str, owner: psycopg.Connection) -> None:
    """The reconciler's own items close by the holder rule, not by this function."""
    write(
        app_url,
        caller=RECONCILER,
        kind="pr-approve",
        subject_type="pr",
        subject_ref="202",
        claimed_by=RECONCILER.identity,
    )
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "approved")
    assert "not by a person" in refused(exc)
    assert state(owner) == (True, None, None)


def test_a_closed_item_is_refused(app_url: str, owner: psycopg.Connection) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    with as_tier(app_url, OPERATOR) as conn:
        conn.execute(
            "UPDATE items SET closed_at = now(), resolution = 'done' WHERE id = %s", (ITEM,)
        )
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "merged")
    assert exc.value.sqlstate == "BRD01"


def test_a_waiting_item_is_refused(app_url: str, owner: psycopg.Connection) -> None:
    write(app_url, OTHER)
    with as_tier(app_url, SESSION) as conn:
        insert_row(conn, id=ITEM, kind="session", closes_on=Jsonb(MERGED), created_run="0a1b2c3d")
        conn.execute("INSERT INTO item_after (item_id, after_id) VALUES (%s, %s)", (ITEM, OTHER))
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "merged")
    assert exc.value.sqlstate == "BRD02"
    assert state(owner) == (True, None, None)


def test_a_done_close_lets_what_waits_go_ahead(app_url: str, owner: psycopg.Connection) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    with as_tier(app_url, SESSION) as conn:
        insert_row(conn, id=OTHER, created_run="0a1b2c3d")
        conn.execute("INSERT INTO item_after (item_id, after_id) VALUES (%s, %s)", (OTHER, ITEM))
    close(app_url, "merged")
    # Nothing cascaded, and the waiting item now closes as done.
    assert state(owner, OTHER) == (True, None, None)
    with as_tier(app_url, OPERATOR) as conn:
        changed = conn.execute(
            "UPDATE items SET closed_at = now(), resolution = 'done' WHERE id = %s", (OTHER,)
        )
        assert changed.rowcount == 1


# ---- which kinds a fact closes (0024) ----

# A PR fact closes every kind a person holds but a decision: a merge can't stand in for the
# operator's answer (the operator's choice, 2026-12-11). A pr-approve item takes only its own.
PR_FACT_KINDS: list[dict[str, Any]] = [
    {"kind": "session"},
    {"kind": "manual"},
    {"kind": "kubectl"},
    {"kind": "music-tool"},
    {"kind": "terraform-apply"},
    {"kind": "pr-merge", "subject_type": "pr", "subject_ref": "303"},
]


@pytest.mark.parametrize("fact", [MERGED, READY], ids=["pr-merged", "pr-ready"])
def test_a_pr_fact_is_refused_on_a_decision(
    app_url: str, owner: psycopg.Connection, fact: dict[str, Any]
) -> None:
    for caller in (SESSION, RECONCILER):
        with pytest.raises(
            errors.CheckViolation, match=f"a decision item takes no {fact['type']} fact"
        ):
            write(app_url, caller=caller, kind="decision", closes_on=Jsonb(fact))
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


@pytest.mark.parametrize("row", PR_FACT_KINDS, ids=lambda row: row["kind"])
def test_a_pr_fact_closes_every_other_kind(
    app_url: str, owner: psycopg.Connection, row: dict[str, Any]
) -> None:
    write(app_url, closes_on=Jsonb(MERGED), **row)
    close(app_url, "merged")
    assert state(owner) == (False, "done", {"cause": "merged", "fact": MERGED})


def test_close_for_fact_refuses_a_decision(
    app_url: str, owner: psycopg.Connection, conn: psycopg.Connection
) -> None:
    """A decision written before 0024 with a fact (here past the trigger, as the superuser
    with triggers off) is never closed for it."""
    conn.execute("SET session_replication_role = replica")
    insert_row(conn, id=ITEM, kind="decision", closes_on=Jsonb(MERGED))
    conn.execute("SET session_replication_role = DEFAULT")
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "merged")
    assert "is a decision item, which no fact closes" in refused(exc)
    assert state(owner) == (True, None, None)


# ---- comment-done, on a session item with a ticket only (0043) ----


def test_comment_done_closes_with_the_comment_s_link(
    app_url: str, owner: psycopg.Connection
) -> None:
    write(app_url, closes_on=Jsonb(COMMENT_DONE))
    assert close(app_url, "commented", link=COMMENT) == COMMENT_DONE
    assert state(owner) == (
        False,
        "done",
        {"cause": "commented", "fact": COMMENT_DONE, "comment": COMMENT},
    )


@pytest.mark.parametrize(
    "row",
    [row for row in PR_FACT_KINDS if row["kind"] != "session"] + [{"kind": "decision"}],
    ids=lambda row: row["kind"],
)
def test_comment_done_is_refused_on_any_other_kind(
    app_url: str, owner: psycopg.Connection, row: dict[str, Any]
) -> None:
    refusal = f"a {row['kind']} item takes no comment-done fact"
    for caller in (SESSION, RECONCILER):
        with pytest.raises(errors.CheckViolation, match=refusal):
            write(app_url, caller=caller, closes_on=Jsonb(COMMENT_DONE), **row)
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


@pytest.mark.parametrize(
    "row",
    [
        {"subject_type": "finding", "subject_ref": "finding:press", "subject_repo": None},
        {"subject_type": None, "subject_ref": None, "subject_repo": None},
    ],
    ids=["a-finding", "a-key-only"],
)
def test_comment_done_is_refused_on_a_session_item_with_no_ticket(
    app_url: str, owner: psycopg.Connection, row: dict[str, Any]
) -> None:
    with pytest.raises(errors.CheckViolation, match="items_closes_on_comment_done_on_ticket"):
        write(app_url, key="finding:press", closes_on=Jsonb(COMMENT_DONE), **row)
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


def test_comment_done_refuses_any_other_cause(app_url: str, owner: psycopg.Connection) -> None:
    write(app_url, closes_on=Jsonb(COMMENT_DONE))
    for cause in ("merged", "ready", "approved", "applied"):
        with pytest.raises(psycopg.Error) as exc:
            close(app_url, cause)
        assert f"with the cause commented, not {cause}" in refused(exc)
    assert state(owner) == (True, None, None)


@pytest.mark.parametrize("link", [None, *NOT_COMMENTS])
def test_commented_needs_an_issue_comment_s_link(
    app_url: str, owner: psycopg.Connection, link: str | None
) -> None:
    write(app_url, closes_on=Jsonb(COMMENT_DONE))
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "commented", link=link)
    assert "with the link of a GitHub issue comment only" in refused(exc)
    assert state(owner) == (True, None, None)


def test_commented_is_refused_on_an_item_that_did_not_declare_it(
    app_url: str, owner: psycopg.Connection
) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    write(app_url, OTHER)
    for item_id, refusal in ((ITEM, "not commented"), (OTHER, "declared no closes_on")):
        with pytest.raises(psycopg.Error) as exc:
            close(app_url, "commented", item_id, link=COMMENT)
        assert refusal in refused(exc)
        assert state(owner, item_id) == (True, None, None)


@pytest.mark.parametrize(
    ("row", "fact", "cause"),
    [
        ({}, MERGED, "merged"),
        ({}, READY, "ready"),
        ({"kind": "terraform-apply"}, APPLIED, "applied"),
        ({"kind": "pr-approve", "subject_type": "pr", "subject_ref": "202"}, APPROVED, "approved"),
    ],
    ids=["pr-merged", "pr-ready", "applied", "pr-approved"],
)
def test_the_other_facts_refuse_a_link_and_close_as_before(
    app_url: str, owner: psycopg.Connection, row: dict[str, Any], fact: dict[str, Any], cause: str
) -> None:
    write(app_url, closes_on=Jsonb(fact), **row)
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, cause, link=COMMENT)
    assert f"goes with the cause commented only, not {cause}" in refused(exc)
    assert state(owner) == (True, None, None)
    close(app_url, cause)
    assert state(owner) == (False, "done", {"cause": cause, "fact": fact})


def test_a_call_with_two_arguments_still_closes(app_url: str, owner: psycopg.Connection) -> None:
    """The board that still runs while 0043 applies calls it so."""
    write(app_url, closes_on=Jsonb(MERGED))
    with as_tier(app_url, RECONCILER) as conn:
        conn.execute("SELECT close_for_fact(%s, %s)", (ITEM, "merged"))
    assert state(owner) == (False, "done", {"cause": "merged", "fact": MERGED})


# ---- the reconciler's own decisions, superseded when their fact goes away (0039) ----

SUPERSEDE = "SELECT supersede_decision(%s, %s)"
BLOCK_KEY = "dependency-block:repo:202:aaaaaaaaaaaa"
# An ID for each of the items one test writes, in the letters an ID may hold.
IDS = [letter * 8 for letter in "abcdefghjkmnpqrstuvwxyz"]


def write_decision(app_url: str, item_id: str = ITEM, **row: Any) -> None:
    """The reconciler's decision, on a blocked bump's head by default, which the operator
    holds."""
    written: dict[str, Any] = {"caller": RECONCILER, "kind": "decision", "key": BLOCK_KEY}
    write(app_url, item_id, **written | row)


def supersede(
    app_url: str,
    cause: str | None = "head-moved",
    caller: Caller = RECONCILER,
    item_id: str = ITEM,
) -> None:
    with as_tier(app_url, caller) as conn:
        conn.execute(SUPERSEDE, (item_id, cause))


@pytest.mark.parametrize(("key", "cause"), SUPERSEDING)
def test_the_reconciler_supersedes_its_decision_a_person_holds(
    app_url: str, owner: psycopg.Connection, key: str, cause: str
) -> None:
    write_decision(app_url, key=key)
    supersede(app_url, cause)
    assert state(owner) == (False, "superseded", {"cause": cause})
    found = owner.execute("SELECT claimed_by, closed_by FROM items WHERE id = %s", (ITEM,))
    assert found.fetchone() == (OPERATOR.identity, RECONCILER.identity)


@pytest.mark.parametrize("key", SUPERSEDED_ON)
def test_a_cause_outside_the_key_s_row_is_refused(
    app_url: str, owner: psycopg.Connection, key: str
) -> None:
    write_decision(app_url, key=key)
    causes = " or ".join(SUPERSEDED_ON[key])
    for cause in NOT_SUPERSEDED_ON[key]:
        with pytest.raises(psycopg.Error) as exc:
            supersede(app_url, cause)
        assert f"superseded with the cause {causes}, not {cause}" in refused(exc)
    assert state(owner) == (True, None, None)


def test_no_cause_is_refused(app_url: str, owner: psycopg.Connection) -> None:
    write_decision(app_url)
    with pytest.raises(psycopg.Error) as exc:
        supersede(app_url, None)
    assert "not (none)" in refused(exc)
    assert state(owner) == (True, None, None)


def test_a_decision_under_another_key_is_not_superseded(
    app_url: str, owner: psycopg.Connection
) -> None:
    keys = [None, *NOT_SUPERSEDED_KEYS]
    for item_id, key in zip(IDS[: len(keys)], keys, strict=True):
        write_decision(app_url, item_id, key=key)
        for cause in ("head-moved", "merged", "closed", "carried"):
            with pytest.raises(psycopg.Error) as exc:
                supersede(app_url, cause, item_id=item_id)
            assert "is not a decision of the reconciler's that a person holds" in refused(exc)
        assert state(owner, item_id) == (True, None, None)


@pytest.mark.parametrize(
    "row",
    [
        {"kind": "session"},
        {"caller": SESSION},
        {"caller": NIGHTLY},
        {"claimed_by": RECONCILER.identity},
    ],
    ids=["another-kind", "a-session-s", "the-nightly-s", "held-by-a-process"],
)
def test_no_other_item_under_the_key_is_superseded(
    app_url: str, owner: psycopg.Connection, row: dict[str, Any]
) -> None:
    for item_id, (key, causes) in zip(
        IDS[: len(SUPERSEDED_ON)], SUPERSEDED_ON.items(), strict=True
    ):
        write_decision(app_url, item_id, key=key, **row)
        with pytest.raises(psycopg.Error) as exc:
            supersede(app_url, causes[0], item_id=item_id)
        assert "is not a decision of the reconciler's that a person holds" in refused(exc)
        assert state(owner, item_id) == (True, None, None)


def test_an_answered_decision_is_not_superseded(app_url: str, owner: psycopg.Connection) -> None:
    write_decision(app_url)
    with as_tier(app_url, OPERATOR) as conn:
        conn.execute(
            "UPDATE items SET closed_at = now(), resolution = 'answered', result = %s "
            "WHERE id = %s",
            (Jsonb({"option": 1}), ITEM),
        )
    with pytest.raises(psycopg.Error) as exc:
        supersede(app_url)
    assert exc.value.sqlstate == "BRD01"
    assert state(owner) == (False, "answered", {"option": 1})


def test_an_item_that_is_not_there_is_refused(migrated: None, app_url: str) -> None:
    with pytest.raises(psycopg.Error) as exc:
        supersede(app_url)
    assert "no item" in refused(exc)


@pytest.mark.parametrize("caller", [NIGHTLY, DISPATCHER], ids=lambda c: c.identity)
def test_another_process_supersedes_no_decision(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    write_decision(app_url)
    with pytest.raises(errors.InsufficientPrivilege, match="only the reconciler"):
        supersede(app_url, caller=caller)
    assert state(owner) == (True, None, None)


@pytest.mark.parametrize("caller", [SESSION, OPERATOR], ids=lambda c: c.identity)
def test_a_session_and_the_operator_may_not_supersede(
    app_url: str, owner: psycopg.Connection, caller: Caller
) -> None:
    write_decision(app_url)
    with pytest.raises(errors.InsufficientPrivilege, match="permission denied for function"):
        supersede(app_url, caller=caller)
    assert state(owner) == (True, None, None)


def test_supersede_decision_runs_as_the_owner_for_the_process_tier_only(
    owner: psycopg.Connection,
) -> None:
    row = owner.execute(
        "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), proacl::text "
        "FROM pg_proc WHERE proname = 'supersede_decision'"
    ).fetchone()
    assert row is not None
    security_definer, config, function_owner, acl = row
    assert security_definer is True
    assert config == ["search_path=pg_catalog, pg_temp"]
    assert function_owner == "board_owner"
    assert "board_process=X" in acl
    assert "board_agent" not in acl and "board_operator" not in acl
    assert "{=X" not in acl and ",=X" not in acl  # nothing for PUBLIC


# ---- the column ----


def test_applied_is_refused_on_any_kind_but_terraform_apply(
    app_url: str, owner: psycopg.Connection
) -> None:
    for kind in ("manual", "session", "kubectl", "music-tool", "decision"):
        with pytest.raises(errors.CheckViolation, match=f"a {kind} item takes no applied fact"):
            write(app_url, kind=kind, closes_on=Jsonb(APPLIED))
    write(app_url, kind="terraform-apply", closes_on=Jsonb(APPLIED))
    close(app_url, "applied")
    assert state(owner) == (False, "done", {"cause": "applied", "fact": APPLIED})


@pytest.mark.parametrize("holder", [NIGHTLY.identity, RECONCILER.identity])
def test_an_item_a_process_holds_carries_no_fact(migrated: None, app_url: str, holder: str) -> None:
    with pytest.raises(errors.CheckViolation, match="items_closes_on_person_s_item"):
        write(app_url, caller=RECONCILER, claimed_by=holder, closes_on=Jsonb(MERGED))


def test_a_stage_item_carries_no_fact(migrated: None, app_url: str) -> None:
    with pytest.raises(errors.CheckViolation, match="a review item takes no pr-merged fact"):
        write(
            app_url,
            caller=RECONCILER,
            assignee="review",
            kind="review",
            claimed_by=None,
            closes_on=Jsonb(MERGED),
        )


@pytest.mark.parametrize(
    "fact",
    [
        {"type": "pr-opened", "repo": REPO, "number": 303},
        {"type": "pr-merged", "repo": REPO},
        {"type": "pr-merged", "repo": REPO, "number": "303"},
        {"type": "pr-merged", "repo": REPO, "number": 0},
        {"type": "pr-merged", "repo": REPO, "number": 3.5},
        {"type": "pr-merged", "repo": "widgets", "number": 303},
        {"type": "pr-merged", "repo": "example/..", "number": 303},
        {"type": "pr-merged", "repo": REPO, "number": 303, "extra": True},
        {"type": "pr-ready", "repo": REPO, "branch": "feat/../trunk"},
        {"type": "pr-ready", "repo": REPO, "branch": "feat//x"},
        {"type": "pr-ready", "repo": REPO, "branch": "feat/x/"},
        {"type": "pr-ready", "repo": REPO, "branch": ""},
        {"type": "pr-ready", "repo": REPO, "branch": 7},
        {"type": "applied", "module": "desec", "pr": 304},
        {"type": "applied", "module": "Desec!", "pr": {"repo": REPO, "number": 304}},
        {"type": "applied", "module": "desec", "pr": {"repo": REPO}},
        {"type": "comment-done", "number": 101},
        ["pr-merged"],
    ],
)
def test_a_malformed_fact_is_refused(migrated: None, app_url: str, fact: Any) -> None:
    applied = isinstance(fact, dict) and cast(dict[str, Any], fact).get("type") == "applied"
    kind = "terraform-apply" if applied else "session"
    with pytest.raises(errors.CheckViolation, match="items_closes_on_well_formed"):
        write(app_url, kind=kind, closes_on=Jsonb(fact))


def test_the_fact_is_never_changed(migrated: None, app_url: str) -> None:
    write(app_url, closes_on=Jsonb(MERGED))
    for caller in (SESSION, RECONCILER, OPERATOR):
        with (
            pytest.raises(errors.InsufficientPrivilege, match="permission denied"),
            as_tier(app_url, caller) as conn,
        ):
            conn.execute("UPDATE items SET closes_on = %s WHERE id = %s", (Jsonb(READY), ITEM))


def test_the_operator_tier_writes_no_fact(migrated: None, app_url: str) -> None:
    with (
        pytest.raises(errors.InsufficientPrivilege, match="permission denied"),
        as_tier(app_url, OPERATOR) as conn,
    ):
        insert_row(conn, created_by=OPERATOR.identity, closes_on=Jsonb(MERGED))


# ---- a pr-approve item a person holds ----


def write_pr_approve(app_url: str, **row: Any) -> None:
    write(app_url, kind="pr-approve", subject_type="pr", subject_ref="202", **row)


def fact_of(owner: psycopg.Connection, item_id: str = ITEM) -> Any:
    found = owner.execute("SELECT closes_on FROM items WHERE id = %s", (item_id,)).fetchone()
    assert found is not None
    return found[0]


def test_the_board_names_a_session_s_pr_approve_item_s_fact(
    app_url: str, owner: psycopg.Connection
) -> None:
    write_pr_approve(app_url)
    assert fact_of(owner) == APPROVED
    close(app_url, "approved")
    assert state(owner) == (False, "done", {"cause": "approved", "fact": APPROVED})


def test_a_session_s_pr_approve_item_closes_on_its_merge(
    app_url: str, owner: psycopg.Connection
) -> None:
    write_pr_approve(app_url, closes_on=Jsonb(APPROVED))
    with pytest.raises(psycopg.Error) as exc:
        close(app_url, "ready")
    assert "approved or merged" in refused(exc)
    close(app_url, "merged")
    assert state(owner) == (False, "done", {"cause": "merged", "fact": APPROVED})


@pytest.mark.parametrize(
    "fact",
    [
        {"type": "pr-merged", "repo": REPO, "number": 202},
        {"type": "pr-approved", "repo": REPO, "number": 203},
        READY,
    ],
)
def test_a_session_names_no_other_fact_on_a_pr_approve_item(
    app_url: str, owner: psycopg.Connection, fact: dict[str, Any]
) -> None:
    with pytest.raises(errors.CheckViolation, match="which the board names itself"):
        write_pr_approve(app_url, closes_on=Jsonb(fact))
    assert owner.execute("SELECT count(*) FROM items").fetchone() == (0,)


def test_pr_approved_is_a_pr_approve_item_s_own(migrated: None, app_url: str) -> None:
    with pytest.raises(errors.CheckViolation, match="a session item takes no pr-approved fact"):
        write(app_url, closes_on=Jsonb(APPROVED))


def test_the_reconciler_s_pr_approve_item_gets_no_fact(
    app_url: str, owner: psycopg.Connection
) -> None:
    write_pr_approve(app_url, caller=RECONCILER, claimed_by=RECONCILER.identity)
    assert fact_of(owner) is None


def test_0022_names_the_fact_of_the_open_pr_approve_items(
    tmp_path: Path, owner_url: str, conn: psycopg.Connection
) -> None:
    """The open pr-approve items sessions wrote before it get their fact; closed ones and
    the reconciler's are left as they are."""
    for path in sorted(DEFAULT_MIGRATIONS_DIR.glob("*.sql")):
        if int(path.name[:4]) <= 21:
            (tmp_path / path.name).write_text(path.read_text())
    assert apply_migrations(owner_url, tmp_path)[-1] == "0021_item_runs"
    pr_approve = {"kind": "pr-approve", "subject_type": "pr"}
    insert_row(conn, id="aaaaaaaa", subject_ref="202", **pr_approve)
    insert_row(conn, id="bbbbbbbb", subject_ref="203", **pr_approve)
    conn.execute("UPDATE items SET closed_at = now(), resolution = 'done' WHERE id = 'bbbbbbbb'")
    insert_row(
        conn,
        id="cccccccc",
        subject_ref="204",
        claimed_by=RECONCILER.identity,
        created_by=RECONCILER.identity,
        **pr_approve,
    )
    insert_row(conn, id="dddddddd")
    # Through 0022 only: a later migration is not this test's.
    closes_on = next(DEFAULT_MIGRATIONS_DIR.glob("0022_*.sql"))
    (tmp_path / closes_on.name).write_text(closes_on.read_text())
    assert apply_migrations(owner_url, tmp_path) == ["0022_closes_on"]
    assert conn.execute("SELECT id, closes_on FROM items ORDER BY id").fetchall() == [
        ("aaaaaaaa", APPROVED),
        ("bbbbbbbb", None),
        ("cccccccc", None),
        ("dddddddd", None),
    ]
