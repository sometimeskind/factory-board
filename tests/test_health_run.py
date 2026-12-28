"""A health run's close (homelab#4661): its findings as fixed fields, and nothing written for
the operator.

The board, the items and the claim helper are test_server.py's. Every key, pointer and run
here is invented.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import test_server
from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from test_run_tools import as_run, later, running
from test_server import AS_OPERATOR, DECISION, RESULT, claim, staged

from factory_board.kinds import STAGE_RESULTS, HealthResult, StageResult

if TYPE_CHECKING:
    from test_server import Board

    from factory_board.auth import Identity

board = test_server.board

HEALTH_RUN = "20260101-health-01"
HOT: dict[str, Any] = {
    "key": "restarts:widgets:press",
    "severity": "warn",
    "evidence": "kubectl get pods -n widgets: the press's restart count",
}
SLOW: dict[str, Any] = {
    "key": "alert-standing:PressSlow:widgets",
    "severity": "info",
    "evidence": "the PressSlow alert in namespace widgets",
}
CLOSE: dict[str, Any] = {
    "kind": "health",
    "summary": "Two findings in widgets.",
    "findings": [HOT, SLOW],
}
NO_FINDINGS: list[dict[str, Any]] = []


def with_finding(**changes: Any) -> dict[str, Any]:
    """The close with one finding, changed."""
    return CLOSE | {"findings": [HOT | changes]}


def without(field: str) -> dict[str, Any]:
    """The close with one finding that lacks a field."""
    return CLOSE | {"findings": [{name: value for name, value in HOT.items() if name != field}]}


def fits(model: type[StageResult], data: dict[str, Any]) -> bool:
    try:
        model.model_validate(data)
    except ValidationError:
        return False
    return True


async def checking(board: Board) -> tuple[Identity, str]:
    """The day's health item, claimed for a run: the run as a caller, and the item's ID."""
    item_id = await staged(board, {"kind": "health"}, key="health:2026-01-01")
    await claim(board, item_id, HEALTH_RUN)
    return as_run(HEALTH_RUN, item_id, "health"), item_id


# ---- the result's fields ----


@pytest.mark.parametrize("findings", [[HOT, SLOW], NO_FINDINGS], ids=["two", "none"])
def test_a_health_close_fits_the_health_result_and_no_other(
    findings: list[dict[str, Any]],
) -> None:
    close = CLOSE | {"findings": findings}
    parsed = HealthResult.model_validate(close)
    assert (parsed.wanted, parsed.friction) == ((), ())
    # A close that leaves `kind` out fits the health result and no other stage's.
    bare = {name: value for name, value in close.items() if name != "kind"}
    assert [stage for stage, model in STAGE_RESULTS.items() if fits(model, bare)] == ["health"]


def test_a_finding_is_info_warn_or_crit_and_a_close_holds_a_hundred() -> None:
    for severity in ("info", "warn", "crit"):
        parsed = HealthResult.model_validate(with_finding(severity=severity))
        assert [finding.severity for finding in parsed.findings] == [severity]
    hundred = [HOT | {"key": f"restarts:widgets:press-{n}"} for n in range(100)]
    assert len(HealthResult.model_validate(CLOSE | {"findings": hundred}).findings) == 100
    with pytest.raises(ValidationError, match="findings"):
        HealthResult.model_validate(CLOSE | {"findings": [*hundred, HOT]})


REFUSED: list[tuple[dict[str, Any], str]] = [
    (without("key"), "key"),
    (without("severity"), "severity"),
    (without("evidence"), "evidence"),
    (with_finding(severity="P1"), "severity"),
    (with_finding(severity="critical"), "severity"),
    (CLOSE | {"findings": [HOT, SLOW | {"key": HOT["key"]}]}, "named twice"),
    # A nightly key's `/` is written as `:`.
    (with_finding(key="restarts:widgets/press"), "key"),
    (with_finding(key="x" * 129), "key"),
    (with_finding(evidence="two\nlines"), "evidence"),
    (with_finding(evidence="x" * 501), "evidence"),
    (with_finding(evidence=""), "evidence"),
    (with_finding(note="hot"), "note"),
    ({name: value for name, value in CLOSE.items() if name != "findings"}, "findings"),
    ({name: value for name, value in CLOSE.items() if name != "summary"}, "summary"),
    (CLOSE | {"summary": "two\nlines"}, "summary"),
    (CLOSE | {"outcome": "healthy"}, "outcome"),
    (CLOSE | {"kind": "digest"}, "kind"),
]


@pytest.mark.parametrize(("close", "message"), REFUSED)
def test_a_health_close_that_does_not_fit_is_refused(close: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        HealthResult.model_validate(close)


# ---- the run ----


async def test_a_health_run_s_close_stores_its_findings(board: Board) -> None:
    run, item_id = await checking(board)
    closed = await board.call(run, "close_my_item", result=CLOSE)
    assert (closed["status"], closed["item"]["id"]) == ("closed", item_id)
    shown = await board.call(AS_OPERATOR, "get_item", item_id=item_id)
    assert (shown["open"], shown["resolution"]) == (False, "done")
    empty: dict[str, list[str]] = {"wanted": [], "friction": []}
    assert shown["result"] == CLOSE | empty
    assert [(entry["run"], entry["ending"]) for entry in shown["claims"]] == [
        (HEALTH_RUN, "closed")
    ]


async def test_a_close_with_a_bad_finding_leaves_the_item_open(board: Board) -> None:
    run, item_id = await checking(board)
    for close, _ in REFUSED:
        with pytest.raises(ToolError):
            await board.call(run, "close_my_item", result=close)
    shown = await board.call(run, "my_item")
    assert (shown["id"], shown["open"]) == (item_id, True)
    # The same run closes it with findings that fit.
    assert (await board.call(run, "close_my_item", result=CLOSE))["status"] == "closed"


async def test_a_health_run_closes_with_its_own_result_and_writes_nothing_else(
    board: Board,
) -> None:
    run, _ = await checking(board)
    with pytest.raises(ToolError, match="a health run closes with a health result"):
        await board.call(run, "close_my_item", result=RESULT)
    with pytest.raises(ToolError, match="a health run writes no items"):
        await board.call(run, "create_item", item=DECISION)
    with pytest.raises(ToolError, match="a health run does not release its item"):
        await board.call(run, "release_my_item", reason="not-live", not_before=later())
    assert (await board.call(AS_OPERATOR, "list_items"))["items"] == []
    checker, _, _ = await running(board)
    with pytest.raises(ToolError, match="a deploy-check run closes with a deploy-check result"):
        await board.call(checker, "close_my_item", result=CLOSE)
