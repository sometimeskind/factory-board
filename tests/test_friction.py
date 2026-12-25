"""What in the code or the tooling cost a run: `friction`, on every stage's close (homelab#3579)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import test_server
from pydantic import ValidationError
from test_run_tools import running
from test_server import AS_OPERATOR, RESULT

from factory_board.kinds import STAGE_RESULTS, Friction, FrictionCost, FrictionKind, WorkResult

if TYPE_CHECKING:
    from test_server import Board

board = test_server.board

FRICTION = {
    "kind": "slow",
    "where": "sometimeskind/homelab: the Validate workflow",
    "cost": "minutes",
    "why": "the check took most of the run",
}
BASE = {"kind": "work", "outcome": "gave-up", "summary": "CI can't be read"}


def test_every_stage_s_result_but_an_approver_s_takes_the_list_and_none_needs_it() -> None:
    # An approver's close has no text of the run's own (homelab#4538).
    assert "friction" not in STAGE_RESULTS["approver"].model_fields
    models = {stage: model for stage, model in STAGE_RESULTS.items() if stage != "approver"}
    assert len(models) == 6
    for stage, model in models.items():
        field = model.model_fields["friction"]
        assert not field.is_required() and field.default == (), stage
        schema = model.model_json_schema()["properties"]["friction"]
        assert schema["maxItems"] == 5, stage


def test_an_entry_is_a_listed_kind_a_pointer_a_cost_and_one_line() -> None:
    friction = Friction.model_validate(FRICTION)
    assert friction.kind is FrictionKind.SLOW and friction.cost is FrictionCost.MINUTES
    for kind in ("slow", "misleading", "flaky", "toil", "bug-seen"):
        assert Friction.model_validate(FRICTION | {"kind": kind}).kind == kind
    assert Friction.model_validate(FRICTION | {"cost": "wrong-turn"}).cost == "wrong-turn"
    for wrong in (
        FRICTION | {"kind": "annoying"},
        FRICTION | {"cost": "hours"},
        FRICTION | {"where": ""},
        FRICTION | {"where": "x" * 201},
        FRICTION | {"where": "a/path\nand more"},
        FRICTION | {"why": ""},
        FRICTION | {"why": "x" * 301},
        FRICTION | {"why": "two\nlines"},
        FRICTION | {"fix": "run it twice"},
    ):
        with pytest.raises(ValidationError):
            Friction.model_validate(wrong)


def test_at_most_five_entries_and_the_same_place_may_come_twice() -> None:
    work = WorkResult
    assert work.model_validate(BASE).friction == ()
    assert len(work.model_validate(BASE | {"friction": [FRICTION, FRICTION]}).friction) == 2
    assert len(work.model_validate(BASE | {"friction": [FRICTION] * 5}).friction) == 5
    with pytest.raises(ValidationError):
        work.model_validate(BASE | {"friction": [FRICTION] * 6})


async def test_the_stored_result_always_has_the_key(board: Board) -> None:
    run, item_id, _ = await running(board)
    closed = await board.call(run, "close_my_item", result=RESULT)
    assert closed["item"]["result"]["friction"] == []

    run, item_id, _ = await running(board, run_id="20260101-deploy-check-02")
    seen = FRICTION | {"kind": "bug-seen", "cost": "wrong-turn"}
    await board.call(run, "close_my_item", result=RESULT | {"friction": [seen]})
    shown = await board.call(AS_OPERATOR, "get_item", item_id=item_id)
    assert shown["result"]["friction"] == [seen]
