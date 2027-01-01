"""The item kinds: validation and the rendered commands. No database.

Every value here is made up.
"""

from __future__ import annotations

import hashlib
from typing import get_args

import pytest
from pydantic import ValidationError

from factory_board import kinds
from factory_board.kinds import (
    Assess,
    Decision,
    DoneWhenCheck,
    Incident,
    IncidentResult,
    Kubectl,
    Machine,
    Manual,
    MusicTool,
    OperatorKind,
    Plan,
    Planning,
    PlanResult,
    PrApprove,
    PrMerge,
    Session,
    Subject,
    SubjectType,
    TerraformApply,
    parse_operator_item,
    parse_stage_item,
)

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "89abcdef0123456789abcdef0123456789abcdef"
ISSUE = Subject(repo="example/repo", type=SubjectType.ISSUE, ref=101)
PR = Subject(repo="example/repo", type=SubjectType.PR, ref=202)


def item(kind: str, **fields: object) -> dict[str, object]:
    return {
        "kind": kind,
        "ticket": {"repo": "example/repo", "number": 101},
        "summary": "Restarts the widget service so it reads the new setting.",
        **fields,
    }


def kubectl(action: dict[str, object], **fields: object) -> dict[str, object]:
    return item("kubectl", action=action, **fields)


RESTART: dict[str, object] = {
    "verb": "rollout restart",
    "namespace": "widgets",
    "resource": "deployment",
    "name": "widget-api",
}


def refused(data: dict[str, object]) -> str:
    with pytest.raises(ValidationError) as excinfo:
        parse_operator_item(data)
    return str(excinfo.value)


# --- Names -----------------------------------------------------------------------------


def test_the_exported_names() -> None:
    assert kinds.OPERATOR_KINDS == (
        "pr-approve",
        "pr-merge",
        "terraform-apply",
        "kubectl",
        "music-tool",
        "decision",
        "session",
        "manual",
    )
    assert kinds.STAGE_KINDS == (
        "assess",
        "work",
        "review",
        "deploy-check",
        "retro",
        "health",
        "digest",
        "merge",
        "incident",
        "plan",
        "approver",
        "postmortem",
    )
    assert kinds.KINDS == kinds.OPERATOR_KINDS + kinds.STAGE_KINDS
    assert kinds.ALERT_STAGES == ("assess", "incident")
    assert kinds.MACHINES == ("browser", "phone-vm", "workstation", "pilot", "other")
    assert kinds.SUBJECT_TYPES == ("issue", "pr", "alert", "finding")
    assert kinds.TERRAFORM_MODULES == (
        "talos",
        "backblaze",
        "desec",
        "cloudflare",
        "tailscale",
        "hetzner",
        "uptimerobot",
        "silhouette",
    )
    assert kinds.KUBECTL_VERBS == ("rollout restart", "create job", "delete", "annotate")


def test_every_operator_kind_has_exactly_one_model() -> None:
    union = get_args(get_args(kinds.OperatorItem)[0])
    tags = [get_args(model.model_fields["kind"].annotation)[0] for model in union]
    assert tuple(tags) == kinds.OPERATOR_KINDS


def test_every_kubectl_verb_has_exactly_one_model() -> None:
    union = get_args(get_args(kinds.KubectlAction)[0])
    tags = [get_args(model.model_fields["verb"].annotation)[0] for model in union]
    assert tuple(tags) == kinds.KUBECTL_VERBS


@pytest.mark.parametrize("stage_kind", kinds.STAGE_KINDS)
def test_a_stage_kind_is_not_an_operator_kind(stage_kind: str) -> None:
    assert "does not match any of the expected tags" in refused(item(stage_kind))


def test_an_item_without_a_kind_is_refused() -> None:
    with pytest.raises(ValidationError, match="Unable to extract tag"):
        parse_operator_item({"ticket": {"repo": "example/repo", "number": 101}})


# --- Subject ---------------------------------------------------------------------------


def test_subject_labels() -> None:
    assert ISSUE.label == "issue example/repo#101"
    assert PR.label == "pr example/repo#202"
    alert = Subject(repo="example/repo", type=SubjectType.ALERT, ref="WidgetQueueStuck")
    assert alert.label == "alert example/repo WidgetQueueStuck"
    finding = Subject.model_validate(
        {"repo": "example/repo", "type": "finding", "ref": "docs:stale-note"}
    )
    assert finding.label == "finding example/repo docs:stale-note"


@pytest.mark.parametrize(
    "subject",
    [
        {"repo": "example/repo", "type": "issue", "ref": "101"},
        {"repo": "example/repo", "type": "pr", "ref": 0},
        {"repo": "example/repo", "type": "pr", "ref": True},
        {"repo": "example/repo", "type": "alert", "ref": 7},
        {"repo": "example/repo", "type": "finding", "ref": "two words"},
        {"repo": "example/repo", "type": "finding", "ref": "id\n"},
        {"repo": "example/repo", "type": "commit", "ref": 1},
        {"repo": "example", "type": "issue", "ref": 1},
        {"repo": "example/repo/extra", "type": "issue", "ref": 1},
        {"repo": "example/..", "type": "issue", "ref": 1},
        {"repo": "example/repo\n", "type": "issue", "ref": 1},
        {"repo": "example/repo", "type": "issue", "ref": 1, "title": "x"},
    ],
)
def test_a_bad_subject_is_refused(subject: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Subject.model_validate(subject)


# --- Assess: an issue, a PR or an alert -------------------------------------------------

TICKET = {"repo": "example/repo", "number": 101}
ON_PR = {"repo": "example/repo", "number": 202}
GROUP_KEY = '{}/{severity="critical"}:{alertname="WidgetPressHot", namespace="widgets"}'
ALERT = {
    "group_key": GROUP_KEY,
    "labels": {"alertname": "WidgetPressHot", "namespace": "widgets", "severity": "critical"},
}


def test_an_assess_item_on_an_issue_or_a_pr_still_validates_as_before() -> None:
    for subject in ({"issue": TICKET}, {"pr": ON_PR}):
        parsed = parse_stage_item({"kind": "assess", **subject})
        assert isinstance(parsed, Assess)
        # No `alert` key: the fields read as they did.
        expected = {"kind": "assess", "issue": None, "pr": None, "note": None} | subject
        assert parsed.model_dump(mode="json") == expected


def test_an_assess_item_on_an_alert_names_the_group_only() -> None:
    parsed = parse_stage_item({"kind": "assess", "alert": ALERT})
    assert isinstance(parsed, Assess) and parsed.alert is not None
    ref = hashlib.sha256(GROUP_KEY.encode()).hexdigest()[:16]
    assert (parsed.alert.ref, parsed.alert.key) == (ref, f"alert:{ref}")
    assert parsed.subject.label == f"alert {ref}"
    assert parsed.model_dump(mode="json") == {
        "kind": "assess",
        "issue": None,
        "pr": None,
        "alert": ALERT,
        "note": None,
    }


@pytest.mark.parametrize(
    "subjects",
    [
        {},
        {"issue": None, "pr": None, "alert": None},
        {"issue": TICKET, "pr": ON_PR},
        {"issue": TICKET, "alert": ALERT},
        {"pr": ON_PR, "alert": ALERT},
        {"issue": TICKET, "pr": ON_PR, "alert": ALERT},
    ],
)
def test_an_assess_item_has_exactly_one_subject(subjects: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="exactly one of issue, pr and alert"):
        parse_stage_item({"kind": "assess", **subjects})


@pytest.mark.parametrize(
    "alert",
    [
        {"labels": {}},
        {"group_key": ""},
        {"group_key": "{}:{alertname=x}\n"},
        ALERT | {"labels": {"pod": "widget-press-0"}},
        ALERT | {"labels": {"alertname": "two\nlines"}},
        ALERT | {"annotations": {"summary": "hot"}},
    ],
)
def test_a_bad_alert_group_is_refused(alert: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        parse_stage_item({"kind": "assess", "alert": alert})


# --- Incident: a page (homelab#3696) ------------------------------------------------------


def test_an_incident_item_names_the_alert_group_as_an_assess_item_does() -> None:
    parsed = Incident.model_validate({"alert": ALERT})
    ref = hashlib.sha256(GROUP_KEY.encode()).hexdigest()[:16]
    assert (parsed.alert.ref, parsed.alert.key) == (ref, f"alert:{ref}")
    assert parsed.subject.label == f"alert {ref}"
    assert parsed.model_dump(mode="json") == {"kind": "incident", "alert": ALERT}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"alert": None},
        {"alert": ALERT | {"labels": {"pod": "widget-press-0"}}},
        {"alert": ALERT, "issue": TICKET},
        {"alert": ALERT, "note": "hot"},
        {"kind": "assess", "alert": ALERT},
    ],
)
def test_an_incident_item_is_about_one_alert_group_and_nothing_else(
    fields: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        Incident.model_validate(fields)


def test_the_reconciler_s_stage_items_have_no_incident() -> None:
    with pytest.raises(ValidationError):
        parse_stage_item({"kind": "incident", "alert": ALERT})


INCIDENT_CLOSE: dict[str, object] = {
    "kind": "incident",
    "outcome": "resolved",
    "summary": "The widget press cooled once its fan was restarted.",
    "severity": "P2",
}


@pytest.mark.parametrize("outcome", ["resolved", "handed-off", "none"])
@pytest.mark.parametrize("severity", ["P0", "P1", "P2", "P3"])
def test_an_incident_close_has_an_outcome_a_summary_and_a_severity(
    outcome: str, severity: str
) -> None:
    close = INCIDENT_CLOSE | {"outcome": outcome, "severity": severity}
    parsed = kinds.STAGE_RESULTS["incident"].model_validate(close)
    assert isinstance(parsed, IncidentResult)
    assert (parsed.outcome, parsed.severity) == (outcome, severity)
    assert (parsed.data_at_risk, parsed.wanted, parsed.friction) == (False, (), ())
    assert IncidentResult.model_validate(close | {"data_at_risk": True}).data_at_risk is True
    # A close that leaves `kind` out fits the incident result and no other stage's.
    bare = {key: value for key, value in close.items() if key != "kind"}
    fits = [stage for stage, model in kinds.STAGE_RESULTS.items() if _fits(model, bare)]
    assert fits == ["incident"]


def _fits(model: type[kinds.StageResult], data: dict[str, object]) -> bool:
    try:
        model.model_validate(data)
    except ValidationError:
        return False
    return True


@pytest.mark.parametrize(
    "close",
    [
        {key: value for key, value in INCIDENT_CLOSE.items() if key != "severity"},
        {key: value for key, value in INCIDENT_CLOSE.items() if key != "summary"},
        INCIDENT_CLOSE | {"severity": "P4"},
        INCIDENT_CLOSE | {"severity": "critical"},
        INCIDENT_CLOSE | {"outcome": "gave-up"},
        INCIDENT_CLOSE | {"summary": "two\nlines"},
        INCIDENT_CLOSE | {"summary": "x" * 501},
        INCIDENT_CLOSE | {"pause": True},
        INCIDENT_CLOSE | {"data_at_risk": "the press's logbook"},
        INCIDENT_CLOSE | {"kind": "work"},
    ],
)
def test_a_bad_incident_close_is_refused(close: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        IncidentResult.model_validate(close)


def test_an_incident_run_writes_a_decision_a_session_or_a_step_for_the_operator() -> None:
    assert kinds.RUN_CREATES["incident"] == {"decision", "session", "manual"}


def test_an_assess_or_an_incident_run_writes_a_work_item() -> None:
    assert {"assess", "incident"} == kinds.WORK_WRITERS


PAGE = "alert:0123456789abcdef"


@pytest.mark.parametrize("kind", ["decision", "session", "manual"])
@pytest.mark.parametrize("key", [f"{PAGE}:1", f"{PAGE}:2", f"{PAGE}:999999"])
def test_an_incident_run_s_item_that_does_not_hold_the_page_is_keyed_by_it(
    kind: str, key: str
) -> None:
    assert kinds.incident_item_key_refusal(key, PAGE, kind) is None


@pytest.mark.parametrize(
    ("key", "page", "kind"),
    [
        (f"{PAGE}:0", PAGE, "manual"),
        (f"{PAGE}:1", PAGE, "kubectl"),
        (f"{PAGE}:0", PAGE, "decision"),
        (f"{PAGE}:01", PAGE, "decision"),
        (f"{PAGE}:1000000", PAGE, "decision"),
        (f"{PAGE}:operator", PAGE, "decision"),
        # The board's report of a serious incident, which no run writes (homelab#4664).
        (f"{PAGE}:report:abcdefgh", PAGE, "session"),
        (PAGE, PAGE, "decision"),
        ("alert:fedcba9876543210:1", PAGE, "decision"),
        (f"{PAGE}:1", None, "decision"),
        (None, PAGE, "session"),
        ("finding:widget-press-hot", PAGE, "session"),
    ],
)
def test_any_other_such_item_is_refused(key: str | None, page: str | None, kind: str) -> None:
    assert kinds.incident_item_key_refusal(key, page, kind) is not None


# --- Plan: an issue too large for one repository's few PRs (homelab#4046) -----------------

PLANNING: dict[str, object] = {
    "why": "repositories",
    "repos": ["example/repo", "example/other"],
    "note": "The press and its feeder change together.",
}
NO_REPOS: list[str] = []


def test_a_plan_item_names_its_issue_and_what_assess_handed_it() -> None:
    parsed = Plan.model_validate({"issue": TICKET} | PLANNING)
    assert parsed.subject.label == "issue example/repo#101"
    assert parsed.model_dump(mode="json") == {"kind": "plan", "issue": TICKET} | PLANNING
    for why in ("repositories", "size", "more-chunks"):
        assert Planning.model_validate(PLANNING | {"why": why}).why == why
    # The note may be left out.
    assert Planning.model_validate({"why": "size", "repos": ["example/repo"]}).note is None


@pytest.mark.parametrize(
    "planning",
    [
        PLANNING | {"why": "too-big"},
        PLANNING | {"repos": NO_REPOS},
        PLANNING | {"repos": ["example/repo", "example/repo"]},
        PLANNING | {"repos": ["example"]},
        PLANNING | {"repos": [f"example/repo-{n}" for n in range(11)]},
        PLANNING | {"note": "two\nlines"},
        PLANNING | {"issue": TICKET},
        {key: value for key, value in PLANNING.items() if key != "why"},
    ],
)
def test_a_bad_plan_is_refused(planning: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Planning.model_validate(planning)


def test_the_reconciler_s_stage_items_have_no_plan() -> None:
    with pytest.raises(ValidationError):
        parse_stage_item({"kind": "plan", "issue": TICKET} | PLANNING)


PLAN_CLOSE: dict[str, object] = {
    "kind": "plan",
    "outcome": "planned",
    "summary": "Filed a chunk per repository.",
}


@pytest.mark.parametrize(
    "close",
    [PLAN_CLOSE, PLAN_CLOSE | {"outcome": "operator", "decision": "abcdefgh"}],
    ids=["planned", "operator"],
)
def test_a_plan_close_fits_the_plan_result_and_no_other(close: dict[str, object]) -> None:
    parsed = kinds.STAGE_RESULTS["plan"].model_validate(close)
    assert isinstance(parsed, PlanResult)
    assert (parsed.wanted, parsed.friction) == ((), ())
    # A close that leaves `kind` out fits the plan result and no other stage's.
    bare = {key: value for key, value in close.items() if key != "kind"}
    fits = [stage for stage, model in kinds.STAGE_RESULTS.items() if _fits(model, bare)]
    assert fits == ["plan"]


@pytest.mark.parametrize(
    ("close", "message"),
    [
        (PLAN_CLOSE | {"outcome": "operator"}, "operator needs `decision`"),
        (PLAN_CLOSE | {"decision": "abcdefgh"}, "for the outcome operator only"),
        (PLAN_CLOSE | {"outcome": "work"}, "outcome"),
        (PLAN_CLOSE | {"summary": "two\nlines"}, "summary"),
        (PLAN_CLOSE | {"kind": "assess"}, "kind"),
        (PLAN_CLOSE | {"plan": PLANNING}, "plan"),
    ],
)
def test_a_bad_plan_close_is_refused(close: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        PlanResult.model_validate(close)


def test_a_plan_run_writes_a_decision_or_a_step_for_the_operator() -> None:
    assert kinds.RUN_CREATES["plan"] == {"decision", "manual"}
    assert "plan" not in kinds.WORK_WRITERS


# --- Assess: a bug seen in passing (homelab#3987) ----------------------------------------

BUG_SEEN: dict[str, object] = {
    "item": "abcdefgh",
    "stage": "work",
    "subject": "issue example/repo#101",
    "kind": "bug-seen",
    "where": "example/repo: scripts/count_widgets.py",
    "cost": "minutes",
    "why": "it counts each widget twice",
}


def test_an_assess_item_about_a_bug_seen_names_the_entry_and_no_subject() -> None:
    fields = {"kind": "assess", "issue": None, "pr": None, "bug_seen": BUG_SEEN, "note": None}
    parsed = parse_stage_item(fields)
    assert isinstance(parsed, Assess) and parsed.bug_seen is not None
    assert (parsed.bug_seen.item, parsed.bug_seen.stage) == ("abcdefgh", "work")
    assert parsed.model_dump(mode="json") == fields
    # An item that had only a key has no subject to name.
    keyed = parse_stage_item({"kind": "assess", "bug_seen": BUG_SEEN | {"subject": None}})
    assert isinstance(keyed, Assess) and keyed.bug_seen is not None
    assert keyed.bug_seen.subject is None
    # The board keys it; there is no subject to write it under.
    with pytest.raises(ValueError, match="no subject"):
        _ = parsed.subject


@pytest.mark.parametrize("other", [{"issue": TICKET}, {"pr": ON_PR}, {"alert": ALERT}])
def test_an_assess_item_about_a_bug_seen_has_no_other_subject(other: dict[str, object]) -> None:
    with pytest.raises(ValidationError, match="exactly one of"):
        parse_stage_item({"kind": "assess", "bug_seen": BUG_SEEN, **other})


@pytest.mark.parametrize(
    "bug_seen",
    [
        BUG_SEEN | {"kind": "slow"},
        BUG_SEEN | {"item": "ABCDEFGH"},
        BUG_SEEN | {"stage": "operator"},
        BUG_SEEN | {"where": "x" * 201},
        BUG_SEEN | {"why": "two\nlines"},
        BUG_SEEN | {"cost": "hours"},
        {key: value for key, value in BUG_SEEN.items() if key != "where"},
        BUG_SEEN | {"fix": "count once"},
    ],
)
def test_a_bad_bug_seen_is_refused(bug_seen: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        parse_stage_item({"kind": "assess", "bug_seen": bug_seen})


def test_bug_seen_is_a_reason_of_its_own() -> None:
    assert kinds.AssessReason("bug-seen") is kinds.AssessReason.BUG_SEEN


# --- Each kind: its model, its command, its machine ------------------------------------


def test_pr_approve() -> None:
    parsed = parse_operator_item(
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="workstation")
    )
    assert isinstance(parsed, PrApprove)
    assert parsed.subject == PR
    rendered = parsed.render(PR)
    assert rendered.kind is OperatorKind.PR_APPROVE
    assert rendered.machine is Machine.WORKSTATION
    assert rendered.commands == ("gh pr review 202 --repo example/repo --approve",)
    assert rendered.url == "https://github.com/example/repo/pull/202"
    assert rendered.free_text is False
    assert rendered.confirmation == (
        "pr-approve for pr example/repo#202: "
        "gh pr review 202 --repo example/repo --approve (head 0123456789ab)"
    )


def test_pr_approve_takes_browser_or_workstation_only() -> None:
    fields = {"repo": "example/repo", "number": 202, "head_sha": SHA}
    browser = parse_operator_item(item("pr-approve", machine="browser", **fields))
    assert browser.render(PR).machine is Machine.BROWSER
    refused(item("pr-approve", machine="pilot", **fields))
    refused(item("pr-approve", machine="phone-vm", **fields))
    assert "machine" in refused(item("pr-approve", **fields))


def test_pr_merge() -> None:
    parsed = parse_operator_item(item("pr-merge", repo="example/repo", number=202, head_sha=SHA))
    assert isinstance(parsed, PrMerge)
    rendered = parsed.render(PR)
    assert rendered.kind is OperatorKind.PR_MERGE
    assert rendered.machine is Machine.BROWSER
    assert rendered.commands == ()
    assert rendered.url == "https://github.com/example/repo/pull/202"
    assert rendered.confirmation == (
        "pr-merge for pr example/repo#202: "
        "merge https://github.com/example/repo/pull/202 (head 0123456789ab)"
    )


def test_pr_merge_does_not_take_a_machine() -> None:
    fields = {"repo": "example/repo", "number": 202, "head_sha": SHA}
    assert "Extra inputs are not permitted" in refused(
        item("pr-merge", machine="workstation", **fields)
    )


def test_the_head_sha_can_be_replaced() -> None:
    parsed = parse_operator_item(item("pr-merge", repo="example/repo", number=202, head_sha=SHA))
    assert isinstance(parsed, PrMerge)
    moved = parsed.with_head_sha(OTHER_SHA)
    assert isinstance(moved, PrMerge)
    assert moved.head_sha == OTHER_SHA
    assert parsed.head_sha == SHA
    assert moved.model_dump(exclude={"head_sha"}) == parsed.model_dump(exclude={"head_sha"})
    with pytest.raises(ValidationError):
        parsed.with_head_sha("0123abc")


@pytest.mark.parametrize(
    "head_sha",
    [
        "0123abc",
        SHA.upper(),
        SHA[:-1],
        SHA + "0",
        SHA[:-1] + "g",
        SHA + "\n",
        "",
    ],
)
def test_a_bad_head_sha_is_refused(head_sha: str) -> None:
    for kind, extra in (("pr-merge", {}), ("pr-approve", {"machine": "browser"})):
        message = refused(item(kind, repo="example/repo", number=202, head_sha=head_sha, **extra))
        assert "head_sha" in message


@pytest.mark.parametrize(("kind", "sha"), [("review", "head_sha"), ("deploy-check", "merge_sha")])
def test_a_review_and_a_deploy_check_name_the_merges_their_pr_carries(kind: str, sha: str) -> None:
    fields = {"kind": kind, "repo": "example/repo", "number": 202, sha: SHA}
    carried = [{"repo": "example/other", "number": number} for number in (7, 8)]
    parsed = parse_stage_item(fields | {"carries": carried})
    assert parsed.model_dump(mode="json")["carries"] == carried
    # One that carries none has no such field.
    assert "carries" not in parse_stage_item(fields).model_dump(mode="json")
    with pytest.raises(ValidationError, match="a carried PR is named twice"):
        parse_stage_item(fields | {"carries": [carried[0], carried[0]]})


def test_terraform_apply() -> None:
    parsed = parse_operator_item(
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="One record added, nothing changed or destroyed.",
        )
    )
    assert isinstance(parsed, TerraformApply)
    assert parsed.pr.url == "https://github.com/example/repo/pull/202"
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.TERRAFORM_APPLY
    assert rendered.machine is Machine.WORKSTATION
    assert rendered.commands == ("just plan-desec", "just apply-desec")
    assert rendered.url is None
    assert rendered.confirmation == (
        "terraform-apply for issue example/repo#101: just plan-desec then just apply-desec"
    )


@pytest.mark.parametrize(
    "module", [module for module in kinds.TERRAFORM_MODULES if module != "silhouette"]
)
def test_terraform_apply_renders_every_homelab_module(module: str) -> None:
    parsed = parse_operator_item(
        item(
            "terraform-apply",
            module=module,
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        )
    )
    assert parsed.render(ISSUE).commands == (f"just plan-{module}", f"just apply-{module}")


def test_terraform_apply_renders_silhouettes_own_commands() -> None:
    parsed = parse_operator_item(
        item(
            "terraform-apply",
            module="silhouette",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        )
    )
    rendered = parsed.render(ISSUE)
    assert rendered.machine is Machine.WORKSTATION
    assert rendered.commands == (
        "just infra/silhouette/tf plan",
        "just infra/silhouette/tf apply",
    )
    assert rendered.confirmation == (
        "terraform-apply for issue example/repo#101: "
        "just infra/silhouette/tf plan then just infra/silhouette/tf apply"
    )


@pytest.mark.parametrize("module", ["widgets", "talos; true", "Talos", ""])
def test_an_unknown_terraform_module_is_refused(module: str) -> None:
    message = refused(
        item(
            "terraform-apply",
            module=module,
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        )
    )
    assert "module" in message


def test_terraform_apply_carries_no_plan() -> None:
    assert "Extra inputs are not permitted" in refused(
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
            plan="+ resource ...",
        )
    )


@pytest.mark.parametrize(
    ("action", "command"),
    [
        (RESTART, "kubectl rollout restart deployment/widget-api -n widgets"),
        (
            {**RESTART, "resource": "statefulset", "name": "widget-db"},
            "kubectl rollout restart statefulset/widget-db -n widgets",
        ),
        (
            {
                "verb": "create job",
                "namespace": "widgets",
                "cronjob": "widget-sweep",
                "job": "widget-sweep-manual-1",
            },
            "kubectl create job widget-sweep-manual-1 --from=cronjob/widget-sweep -n widgets",
        ),
        (
            {
                "verb": "delete",
                "namespace": "widgets",
                "resource": "certificates.example.io",
                "name": "widget.example.org",
            },
            "kubectl delete certificates.example.io widget.example.org -n widgets",
        ),
        (
            {"verb": "annotate", "namespace": "gitops", "application": "widgets"},
            "kubectl annotate applications.argoproj.io widgets "
            "argocd.argoproj.io/refresh=normal --overwrite -n gitops",
        ),
        (
            {"verb": "annotate", "namespace": "gitops", "application": "widgets", "hard": True},
            "kubectl annotate applications.argoproj.io widgets "
            "argocd.argoproj.io/refresh=hard --overwrite -n gitops",
        ),
    ],
)
def test_kubectl(action: dict[str, object], command: str) -> None:
    parsed = parse_operator_item(kubectl(action))
    assert isinstance(parsed, Kubectl)
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.KUBECTL
    assert rendered.machine is Machine.PHONE_VM
    assert rendered.commands == (command,)
    assert rendered.commands[0].startswith("kubectl ")
    assert "KUBECONFIG" not in rendered.commands[0]
    assert rendered.url is None
    assert rendered.free_text is False
    assert rendered.confirmation == f"kubectl for issue example/repo#101: {command}"


def test_kubectl_break_glass_runs_on_the_workstation() -> None:
    parsed = parse_operator_item(
        kubectl(
            RESTART,
            break_glass=True,
            break_glass_reason="The phone's login service is down.",
        )
    )
    rendered = parsed.render(ISSUE)
    assert rendered.machine is Machine.WORKSTATION
    assert rendered.commands == ("kubectl rollout restart deployment/widget-api -n widgets",)
    assert "KUBECONFIG" not in rendered.commands[0]


def test_kubectl_break_glass_needs_a_reason() -> None:
    assert "break_glass needs a break_glass_reason" in refused(kubectl(RESTART, break_glass=True))
    refused(kubectl(RESTART, break_glass=True, break_glass_reason=""))
    assert "break_glass_reason is set but break_glass is not" in refused(
        kubectl(RESTART, break_glass_reason="The phone's login service is down.")
    )


@pytest.mark.parametrize("verb", ["exec", "patch", "apply", "scale", "rollout undo", "get", ""])
def test_a_fifth_kubectl_verb_is_refused(verb: str) -> None:
    assert "does not match any of the expected tags" in refused(kubectl({**RESTART, "verb": verb}))


@pytest.mark.parametrize(
    "name",
    [
        "Widget-Api",
        "widget_api",
        "-widget",
        "widget-",
        "widget..api",
        ".widget",
        "widget api",
        "",
        "w" * 254,
        # Smuggled shell and flags.
        "widget-api\n",
        "widget-api\nkubectl delete namespace widgets",
        "widget-api; true",
        "widget-api && true",
        "widget-api|true",
        "$(true)",
        "`true`",
        "widget-api>out",
        "widget-api --all",
        "--all",
        "widget-api\t",
        "widget-api\x00",
        "widget/api",
        "widget-\u0430pi",
    ],
)
def test_a_bad_kubernetes_name_is_refused(name: str) -> None:
    actions: list[dict[str, object]] = [
        {**RESTART, "name": name},
        {**RESTART, "namespace": name},
        {"verb": "create job", "namespace": "widgets", "cronjob": name, "job": "run-1"},
        {"verb": "create job", "namespace": "widgets", "cronjob": "widget-sweep", "job": name},
        {"verb": "delete", "namespace": "widgets", "resource": name, "name": "widget"},
        {"verb": "delete", "namespace": "widgets", "resource": "configmap", "name": name},
        {"verb": "annotate", "namespace": "gitops", "application": name},
        {"verb": "annotate", "namespace": name, "application": "widgets"},
    ]
    for action in actions:
        refused(kubectl(action))


def test_a_namespace_is_a_label_not_a_subdomain() -> None:
    refused(kubectl({**RESTART, "namespace": "widgets.example"}))
    refused(kubectl({**RESTART, "namespace": "w" * 64}))
    parse_operator_item(kubectl({**RESTART, "namespace": "w" * 63}))
    parse_operator_item(kubectl({**RESTART, "name": "w" * 63 + "." + "w" * 63}))


@pytest.mark.parametrize(
    "action",
    [
        {**RESTART, "resource": "pod"},
        {**RESTART, "resource": "deployment/widget-api"},
        {**RESTART, "selector": "app=widget"},
        {**RESTART, "args": ["--all"]},
        {"verb": "delete", "namespace": "widgets", "resource": "configmap", "name": "w", "all": 1},
        {"verb": "delete", "resource": "configmap", "name": "w"},
        {"verb": "create job", "namespace": "widgets", "cronjob": "widget-sweep"},
        {
            "verb": "annotate",
            "namespace": "gitops",
            "application": "widgets",
            "annotation": "example.org/owner=someone",
        },
        {"verb": "annotate", "namespace": "gitops", "application": "widgets", "hard": "yes"},
        {"verb": "annotate", "namespace": "gitops", "resource": "deployment", "name": "w"},
    ],
)
def test_kubectl_has_no_free_arguments(action: dict[str, object]) -> None:
    refused(kubectl(action))


def test_music_tool() -> None:
    parsed = parse_operator_item(
        item(
            "music-tool",
            tool="reset_widget",
            arguments={"album": 'An "Example" Album', "apply": False, "limit": 3, "ratio": 0.5},
        )
    )
    assert isinstance(parsed, MusicTool)
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.MUSIC_TOOL
    assert rendered.machine is Machine.BROWSER
    command = 'reset_widget(album="An \\"Example\\" Album", apply=false, limit=3, ratio=0.5)'
    assert rendered.commands == (command,)
    assert rendered.confirmation == f"music-tool for issue example/repo#101: {command}"


def test_music_tool_without_arguments() -> None:
    parsed = parse_operator_item(item("music-tool", tool="start_scan"))
    assert parsed.render(ISSUE).commands == ("start_scan()",)
    nothing = parse_operator_item(item("music-tool", tool="start_scan", arguments={"x": None}))
    assert nothing.render(ISSUE).commands == ("start_scan(x=null)",)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("reset-widget", {}),
        ("Reset", {}),
        ("reset widget", {}),
        ("reset_widget()", {}),
        ("reset_widget\n", {}),
        ("reset_widget", {"bad-key": 1}),
        ("reset_widget", {"album": ["a", "b"]}),
        ("reset_widget", {"album": {"nested": 1}}),
        ("reset_widget", {"album": "two\nlines"}),
        ("reset_widget", {"ratio": float("nan")}),
        ("reset_widget", {"ratio": float("inf")}),
        ("reset_widget", {f"k{n}": n for n in range(21)}),
    ],
)
def test_a_bad_music_tool_is_refused(tool: str, arguments: dict[str, object]) -> None:
    refused(item("music-tool", tool=tool, arguments=arguments))


def test_decision() -> None:
    parsed = parse_operator_item(
        item("decision", options=["Keep the old widget.", "Replace it with the new one."])
    )
    assert isinstance(parsed, Decision)
    assert parsed.options == ("Keep the old widget.", "Replace it with the new one.")
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.DECISION
    assert rendered.machine is None
    assert rendered.commands == ()
    assert rendered.url is None
    assert rendered.confirmation == "decision for issue example/repo#101: choose one of 2 options"


@pytest.mark.parametrize(
    "options",
    [
        [],
        ["Only one option."],
        ["The same.", "The same."],
        ["Fine.", ""],
        ["Fine.", "Two\nlines."],
        ["Fine.", 3],
        [f"Option {n}." for n in range(11)],
    ],
)
def test_a_bad_decision_is_refused(options: list[object]) -> None:
    assert "options" in refused(item("decision", options=options))


RECOMMENDED: dict[str, object] = {
    "recommended": 2,
    "recommended_reason": "The old widget has no spare parts.",
}


def test_a_decision_may_recommend_an_option_with_a_reason() -> None:
    options = ["Keep the old widget.", "Replace it with the new one."]
    plain = parse_operator_item(item("decision", options=options))
    parsed = parse_operator_item(item("decision", options=options, **RECOMMENDED))
    assert isinstance(parsed, Decision)
    assert (parsed.recommended, parsed.recommended_reason) == (
        2,
        "The old widget has no spare parts.",
    )
    dumped = parsed.model_dump(mode="json")
    assert dumped == plain.model_dump(mode="json") | RECOMMENDED
    assert parse_operator_item(dumped) == parsed
    # The operator's confirmation is of the question, not of the advice.
    assert parsed.render(ISSUE) == plain.render(ISSUE)


def test_a_decision_without_a_recommendation_has_no_field_of_one() -> None:
    data = item("decision", options=["One.", "Two."])
    for given in (data, {**data, "recommended": None, "recommended_reason": None}):
        assert parse_operator_item(given).model_dump(mode="json") == data


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"recommended": 1}, "recommended needs a recommended_reason"),
        ({"recommended_reason": "It is cheaper."}, "recommended is not"),
        ({**RECOMMENDED, "recommended": 0}, "greater than or equal to 1"),
        ({**RECOMMENDED, "recommended": -1}, "greater than or equal to 1"),
        ({**RECOMMENDED, "recommended": 3}, "the number of an option, from 1 to 2"),
        ({**RECOMMENDED, "recommended": 11}, "less than or equal to 10"),
        ({**RECOMMENDED, "recommended": "2"}, "valid integer"),
        ({**RECOMMENDED, "recommended": True}, "valid integer"),
        ({**RECOMMENDED, "recommended_reason": ""}, "at least 1 character"),
        ({**RECOMMENDED, "recommended_reason": "two\nlines"}, "control or format character"),
        ({**RECOMMENDED, "recommended_reason": "r" * 501}, "at most 500 characters"),
    ],
)
def test_a_bad_recommendation_is_refused(fields: dict[str, object], message: str) -> None:
    assert message in refused(item("decision", options=["One.", "Two."], **fields))


def test_an_option_may_ask_for_a_fact_under_a_label() -> None:
    # homelab#4899.
    options = ["Use the spare room.", "Use another room.", "Use none."]
    labels = [{"option": 3, "label": "what you saw"}, {"option": 2, "label": "r" * 100}]
    plain = parse_operator_item(item("decision", options=options))
    parsed = parse_operator_item(item("decision", options=options, fact_labels=labels))
    assert isinstance(parsed, Decision)
    assert [parsed.fact_label(number) for number in (1, 2, 3)] == [None, "r" * 100, "what you saw"]
    dumped = parsed.model_dump(mode="json")
    assert dumped == plain.model_dump(mode="json") | {"fact_labels": labels}
    assert parse_operator_item(dumped) == parsed
    assert parsed.render(ISSUE) == plain.render(ISSUE)


def test_a_decision_in_which_no_option_asks_for_a_fact_has_no_field_of_one() -> None:
    data = item("decision", options=["One.", "Two."])
    no_labels: list[object] = []
    for given in (data, {**data, "fact_labels": no_labels}):
        assert parse_operator_item(given).model_dump(mode="json") == data


@pytest.mark.parametrize(
    ("labels", "message"),
    [
        ([{"option": 3, "label": "room ID"}], "the number of an option, from 1 to 2"),
        ([{"option": 0, "label": "room ID"}], "greater than or equal to 1"),
        ([{"option": 11, "label": "room ID"}], "less than or equal to 10"),
        ([{"option": "2", "label": "room ID"}], "valid integer"),
        (
            [{"option": 2, "label": "room ID"}, {"option": 2, "label": "what you saw"}],
            "two fact labels",
        ),
        ([{"option": 2, "label": ""}], "at least 1 character"),
        ([{"option": 2, "label": " "}], "whitespace"),
        ([{"option": 2, "label": "room\nID"}], "control or format character"),
        ([{"option": 2, "label": "r" * 101}], "at most 100 characters"),
        ([{"option": 2}], "Field required"),
        ([{"label": "room ID"}], "Field required"),
        ([{"option": 2, "label": "room ID", "why": "x"}], "Extra inputs are not permitted"),
    ],
)
def test_a_bad_fact_label_is_refused(labels: list[dict[str, object]], message: str) -> None:
    assert message in refused(item("decision", options=["One.", "Two."], fact_labels=labels))


def test_session() -> None:
    prompt = "Plan example/repo#101: split it into sub-issues and write the work doc."
    parsed = parse_operator_item(item("session", prompt=prompt))
    assert isinstance(parsed, Session)
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.SESSION
    assert rendered.machine is Machine.PILOT
    assert rendered.commands == (prompt,)
    assert rendered.free_text is True
    assert rendered.confirmation == f"session for issue example/repo#101: free text: {prompt}"


def test_manual_is_marked_free_text() -> None:
    command = "widgetctl rebuild --index main && widgetctl status | head -3"
    parsed = parse_operator_item(item("manual", command=command, machine="workstation"))
    assert isinstance(parsed, Manual)
    rendered = parsed.render(ISSUE)
    assert rendered.kind is OperatorKind.MANUAL
    assert rendered.machine is Machine.WORKSTATION
    assert rendered.commands == (command,)
    assert rendered.free_text is True
    assert rendered.confirmation == f"manual for issue example/repo#101: free text: {command}"


def test_manual_elsewhere_names_its_place() -> None:
    fields = {"command": "hold the reset button for ten seconds"}
    parsed = parse_operator_item(item("manual", machine="other", place="widget press", **fields))
    assert isinstance(parsed, Manual)
    rendered = parsed.render(ISSUE)
    assert rendered.machine is Machine.OTHER
    assert rendered.place == "widget press"
    assert "needs a place" in refused(item("manual", machine="other", **fields))
    assert "only for machine 'other'" in refused(
        item("manual", machine="workstation", place="widget press", **fields)
    )
    refused(item("manual", machine="other", place="", **fields))
    refused(item("manual", machine="other", place="line\nbreak", **fields))
    refused(item("manual", machine="other", place="x" * 61, **fields))
    # No other kind takes the value or the field.
    pr = {"repo": "example/repo", "number": 202, "head_sha": SHA}
    refused(item("pr-approve", machine="other", **pr))
    refused(item("decision", options=["one", "two"], place="widget press"))


# --- A step by hand that names where its steps are written (homelab#4866) ------------------

STEPS: dict[str, object] = {
    "repo": "example/other",
    "path": "docs/widgets/press-v2.md",
    "heading": "Oil the press: `once` a year",
}


def test_manual_may_name_where_its_steps_are_written() -> None:
    data = item("manual", machine="workstation", steps=STEPS)
    parsed = parse_operator_item(data)
    assert isinstance(parsed, Manual)
    rendered = parsed.render(ISSUE)
    assert rendered.machine is Machine.WORKSTATION
    assert (rendered.commands, rendered.free_text) == ((), False)
    assert rendered.steps is not None
    assert rendered.steps.model_dump() == STEPS
    assert rendered.url == "https://github.com/example/other/blob/HEAD/docs/widgets/press-v2.md"
    assert rendered.confirmation == (
        'manual for issue example/repo#101: the steps under "Oil the press: `once` a year" in '
        "docs/widgets/press-v2.md of example/other"
    )
    # Its fields have no command, not even an empty one.
    dumped = parsed.model_dump(mode="json")
    assert dumped == data | {"place": None}
    assert parse_operator_item(dumped) == parsed


def test_manual_with_a_command_reads_as_before() -> None:
    data = item("manual", command="widgetctl status", machine="pilot")
    parsed = parse_operator_item(data)
    assert parsed.model_dump(mode="json") == data | {"place": None}
    assert parsed.render(ISSUE).steps is None


def test_manual_has_exactly_one_of_a_command_and_steps() -> None:
    message = "exactly one of `command` and `steps`"
    assert message in refused(item("manual", machine="pilot"))
    assert message in refused(item("manual", machine="pilot", command=None, steps=None))
    both = item("manual", machine="pilot", command="widgetctl status", steps=STEPS)
    assert message in refused(both)


@pytest.mark.parametrize(
    "path",
    [
        "..",
        "../press.md",
        "docs/../press.md",
        "docs/..",
        "/docs/press.md",
        "/",
        "docs//press.md",
        "docs/",
        "docs/press.md\n",
        "docs/press.md\nmake widgets",
        "docs/press.md#oil",
        "docs/press.md?plain=1",
        "docs/%2e%2e/press.md",
        "docs\\press.md",
        "",
        "p" * 256,
    ],
)
def test_steps_are_in_a_path_from_the_repo_s_root(path: str) -> None:
    assert "steps.path" in refused(item("manual", machine="pilot", steps=STEPS | {"path": path}))


@pytest.mark.parametrize("heading", ["", "two\nlines", "a\ttab", " leading space", "h" * 201])
def test_steps_are_under_a_heading_of_one_clean_line(heading: str) -> None:
    bad = STEPS | {"heading": heading}
    assert "steps.heading" in refused(item("manual", machine="pilot", steps=bad))


@pytest.mark.parametrize("name", ["repo", "path", "heading"])
def test_steps_need_a_repo_a_path_and_a_heading(name: str) -> None:
    short = {key: value for key, value in STEPS.items() if key != name}
    assert f"steps.{name}" in refused(item("manual", machine="pilot", steps=short))


def test_steps_elsewhere_name_their_place_too() -> None:
    data = item("manual", machine="other", place="widget press", steps=STEPS)
    assert parse_operator_item(data).render(ISSUE).place == "widget press"
    assert "needs a place" in refused(item("manual", machine="other", steps=STEPS))
    assert "machine" in refused(item("manual", steps=STEPS))


def test_only_manual_and_session_are_free_text() -> None:
    examples: list[dict[str, object]] = [
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="browser"),
        item("pr-merge", repo="example/repo", number=202, head_sha=SHA),
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        ),
        kubectl(RESTART),
        item("music-tool", tool="start_scan", arguments={"album": "An Example"}),
        item("decision", options=["One.", "Two."]),
        item("session", prompt="Plan it."),
        item("manual", command="widgetctl status", machine="pilot"),
    ]
    assert [str(data["kind"]) for data in examples] == list(kinds.OPERATOR_KINDS)
    for data in examples:
        rendered = parse_operator_item(data).render(ISSUE)
        unchecked = data["kind"] in ("session", "manual")
        assert rendered.free_text is unchecked
        assert ("free text: " in rendered.confirmation) is unchecked


def test_the_summary_is_never_part_of_a_command() -> None:
    marker = "MARKER-IN-THE-SUMMARY"
    examples: list[dict[str, object]] = [
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="browser"),
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan=marker,
        ),
        kubectl(RESTART, break_glass=True, break_glass_reason=marker),
        item("decision", options=[f"{marker} one.", f"{marker} two."]),
    ]
    for data in examples:
        rendered = parse_operator_item({**data, "summary": marker}).render(ISSUE)
        assert marker not in rendered.model_dump_json()


def test_manual_needs_a_known_machine() -> None:
    assert "machine" in refused(item("manual", command="widgetctl status"))
    assert "machine" in refused(item("manual", command="widgetctl status", machine="laptop"))


# --- Rules for every kind --------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        item("pr-merge", repo="example/repo", number=202, head_sha=SHA, note="x"),
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="browser", x=1),
        kubectl(RESTART, urgent=True),
        item("music-tool", tool="start_scan", apply=True),
        item("decision", options=["One.", "Two."], default=0),
        item("session", prompt="Plan it.", machine="pilot"),
        item("manual", command="widgetctl status", machine="pilot", free_text=False),
    ],
)
def test_an_unknown_field_is_refused(data: dict[str, object]) -> None:
    assert "Extra inputs are not permitted" in refused(data)


@pytest.mark.parametrize(
    "text",
    [
        "two\nlines",
        "carriage\rreturn",
        "a\ttab",
        "nul\x00byte",
        "escape\x1b[31m",
        "line\u2028separator",
        "paragraph\u2029separator",
        "bidi\u202eoverride",
        "zero\u200bwidth",
        " leading space",
        "trailing space ",
        "",
    ],
)
def test_text_is_one_clean_line(text: str) -> None:
    refused(item("manual", command=text, machine="pilot"))
    refused(item("session", prompt=text))
    refused(item("decision", options=["Fine.", text]))
    refused({**item("session", prompt="Plan it."), "summary": text})
    refused(
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan=text,
        )
    )
    refused(kubectl(RESTART, break_glass=True, break_glass_reason=text))
    refused(item("music-tool", tool="start_scan", arguments={"album": text or "\n"}))


def test_strings_are_length_bounded() -> None:
    refused({**item("session", prompt="Plan it."), "summary": "s" * 501})
    refused(item("session", prompt="p" * 2001))
    refused(item("manual", command="c" * 2001, machine="pilot"))
    refused(item("decision", options=["Fine.", "o" * 501]))
    refused(item("music-tool", tool="t" * 65))
    refused(item("music-tool", tool="start_scan", arguments={"album": "a" * 501}))
    parse_operator_item(item("session", prompt="p" * 2000))


@pytest.mark.parametrize(
    "ticket",
    [
        101,
        {"repo": "example/repo"},
        {"repo": "example/repo", "number": "101"},
        {"repo": "example/repo", "number": 0},
        {"repo": "example/repo", "number": -1},
        {"repo": "example/repo", "number": True},
        {"repo": "example/repo; true", "number": 101},
        {"repo": "example/repo", "number": 101, "title": "x"},
    ],
)
def test_a_bad_ticket_is_refused(ticket: object) -> None:
    assert "ticket" in refused({**item("session", prompt="Plan it."), "ticket": ticket})


FINDING = Subject(repo="example/repo", type=SubjectType.FINDING, ref="docs:stale-note")


def without_ticket(data: dict[str, object]) -> dict[str, object]:
    return {name: value for name, value in data.items() if name != "ticket"}


def test_an_item_needs_no_ticket() -> None:
    examples: list[dict[str, object]] = [
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="browser"),
        item("pr-merge", repo="example/repo", number=202, head_sha=SHA),
        item(
            "terraform-apply",
            module="desec",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        ),
        kubectl(RESTART),
        item("music-tool", tool="start_scan"),
        item("decision", options=["One.", "Two."]),
        item("session", prompt="Plan it."),
        item("manual", command="widgetctl status", machine="pilot"),
    ]
    assert [str(data["kind"]) for data in examples] == list(kinds.OPERATOR_KINDS)
    for data in examples:
        for bare in (without_ticket(data), {**data, "ticket": None}):
            parsed = parse_operator_item(bare)
            assert parsed.ticket is None
            # The rendering is the same with or without a ticket.
            assert parsed.render(FINDING) == parse_operator_item(data).render(FINDING)
            assert "KUBECONFIG" not in parsed.render(FINDING).model_dump_json()
            dumped = parsed.model_dump(mode="json")
            assert dumped["ticket"] is None
            assert parse_operator_item(dumped) == parsed


def test_an_item_without_a_ticket_renders_its_subject_and_command() -> None:
    parsed = parse_operator_item(without_ticket(kubectl(RESTART)))
    rendered = parsed.render(FINDING)
    assert rendered.machine is Machine.PHONE_VM
    assert rendered.commands == ("kubectl rollout restart deployment/widget-api -n widgets",)
    assert rendered.confirmation == (
        "kubectl for finding example/repo docs:stale-note: "
        "kubectl rollout restart deployment/widget-api -n widgets"
    )
    moved = parse_operator_item(
        without_ticket(item("pr-merge", repo="example/repo", number=202, head_sha=SHA))
    )
    assert isinstance(moved, PrMerge)
    assert moved.with_head_sha(OTHER_SHA).ticket is None


def test_every_item_needs_a_summary() -> None:
    assert "summary" in refused({"kind": "session", "prompt": "Plan it."})
    assert "summary" in refused(
        {"kind": "session", "ticket": {"repo": "example/repo", "number": 101}, "prompt": "Plan."}
    )


@pytest.mark.parametrize(
    "repo", ["example", "example/", "/repo", "example/repo/pull", "-example/repo", "example/re po"]
)
def test_a_bad_pr_repo_is_refused(repo: str) -> None:
    assert "repo" in refused(item("pr-merge", repo=repo, number=202, head_sha=SHA))


def test_items_are_frozen() -> None:
    parsed = parse_operator_item(item("session", prompt="Plan it."))
    with pytest.raises(ValidationError, match="frozen"):
        parsed.summary = "Something else."  # pyright: ignore[reportAttributeAccessIssue]


def test_an_item_survives_a_json_round_trip() -> None:
    examples: list[dict[str, object]] = [
        item("pr-approve", repo="example/repo", number=202, head_sha=SHA, machine="browser"),
        item("pr-merge", repo="example/repo", number=202, head_sha=SHA),
        item(
            "terraform-apply",
            module="talos",
            pr={"repo": "example/repo", "number": 202},
            expected_plan="Nothing destroyed.",
        ),
        kubectl(RESTART, break_glass=True, break_glass_reason="The login service is down."),
        kubectl({"verb": "annotate", "namespace": "gitops", "application": "widgets"}),
        item("music-tool", tool="start_scan", arguments={"apply": True, "n": 1, "x": None}),
        item("decision", options=["One.", "Two."]),
        item("session", prompt="Plan it."),
        item("manual", command="widgetctl status", machine="phone-vm"),
    ]
    for data in examples:
        parsed = parse_operator_item(data)
        dumped = parsed.model_dump(mode="json")
        assert dumped["kind"] == data["kind"]
        assert parse_operator_item(dumped) == parsed


# ---- done-when items: kind and probe (homelab#3638) ----

PROMQL: dict[str, object] = {
    "source": "prometheus",
    "query": 'sum(up{job="widgets"})',
    "expect": {"type": "compare", "op": ">=", "value": 1},
}
LOGQL: dict[str, object] = {
    "source": "loki",
    "query": '{namespace="widgets"} |= "synced"',
    "expect": {"type": "some"},
    "reason": "the widgets sync logs a line per run",
}
IMAGE: dict[str, object] = {
    "source": "kubectl",
    "namespace": "widgets",
    "resource": "deployments.apps",
    "name": "widgets",
    "jsonpath": "{.spec.template.spec.containers[0].image}",
    "expect": {"type": "equals", "value": "ghcr.io/example/widgets:1.2.3"},
}
GONE: dict[str, object] = {
    "source": "kubectl",
    "namespace": "widgets",
    "resource": "cronjob",
    "name": "widgets-old",
    "jsonpath": None,
    "expect": {"type": "none"},
}


def check(**fields: object) -> dict[str, object]:
    row: dict[str, object] = {"item": "1"}
    return row | fields


@pytest.mark.parametrize(
    "probe",
    [
        PROMQL,
        PROMQL | {"expect": {"type": "compare", "op": "<", "value": 0.5}},
        LOGQL,
        LOGQL | {"expect": {"type": "none"}},
        IMAGE,
        IMAGE | {"expect": {"type": "compare", "op": "==", "value": 3}},
        GONE,
        GONE | {"name": None, "expect": {"type": "compare", "op": ">", "value": 0}},
    ],
)
def test_a_probe_item_carries_its_probe(probe: dict[str, object]) -> None:
    row = DoneWhenCheck.model_validate(check(kind="probe", probe=probe))
    assert row.model_dump(mode="json") == check(kind="probe", probe=probe)
    assert DoneWhenCheck.model_validate(row.model_dump(mode="json")) == row


def test_only_a_probe_item_has_a_probe() -> None:
    for kind in ("ci", "operator", None):
        assert DoneWhenCheck.model_validate(check(kind=kind)).probe is None
    # Rows written before assess writes kinds still validate.
    assert DoneWhenCheck.model_validate(check()).kind is None
    with pytest.raises(ValidationError, match="the kind probe needs `probe`"):
        DoneWhenCheck.model_validate(check(kind="probe"))
    for kind in ("ci", "operator", None):
        with pytest.raises(ValidationError, match="`probe` is for the kind probe only"):
            DoneWhenCheck.model_validate(check(kind=kind, probe=PROMQL))
    with pytest.raises(ValidationError, match="kind"):
        DoneWhenCheck.model_validate(check(kind="manual"))


@pytest.mark.parametrize(
    ("probe", "message"),
    [
        ({k: v for k, v in LOGQL.items() if k != "reason"}, "reason"),
        (PROMQL | {"reason": "why"}, "reason"),
        (PROMQL | {"expect": {"type": "equals", "value": "1"}}, "not equals"),
        (LOGQL | {"expect": {"type": "equals", "value": "1"}}, "not equals"),
        (PROMQL | {"query": "up\nor vector(1)"}, "control"),
        (PROMQL | {"query": ""}, "query"),
        (PROMQL | {"query": "u" * 1001}, "query"),
        (PROMQL | {"expect": {"type": "compare", "op": "=~", "value": 1}}, "op"),
        (PROMQL | {"expect": {"type": "compare", "op": ">", "value": "1"}}, "value"),
        (PROMQL | {"expect": {"type": "compare", "op": ">", "value": float("nan")}}, "value"),
        (PROMQL | {"expect": {"type": "compare", "op": ">"}}, "value"),
        (PROMQL | {"expect": {"type": "most"}}, "type"),
        (PROMQL | {"source": "shell"}, "source"),
        (GONE | {"resource": "secrets"}, "no Secret"),
        (GONE | {"resource": "secret"}, "no Secret"),
        (GONE | {"expect": {"type": "equals", "value": "x"}}, "equals is for a probe with"),
        (IMAGE | {"expect": {"type": "some"}}, "compare or equals"),
        (IMAGE | {"jsonpath": ".spec.replicas"}, "jsonpath"),
        (IMAGE | {"jsonpath": "{.a}\n{.b}"}, "jsonpath"),
        (GONE | {"namespace": "Widgets"}, "namespace"),
        (GONE | {"name": "--kubeconfig=/x"}, "name"),
        (GONE | {"query": "get pods"}, "query"),
    ],
)
def test_a_probe_that_does_not_fit_is_refused(probe: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        DoneWhenCheck.model_validate(check(kind="probe", probe=probe))
