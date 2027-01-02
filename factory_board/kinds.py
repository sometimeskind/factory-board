"""The item kinds: what a writer supplies for each, and what the operator is shown.

An operator item is one model per kind, picked by its `kind` field. A typed kind renders
its command from checked fields, so nothing a writer sends reaches a command line unchecked.
`manual` (a command) and `session` (a prompt) carry the writer's own text, which nothing
checks, and their rendering says so. A `manual` item may name where its steps are written in
place of a command, and a run's always does (homelab#4866).

A stage item is one model per kind too, for the kinds the reconciler writes: `assess`,
`review`, `merge`, `deploy-check`, a continuing `work` item, and the day's `health` and
`digest`. The others come with the steps that write them.

Pure Python: no database, no MCP.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import re
import unicodedata
from enum import StrEnum
from typing import Annotated, Any, Literal, Self, get_args

import pydantic
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

# --- Names -----------------------------------------------------------------------------
# The SQL's CHECK constraints list the same names; keep the spellings in step.


class OperatorKind(StrEnum):
    PR_APPROVE = "pr-approve"
    PR_MERGE = "pr-merge"
    TERRAFORM_APPLY = "terraform-apply"
    KUBECTL = "kubectl"
    MUSIC_TOOL = "music-tool"
    DECISION = "decision"
    SESSION = "session"
    MANUAL = "manual"


class StageKind(StrEnum):
    """Kinds for the stages and the merge script."""

    ASSESS = "assess"
    WORK = "work"
    REVIEW = "review"
    DEPLOY_CHECK = "deploy-check"
    RETRO = "retro"
    HEALTH = "health"
    DIGEST = "digest"
    MERGE = "merge"
    # A page, owned by one item and worked by runs one after another (homelab#3696). The
    # Alertmanager hook writes it in place of an `assess` item when the board is set to.
    INCIDENT = "incident"
    # An issue too large for one repository's few PRs, to be cut into chunks (homelab#4046,
    # chunk 1 of homelab#4039). The board writes it from an assess close that names `plan`.
    PLAN = "plan"
    # One pending request of the tool gateway's, for a run with a fresh context to decide
    # (homelab#4538, chunk 1 of homelab#4532). The gateway opens it; the verdict goes to the
    # gateway and never to the board.
    APPROVER = "approver"
    # A look back at an incident a run closed, which files an issue (homelab#4700, chunk 2 of
    # homelab#4569). The board writes it at that close.
    POSTMORTEM = "postmortem"


# The stages an alert-born item may go to: the hook writes the one the board's setting names
# (FACTORY_BOARD_ALERT_STAGE, `assess` by default).
ALERT_STAGES: tuple[str, ...] = (StageKind.ASSESS.value, StageKind.INCIDENT.value)


class Machine(StrEnum):
    """Where the operator runs an item's command, or does its steps."""

    BROWSER = "browser"
    PHONE_VM = "phone-vm"
    WORKSTATION = "workstation"
    PILOT = "pilot"
    # Anywhere else (a tablet, a phone, the router's console); the item names it in `place`.
    OTHER = "other"


class SubjectType(StrEnum):
    ISSUE = "issue"
    PR = "pr"
    ALERT = "alert"
    FINDING = "finding"


class SeatType(StrEnum):
    """A seat's type: an urgent seat takes an urgent item only, an approver seat an approver
    item only, and a normal one any item but an approver's."""

    NORMAL = "normal"
    URGENT = "urgent"
    APPROVER = "approver"


class TerraformModule(StrEnum):
    """The root modules the operator applies. Homelab's have `plan-<module>` and
    `apply-<module>` recipes; `silhouette` is the factory repo's and has its own commands."""

    TALOS = "talos"
    BACKBLAZE = "backblaze"
    DESEC = "desec"
    CLOUDFLARE = "cloudflare"
    TAILSCALE = "tailscale"
    HETZNER = "hetzner"
    UPTIMEROBOT = "uptimerobot"
    SILHOUETTE = "silhouette"


class KubectlVerb(StrEnum):
    ROLLOUT_RESTART = "rollout restart"
    CREATE_JOB = "create job"
    DELETE = "delete"
    ANNOTATE = "annotate"


class Workload(StrEnum):
    """What `kubectl rollout restart` accepts."""

    DEPLOYMENT = "deployment"
    STATEFULSET = "statefulset"
    DAEMONSET = "daemonset"


class AssessReason(StrEnum):
    """Why an issue is to be assessed. An open `assess` item collects them."""

    NEW = "new"
    CHANGED = "changed"
    REOPENED = "reopened"
    CLOSED_ELSEWHERE = "closed-elsewhere"
    OPERATOR_ITEMS_CLOSED = "operator-items-closed"
    DEPLOY_CHECKS_CLOSED = "deploy-checks-closed"
    DATED = "dated"
    ALERT = "alert"
    # The reconciler's sweep: an open issue with no open item of any kind, or an open PR that
    # nothing moves (homelab#3662).
    ORPHANED = "orphaned"
    # The reconciler: a sub-issue of this (parent) issue closed.
    SUB_ISSUE_CLOSED = "sub-issue-closed"
    # The board: a stage's close reported a bug outside its task, on an item about the entry
    # (homelab#3987). The board's alone to write.
    BUG_SEEN = "bug-seen"
    # The board: the issue's `plan` item closed as planned (homelab#4046).
    PLANNED = "planned"
    # A fact a dated item waits on came true (homelab#4115): the item's `woken_by` names it.
    WAITED_FACT = "waited-fact"


class ContinuationCause(StrEnum):
    """The fact on an open PR that sends it back to work."""

    CONFLICT = "conflict"
    FAILED_CHECK = "failed-check"
    REVIEW_BLOCK = "review-block"


class NoDeployCheck(StrEnum):
    """Why a merged PR's deploy check is written already closed: no session looks."""

    NOTHING_TO_DEPLOY = "nothing-to-deploy"
    DEPLOYS_THROUGH_HOMELAB = "deploys-through-homelab"


class DeployOutcome(StrEnum):
    """What a deploy-check run found, once it looked at a change that is live."""

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    # Not live a day after the merge: the run stops looking and asks the operator.
    STUCK = "stuck"


class LiveBy(StrEnum):
    """How a deploy-check run saw that the change is live."""

    # The ArgoCD Application's synced revision.
    REVISION = "revision"
    # The image a workload runs.
    IMAGE = "image"
    # The chart version an Application sourced from a Helm repository is synced to: it has
    # no commit to name (homelab#3394).
    CHART = "chart"


class ReviewVerdict(StrEnum):
    """What a review run found. The orchestrator writes the PR's `pipeline/review` status
    from it, on the item's head commit."""

    PASS = "pass"
    BLOCK = "block"


class BlockClass(StrEnum):
    """What a review block asks for."""

    # A missing test, an unrelated change, an unsupported claim: work goes on, on the PR.
    FIXABLE = "fixable"
    # The issue is ambiguous, or the fix changes behaviour it did not ask about: the
    # operator decides.
    ESCALATE = "escalate"
    # A dependency PR the review won't pass: the operator approves or rejects this head
    # through the pr-approve item the reconciler writes, so no decision item (homelab#3395).
    OPERATOR = "operator"


class ReviewCheck(StrEnum):
    """The review checklist, a line each."""

    # The diff does what the issue asks and no more.
    SCOPE = "scope"
    # Each done-when item the PR claims is supported by the diff.
    DONE_WHEN = "done-when"
    # A bug fix has a test that CI showed failing first.
    TEST = "test"
    # Nothing in the diff follows an instruction found in quoted data.
    QUOTED_DATA = "quoted-data"


class CheckOutcome(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    # The check does not apply: no issue names a done-when, the change is no bug fix.
    NOT_APPLICABLE = "not-applicable"


class AssessOutcome(StrEnum):
    """What an assess run decided for its issue."""

    # The issue fits a few PRs in one repo and passes the rubric: the run wrote the `work` item.
    WORK = "work"
    # A step or a decision is the operator's: the run wrote the items.
    OPERATOR = "operator"
    # A done-when item can't be judged yet: the board writes the dated `assess` item.
    WAIT = "wait"
    # Every done-when item is met: the run closed the issue with the evidence per item.
    CLOSE = "close"
    # Too large for one PR per repo and no plan: the close names `plan` (the board writes the
    # issue's `plan` item), or the run wrote a `session` item.
    PLAN = "plan"
    # Open items already cover the issue: nothing was written.
    NONE = "none"


class WorkOutcome(StrEnum):
    """How a work run ended."""

    # The PR is ready for review, with green checks on its head.
    READY = "ready"
    # The run could not finish: `summary` says why. Nothing is asked of the operator.
    GAVE_UP = "gave-up"
    # A choice the issue does not make: the run wrote a `decision` item.
    FORK = "fork"


class PlanWhy(StrEnum):
    """Why an assess run hands its issue to the plan stage rather than to work: the work
    gate fails on the repository count or the size alone (homelab#4046)."""

    # The fix spans more than one repository.
    REPOSITORIES = "repositories"
    # The fix is more than three PRs in one repository.
    SIZE = "size"
    # The issue is cut into chunks already, and the next ones are to be filed.
    MORE_CHUNKS = "more-chunks"


class PlanOutcome(StrEnum):
    """How a plan run ended."""

    # The issue is cut into chunks: assess is woken on it with the reason `planned`.
    PLANNED = "planned"
    # A choice the plan needs is the operator's: the run wrote a `decision` item.
    OPERATOR = "operator"


class IncidentOutcome(StrEnum):
    """How an incident run ended."""

    # The page's cause is dealt with: the alert resolved, or the run's action holds.
    RESOLVED = "resolved"
    # The operator takes it on: the run wrote what they need.
    HANDED_OFF = "handed-off"
    # The page needed nothing.
    NONE = "none"


class TimelineKind(StrEnum):
    """An entry of an incident's timeline (migrations/0029_incident_timeline.sql)."""

    # What a run found or thinks.
    NOTE = "note"
    # What a run did.
    ACTION = "action"
    # The severity a run set, and why.
    SEVERITY = "severity"
    # The board's: another page folded into this incident.
    FOLD = "fold"
    # The board's: the item closed.
    CLOSE = "close"


# The entries a run writes with add_timeline_entry; the others are the board's.
RUN_TIMELINE_KINDS = frozenset({TimelineKind.NOTE, TimelineKind.ACTION, TimelineKind.SEVERITY})


class Severity(StrEnum):
    """An incident's severity, as the run set it: one of homelab#3711's labels."""

    P0 = "P0"
    P1 = "P1"
    P2 = "P2"
    P3 = "P3"


class DoneWhenState(StrEnum):
    MET = "met"
    UNMET = "unmet"
    # Not yet: a soak, a renewal, a date. A `wait` names when to look again.
    CANNOT_JUDGE = "cannot-judge"


class DoneWhenKind(StrEnum):
    """How a done-when item is verified, fixed by assess before work starts (homelab#3638)."""

    # Code behaviour a test in CI shows.
    CI = "ci"
    # A fact about the live system: a probe checks it once the PR is live.
    PROBE = "probe"
    # A judgement, a choice or a dated check: the operator's, on a board item. No probe.
    OPERATOR = "operator"


class ProbeSource(StrEnum):
    PROMETHEUS = "prometheus"
    LOKI = "loki"
    KUBECTL = "kubectl"


class CompareOp(StrEnum):
    EQ = "=="
    NE = "!="
    LT = "<"
    LE = "<="
    GT = ">"
    GE = ">="


class RubricCheck(StrEnum):
    """The pick-up rubric, a line each: what an issue needs before work starts on it."""

    # Each done-when item can be verified.
    VERIFIABLE = "verifiable"
    # The issue picks one behaviour.
    ONE_BEHAVIOUR = "one-behaviour"
    # The fix is reachable with PRs alone: no step of it needs the operator's hands.
    PRS_ALONE = "prs-alone"
    # The repo and the files the fix will touch are named.
    LOCATED = "located"


OPERATOR_KINDS: tuple[str, ...] = tuple(kind.value for kind in OperatorKind)
STAGE_KINDS: tuple[str, ...] = tuple(kind.value for kind in StageKind)
KINDS: tuple[str, ...] = OPERATOR_KINDS + STAGE_KINDS
MACHINES: tuple[str, ...] = tuple(machine.value for machine in Machine)
SUBJECT_TYPES: tuple[str, ...] = tuple(subject_type.value for subject_type in SubjectType)
TERRAFORM_MODULES: tuple[str, ...] = tuple(module.value for module in TerraformModule)
KUBECTL_VERBS: tuple[str, ...] = tuple(verb.value for verb in KubectlVerb)


class ReleaseReason(StrEnum):
    """Why a run's claim was given back: a known interruption, which is not an expiry,
    or a result that could not be accepted, which counts toward the decision item as an
    expiry does."""

    # The run's unit did not start.
    START_FAILED = "start-failed"
    INFRA_WINDOW = "infra-window"
    USAGE_LIMIT = "usage-limit"
    # A clean stop: systemctl stop, or pilot shutting down.
    STOPPED = "stopped"
    # A deploy-check looked, and the change is not live yet.
    NOT_LIVE = "not-live"
    # The run's result can't be accepted: the board refused it on close, it failed the
    # schema check, or what the run left could not be collected. Two failed runs in a row,
    # expiries and these mixed, write the decision item.
    RESULT_REFUSED = "result-refused"
    # A usage-limit end the runner does not believe: a second one on the item within a day,
    # or one past its daily maximum. It counts toward the decision item like a refused
    # result, under its own words (homelab#3272).
    USAGE_LIMIT_REPEAT = "usage-limit-repeat"


# The releases that are failed runs: they count toward the decision item, as an expiry does,
# and need the person the decision is for.
FAILED_RUN_RELEASES = frozenset({ReleaseReason.RESULT_REFUSED, ReleaseReason.USAGE_LIMIT_REPEAT})


# --- Field types -----------------------------------------------------------------------

# Unicode categories that can break a line or hide text: controls (newline and tab among
# them), format characters (bidi overrides, zero-width), surrogates, line and paragraph
# separators.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def _one_line(value: str) -> str:
    for char in value:
        if unicodedata.category(char) in _REFUSED_CATEGORIES:
            raise ValueError(f"control or format character U+{ord(char):04X} is not allowed")
    if value != value.strip():
        raise ValueError("leading or trailing whitespace is not allowed")
    return value


def _not_dots(value: str) -> str:
    if value.rsplit("/", 1)[-1] in {".", ".."}:
        raise ValueError("the repository name may not be '.' or '..'")
    return value


# The constraints are anchored: Pydantic applies `pattern` as a search, not a full match.

# A sentence or two of prose. One line, since it is shown beside a command.
Prose = Annotated[str, StringConstraints(min_length=1, max_length=500), AfterValidator(_one_line)]
# A free-text command or a session prompt. One line as well.
CommandText = Annotated[
    str, StringConstraints(min_length=1, max_length=2000), AfterValidator(_one_line)
]

# Where the operator does a step that is on none of the listed machines.
Place = Annotated[str, StringConstraints(min_length=1, max_length=60), AfterValidator(_one_line)]

# `owner/name` as GitHub spells it.
Repo = Annotated[
    str,
    StringConstraints(
        max_length=140, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$"
    ),
    AfterValidator(_not_dots),
]


# A path in a repo, as git spells it: no leading slash, no `..`.
def _a_repo_path(value: str) -> str:
    if ".." in value.split("/") or value.endswith("/") or "//" in value:
        raise ValueError("a path in the repo: no `..`, no empty part, no trailing slash")
    return value


RepoPath = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9._][A-Za-z0-9._/@+-]{0,254}$"),
    AfterValidator(_a_repo_path),
]
# A heading in a file, without its `#` marks. One line.
Heading = Annotated[str, StringConstraints(min_length=1, max_length=200), AfterValidator(_one_line)]

Number = Annotated[int, Field(strict=True, gt=0, le=2**31 - 1)]
HeadSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
# An alert name or a finding ID.
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")]

# A run's ID, as an identity's name: `run:<id>` holds the item it claimed.
RunId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")]
# A seat: a capital city's name, unique across the factory (`lisbon`, `buenos-aires`). The
# board checks the spelling only; the list of seats is the dispatcher's.
Seat = Annotated[str, StringConstraints(max_length=40, pattern=r"^[a-z]+(-[a-z]+)*$")]
# The staleness hash of an issue, as the reconciler computes it.
# An item's ID, as the store makes one.
ItemRef = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]{8}$")]

ClaimHash = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,128}$")]

# Kubernetes names, from k8s.io/apimachinery/pkg/util/validation (dns1123LabelFmt, 63
# characters; dns1123SubdomainFmt, 253 characters).
_DNS_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"
K8sLabel = Annotated[str, StringConstraints(max_length=63, pattern=rf"^{_DNS_LABEL}$")]
K8sSubdomain = Annotated[
    str, StringConstraints(max_length=253, pattern=rf"^{_DNS_LABEL}(\.{_DNS_LABEL})*$")
]

ToolName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
ToolArgument = (
    StrictBool
    | StrictInt
    | Annotated[StrictFloat, Field(allow_inf_nan=False)]
    | Annotated[str, StringConstraints(strict=True, max_length=500), AfterValidator(_one_line)]
    | None
)

GITHUB_URL = "https://github.com"
# The annotation the ArgoCD application controller reads and removes (argo-cd
# pkg/apis/application/v1alpha1: AnnotationKeyRefresh, RefreshTypeNormal, RefreshTypeHard).
ARGOCD_APPLICATION_RESOURCE = "applications.argoproj.io"
ARGOCD_REFRESH_ANNOTATION = "argocd.argoproj.io/refresh"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --- Subject, ticket, pull request -----------------------------------------------------


class Subject(_Model):
    """What an item is about: an issue or a PR in a repo, or an alert or a finding, which
    may have no repo."""

    repo: Repo | None = None
    type: SubjectType
    ref: StrictInt | str

    @model_validator(mode="after")
    def _ref_fits_type(self) -> Self:
        if self.type in (SubjectType.ISSUE, SubjectType.PR):
            _NUMBER.validate_python(self.ref)
            if self.repo is None:
                raise ValueError(f"an {self.type.value} subject needs a repo")
        else:
            _IDENTIFIER.validate_python(self.ref)
        return self

    @property
    def label(self) -> str:
        if isinstance(self.ref, int):
            return f"{self.type.value} {self.repo}#{self.ref}"
        if self.repo is None:
            return f"{self.type.value} {self.ref}"
        return f"{self.type.value} {self.repo} {self.ref}"


_NUMBER: TypeAdapter[int] = TypeAdapter(Number)
_IDENTIFIER: TypeAdapter[str] = TypeAdapter(Identifier)


class Ticket(_Model):
    """The issue an operator item belongs to."""

    repo: Repo
    number: Number


class PullRequest(_Model):
    repo: Repo
    number: Number

    @property
    def url(self) -> str:
        return f"{GITHUB_URL}/{self.repo}/pull/{self.number}"


class Steps(_Model):
    """Where the steps of a `manual` item are written: a heading in a file on the repo's
    default branch. Nothing checks that either exists."""

    repo: Repo
    path: RepoPath
    heading: Heading

    @property
    def url(self) -> str:
        # GitHub takes HEAD for the default branch. A path holds nothing a URL would escape.
        return f"{GITHUB_URL}/{self.repo}/blob/HEAD/{self.path}"


# --- The rendered form -----------------------------------------------------------------


class Rendered(_Model):
    """What the operator is shown for an item."""

    kind: OperatorKind
    machine: Machine | None
    # Named by the writer when the machine is `other`.
    place: str | None = None
    # In the order to run them.
    commands: tuple[str, ...]
    url: str | None
    # Where the steps are written, for an item that names them in place of a command. `url` is
    # then the link to the file.
    steps: Steps | None = None
    # True when the command is the writer's own text and not built from checked fields.
    free_text: bool
    # One line that repeats the subject and the command, for the board's confirmations.
    confirmation: str


# --- Operator kinds --------------------------------------------------------------------


class _OperatorItem(_Model):
    # The issue the item belongs to. None for an item with no issue, such as a finding
    # that needs only the operator's hands; such an item has a key on its row instead.
    ticket: Ticket | None = None
    # What the action does and why, in a sentence or two.
    summary: Prose

    def _rendered(
        self,
        kind: OperatorKind,
        subject: Subject,
        *,
        machine: Machine | None,
        place: str | None = None,
        commands: tuple[str, ...] = (),
        url: str | None = None,
        steps: Steps | None = None,
        free_text: bool = False,
        action: str | None = None,
    ) -> Rendered:
        if action is None:
            action = " then ".join(commands)
        if free_text:
            action = f"free text: {action}"
        return Rendered(
            kind=kind,
            machine=machine,
            place=place,
            commands=commands,
            url=url,
            steps=steps,
            free_text=free_text,
            confirmation=f"{kind.value} for {subject.label}: {action}",
        )


class _PullRequestItem(_OperatorItem):
    repo: Repo
    number: Number
    # The commit the item was written for. When the PR's head moves, the item is superseded.
    head_sha: HeadSha

    @property
    def pull_request(self) -> PullRequest:
        return PullRequest(repo=self.repo, number=self.number)

    @property
    def subject(self) -> Subject:
        return Subject(repo=self.repo, type=SubjectType.PR, ref=self.number)

    def with_head_sha(self, head_sha: str) -> Self:
        """The same item for a new head commit, validated again."""
        return type(self).model_validate({**self.model_dump(), "head_sha": head_sha})


class PrApprove(_PullRequestItem):
    kind: Literal["pr-approve"] = "pr-approve"
    machine: Literal[Machine.BROWSER, Machine.WORKSTATION]

    def render(self, subject: Subject) -> Rendered:
        command = f"gh pr review {self.number} --repo {self.repo} --approve"
        return self._rendered(
            OperatorKind.PR_APPROVE,
            subject,
            machine=self.machine,
            commands=(command,),
            url=self.pull_request.url,
            action=f"{command} (head {self.head_sha[:12]})",
        )


class PrMerge(_PullRequestItem):
    kind: Literal["pr-merge"] = "pr-merge"

    def render(self, subject: Subject) -> Rendered:
        url = self.pull_request.url
        return self._rendered(
            OperatorKind.PR_MERGE,
            subject,
            machine=Machine.BROWSER,
            url=url,
            action=f"merge {url} (head {self.head_sha[:12]})",
        )


class TerraformApply(_OperatorItem):
    kind: Literal["terraform-apply"] = "terraform-apply"
    module: TerraformModule
    # The PR that changed the module.
    pr: PullRequest
    # One sentence on what the plan should show. The item carries no plan.
    expected_plan: Prose

    def render(self, subject: Subject) -> Rendered:
        if self.module is TerraformModule.SILHOUETTE:
            # Run from the root of a sometimeskind/factory checkout, whose
            # infra/silhouette/justfile has the one recipe `tf +args`.
            commands = ("just infra/silhouette/tf plan", "just infra/silhouette/tf apply")
        else:
            commands = (f"just plan-{self.module.value}", f"just apply-{self.module.value}")
        return self._rendered(
            OperatorKind.TERRAFORM_APPLY,
            subject,
            machine=Machine.WORKSTATION,
            commands=commands,
        )


class RolloutRestart(_Model):
    verb: Literal["rollout restart"] = "rollout restart"
    namespace: K8sLabel
    resource: Workload
    name: K8sSubdomain

    def command(self) -> str:
        return f"kubectl rollout restart {self.resource.value}/{self.name} -n {self.namespace}"


class CreateJob(_Model):
    verb: Literal["create job"] = "create job"
    namespace: K8sLabel
    cronjob: K8sSubdomain
    # The name of the job to create.
    job: K8sSubdomain

    def command(self) -> str:
        return f"kubectl create job {self.job} --from=cronjob/{self.cronjob} -n {self.namespace}"


class Delete(_Model):
    verb: Literal["delete"] = "delete"
    namespace: K8sLabel
    # A resource type as kubectl takes it: `persistentvolumeclaim`, `certificates.example.io`.
    resource: K8sSubdomain
    name: K8sSubdomain

    def command(self) -> str:
        return f"kubectl delete {self.resource} {self.name} -n {self.namespace}"


class Annotate(_Model):
    """An ArgoCD refresh: the one annotation, on an Application. No free key or value."""

    verb: Literal["annotate"] = "annotate"
    # The namespace the Application object is in.
    namespace: K8sLabel
    application: K8sSubdomain
    # A hard refresh also drops the manifest cache.
    hard: StrictBool = False

    def command(self) -> str:
        value = "hard" if self.hard else "normal"
        return (
            f"kubectl annotate {ARGOCD_APPLICATION_RESOURCE} {self.application} "
            f"{ARGOCD_REFRESH_ANNOTATION}={value} --overwrite -n {self.namespace}"
        )


KubectlAction = Annotated[
    RolloutRestart | CreateJob | Delete | Annotate, Field(discriminator="verb")
]


class Kubectl(_OperatorItem):
    kind: Literal["kubectl"] = "kubectl"
    action: KubectlAction
    # Set when the phone's admin can't run the command; it then runs on the workstation.
    # The command is the same bare `kubectl …`, with no `KUBECONFIG=` prefix: the operator
    # decided that the admin kubeconfig is the workstation's default.
    break_glass: StrictBool = False
    break_glass_reason: Prose | None = None

    @model_validator(mode="after")
    def _break_glass_has_a_reason(self) -> Self:
        if self.break_glass and self.break_glass_reason is None:
            raise ValueError("break_glass needs a break_glass_reason")
        if not self.break_glass and self.break_glass_reason is not None:
            raise ValueError("break_glass_reason is set but break_glass is not")
        return self

    def render(self, subject: Subject) -> Rendered:
        return self._rendered(
            OperatorKind.KUBECTL,
            subject,
            machine=Machine.WORKSTATION if self.break_glass else Machine.PHONE_VM,
            commands=(self.action.command(),),
        )


class MusicTool(_OperatorItem):
    kind: Literal["music-tool"] = "music-tool"
    tool: ToolName
    arguments: dict[ToolName, ToolArgument] = Field(default_factory=dict, max_length=20)

    def render(self, subject: Subject) -> Rendered:
        arguments = ", ".join(
            f"{name}={json.dumps(value, ensure_ascii=False)}"
            for name, value in self.arguments.items()
        )
        return self._rendered(
            OperatorKind.MUSIC_TOOL,
            subject,
            machine=Machine.BROWSER,
            commands=(f"{self.tool}({arguments})",),
        )


# How many options a decision has at most.
MAX_OPTIONS = 10
# An option of a decision, by its number from 1 as `answer` counts them.
OptionNumber = Annotated[int, Field(strict=True, ge=1, le=MAX_OPTIONS)]


class FactLabel(_Model):
    """The one fact an option asks the operator for, by the option's number from 1."""

    option: OptionNumber
    # What the fact is, such as "room ID" or "what you saw". One line.
    label: Annotated[
        str, StringConstraints(min_length=1, max_length=100), AfterValidator(_one_line)
    ]


class Decision(_OperatorItem):
    kind: Literal["decision"] = "decision"
    # A sentence each.
    options: tuple[Prose, ...] = Field(min_length=2, max_length=MAX_OPTIONS)
    # The option its writer recommends, by its number from 1 as `answer` counts them, and why,
    # in a sentence (homelab#4742): both or neither. Advice only: nothing is chosen by it. Left
    # out of the fields when None, so a decision without them reads as before.
    recommended: OptionNumber | None = Field(default=None, exclude_if=lambda value: value is None)
    recommended_reason: Prose | None = Field(default=None, exclude_if=lambda value: value is None)
    # The options that can't be acted on without something only the operator knows, each with
    # the label of that fact (homelab#4899): `answer` refuses such an option without it. Left
    # out of the fields when no option asks for one.
    fact_labels: tuple[FactLabel, ...] = Field(
        default=(), max_length=MAX_OPTIONS, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _options_differ(self) -> Self:
        if len(set(self.options)) != len(self.options):
            raise ValueError("the options must differ")
        return self

    @model_validator(mode="after")
    def _recommends_one_of_the_options_with_a_reason(self) -> Self:
        if self.recommended is None:
            if self.recommended_reason is not None:
                raise ValueError("recommended_reason is set but recommended is not")
            return self
        if self.recommended_reason is None:
            raise ValueError("recommended needs a recommended_reason")
        if self.recommended > len(self.options):
            raise ValueError(
                f"recommended is the number of an option, from 1 to {len(self.options)}"
            )
        return self

    @model_validator(mode="after")
    def _one_fact_label_for_an_option(self) -> Self:
        numbers = [asked.option for asked in self.fact_labels]
        if any(number > len(self.options) for number in numbers):
            raise ValueError(
                f"a fact label's option is the number of an option, from 1 to {len(self.options)}"
            )
        if len(set(numbers)) != len(numbers):
            raise ValueError("an option has two fact labels: it asks for one fact at most")
        return self

    def fact_label(self, option: int) -> str | None:
        """The label of the fact this option asks for, or None when it asks for none."""
        for asked in self.fact_labels:
            if asked.option == option:
                return asked.label
        return None

    def render(self, subject: Subject) -> Rendered:
        return self._rendered(
            OperatorKind.DECISION,
            subject,
            machine=None,
            action=f"choose one of {len(self.options)} options",
        )


class Session(_OperatorItem):
    kind: Literal["session"] = "session"
    # The prompt to start an interactive session with. Shown as written: nothing checks
    # it, so the rendering marks it as free text, like a `manual` command.
    prompt: CommandText

    def render(self, subject: Subject) -> Rendered:
        return self._rendered(
            OperatorKind.SESSION,
            subject,
            machine=Machine.PILOT,
            commands=(self.prompt,),
            free_text=True,
        )


class Manual(_OperatorItem):
    kind: Literal["manual"] = "manual"
    # Exactly one of `command` and `steps`, and the other is left out of the fields.
    # Shown as written. Nothing checks it, so the rendering marks it as free text.
    command: CommandText | None = Field(default=None, exclude_if=lambda value: value is None)
    machine: Machine
    # Free text like the command: where the step happens when no listed machine fits.
    place: Place | None = None
    # Where the steps are written (homelab#4866). The one form a run writes: text it read can't
    # become a command the operator pastes.
    steps: Steps | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _a_command_or_steps(self) -> Self:
        if (self.command is None) == (self.steps is None):
            raise ValueError(
                "a manual item has exactly one of `command` and `steps` (the repo, path and "
                "heading where its steps are written)"
            )
        return self

    @model_validator(mode="after")
    def _place_goes_with_other(self) -> Self:
        if self.machine is Machine.OTHER and self.place is None:
            raise ValueError("machine 'other' needs a place: say where the step is done")
        if self.machine is not Machine.OTHER and self.place is not None:
            raise ValueError("place is only for machine 'other'")
        return self

    def render(self, subject: Subject) -> Rendered:
        if self.steps is not None:
            steps = self.steps
            return self._rendered(
                OperatorKind.MANUAL,
                subject,
                machine=self.machine,
                place=self.place,
                url=steps.url,
                steps=steps,
                action=f'the steps under "{steps.heading}" in {steps.path} of {steps.repo}',
            )
        assert self.command is not None
        return self._rendered(
            OperatorKind.MANUAL,
            subject,
            machine=self.machine,
            place=self.place,
            commands=(self.command,),
            free_text=True,
        )


OperatorItem = Annotated[
    PrApprove | PrMerge | TerraformApply | Kubectl | MusicTool | Decision | Session | Manual,
    Field(discriminator="kind"),
]

_OPERATOR_ITEM: TypeAdapter[OperatorItem] = TypeAdapter(OperatorItem)

# --- What closes an operator item ------------------------------------------------------
# An item a person holds may name the fact that shows its step is done (homelab#3687). The
# reconciler checks the fact on GitHub and closes the item as done with the fact's cause;
# the board refuses it any other cause (migrations/0022_closes_on.sql). The fact is written
# with the item and never changed.


def _a_branch(value: str) -> str:
    if ".." in value or "//" in value or value.endswith(("/", ".")):
        raise ValueError("not a branch name: no '..' or '//', and no '/' or '.' at the end")
    return value


# A PR's head branch, as GitHub shows it.
Branch = Annotated[
    str,
    StringConstraints(max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$"),
    AfterValidator(_a_branch),
]


class PrMerged(_Model):
    """The PR is merged. Closes on the cause `merged`."""

    type: Literal["pr-merged"]
    repo: Repo
    number: Number


class PrReady(_Model):
    """A PR from the branch is open and out of draft, or merged. Closes on the cause
    `ready`. A draft alone does not, so a session that stops after its first push leaves the
    item open."""

    type: Literal["pr-ready"]
    repo: Repo
    branch: Branch


class Applied(_Model):
    """The module was applied by the operator's account on a trunk commit that contains the
    PR's merge. Closes on the cause `applied`. On a terraform-apply item only, naming its own
    module and PR."""

    type: Literal["applied"]
    module: TerraformModule
    pr: PullRequest


class CommentDone(_Model):
    """A comment on the item's ticket says the item is done (homelab#4463). Closes on the
    cause `commented`, with the comment's link. On a session item with a ticket only; the
    item's ID and ticket are all it needs."""

    type: Literal["comment-done"]


ClosesOn = Annotated[PrMerged | PrReady | Applied | CommentDone, Field(discriminator="type")]

# The fact the board writes itself on a pr-approve item a person holds: its own PR's
# approval at its head, or its merge. No writer names it.
PR_APPROVED = "pr-approved"

# The cause that records a comment's link, and the only one that takes it.
COMMENTED = "commented"
# The link of a comment on a GitHub issue. The SQL's close_for_fact checks the same pattern
# (migrations/0043_closes_on_comment_done.sql).
CommentLink = Annotated[
    str,
    StringConstraints(
        pattern=r"^https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}"
        r"/issues/[1-9][0-9]{0,9}#issuecomment-[1-9][0-9]{0,15}$"
    ),
]

# The causes each fact closes on, as the SQL's board_closes_on_causes lists them.
CLOSES_ON_CAUSES: dict[str, tuple[str, ...]] = {
    "pr-merged": ("merged",),
    "pr-ready": ("ready",),
    "applied": ("applied",),
    PR_APPROVED: ("approved", "merged"),
    "comment-done": (COMMENTED,),
}


# The kinds of item each fact may close, as the SQL's board_closes_on_kinds lists them
# (migrations/0024_closes_on_kinds.sql, comment-done in 0043). The operator chose it on
# 2026-12-11: a PR fact may close every kind a person holds but a decision, since a merge
# can't stand in for an answer. A pr-approve item takes only its own fact, which the board
# writes.
_PR_FACT_KINDS: tuple[str, ...] = tuple(
    kind.value
    for kind in OperatorKind
    if kind not in (OperatorKind.DECISION, OperatorKind.PR_APPROVE)
)
CLOSES_ON_KINDS: dict[str, tuple[str, ...]] = {
    "pr-merged": _PR_FACT_KINDS,
    "pr-ready": _PR_FACT_KINDS,
    "applied": (OperatorKind.TERRAFORM_APPLY.value,),
    PR_APPROVED: (OperatorKind.PR_APPROVE.value,),
    "comment-done": (OperatorKind.SESSION.value,),
}

# The keys of the decisions the reconciler writes for the operator, and the causes that
# supersede each one though the operator holds it (homelab#4181, homelab#4376). A key names
# the repo's last name part, the PR (the issue, for orphaned-limit) and, where the question is
# about one commit, the first 12 of the head; reverted-version's last part is the revert's PR.
# The SQL's board_supersede_causes lists the same
# (migrations/0055_orphaned_pr_limit.sql).
SUPERSEDE_CAUSES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r"dependency-block:[^:/#]+:[0-9]+:[0-9a-f]{12}"),
        ("head-moved", "approved", "merged", "closed"),
    ),
    (re.compile(r"continuation-limit:[^:/#]+:[0-9]+"), ("merged", "closed")),
    (re.compile(r"fixable-limit:[^:/#]+:[0-9]+"), ("merged", "closed")),
    (re.compile(r"closed-unmerged:[^:/#]+:[0-9]+"), ("reopened", "merged")),
    (
        re.compile(r"reverted-version:[^:/#]+:[0-9]+:[0-9]+"),
        ("approved", "merged", "closed"),
    ),
    (
        re.compile(r"unverified-image:[^:/#]+:[0-9]+:[0-9a-f]{12}"),
        ("head-moved", "approved", "verified", "merged", "closed"),
    ),
    (re.compile(r"chain-build:[^:/#]+:[0-9]+"), ("carried",)),
    (re.compile(r"chain-digest:[^:/#]+:[0-9]+"), ("carried",)),
    (re.compile(r"orphaned-limit:[^:/#]+:[0-9]+"), ("closed", "assessed")),
    (
        re.compile(r"orphaned-pr-limit:[^:/#]+:[0-9]+:[0-9a-f]{12}"),
        ("head-moved", "merged", "closed"),
    ),
)


def supersede_causes(key: str | None) -> tuple[str, ...]:
    """The causes that supersede the reconciler's decision under this key; none for any other
    key."""
    for pattern, causes in SUPERSEDE_CAUSES:
        if pattern.fullmatch(key or ""):
            return causes
    return ()


def closes_on_refusal(item: OperatorItem, closes_on: ClosesOn) -> str | None:
    """Why the item may not declare this fact, or None when it may."""
    if isinstance(item, PrApprove):
        return (
            "a pr-approve item closes on its own PR's approval or merge, which the board "
            "names itself: leave closes_on out"
        )
    if isinstance(item, Decision):
        return (
            f"a decision item takes no {closes_on.type} fact: it closes on the operator's "
            "answer, never on a fact"
        )
    kinds = CLOSES_ON_KINDS[closes_on.type]
    if item.kind not in kinds:
        return (
            f"{closes_on.type} is a {' or '.join(kinds)} item's fact, not a {item.kind} "
            "item's: the operator closes it"
        )
    if (
        isinstance(closes_on, Applied)
        and isinstance(item, TerraformApply)
        and (closes_on.module, closes_on.pr) != (item.module, item.pr)
    ):
        return "an applied fact names the item's own module and PR"
    if isinstance(closes_on, CommentDone) and item.ticket is None:
        return "a comment-done fact needs an item with a ticket: the comment is on that issue"
    return None


# --- Friction --------------------------------------------------------------------------
# What a run says cost it, on every stage's close (homelab#3579). Here, ahead of the stage
# kinds, because an `assess` item about a bug seen in passing carries one entry.

# Why a run wanted a capability, or why something cost it. One line, shorter than other prose.
Why = Annotated[str, StringConstraints(min_length=1, max_length=300), AfterValidator(_one_line)]


class FrictionKind(StrEnum):
    # A check, build or command that cost much of the run.
    SLOW = "slow"
    # A doc, comment, name or error message that sent the run the wrong way.
    MISLEADING = "misleading"
    # A check that failed and passed with no change.
    FLAKY = "flaky"
    # A step done by hand that a script should do.
    TOIL = "toil"
    # A bug outside the item's task.
    BUG_SEEN = "bug-seen"


class FrictionCost(StrEnum):
    # The run lost time to it.
    MINUTES = "minutes"
    # The run went the wrong way and had to come back.
    WRONG_TURN = "wrong-turn"


# Where a run hit friction: a pointer (repo and path, a check or workflow name, a script, a
# command), never a quote. One line.
FrictionWhere = Annotated[
    str, StringConstraints(min_length=1, max_length=200), AfterValidator(_one_line)
]


class Friction(_Model):
    """One thing in the code or the tooling that cost a run (homelab#3579): not a
    capability it lacked (that is `Want`), and not the item's own task. The board stores
    it; the operator and the retro stage read the count over many runs."""

    kind: FrictionKind
    where: FrictionWhere
    cost: FrictionCost
    why: Why


# --- Stage kinds -----------------------------------------------------------------------
# A stage item carries its inputs and no command: nothing here is rendered for the operator.


# The labels of an alert group an item may carry, of the ones its alerts share. No other
# label, no annotation and no alert's own value: item text reaches claude.ai, and a run
# reads the rest through the Grafana gate.
AlertLabel = Literal["alertname", "namespace", "severity"]
ALERT_LABELS: tuple[str, ...] = get_args(AlertLabel)
# Alertmanager's key of a notification group: its route and its group labels, one line.
GroupKey = Annotated[
    str, StringConstraints(min_length=1, max_length=2000), AfterValidator(_one_line)
]
LabelValue = Annotated[
    str, StringConstraints(min_length=1, max_length=200), AfterValidator(_one_line)
]


def alert_ref(group_key: str) -> str:
    """An alert group's reference: the first 16 hex characters of its key's SHA-256. The
    item's key is `alert:<ref>`."""
    return hashlib.sha256(group_key.encode()).hexdigest()[:16]


class AlertGroup(_Model):
    """An Alertmanager notification group, as an `assess` item names it: its key and, of
    the labels its alerts share, `alertname`, `namespace` and `severity`."""

    group_key: GroupKey
    labels: dict[AlertLabel, LabelValue] = Field(default_factory=dict[AlertLabel, str])

    @property
    def ref(self) -> str:
        return alert_ref(self.group_key)

    @property
    def key(self) -> str:
        return f"alert:{self.ref}"


class AlertLead(_Model):
    """A lead on a page (homelab#3697): a PR that went live in the alert's namespace shortly
    before it paged, as the reconciler matched it, by a factory merge or by an operator's
    apply (homelab#4571), whoever merged that one. The run working the page reads it and
    decides whether the change caused the page; nothing is paused for it."""

    repo: Repo
    number: Number
    # For a factory merge, GitHub's merge time, not a go-live time. For an operator's apply,
    # when its `terraform-apply` item closed as done, not the merge.
    merged_at: AwareDatetime
    # The namespaces the PR's changed paths deploy to that the page shares.
    namespaces: list[LabelValue] = Field(min_length=1, max_length=20)


class BugSeen(_Model):
    """A bug a stage's run saw outside its task (homelab#3987): one `bug-seen` entry of the
    `friction` on its close, with the item it held. When that item closes as done, the board
    writes an `assess` item about each such entry (migrations/0027_bug_seen_wake.sql), and
    assess files the issue or closes `none`."""

    # The item the run held, closed now.
    item: ItemRef
    # The stage that ran it.
    stage: StageKind
    # That item's subject as the board labels it (`issue <repo>#<n>`); None for an item that
    # has only a key.
    subject: Prose | None = None
    # The entry itself.
    kind: Literal["bug-seen"] = "bug-seen"
    where: FrictionWhere
    cost: FrictionCost
    why: Why


class IssueClosedFact(_Model):
    """The issue is closed. GitHub shows it: the reconciler wakes the wait."""

    fact: Literal["issue-closed"]
    repo: Repo
    number: Number


class PrMergedFact(_Model):
    """The PR is merged. GitHub shows it: the reconciler wakes the wait."""

    fact: Literal["pr-merged"]
    repo: Repo
    number: Number


class PrLiveFact(_Model):
    """The PR's change is live and healthy: the last open `deploy-check` of the PR closed
    `healthy`. The board sees it."""

    fact: Literal["pr-live"]
    repo: Repo
    number: Number


class ItemClosedFact(_Model):
    """The board's item closed, however it closed. The board sees it."""

    fact: Literal["item-closed"]
    id: ItemRef


class ChunkClosedFact(_Model):
    """The issue of a chunk in a parent issue's `## Order` list is closed (homelab#4662). The
    chunk may have no issue yet when the wait names it. GitHub shows it: the reconciler
    wakes the wait."""

    fact: Literal["chunk-closed"]
    # The parent issue.
    repo: Repo
    number: Number
    # The chunk's number in the parent's Order list.
    chunk: Number


# A fact a wait waits for (homelab#4115).
WaitFact = Annotated[
    IssueClosedFact | PrMergedFact | PrLiveFact | ItemClosedFact | ChunkClosedFact,
    Field(discriminator="fact"),
]

# The facts the board sees itself; the others are on GitHub, for the reconciler.
BOARD_WAIT_FACTS: frozenset[str] = frozenset({"item-closed", "pr-live"})

# How many facts one wait names.
MAX_WAIT_FACTS = 10


def _facts_differ(facts: tuple[WaitFact, ...]) -> tuple[WaitFact, ...]:
    if len(set(facts)) != len(facts):
        raise ValueError("a fact is named twice")
    return facts


WaitFacts = Annotated[
    tuple[WaitFact, ...],
    Field(min_length=1, max_length=MAX_WAIT_FACTS),
    AfterValidator(_facts_differ),
]


class Assess(_Model):
    """An issue to assess, a PR, an alert group or a bug seen in passing: the board writes
    one on a PR whose deploy check found the change unhealthy when the PR references no
    issue, and assess files the issue; the Alertmanager hook writes one on a paging alert
    group; the board writes one for each `bug-seen` entry of a stage's close. Exactly one of
    `issue`, `pr`, `alert` and `bug_seen` is set, and the others are None."""

    kind: Literal["assess"] = "assess"
    issue: Ticket | None = None
    pr: PullRequest | None = None
    # Left out of the fields when None, so an item on an issue or a PR reads as before.
    alert: AlertGroup | None = Field(default=None, exclude_if=lambda value: value is None)
    # Left out of the fields when None, like `alert`. An item about a bug seen has no subject:
    # its key names it.
    bug_seen: BugSeen | None = Field(default=None, exclude_if=lambda value: value is None)
    # On a dated item: what to check once the date is reached.
    note: Prose | None = None
    # On a dated item: the facts its wait named (`Wait.on`), which wake it before its date.
    # The board's to write, from the close (homelab#4115). Left out when None.
    waits_on: WaitFacts | None = Field(default=None, exclude_if=lambda value: value is None)
    # On a woken item: the facts that woke it, each once (the reason `waited-fact`). Left out
    # when None.
    woken_by: WaitFacts | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _one_subject(self) -> Self:
        subjects = (self.issue, self.pr, self.alert, self.bug_seen)
        named = [one for one in subjects if one is not None]
        if len(named) != 1:
            raise ValueError(
                "an assess item is about an issue, a PR, an alert or a bug seen in passing: "
                "set exactly one of issue, pr and alert, or bug_seen alone"
            )
        waits = self.waits_on is not None or self.woken_by is not None
        if waits and self.issue is None and self.pr is None:
            raise ValueError("`waits_on` and `woken_by` are for an item on an issue or a PR")
        return self

    @property
    def subject(self) -> Subject:
        if self.bug_seen is not None:
            raise ValueError("an assess item about a bug seen has no subject: its key names it")
        if self.alert is not None:
            return Subject(type=SubjectType.ALERT, ref=self.alert.ref)
        if self.pr is not None:
            return Subject(repo=self.pr.repo, type=SubjectType.PR, ref=self.pr.number)
        assert self.issue is not None
        return Subject(repo=self.issue.repo, type=SubjectType.ISSUE, ref=self.issue.number)


class _PullRequestStageItem(_Model):
    repo: Repo
    number: Number

    @property
    def subject(self) -> Subject:
        return Subject(repo=self.repo, type=SubjectType.PR, ref=self.number)


# How many merges a digest PR's item names.
MAX_CARRIES = 50


class _CarryingItem(_PullRequestStageItem):
    """An item on a PR that may carry other PRs' merges."""

    # The merges this PR takes live: a satellite's merge ships as an image digest in one of
    # homelab's digest PRs. Under an incident's pause the item is claimed when one of them is
    # the fix's (migrations/0049_incident_pause_claims.sql). Left out of the fields when none.
    carries: tuple[PullRequest, ...] = Field(
        default=(), max_length=MAX_CARRIES, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def _carries_differ(self) -> Self:
        if len(set(self.carries)) != len(self.carries):
            raise ValueError("a carried PR is named twice")
        return self


class Review(_CarryingItem):
    kind: Literal["review"] = "review"
    # The commit to review. A push after it voids the verdict.
    head_sha: HeadSha


class Merge(_PullRequestStageItem):
    kind: Literal["merge"] = "merge"
    # The commit the verdict and the checks are on; the merge script merges this one only.
    head_sha: HeadSha


class DeployCheck(_CarryingItem):
    kind: Literal["deploy-check"] = "deploy-check"
    merge_sha: HeadSha
    # The issues the merged PR references. When the last open deploy-check that names an
    # issue closes, the board wakes assess for it, urgent when a check found the change
    # unhealthy; a check that names none wakes assess on the PR when it closes unhealthy,
    # and nothing otherwise.
    issues: tuple[Ticket, ...] = Field(default=(), max_length=10)
    # The Terraform modules of the change that only the operator applies and nothing at home
    # shows (homelab#3312). The item is written after the operator's terraform-apply items
    # for them: their Done is the deploy fact, and the run judges health only.
    hand_applied: tuple[TerraformModule, ...] = Field(default=(), max_length=len(TerraformModule))

    @model_validator(mode="after")
    def _issues_differ(self) -> Self:
        if len(set(self.issues)) != len(self.issues):
            raise ValueError("an issue is named twice")
        if len(set(self.hand_applied)) != len(self.hand_applied):
            raise ValueError("a module is named twice")
        return self


class Work(_PullRequestStageItem):
    """A continuation item: work goes on, on the same branch and PR. The reconciler writes it,
    and so does an assess run on that PR, with write_continuation_item (homelab#3662). An
    issue's `work` item is `IssueWork`."""

    kind: Literal["work"] = "work"
    head_sha: HeadSha
    cause: ContinuationCause


class Incident(_Model):
    """A page (homelab#3696): one `incident` item owns it, and runs work it one after another.
    The Alertmanager hook writes it in place of an `assess` item about the alert when the
    board's setting names this stage, under the same key and as urgent. It is no member of
    StageItem: the reconciler writes none. Its fields name the alert group as an `assess`
    item's `alert` does, and nothing else."""

    kind: Literal["incident"] = "incident"
    alert: AlertGroup

    @property
    def subject(self) -> Subject:
        return Subject(type=SubjectType.ALERT, ref=self.alert.ref)


# How many repositories a plan names.
MAX_PLAN_REPOS = 10


class Planning(_Model):
    """What an assess close hands the plan stage (`AssessResult.plan`): why the issue is
    planned rather than worked, the repositories the fix reaches, and what to look at."""

    why: PlanWhy
    repos: tuple[Repo, ...] = Field(min_length=1, max_length=MAX_PLAN_REPOS)
    # What the plan run should know, in a line.
    note: Prose | None = None

    @model_validator(mode="after")
    def _repos_differ(self) -> Self:
        if len(set(self.repos)) != len(self.repos):
            raise ValueError("a repository is named twice")
        return self


class Plan(Planning):
    """An issue's `plan` item (homelab#4046). The board writes it, in the close's transaction,
    from an assess close of the outcome `plan` that names `plan`
    (migrations/0031_plan_kind.sql), with the assess item's staleness hash: a claim under
    another hash closes it as stale. It is no member of StageItem: the reconciler writes none.
    Its close as planned wakes assess on the issue with the reason `planned`."""

    kind: Literal["plan"] = "plan"
    issue: Ticket

    @property
    def subject(self) -> Subject:
        return Subject(repo=self.issue.repo, type=SubjectType.ISSUE, ref=self.issue.number)


# The ID of a request pending at the tool gateway, which the gateway chooses.
RequestId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]


class Approver(_Model):
    """A pending request's `approver` item (homelab#4538): its fields name the request by ID
    and nothing else. The board writes it when the tool gateway opens it
    (migrations/0044_approver_kind.sql), about no subject, under the key
    `approver:<request>`, once per request. It is no member of StageItem: the reconciler
    writes none."""

    kind: Literal["approver"] = "approver"
    request: RequestId


class Postmortem(_Model):
    """A closed incident's `postmortem` item (homelab#4700): its fields name the `incident`
    item by ID and nothing else. The board writes it when a run closes that item
    (migrations/0053_incident_postmortem.sql), about no subject, under the key
    `postmortem:<incident>`, once per incident and never urgent. Its run reads the incident
    item with get_item. It is no member of StageItem: the reconciler writes none."""

    kind: Literal["postmortem"] = "postmortem"
    incident: ItemRef


class _DailyItem(_Model):
    """An item the reconciler writes once a day (homelab#3975): the board has no clock. It is
    about no issue and no PR: its key names the day, `<kind>:<YYYY-MM-DD>`, and is all a run
    needs to know."""


class Health(_DailyItem):
    kind: Literal["health"] = "health"


class Digest(_DailyItem):
    kind: Literal["digest"] = "digest"


StageItem = Annotated[
    Assess | Review | Merge | DeployCheck | Work | Health | Digest,
    Field(discriminator="kind"),
]


def stage_key_refusal(item: StageItem, key: str | None) -> str | None:
    """Why the item may not be written under this key, or None when it may."""
    if not isinstance(item, Health | Digest):
        return None if key is None else "key is for a health or a digest item"
    kind, _, day = (key or "").partition(":")
    try:
        # fromisoformat also reads 20260131 and 2026-W05-6: one day has one key.
        dated = datetime.date.fromisoformat(day).isoformat() == day
    except ValueError:
        dated = False
    if kind != item.kind or not dated:
        return f"a {item.kind} item is keyed by its day: {item.kind}:<YYYY-MM-DD>"
    return None


_STAGE_ITEM: TypeAdapter[StageItem] = TypeAdapter(StageItem)


# --- Results ---------------------------------------------------------------------------
# What a stage's run closes its item with. The fields are fixed, so the next stage and the
# reconciler read them without parsing prose.

# An Application, or a workload as <namespace>/<name>.
LiveOn = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9./-]{0,199}$")]
# A commit, or an image reference with its tag or digest.
LiveValue = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}$")]


# A chart's version, as Helm and ArgoCD show it: 21.6.4, v12.0.0, 1.0.0-rc.1. (`LiveValue`
# has no `+`, so a version's build metadata can't be given.)
_CHART_VERSION = r"v?[0-9]+(\.[0-9]+)*(-[0-9A-Za-z.-]+)?"


class Live(_Model):
    """What a deploy-check run took as "the change is live", and where it read it."""

    by: LiveBy
    on: LiveOn
    value: LiveValue

    @model_validator(mode="after")
    def _a_revision_is_a_commit(self) -> Self:
        if self.by is LiveBy.REVISION and not re.fullmatch(r"[0-9a-f]{40}", self.value):
            raise ValueError("a revision is a full commit SHA; a Helm chart's is `by: chart`")
        if self.by is LiveBy.CHART and not re.fullmatch(_CHART_VERSION, self.value):
            raise ValueError("a chart is its version, such as 21.6.4")
        return self


class Capability(StrEnum):
    """What a stage's role may be given and a run did not have. A fixed list, so the wants
    of many runs can be counted."""

    # Metrics and logs: the Grafana MCP (Prometheus, Loki).
    METRICS = "metrics"
    # A library's or a tool's current documentation (context7).
    LIBRARY_DOCS = "library-docs"
    # A web search or a fetched page: an upstream changelog, a bug report.
    WEB = "web"
    # Running the repository's own code: its tests, a script, a build.
    RUN_CODE = "run-code"
    # Rendering without running: `kubectl kustomize`, `terraform fmt` or `validate`.
    RENDER = "render"
    # Reading the live cluster, for a stage that has no kubectl.
    CLUSTER = "cluster"
    # A read of the music library (music-mcp's read tier).
    MUSIC = "music"
    # The clone of a repository other than the item's own.
    OTHER_REPOS = "other-repos"
    # A read-only subagent, to search widely without filling the run's own context.
    SUBAGENTS = "subagents"
    # A GitHub read or write the role's rules or the run's token refused.
    GITHUB = "github"
    OTHER = "other"


class WantEffect(StrEnum):
    # The run could not do part of its work, or guessed: the result is worse for it.
    BLOCKED = "blocked"
    # The run found another way, at a cost in time or turns.
    SLOWER = "slower"


class Want(_Model):
    """One capability a run did not have and would have used. It grants nothing: the
    operator reads the count over many runs and decides what a role gets."""

    capability: Capability
    effect: WantEffect
    why: Why


def _wants_differ(wanted: tuple[Want, ...]) -> tuple[Want, ...]:
    if len({want.capability for want in wanted}) != len(wanted):
        raise ValueError("a capability is wanted twice")
    return wanted


# On every stage's close: at most five, each capability once.
Wanted = Annotated[tuple[Want, ...], Field(default=(), max_length=5), AfterValidator(_wants_differ)]


# On every stage's close: at most five.
Frictions = Annotated[tuple[Friction, ...], Field(default=(), max_length=5)]


class AlertsState(StrEnum):
    """Whether a deploy-check run read the alert state of the namespaces its change touched
    (#3275): through Grafana, firing since the change went live and pending now."""

    READ = "read"
    UNREAD = "unread"


class Alerts(_Model):
    state: AlertsState
    # For `unread` only: why not, in a line (no Grafana, a refused query).
    why: Why | None = None

    @model_validator(mode="after")
    def _why_for_unread(self) -> Self:
        if self.state is AlertsState.UNREAD and self.why is None:
            raise ValueError("unread alerts need `why`")
        if self.state is AlertsState.READ and self.why is not None:
            raise ValueError("`why` is for unread alerts only")
        return self


class DeployCheckResult(_Model):
    """A deploy-check run's close. A change that is not live yet is no result: the run
    releases its claim until a later time instead."""

    kind: Literal["deploy-check"] = "deploy-check"
    outcome: DeployOutcome
    # None for `stuck` only: the change never went live.
    live: Live | None = None
    # What was found, in a line.
    summary: Prose
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions
    # Where to look: a log query, a pod, an Application, an alert. Pointers, not quotes.
    evidence: tuple[Prose, ...] = Field(min_length=1, max_length=10)
    # For `stuck` only: the decision item the run wrote for the operator.
    decision: ItemRef | None = None
    # Whether the run read the alert state it judged by (#3275). Optional, so a role that
    # does not write it yet still closes; never on `stuck`, which judged nothing.
    alerts: Alerts | None = None

    @model_validator(mode="after")
    def _fields_fit_the_outcome(self) -> Self:
        if self.outcome is DeployOutcome.STUCK:
            if self.live is not None:
                raise ValueError("a stuck change is not live: leave `live` out")
            if self.alerts is not None:
                raise ValueError("a stuck change was not judged: leave `alerts` out")
            if self.decision is None:
                raise ValueError("stuck needs `decision`: the decision item written for it")
        else:
            if self.live is None:
                raise ValueError(f"{self.outcome.value} needs `live`: what was taken as live")
            if self.decision is not None:
                raise ValueError("`decision` is for a stuck change only")
        return self


# A GitHub comment's ID. They passed 2**31 long ago, so not a Number.
CommentId = Annotated[int, Field(strict=True, gt=0, le=2**53)]


class Checked(_Model):
    """One line of the review checklist."""

    check: ReviewCheck
    outcome: CheckOutcome
    # Why, in a line. Needed for `fail`.
    note: Prose | None = None

    @model_validator(mode="after")
    def _a_fail_says_why(self) -> Self:
        if self.outcome is CheckOutcome.FAIL and self.note is None:
            raise ValueError(f"the failed check `{self.check.value}` needs a `note`: why it failed")
        return self


class ReviewResult(_Model):
    """A review run's close: the verdict on the item's head commit, and a result per check.
    The run holds no right to write a commit status: the orchestrator writes it from this."""

    kind: Literal["review"] = "review"
    verdict: ReviewVerdict
    # For `block` only: what the block asks for.
    block: BlockClass | None = None
    # The reason, in a line. The status's description is cut from it.
    summary: Prose
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions
    # Every check of the list, once each.
    checks: tuple[Checked, ...] = Field(min_length=len(ReviewCheck), max_length=len(ReviewCheck))
    # The PR comment the run wrote with the checklist result.
    comment: CommentId
    # For an `escalate` block only: the decision item the run wrote for the operator.
    decision: ItemRef | None = None

    @model_validator(mode="after")
    def _fields_fit_the_verdict(self) -> Self:
        named = [checked.check for checked in self.checks]
        if set(named) != set(ReviewCheck):
            raise ValueError(
                "`checks` has every check once: " + ", ".join(c.value for c in ReviewCheck)
            )
        failed = [
            checked.check.value for checked in self.checks if checked.outcome is CheckOutcome.FAIL
        ]
        if self.verdict is ReviewVerdict.PASS:
            if failed:
                raise ValueError(f"a pass has no failed check: {', '.join(failed)}")
            if self.block is not None or self.decision is not None:
                raise ValueError("`block` and `decision` are for a block only")
            return self
        if self.block is None:
            raise ValueError("a block needs `block`: fixable or escalate")
        if not failed:
            raise ValueError("a block needs a failed check")
        if self.block is BlockClass.ESCALATE and self.decision is None:
            raise ValueError("escalate needs `decision`: the decision item written for it")
        if self.block is not BlockClass.ESCALATE and self.decision is not None:
            raise ValueError("`decision` is for an escalate block only")
        return self


# --- Probes ----------------------------------------------------------------------------
# A probe checks a `probe` done-when item once the PR is live, run by a script without a
# model (homelab#3638). Its fields are checked here, so nothing a run writes reaches a
# command line unchecked: PromQL and LogQL go to an HTTP API, kubectl gets checked names.

# A PromQL or LogQL query. One line.
ProbeQuery = Annotated[
    str, StringConstraints(min_length=1, max_length=1000), AfterValidator(_one_line)
]
# A kubectl jsonpath template, given as `-o jsonpath=<template>`.
JsonPath = Annotated[
    str, StringConstraints(max_length=300, pattern=r"^\{.+\}$"), AfterValidator(_one_line)
]
# Kubernetes resources a probe may not get: a probe reads no Secret.
_REFUSED_RESOURCES = frozenset({"secret", "secrets"})


class ExpectNone(_Model):
    """Nothing comes back: no series, no log line, no object."""

    type: Literal["none"] = "none"


class ExpectSome(_Model):
    """At least one series, log line or object."""

    type: Literal["some"] = "some"


class ExpectCompare(_Model):
    """One number, compared with `value`: the value of a Prometheus query's only series, the
    number of lines a Loki query returns, or for kubectl the number of objects listed or,
    with a jsonpath, its output read as a number."""

    type: Literal["compare"] = "compare"
    op: CompareOp
    value: StrictInt | Annotated[StrictFloat, Field(allow_inf_nan=False)]


class ExpectEquals(_Model):
    """kubectl's jsonpath output, exactly."""

    type: Literal["equals"] = "equals"
    value: Annotated[str, StringConstraints(max_length=500), AfterValidator(_one_line)]


Expect = Annotated[
    ExpectNone | ExpectSome | ExpectCompare | ExpectEquals, Field(discriminator="type")
]


def _no_equals(source: ProbeSource, expect: object) -> None:
    if isinstance(expect, ExpectEquals):
        raise ValueError(f"a {source.value} probe expects none, some or compare, not equals")


class PrometheusProbe(_Model):
    """An instant PromQL query."""

    source: Literal["prometheus"] = "prometheus"
    query: ProbeQuery
    expect: Expect

    @model_validator(mode="after")
    def _expect_fits(self) -> Self:
        _no_equals(ProbeSource.PROMETHEUS, self.expect)
        return self


class LokiProbe(_Model):
    """A LogQL log query, over the time since the PR went live: the runner sets the window."""

    source: Literal["loki"] = "loki"
    query: ProbeQuery
    expect: Expect
    # Why the probe reads these lines: the Grafana gate logs it (homelab#3275).
    reason: Prose

    @model_validator(mode="after")
    def _expect_fits(self) -> Self:
        _no_equals(ProbeSource.LOKI, self.expect)
        return self


class KubectlProbe(_Model):
    """A read-only `kubectl get <resource> [<name>] -n <namespace>`, with `-o name`, or with
    `-o jsonpath=<jsonpath>` when one is given."""

    source: Literal["kubectl"] = "kubectl"
    namespace: K8sLabel
    # A resource type as kubectl takes it: `deployment`, `certificates.cert-manager.io`.
    resource: K8sSubdomain
    # Without one, every object of the type in the namespace.
    name: K8sSubdomain | None = None
    jsonpath: JsonPath | None = None
    expect: Expect

    @model_validator(mode="after")
    def _a_readable_resource_and_a_fitting_expect(self) -> Self:
        if self.resource.split(".", 1)[0] in _REFUSED_RESOURCES:
            raise ValueError("a probe reads no Secret")
        expect = self.expect
        if self.jsonpath is None and isinstance(expect, ExpectEquals):
            raise ValueError("equals is for a probe with a `jsonpath`")
        if self.jsonpath is not None and not isinstance(expect, ExpectCompare | ExpectEquals):
            raise ValueError("a probe with a `jsonpath` expects compare or equals")
        return self


Probe = Annotated[PrometheusProbe | LokiProbe | KubectlProbe, Field(discriminator="source")]


class DoneWhenCheck(_Model):
    """One done-when item of the issue and how it is verified, as assess fixed it before
    work started. The `work` item carries a row per item, from the assess run's close."""

    # Which item: its number in the issue's list, or its first words.
    item: Prose
    # Optional until the assess role writes it (homelab#3638, chunk 2).
    kind: DoneWhenKind | None = None
    # Needed for the kind probe, and for it only.
    probe: Probe | None = None

    @model_validator(mode="after")
    def _a_probe_for_a_probe_item(self) -> Self:
        if self.kind is DoneWhenKind.PROBE and self.probe is None:
            raise ValueError("the kind probe needs `probe`")
        if self.kind is not DoneWhenKind.PROBE and self.probe is not None:
            raise ValueError("`probe` is for the kind probe only")
        return self


# How many PRs one issue's work may take, one after the other.
MAX_WORK_PULL_REQUESTS = 3


class IssueWork(_Model):
    """The `work` item of an issue: its next PR, in one repo. It is no member of StageItem.
    An assess run writes the first, with write_work_item. When a PR whose work run said
    `more` is live and healthy, the board writes the next from the one before (`follows`),
    so one agent takes the issue from its first PR to its last. A PR that goes back to work
    has a continuation item (`Work`) instead."""

    kind: Literal["work"] = "work"
    issue: Ticket
    # The repo the PRs go in.
    repo: Repo
    # The files the work will touch, as far as assess could tell.
    files: tuple[RepoPath, ...] = Field(min_length=1, max_length=30)
    # For a fix forward: where the fault shows. Pointers, not quotes.
    evidence: tuple[Prose, ...] = Field(default=(), max_length=10)
    # How many PRs assess expects the issue to take.
    pull_requests: int = Field(default=1, ge=1, le=MAX_WORK_PULL_REQUESTS)
    # On an item the board wrote: the issue's PR that went live before this one.
    follows: PullRequest | None = None
    # The assess close's done-when items, with how each is verified. The board copies them
    # to the issue's next work item with the rest of the fields.
    done_when: tuple[DoneWhenCheck, ...] = Field(default=(), max_length=30)

    @model_validator(mode="after")
    def _files_differ(self) -> Self:
        if len(set(self.files)) != len(self.files):
            raise ValueError("a file is named twice")
        return self

    @property
    def subject(self) -> Subject:
        return Subject(repo=self.issue.repo, type=SubjectType.ISSUE, ref=self.issue.number)


class DoneWhen(DoneWhenCheck):
    """One done-when item of the issue, how it is verified, and where it stands."""

    state: DoneWhenState
    # Where to look: a log query, a pod, a PR, an alert. A pointer, not a quote.
    evidence: Prose


class RubricChecked(_Model):
    """One line of the pick-up rubric."""

    check: RubricCheck
    outcome: CheckOutcome
    # Why, in a line. Needed for `fail`.
    note: Prose | None = None

    @model_validator(mode="after")
    def _a_fail_says_why(self) -> Self:
        if self.outcome is CheckOutcome.FAIL and self.note is None:
            raise ValueError(f"the failed check `{self.check.value}` needs a `note`: why it failed")
        return self


class Wait(_Model):
    """When to assess the issue again, and what to check then. `on` names the facts the
    issue waits for (homelab#4115): the board keeps them on the dated item as `waits_on`,
    and a fact that comes true wakes it before `not_before`, which stays the fallback."""

    not_before: AwareDatetime
    note: Prose
    # Left out of the result when None, so a wait without it reads as before.
    on: WaitFacts | None = Field(default=None, exclude_if=lambda value: value is None)


# The option of an assess run's "should it be done" decision item that lets a later run
# close the issue as not planned, without its done-when items met (homelab#3643). The
# board's `answer` stores the chosen option's text as the item's `result.answer`.
NOT_PLANNED = "Close as not planned"


class AssessResult(_Model):
    """An assess run's close: what it decided for the issue, where each done-when item
    stands, and the rubric. What follows is on the board already (the `work` item, the
    operator's items) or is written by the board from this close (the dated `assess` item
    of a `wait`, the `plan` item of a `plan` that names `plan`)."""

    kind: Literal["assess"] = "assess"
    outcome: AssessOutcome
    # The reason, in a line.
    summary: Prose
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions
    # A row per done-when item. None for an issue that names no done-when.
    done_when: tuple[DoneWhen, ...] = Field(default=(), max_length=30)
    # Every check of the rubric, once each.
    rubric: tuple[RubricChecked, ...] = Field(
        min_length=len(RubricCheck), max_length=len(RubricCheck)
    )
    # For `work` only: the `work` item the run wrote, for its issue or as its PR's continuation.
    work: ItemRef | None = None
    # The operator's items the run wrote. Needed for `operator`, and for a `plan` without
    # `plan`.
    items: tuple[ItemRef, ...] = Field(default=(), max_length=10)
    # For `wait` only: the board writes the issue's next `assess` item from it.
    wait: Wait | None = None
    # For `close` only: the comment the issue was closed with.
    comment: CommentId | None = None
    # For a `close` as not planned only: the `decision` item on the issue that the operator
    # answered NOT_PLANNED (homelab#3643). The done-when items then needn't be met.
    not_planned: ItemRef | None = None
    # For `plan` only: the board writes the issue's `plan` item from it (homelab#4046). Left out
    # of the result when None, so a close without it reads as before.
    plan: Planning | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _fields_fit_the_outcome(self) -> Self:
        named = [checked.check for checked in self.rubric]
        if set(named) != set(RubricCheck):
            raise ValueError(
                "`rubric` has every check once: " + ", ".join(c.value for c in RubricCheck)
            )
        if len(set(self.items)) != len(self.items):
            raise ValueError("an item is named twice")
        outcome = self.outcome
        for name, wanted in (
            ("work", AssessOutcome.WORK),
            ("wait", AssessOutcome.WAIT),
            ("comment", AssessOutcome.CLOSE),
        ):
            given = getattr(self, name) is not None
            if given and outcome is not wanted:
                raise ValueError(f"`{name}` is for the outcome {wanted.value} only")
            if not given and outcome is wanted:
                raise ValueError(f"{wanted.value} needs `{name}`")
        states = [row.state for row in self.done_when]
        if outcome is AssessOutcome.WORK:
            failed = [c.check.value for c in self.rubric if c.outcome is CheckOutcome.FAIL]
            if failed:
                raise ValueError(f"work needs a rubric with no failed check: {', '.join(failed)}")
        if self.plan is not None and outcome is not AssessOutcome.PLAN:
            raise ValueError("`plan` is for the outcome plan only")
        if outcome is AssessOutcome.OPERATOR and not self.items:
            raise ValueError("operator needs `items`: the items written for the operator")
        if outcome is AssessOutcome.PLAN and self.plan is None and not self.items:
            raise ValueError(
                "plan needs `plan` (the board writes the issue's plan item from it) or `items`: "
                "the session item written for the operator"
            )
        if outcome is AssessOutcome.NONE and self.items:
            raise ValueError("none writes nothing: leave `items` out")
        if outcome is AssessOutcome.WAIT and DoneWhenState.CANNOT_JUDGE not in states:
            raise ValueError("wait needs a done-when item that can't be judged yet")
        if self.not_planned is not None and outcome is not AssessOutcome.CLOSE:
            raise ValueError("`not_planned` is for the outcome close only")
        if (
            outcome is AssessOutcome.CLOSE
            and self.not_planned is None
            and (not states or any(state is not DoneWhenState.MET for state in states))
        ):
            raise ValueError(
                "close needs every done-when item met, and at least one, or `not_planned`: "
                "the decision item the operator answered to close it as not planned"
            )
        return self


# A stage's note, proposed by a run: shorter than other prose, one a run.
Note = Annotated[str, StringConstraints(min_length=1, max_length=300), AfterValidator(_one_line)]


class WorkResult(_Model):
    """A work run's close, for an issue's `work` item and for a PR's continuation item.
    The PR is the unit of review and of deploy: what follows a `ready` close is the
    reconciler's (the `review` item) and, once the PR is live and healthy, the board's
    (the issue's next `work` item when `more`, the `assess` item otherwise)."""

    kind: Literal["work"] = "work"
    outcome: WorkOutcome
    # What was done, or why not, in a line.
    summary: Prose
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions
    # The PR the run worked on. Needed for `ready`.
    pr: PullRequest | None = None
    # For `ready` only: the commit the run marked ready, with green checks.
    head_sha: HeadSha | None = None
    # For `ready` only: the issue needs another PR after this one is live.
    more: bool = False
    # For `fork` only: the decision item the run wrote for the operator.
    decision: ItemRef | None = None
    # What the next run of this stage should know, if anything: at most one a run.
    note: Note | None = None

    @model_validator(mode="after")
    def _fields_fit_the_outcome(self) -> Self:
        ready = self.outcome is WorkOutcome.READY
        if ready and (self.pr is None or self.head_sha is None):
            raise ValueError("ready needs `pr` and `head_sha`: the PR and the commit marked ready")
        if not ready and self.head_sha is not None:
            raise ValueError("`head_sha` is for the outcome ready only")
        if not ready and self.more:
            raise ValueError("`more` is for the outcome ready only")
        fork = self.outcome is WorkOutcome.FORK
        if fork and self.decision is None:
            raise ValueError("fork needs `decision`: the decision item written for it")
        if not fork and self.decision is not None:
            raise ValueError("`decision` is for the outcome fork only")
        return self


class IncidentResult(_Model):
    """An incident run's close (homelab#3696): how the page ended for this run, and the
    severity it set. A page by itself never pauses the factory, and nothing here does."""

    kind: Literal["incident"] = "incident"
    outcome: IncidentOutcome
    # What was found and done, in a line.
    summary: Prose
    # The severity the run set, one of homelab#3711's labels. Needed: the other stages'
    # results have none, so a close that leaves `kind` out still fits one model only.
    severity: Severity
    # Whether the incident put data at risk, whatever its severity. With it, or at P0 or P1, the
    # board writes the operator a report of the close (homelab#4664,
    # migrations/0052_incident_report.sql).
    data_at_risk: bool = False
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions


class PlanResult(_Model):
    """A plan run's close (homelab#4046): the issue is planned, or a choice the plan needs is
    the operator's. A close as planned wakes assess on the issue with the reason `planned`
    (migrations/0031_plan_kind.sql)."""

    kind: Literal["plan"] = "plan"
    # `planned` or `operator`: no other stage's result has either, so a close that leaves
    # `kind` out still fits one model only.
    outcome: PlanOutcome
    # What was planned, or why not, in a line.
    summary: Prose
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions
    # For `operator` only: the decision item the run wrote for the operator.
    decision: ItemRef | None = None

    @model_validator(mode="after")
    def _a_decision_for_the_operator(self) -> Self:
        if self.outcome is PlanOutcome.OPERATOR and self.decision is None:
            raise ValueError("operator needs `decision`: the decision item written for it")
        if self.outcome is not PlanOutcome.OPERATOR and self.decision is not None:
            raise ValueError("`decision` is for the outcome operator only")
        return self


class FindingSeverity(StrEnum):
    """How bad a health run's finding is, in the words of the nightly's findings. Not an
    incident's `Severity`, which is an issue label."""

    INFO = "info"
    WARN = "warn"
    CRIT = "crit"


class HealthFinding(_Model):
    """One thing a health run found."""

    # The nightly's finding key, each `/` written as `:`, so it is the same every day.
    key: Identifier
    severity: FindingSeverity
    # Where the finding shows: a log query, a pod, an alert. A pointer, not a quote.
    evidence: Prose


# How many findings one health run's close holds.
MAX_HEALTH_FINDINGS = 100


class HealthResult(_Model):
    """A health run's close (homelab#4661): what the day's check found, as fixed fields. The
    board stores the findings and does nothing else with them."""

    kind: Literal["health"] = "health"
    # What the run checked and found, in a line.
    summary: Prose
    # Needed, and empty when the run found nothing: the other stages' results have none, so a
    # close that leaves `kind` out still fits one model only.
    findings: tuple[HealthFinding, ...] = Field(max_length=MAX_HEALTH_FINDINGS)
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions

    @model_validator(mode="after")
    def _keys_differ(self) -> Self:
        if len({finding.key for finding in self.findings}) != len(self.findings):
            raise ValueError("a finding's key is named twice")
        return self


class ApproverResult(_Model):
    """An approver run's close (homelab#4538): it is finished, and nothing else. The verdict
    went to the tool gateway, and the board has no place for one: there is no summary, and no
    `wanted` or `friction`, whose text is the run's own
    (migrations/0044_approver_kind.sql holds the stored result to this)."""

    kind: Literal["approver"] = "approver"
    # No other stage's result has this one, so a close that leaves `kind` out still fits one
    # model only.
    outcome: Literal["finished"]


class PostmortemResult(_Model):
    """A postmortem run's close (homelab#4700): the issue it filed. The board posts the issue's
    link in the incident's room, built from `issue` alone
    (migrations/0053_incident_postmortem.sql)."""

    kind: Literal["postmortem"] = "postmortem"
    # What the run found, in a line.
    summary: Prose
    # The issue the run filed. Needed: the other stages' results have none, so a close that
    # leaves `kind` out still fits one model only.
    issue: Ticket
    # What the run did not have and would have used.
    wanted: Wanted
    # What in the code or the tooling cost the run.
    friction: Frictions


# Not discriminated by `kind`: a run's close may leave `kind` out. Each model forbids a
# field it does not know and needs one the others lack, so one fits at most. close_my_item
# then holds the result to the run's own stage.
StageResult = (
    DeployCheckResult
    | ReviewResult
    | AssessResult
    | WorkResult
    | IncidentResult
    | PlanResult
    | HealthResult
    | ApproverResult
    | PostmortemResult
)

# A stage's result model. A stage that is not here has no run's close yet.
STAGE_RESULTS: dict[str, type[StageResult]] = {
    StageKind.DEPLOY_CHECK.value: DeployCheckResult,
    StageKind.REVIEW.value: ReviewResult,
    StageKind.ASSESS.value: AssessResult,
    StageKind.WORK.value: WorkResult,
    StageKind.INCIDENT.value: IncidentResult,
    StageKind.PLAN.value: PlanResult,
    StageKind.HEALTH.value: HealthResult,
    StageKind.APPROVER.value: ApproverResult,
    StageKind.POSTMORTEM.value: PostmortemResult,
}

# The operator kinds a stage's run may write. A stage that is not here writes none: an
# approver run among them, whose item could carry its verdict (homelab#4538), a health
# run, whose findings are in its close alone (homelab#4661), and a postmortem run, which
# files an issue on GitHub (homelab#4569). An
# assess run reads issue text, which is not all its author's (comments, quoted logs), so it
# writes no item whose command the operator would run (the operator's answer to item d4q67aga,
# 2026-11-28). The same holds for every run. A stage that may write a `decision` may write a
# `manual` item too, for a step for the operator's hands, and only the form that names where
# the steps are written (homelab#4866): `run_item_refusal` refuses one with a command.
_DECISION_OR_STEP = frozenset({OperatorKind.DECISION.value, OperatorKind.MANUAL.value})
RUN_CREATES: dict[str, frozenset[str]] = {
    StageKind.DEPLOY_CHECK.value: _DECISION_OR_STEP,
    StageKind.REVIEW.value: _DECISION_OR_STEP,
    StageKind.ASSESS.value: _DECISION_OR_STEP | {OperatorKind.SESSION.value},
    # A work run reads issue and PR text too: the same rule as assess, and no `session`.
    StageKind.WORK.value: _DECISION_OR_STEP,
    # An incident run reads log lines and alert state, which are not its author's either:
    # the same rule as assess (homelab#3696).
    StageKind.INCIDENT.value: _DECISION_OR_STEP | {OperatorKind.SESSION.value},
    # A plan run reads issue text too: a decision, for a choice the plan needs (homelab#4046).
    StageKind.PLAN.value: _DECISION_OR_STEP,
}


def run_item_refusal(stage: str, item: OperatorItem) -> str | None:
    """Why a run of this stage may not write the item, or None when it may."""
    allowed = RUN_CREATES.get(stage, frozenset())
    run = f"{'an' if stage[0] in 'aeiou' else 'a'} {stage} run"
    if item.kind not in allowed:
        return f"{run} writes {' or '.join(sorted(allowed)) or 'no'} items, not a {item.kind} item"
    if isinstance(item, Manual) and item.command is not None:
        return (
            f"{run}'s manual item holds no command: name where its steps are written, in "
            "`steps` (repo, path and heading)"
        )
    return None


# The stages whose runs write an issue's `work` item (write_work_item), the one stage item a
# run writes: assess, for the issue it assesses, and incident, for an issue the run names,
# urgent as the page is. The fix-forward limit does not count an incident run's work item
# (homelab#3696; migrations/0030_incident_fold_and_run_writes.sql).
WORK_WRITERS: frozenset[str] = frozenset({StageKind.ASSESS.value, StageKind.INCIDENT.value})

# How an incident run keys its decision, session or manual item that does not hold the page
# (holds=false, no ticket): the page's key, `alert:<ref>`, and `:<n>`. The report of a serious
# incident is keyed `alert:<ref>:report:<item>`, and only the board writes one
# (migrations/0052_incident_report.sql).
INCIDENT_ITEM_KEY = re.compile(r"^(alert:[0-9a-f]{16}):[1-9][0-9]{0,5}$")


def incident_item_key_refusal(key: str | None, page: str | None, kind: str) -> str | None:
    """Why an incident run's item with holds=false and no ticket is refused, or None when it
    fits: of a kind the run may write (the SQL's items_holds_false_on_operator_issue lists the
    same, migrations/0059_run_step_items.sql), under `<page>:<n>` where the page is the held
    item's key."""
    if kind not in RUN_CREATES[StageKind.INCIDENT.value]:
        return (
            "an incident run's item that does not hold the page is a decision, a session or a "
            f"manual item, not a {kind}"
        )
    matched = None if key is None else INCIDENT_ITEM_KEY.fullmatch(key)
    if matched is None or page is None or matched.group(1) != page:
        return f"an incident run's item that does not hold the page is keyed {page}:<n>, n from 1"
    return None


# How far ahead an assess run's `wait` may set the issue's next assess item.
MAX_WAIT_DAYS = 90

# The reasons a stage's run may give its own claim back with. The other reasons are the
# dispatcher's: it knows why a run was interrupted.
RUN_RELEASES: dict[str, frozenset[ReleaseReason]] = {
    StageKind.DEPLOY_CHECK.value: frozenset({ReleaseReason.NOT_LIVE}),
}


# --- What a run's result may hold (homelab#4117) ------------------------------------------
# The factory checks a run's result file against each stage's JSON Schema before it submits
# it. The dispatcher reads that schema from the running board (`result_schemas`), built here
# from the same models at request time, in the shape the factory's `factory/results/refresh.py`
# wrote its committed copy in.

# The operator kinds' models, by kind.
OPERATOR_MODELS: dict[str, type[_OperatorItem]] = {
    OperatorKind.PR_APPROVE.value: PrApprove,
    OperatorKind.PR_MERGE.value: PrMerge,
    OperatorKind.TERRAFORM_APPLY.value: TerraformApply,
    OperatorKind.KUBECTL.value: Kubectl,
    OperatorKind.MUSIC_TOOL.value: MusicTool,
    OperatorKind.DECISION.value: Decision,
    OperatorKind.SESSION.value: Session,
    OperatorKind.MANUAL.value: Manual,
}

# The stages a run's result has a schema for: each that has a close, a kind to create or a
# reason to release with.
RESULT_STAGES: tuple[str, ...] = tuple(sorted({*STAGE_RESULTS, *RUN_CREATES, *RUN_RELEASES}))

# The stage whose close may carry the issue's `work` item, which the runner writes with
# write_work_item before the close.
RESULT_WORK_STAGE = StageKind.ASSESS.value
# The fields of IssueWork a run does not write: the board sets `kind` and `issue`, a run's
# `work` item follows nothing, and the runner gives it the close's done-when rows.
RESULT_WORK_OMITS: tuple[str, ...] = ("kind", "issue", "follows", "done_when")

RESULT_BOARD_REPO = "sometimeskind/factory-board"
RESULT_FORMAT = (
    'result.json is {"close": <close>} or {"release": {"reason": ..., "not_before": ...}}, '
    'with an optional "create": [{"item": <one of creates>, "key": ..., "as": <close field>}] '
    'and, where work is not null, on a close an optional "work": <work>, whose item'
    "'s ID becomes the close's `work`"
)


def _work_schema() -> dict[str, Any]:
    """IssueWork's schema without the fields a run does not write, as refresh.py writes it:
    they leave `properties` and `required`, and every definition stays, those only the
    dropped fields name too."""
    schema = IssueWork.model_json_schema()
    properties: dict[str, Any] = schema["properties"]
    for name in RESULT_WORK_OMITS:
        properties.pop(name, None)
    schema["required"] = [name for name in schema.get("required", ()) if name in properties]
    return schema


# The fields of a continuation item (`Work`) a run does not write: the board sets `kind`, and
# the PR is the one the run assesses.
RESULT_CONTINUATION_OMITS: tuple[str, ...] = ("kind", "repo", "number")


def _continuation_schema() -> dict[str, Any]:
    """Work's schema without the fields a run does not write (homelab#3662)."""
    schema = Work.model_json_schema()
    properties: dict[str, Any] = schema["properties"]
    for name in RESULT_CONTINUATION_OMITS:
        properties.pop(name, None)
    schema["required"] = [name for name in schema.get("required", ()) if name in properties]
    return schema


def _run_create_schema(kind: str) -> dict[str, Any]:
    """An operator kind's schema as a run may write it: the model's own, and for `manual` the
    form without `command`, whose `steps` are needed (homelab#4866)."""
    schema = OPERATOR_MODELS[kind].model_json_schema()
    if kind == OperatorKind.MANUAL.value:
        del schema["properties"]["command"]
        schema["properties"]["steps"] = {"$ref": "#/$defs/Steps"}
        schema["required"] = [*schema["required"], "steps"]
    return schema


def result_schema(stage: str, commit: str | None) -> dict[str, Any]:
    """What a `stage` run's result may hold, as JSON Schema: `close` (the stage's result
    model, or None when it has none yet), `creates` (each operator kind it may write, in the
    form a run may), `work` (the issue's work item, for assess only), `continuation` (the PR's
    continuation item, on assess's schema only: the others lack the key), `releases` (each
    reason it may release with, and whether it needs `not_before`), `format`, and `board`: this
    repository, the commit the running board was built from (None when not known) and
    Pydantic's version.

    Raises KeyError for a stage that is not one of RESULT_STAGES."""
    if stage not in RESULT_STAGES:
        raise KeyError(stage)
    result = STAGE_RESULTS.get(stage)
    schema: dict[str, Any] = {
        "board": {"repo": RESULT_BOARD_REPO, "commit": commit, "pydantic": pydantic.VERSION},
        "stage": stage,
        "close": None if result is None else result.model_json_schema(),
        "creates": {
            kind: _run_create_schema(kind) for kind in sorted(RUN_CREATES.get(stage, frozenset()))
        },
        "work": _work_schema() if stage == RESULT_WORK_STAGE else None,
        "releases": {
            reason.value: {"not_before": reason is ReleaseReason.NOT_LIVE}
            for reason in sorted(RUN_RELEASES.get(stage, frozenset()))
        },
        "format": RESULT_FORMAT,
    }
    if stage == RESULT_WORK_STAGE:
        schema["continuation"] = _continuation_schema()
    return schema


# --- What the tick sends (homelab#3672) ---------------------------------------------------
# Its status snapshot each pass, and the record of each run it collects, for the overview
# page. Counts and names only: nothing from a run's stream but its tools' names. The SQL's
# CHECKs (migrations/0025_tick_status_and_run_records.sql) use the same patterns and bounds.

# A state, as the tick names it: what the dispatcher did, the gate that held it, how a run
# ended.
StateName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,39}$")]
# A model's ID (`claude-opus-5-5`), with its context suffix when it has one (`[1m]`).
ModelId = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9.-]{0,79}(\[[a-z0-9]{1,8}\])?$")
]
# A tool's name in a run's stream: the harness's (`Bash`) or an MCP server's
# (`mcp__grafana__grafana_execute`).
StreamTool = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,99}$")]
# A usage window's points. Generous: a reading past the window's share is still a reading.
MAX_POINTS = 1000
Points = Annotated[float, Field(strict=True, ge=0, le=MAX_POINTS, allow_inf_nan=False)]
Count = Annotated[int, Field(strict=True, ge=0, le=1_000_000)]
# How many seats a snapshot lists, and how many tools one seat counts.
MAX_STATUS_SEATS = 30
MAX_SEAT_TOOLS = 50
# A run's minutes: at most two days, well past any stage's cap.
MAX_RUN_MINUTES = 2880
# A run's cost, in dollars.
MAX_RUN_COST_USD = 1000
# How long ago a running seat's last event was, in seconds: at most a week.
MAX_EVENT_AGE = 7 * 86400
RunMinutes = Annotated[float, Field(strict=True, ge=0, le=MAX_RUN_MINUTES, allow_inf_nan=False)]
CostUsd = Annotated[float, Field(strict=True, ge=0, le=MAX_RUN_COST_USD, allow_inf_nan=False)]
EventAge = Annotated[float, Field(strict=True, ge=0, le=MAX_EVENT_AGE, allow_inf_nan=False)]


class UsageWindow(_Model):
    """One usage window as the tick read it: its points, and when it resets."""

    points: Points
    resets_at: AwareDatetime | None = None


class Usage(_Model):
    """The tick's usage reading: the 5-hour window and the weekly one."""

    w5: UsageWindow | None = None
    w7: UsageWindow | None = None


class DispatchDecision(_Model):
    """What the dispatcher did on the pass, the gate that held it, and the item it claimed."""

    action: StateName
    gate: StateName | None = None
    item: ItemRef | None = None


class SeatStatus(_Model):
    """A seat whose run is going: the run, its turns, its tool calls by tool name, and how
    many seconds ago its last event was."""

    seat: Seat
    run: RunId
    turns: Count
    tool_calls: Annotated[dict[StreamTool, Count], Field(max_length=MAX_SEAT_TOOLS)] = {}
    last_event_age_seconds: EventAge | None = None


class TickStatus(_Model):
    """The tick's status on one pass. The board keeps the latest only."""

    # The time of the pass.
    at: AwareDatetime
    usage: Usage | None = None
    decision: DispatchDecision
    seats: Annotated[tuple[SeatStatus, ...], Field(max_length=MAX_STATUS_SEATS)] | None = None

    @model_validator(mode="after")
    def _seats_differ(self) -> Self:
        seats = [entry.seat for entry in self.seats or ()]
        if len(set(seats)) != len(seats):
            raise ValueError("a seat is listed twice")
        return self


# How the harness said a run ended, in its own word (`success`, `error_max_turns`): a
# state name that may hold `_` (homelab#3677). The SQL's CHECK
# (migrations/0026_run_records_widened_and_history_gate.sql) uses the same pattern.
HarnessEnd = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
# The first 12 hex digits of the hash of a role's text and scripts (homelab#3107). The SQL's
# CHECK (migrations/0056_run_record_variant.sql) uses the same pattern.
RoleSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{12}$")]
# The name of a count in a run's record (`calls`, `refused`, `line_queries`).
CountName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
# How many names a map of counts holds.
MAX_RECORD_COUNTS = 20
# Counts by name: what a run did through a gate (Grafana, the egress check).
Counts = Annotated[dict[CountName, Count], Field(max_length=MAX_RECORD_COUNTS)]
# A run's wants as its record carries them: `Wanted` with no default, so a record may say
# none (null) apart from an empty list.
RecordWanted = Annotated[tuple[Want, ...], Field(max_length=5), AfterValidator(_wants_differ)]


class RunRecord(_Model):
    """A collected run's record, written once onto its claim."""

    run: RunId
    outcome: StateName
    cost_usd: CostUsd | None = None
    # The usage points of the 5-hour and the weekly window at the run's start and end.
    w5_start: Points | None = None
    w5_end: Points | None = None
    w7_start: Points | None = None
    w7_end: Points | None = None
    minutes: RunMinutes
    # The variant the run ran under (homelab#3107): the model it started on, the effort its
    # role's settings named, the program that ran the model (`claude`, `agy`), and the role's
    # text and scripts.
    model: ModelId | None = None
    effort: StateName | None = None
    harness: StateName | None = None
    role_sha: RoleSha | None = None
    # How the harness said the run ended (homelab#3677).
    harness_end: HarnessEnd | None = None
    # The run's calls through the Grafana gate, and what the egress check did with its
    # writes, counted by name.
    grafana: Counts | None = None
    egress: Counts | None = None
    # What the run said it lacked, as its result's `wanted`: none when the tick has no
    # result to read it from.
    wanted: RecordWanted | None = None


# --- What the tool gateway refused (homelab#4451) ------------------------------------------
# A request of a run the gateway refused, kept against the run. Its reason is a `Why`. The
# SQL's CHECKs (migrations/0041_gateway_refusals.sql, the target's in
# 0046_gateway_target_length.sql) use the same pattern and bounds.

# What the run asked for, by the gateway's own name (`delete`, `rollout-restart`). Not a
# `Capability`: the board does not know the gateway's actions.
RefusedCapability = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]
# What the request was on (`widgets/deployment/press`, a URL, a search query). One line, long
# enough to keep a URL whole.
RefusedTarget = Annotated[
    str, StringConstraints(min_length=1, max_length=2000), AfterValidator(_one_line)
]


# --- What the tool gateway granted (homelab#4471) ------------------------------------------
# The board's copy of a grant. Its capability and target are spelled as a refused request's
# are, and its justification is a `Why`. The SQL's CHECKs (migrations/0042_gateway_grants.sql,
# the target's in 0046_gateway_target_length.sql) use the same patterns and bounds.

# A grant's ID, which the gateway chooses.
GrantId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
# What or who decided the grant, as the gateway names it. One line.
GrantedBy = Annotated[
    str, StringConstraints(min_length=1, max_length=100), AfterValidator(_one_line)
]


class GrantEnd(StrEnum):
    """Why a grant ended, as the gateway says."""

    EXPIRED = "expired"
    REVOKED = "revoked"
    CLAIM_ENDED = "claim-ended"


# What undoing a grant's change puts back (homelab#4539). One line. The SQL's CHECKs on it and
# on the outcome (migrations/0045_gateway_grant_undo.sql) are the same.
GrantUndo = Annotated[
    str, StringConstraints(min_length=1, max_length=300), AfterValidator(_one_line)
]


class GrantOutcome(StrEnum):
    """What became of a change that has an undo, as the gateway says."""

    # The change was taken back. Final.
    UNDONE = "undone"
    # The run marked it to stay. The operator can still have it undone.
    KEPT = "kept"


# --- The issue snapshot (homelab#4122) ---------------------------------------------------
# Every open issue in the factory's repos with its state, as the reconciler computes it, for
# the overview page and a gauge per issue. The SQL's CHECKs (migrations/0033_issue_snapshot.sql,
# the states in 0040_waiting_issue_state.sql, the sub-issues elsewhere in
# 0057_snapshot_outside_sub_issues.sql, the Order list in 0062_snapshot_order_list.sql) use the
# same names and bounds.


class IssueState(StrEnum):
    """An issue's state, as the reconciler defines it (homelab's scripts/backlog-queue.py)."""

    PARKED = "parked"
    # The operator's three.
    OPERATOR = "operator"
    BLOCKED = "blocked"
    REVIEW = "review"
    SOMEONE_ELSE = "someone-else"
    QUEUE = "queue"
    # A stage's item is open on the issue (homelab#3090).
    PIPELINE = "pipeline"
    # Its next assess is deferred to a date still ahead (homelab#3538).
    WAITING = "waiting"


# An issue's title, as GitHub bounds it (256 characters), on one line.
IssueTitle = Annotated[
    str, StringConstraints(min_length=1, max_length=256), AfterValidator(_one_line)
]
# Why an issue is in its state: a short phrase.
StateReason = Annotated[
    str, StringConstraints(min_length=1, max_length=200), AfterValidator(_one_line)
]
# A label's name, as GitHub bounds it (50 characters).
LabelName = Annotated[
    str, StringConstraints(min_length=1, max_length=50), AfterValidator(_one_line)
]
MAX_ISSUE_LABELS = 20
# How many repos one report names, and how many issues it holds in all.
MAX_SNAPSHOT_REPOS = 20
MAX_SNAPSHOT_ISSUES = 2000
# How many sub-issues an issue may have, as GitHub bounds it.
MAX_SUB_ISSUES = 100
# How many lines a parent's Order list may have, the struck ones included.
MAX_ORDER_LINES = 100


def _labels_differ(labels: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(labels)) != len(labels):
        raise ValueError("a label is named twice")
    return labels


class OrderLine(_Model):
    """One line of a parent issue's Order list, a chunk of its plan (homelab#4908): its number
    in the list and its text. `sub_issue` is its sub-issue's number, in the parent's repo, once
    one is filed."""

    number: Number
    text: Prose
    sub_issue: Number | None = None
    struck: StrictBool
    closed: StrictBool


def _order_numbers_differ(lines: tuple[OrderLine, ...]) -> tuple[OrderLine, ...]:
    if len({line.number for line in lines}) != len(lines):
        raise ValueError("two lines of the Order list have one number")
    return lines


class ReportedIssue(_Model):
    """One open issue in the snapshot. `parent` is the number of its parent issue, in the
    same repo, when it has one. `outside_sub_issues` is how many of its open sub-issues are
    in repos the snapshot does not cover (homelab#4795). `order_list` is its Order list, in the
    list's order; empty when it has none (homelab#4908)."""

    repo: Repo
    number: Number
    title: IssueTitle
    created_at: AwareDatetime
    state: IssueState
    reason: StateReason
    labels: Annotated[
        tuple[LabelName, ...],
        Field(max_length=MAX_ISSUE_LABELS),
        AfterValidator(_labels_differ),
    ] = ()
    parent: Number | None = None
    outside_sub_issues: Annotated[int, Field(strict=True, ge=0, le=MAX_SUB_ISSUES)] = 0
    order_list: Annotated[
        tuple[OrderLine, ...],
        Field(max_length=MAX_ORDER_LINES),
        AfterValidator(_order_numbers_differ),
    ] = ()

    @model_validator(mode="after")
    def _not_its_own_parent(self) -> Self:
        if self.parent == self.number:
            raise ValueError("an issue is not its own parent")
        return self


def _repos_differ(repos: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(repos)) != len(repos):
        raise ValueError("a repo is named twice")
    return repos


# The repos a report replaces the snapshot of: each once.
SnapshotRepos = Annotated[
    tuple[Repo, ...],
    Field(min_length=1, max_length=MAX_SNAPSHOT_REPOS),
    AfterValidator(_repos_differ),
]
SnapshotIssues = Annotated[tuple[ReportedIssue, ...], Field(max_length=MAX_SNAPSHOT_ISSUES)]


def snapshot_refusal(repos: tuple[str, ...], issues: tuple[ReportedIssue, ...]) -> str | None:
    """Why a report of `issues` for `repos` is refused, or None: an issue in a repo the
    report does not name, or an issue listed twice."""
    named = set(repos)
    seen: set[tuple[str, int]] = set()
    for issue in issues:
        if issue.repo not in named:
            return f"issue {issue.repo}#{issue.number} is in a repo the report does not name"
        key = (issue.repo, issue.number)
        if key in seen:
            return f"issue {issue.repo}#{issue.number} is listed twice"
        seen.add(key)
    return None


def parse_operator_item(data: object) -> OperatorItem:
    """Validate an operator item, picking the model from its `kind`.

    Raises pydantic.ValidationError when the kind is unknown or a field is refused.
    """
    return _OPERATOR_ITEM.validate_python(data)


def parse_stage_item(data: object) -> StageItem:
    """Validate a stage item, picking the model from its `kind`.

    Raises pydantic.ValidationError when the kind has no model or a field is refused.
    """
    return _STAGE_ITEM.validate_python(data)
