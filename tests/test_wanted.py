"""What a run did not have and would have used: `wanted`, on every stage's close."""

import pytest
from pydantic import ValidationError

from factory_board.kinds import STAGE_RESULTS, Capability, Want, WantEffect, WorkResult

WANT = {
    "capability": "metrics",
    "effect": "blocked",
    "why": "the alert's history is only in Prometheus",
}


def test_every_stage_s_result_but_an_approver_s_takes_the_list_and_none_needs_it() -> None:
    # An approver's close has no text of the run's own (homelab#4538).
    assert "wanted" not in STAGE_RESULTS["approver"].model_fields
    models = {stage: model for stage, model in STAGE_RESULTS.items() if stage != "approver"}
    assert len(models) == 6
    for stage, model in models.items():
        field = model.model_fields["wanted"]
        assert not field.is_required() and field.default == (), stage
        schema = model.model_json_schema()["properties"]["wanted"]
        assert schema["maxItems"] == 5, stage


def test_a_want_is_a_listed_capability_an_effect_and_one_line() -> None:
    want = Want.model_validate(WANT)
    assert want.capability is Capability.METRICS and want.effect is WantEffect.BLOCKED
    for wrong in (
        WANT | {"capability": "root"},
        WANT | {"effect": "annoying"},
        WANT | {"why": ""},
        WANT | {"why": "x" * 301},
        WANT | {"why": "two\nlines"},
        WANT | {"grant": True},
    ):
        with pytest.raises(ValidationError):
            Want.model_validate(wrong)


def test_a_capability_is_wanted_once_and_at_most_five_are() -> None:
    work = WorkResult
    base = {"kind": "work", "outcome": "gave-up", "summary": "CI can't be read"}
    assert work.model_validate(base).wanted == ()
    assert (
        len(work.model_validate(base | {"wanted": [WANT, WANT | {"capability": "web"}]}).wanted)
        == 2
    )
    with pytest.raises(ValidationError, match="a capability is wanted twice"):
        work.model_validate(base | {"wanted": [WANT, WANT]})
    six = [
        WANT | {"capability": name}
        for name in ("metrics", "web", "run-code", "render", "music", "other")
    ]
    with pytest.raises(ValidationError):
        work.model_validate(base | {"wanted": six})
