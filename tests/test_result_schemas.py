"""Each stage's result schema, as the dispatcher reads it from the running board (homelab#4117).

tests/results/ holds the factory's committed copies, which its `factory/results/refresh.py`
wrote from factory-board 57a5214 (sometimeskind/factory#33). The models they were built from
have changed since, and what changed is added to the copies here: an incident close's
`data_at_risk` (homelab#4664), a decision's `recommended` and `recommended_reason`
(homelab#4742), the `manual` item a run may write (homelab#4866), and a decision's `fact_labels`
(homelab#4899). So the board's own must match them field for field: the factory then checks a
run's result against the running board instead of a copy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pydantic
import pytest
import test_server
from fastmcp import Client
from fastmcp.exceptions import ToolError
from helpers import SHA_A
from test_server import (
    AS_DISPATCHER,
    AS_GATEWAY,
    AS_NIGHTLY,
    AS_OPERATOR,
    AS_RECONCILER,
    AS_RUN,
    AS_SESSION,
    Board,
)

from factory_board.auth import Identity
from factory_board.kinds import (
    RESULT_STAGES,
    RUN_CREATES,
    RUN_RELEASES,
    STAGE_RESULTS,
    AssessResult,
    IssueWork,
    Manual,
    Work,
    result_schema,
)
from factory_board.server import build_server
from factory_board.store import Store

board = test_server.board

RESULTS = Path(__file__).parent / "results"
# What refresh.py writes for a stage, but the board's commit and Pydantic's version.
COMPARED = ("stage", "close", "creates", "work", "releases", "format")


def committed(stage: str) -> dict[str, Any]:
    return json.loads((RESULTS / f"{stage}.json").read_text())


def compared(schema: dict[str, Any]) -> dict[str, Any]:
    return {name: schema[name] for name in COMPARED}


# ---- the schema, from the models ----


@pytest.mark.parametrize("stage", ["work", "incident"])
def test_a_stage_s_schema_is_the_factory_s_committed_copy(stage: str) -> None:
    copy = committed(stage)
    built = result_schema(stage, None)
    assert compared(built) == compared(copy)
    assert set(built) == set(copy)
    assert built["board"] == {
        "repo": copy["board"]["repo"],
        "commit": None,
        "pydantic": copy["board"]["pydantic"],
    }


def test_assess_s_schema_has_its_close_creates_and_work_item() -> None:
    built = result_schema("assess", None)
    # An assess run creates what an incident run does: a decision, a session or a step.
    assert built["creates"] == committed("incident")["creates"]
    assert built["close"] == AssessResult.model_json_schema()
    assert built["releases"] == {}
    assert built["format"] == committed("work")["format"]


def test_assess_s_work_item_is_issue_work_without_what_a_run_does_not_write() -> None:
    # As refresh.py writes it: the board sets kind and issue, the runner gives the item the
    # close's done-when rows, and the item follows nothing. Those fields leave `properties`
    # and `required`, and every definition of IssueWork's schema stays: refresh.py keeps them
    # all, those only the dropped fields name too.
    work = result_schema("assess", None)["work"]
    whole = IssueWork.model_json_schema()
    kept = ("repo", "files", "evidence", "pull_requests")
    assert work == {
        **whole,
        "properties": {name: whole["properties"][name] for name in kept},
        "required": ["repo", "files"],
    }
    assert {"Ticket", "PullRequest", "DoneWhenCheck"} <= set(work["$defs"])
    # Those definitions are the factory's, as its committed copies have them.
    ticket = committed("incident")["creates"]["decision"]["$defs"]["Ticket"]
    assert work["$defs"]["Ticket"] == ticket
    assert work["$defs"]["PullRequest"] == committed("work")["close"]["$defs"]["PullRequest"]


def test_assess_alone_has_a_continuation_without_what_a_run_does_not_write() -> None:
    # homelab#3662: the PR is the one the run assesses.
    continuation = result_schema("assess", None)["continuation"]
    whole = Work.model_json_schema()
    kept = ("head_sha", "cause")
    assert continuation == {
        **whole,
        "properties": {name: whole["properties"][name] for name in kept},
        "required": list(kept),
    }
    for stage in RESULT_STAGES:
        assert ("continuation" in result_schema(stage, None)) == (stage == "assess")


def test_assess_s_schema_has_chunk_closed_under_a_wait_s_facts() -> None:
    # homelab#4662: a run's result is checked against this schema before it is submitted.
    definitions = result_schema("assess", None)["close"]["$defs"]
    (facts,) = [
        shape for shape in definitions["Wait"]["properties"]["on"]["anyOf"] if "items" in shape
    ]
    assert {"$ref": "#/$defs/ChunkClosedFact"} in facts["items"]["oneOf"]
    chunk_closed = definitions["ChunkClosedFact"]
    assert chunk_closed["properties"]["fact"]["const"] == "chunk-closed"
    assert set(chunk_closed["required"]) == {"fact", "repo", "number", "chunk"}
    assert chunk_closed["additionalProperties"] is False
    chunk = chunk_closed["properties"]["chunk"]
    assert (chunk["type"], chunk["exclusiveMinimum"]) == ("integer", 0)


async def test_a_run_s_decision_may_recommend_an_option(board: Board) -> None:
    # homelab#4742: in the schema of every stage whose run may write a decision, as served.
    served = (await board.call(AS_DISPATCHER, "result_schemas"))["stages"]
    writers = {stage for stage, kinds in RUN_CREATES.items() if "decision" in kinds}
    assert "work" in writers
    for stage in writers:
        decision = served[stage]["creates"]["decision"]
        number, none = decision["properties"]["recommended"]["anyOf"]
        assert number == {"type": "integer", "minimum": 1, "maximum": 10}
        assert none == {"type": "null"}
        reason, none = decision["properties"]["recommended_reason"]["anyOf"]
        assert reason == {"type": "string", "minLength": 1, "maxLength": 500}
        assert none == {"type": "null"}
        # A decision without them is still one, and any other field is still refused.
        assert decision["required"] == ["summary", "options"]
        assert decision["additionalProperties"] is False


async def test_a_run_s_manual_item_names_its_steps_and_has_no_command(board: Board) -> None:
    # homelab#4866: in the schema of every stage whose run may write a decision, as served.
    served = (await board.call(AS_DISPATCHER, "result_schemas"))["stages"]
    for stage in RESULT_STAGES:
        creates = served[stage]["creates"]
        assert ("manual" in creates) == ("decision" in creates)
        if "manual" not in creates:
            continue
        manual = creates["manual"]
        assert set(manual["properties"]) == {
            "ticket",
            "summary",
            "kind",
            "machine",
            "place",
            "steps",
        }
        assert manual["required"] == ["summary", "machine", "steps"]
        assert manual["additionalProperties"] is False
        # Not null either: the item needs them.
        assert manual["properties"]["steps"] == {"$ref": "#/$defs/Steps"}
        steps = manual["$defs"]["Steps"]
        assert steps["required"] == ["repo", "path", "heading"]
        assert steps["additionalProperties"] is False
    # The item's own model, as a session writes it, has both forms.
    assert {"command", "steps"} <= set(Manual.model_json_schema()["properties"])


def test_only_a_deploy_check_releases_and_needs_a_time() -> None:
    assert result_schema("deploy-check", None)["releases"] == {"not-live": {"not_before": True}}
    for stage in RESULT_STAGES:
        if stage != "deploy-check":
            assert result_schema(stage, None)["releases"] == {}


def test_every_stage_with_a_close_creates_or_releases_has_a_schema() -> None:
    named = {*STAGE_RESULTS, *RUN_CREATES, *RUN_RELEASES}
    assert tuple(sorted(named)) == RESULT_STAGES
    assert set(RESULT_STAGES) == {
        "approver",
        "assess",
        "deploy-check",
        "health",
        "incident",
        "plan",
        "postmortem",
        "review",
        "work",
    }
    # An approver's run, a health run and a postmortem run write no item (homelab#4538,
    # homelab#4661, homelab#4700).
    assert set(RESULT_STAGES) - set(RUN_CREATES) == {"approver", "health", "postmortem"}
    for stage in RESULT_STAGES:
        built = result_schema(stage, SHA_A)
        assert built["stage"] == stage
        assert built["close"] == STAGE_RESULTS[stage].model_json_schema()
        assert set(built["creates"]) == RUN_CREATES.get(stage, frozenset())
        assert built["work"] is None or stage == "assess"
        assert built["board"] == {
            "repo": "sometimeskind/factory-board",
            "commit": SHA_A,
            "pydantic": pydantic.VERSION,
        }


def test_health_s_close_has_its_findings_and_its_run_creates_and_releases_nothing() -> None:
    # homelab#4661.
    built = result_schema("health", None)
    assert (built["creates"], built["releases"], built["work"]) == ({}, {}, None)
    close = built["close"]
    assert set(close["properties"]) == {"kind", "summary", "findings", "wanted", "friction"}
    assert set(close["required"]) == {"summary", "findings"}
    findings = close["properties"]["findings"]
    assert (findings["type"], findings["maxItems"]) == ("array", 100)
    assert "minItems" not in findings
    assert findings["items"] == {"$ref": "#/$defs/HealthFinding"}
    finding = close["$defs"]["HealthFinding"]
    assert finding["additionalProperties"] is False
    assert set(finding["properties"]) == {"key", "severity", "evidence"}
    assert set(finding["required"]) == {"key", "severity", "evidence"}
    assert close["$defs"]["FindingSeverity"]["enum"] == ["info", "warn", "crit"]
    assert finding["properties"]["evidence"]["maxLength"] == 500


def test_a_postmortem_s_close_needs_its_issue_and_its_run_creates_and_releases_nothing() -> None:
    # homelab#4700.
    built = result_schema("postmortem", None)
    assert (built["creates"], built["releases"], built["work"]) == ({}, {}, None)
    close = built["close"]
    assert set(close["properties"]) == {"kind", "summary", "issue", "wanted", "friction"}
    assert set(close["required"]) == {"summary", "issue"}
    assert close["additionalProperties"] is False
    assert close["properties"]["issue"] == {"$ref": "#/$defs/Ticket"}
    assert set(close["$defs"]["Ticket"]["required"]) == {"repo", "number"}


@pytest.mark.parametrize("stage", ["retro", "digest", "nope", ""])
def test_a_stage_with_no_result_has_no_schema(stage: str) -> None:
    with pytest.raises(KeyError):
        result_schema(stage, None)


# ---- the dispatcher's tool ----


async def test_the_dispatcher_reads_one_stage_s_schema(board: Board) -> None:
    for stage in RESULT_STAGES:
        read = await board.call(AS_DISPATCHER, "result_schemas", stage=stage)
        assert read == result_schema(stage, None)
    work = await board.call(AS_DISPATCHER, "result_schemas", stage="work")
    assert compared(work) == compared(committed("work"))


async def test_the_dispatcher_reads_every_stage_s_schema(board: Board) -> None:
    read = await board.call(AS_DISPATCHER, "result_schemas")
    assert read == {"stages": {stage: result_schema(stage, None) for stage in RESULT_STAGES}}


async def test_the_board_names_the_commit_its_image_was_built_from(store: Store) -> None:
    async def dispatcher() -> Identity:
        return AS_DISPATCHER

    server = build_server(store, dispatcher, "operator", revision=SHA_A)
    async with Client(server) as client:
        one = (await client.call_tool("result_schemas", {"stage": "assess"})).data
        every = (await client.call_tool("result_schemas", {})).data
    assert one["board"]["commit"] == SHA_A
    assert {schema["board"]["commit"] for schema in every["stages"].values()} == {SHA_A}


@pytest.mark.parametrize("stage", ["retro", "digest", "nope", "Work"])
async def test_an_unknown_stage_is_refused(board: Board, stage: str) -> None:
    with pytest.raises(ToolError, match="no result schema for the stage"):
        await board.call(AS_DISPATCHER, "result_schemas", stage=stage)


@pytest.mark.parametrize(
    "identity",
    [AS_OPERATOR, AS_SESSION, AS_NIGHTLY, AS_RECONCILER, AS_RUN, AS_GATEWAY],
)
async def test_a_caller_outside_the_dispatcher_s_tier_is_refused(
    board: Board, identity: Identity
) -> None:
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "result_schemas", stage="work")
    with pytest.raises(ToolError, match="not a tool of this caller's tier"):
        await board.call(identity, "result_schemas")
