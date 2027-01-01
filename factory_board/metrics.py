"""Prometheus metrics. Served on a port of their own, so /metrics is never behind the edge."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable

from prometheus_client import REGISTRY, Counter, Gauge
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector
from pydantic import ValidationError

from factory_board.kinds import TickStatus
from factory_board.store import OutboxStats, Stats, TickSnapshot

log = logging.getLogger(__name__)

# A static token that matched, on a request that did not come through the private route;
# on the Alertmanager hook, a request with no token or a wrong one (`alertmanager`); and,
# as `empty`, an empty bearer token on the MCP's routes.
STATIC_TOKEN_REFUSED = Counter(
    "factory_board_static_token_refused_total",
    "A static token presented off the private route, refused on the Alertmanager hook, "
    "or an empty bearer token",
    ["token"],
)

# Each notification the Alertmanager hook took, by its status (firing, resolved) and what it
# did: `written` an item, `repeat` (nothing: the group's item is open already, or a resolve
# found none open), `closed` the item no run held, or `held` (a run holds it: the resolve is
# recorded on it).
ALERT_NOTIFICATIONS = Counter(
    "factory_board_alert_notifications_total",
    "Alertmanager notifications the hook took, by status and action",
    ["status", "action"],
)

TOOL_CALLS = Counter("factory_board_tool_calls_total", "MCP tool calls", ["tool", "outcome"])

# Read from the database every REFRESH_SECONDS, so they survive a restart and a restore.
OPEN_ITEMS = Gauge(
    "factory_board_open_items", "Open items", ["assignee", "urgent", "deferred", "waiting"]
)
OLDEST_OPEN_ITEM = Gauge(
    "factory_board_oldest_open_item_created_timestamp_seconds",
    "When the oldest open item was created",
    ["assignee", "urgent", "deferred", "waiting"],
)
CLOSED_ITEMS = Gauge("factory_board_closed_items", "Closed items, ever", ["assignee", "resolution"])
# One series per issue the operator has an open item on that holds it, and none for any other
# issue. Read it together with the refresh timestamp: a missing series means "no item" only
# while the gauges are fresh.
ISSUE_OPEN_ITEMS = Gauge(
    "factory_board_issue_open_items",
    "The operator's open items that hold an issue",
    ["repo", "issue"],
)
# Each recently assessed issue's last assess close (homelab#3783): its done-when rows, counted
# by state and kind, under the close's outcome. No series for an issue whose last close is
# older than store.DONE_WHEN_DAYS or has no row: a reader takes that as "no assess record".
# `kind` is empty on a row without one, which Prometheus stores as no label.
ISSUE_DONE_WHEN = Gauge(
    "factory_board_issue_done_when",
    "The done-when rows of each recently assessed issue's last assess close, by state and kind",
    ["repo", "issue", "outcome", "state", "kind"],
)
# The queue the dispatcher reads: what a run may be started on now. Every stage of the order
# has both series, at 0 when its queue is empty, so a rule never sees "no data".
QUEUE_STAGES = (
    "approver",
    "incident",
    "health",
    "digest",
    "review",
    "deploy-check",
    "assess",
    "plan",
    "work",
    "retro",
    "postmortem",
)
CLAIMABLE_ITEMS = Gauge(
    "factory_board_claimable_items",
    "Stage items a run may be started on now: open, unheld, not deferred, not waiting",
    ["stage", "urgent"],
)
# Not the item's creation: a dated item, a released one and one that waited on another
# entered the queue later. No series for an empty queue.
OLDEST_CLAIMABLE_ITEM = Gauge(
    "factory_board_oldest_claimable_item_timestamp_seconds",
    "Since when the item longest in a stage's queue could have been claimed",
    ["stage", "urgent"],
)
# `ending` is closed, released, expired, or running for a claim that has not ended;
# `reason` is a release's reason and empty otherwise.
CLAIMS = Gauge(
    "factory_board_claims",
    "Claims, ever, by the item's stage and how they ended",
    ["stage", "ending", "reason"],
)
FIX_FORWARD_ISSUES = Gauge(
    "factory_board_issues_at_fix_forward_limit",
    "Issues with three work items from assess since the operator last acted on them",
)
# 0 until the reconciler's first heartbeat: a rule on its age leaves 0 out.
RECONCILER_PASS = Gauge(
    "factory_board_reconciler_pass_timestamp_seconds",
    "When the reconciler last recorded a finished pass",
)
# 1 while the operator's pause stands: the dispatcher then starts only health and digest.
PAUSED = Gauge("factory_board_paused", "Whether the factory is paused (1) or not (0)")
# The reconciler's issue snapshot (homelab#4122): one series at 1 per open issue in it, by
# its state, and none for an issue it does not hold. Read it with the snapshot's age: a
# repo's series say what is open only while its snapshot is fresh.
ISSUE_STATE = Gauge(
    "factory_board_issue_state",
    "1 for each open issue in the reconciler's snapshot, by its state",
    ["repo", "issue", "state"],
)
# No series for a repo the reconciler has never reported.
ISSUE_SNAPSHOT_AGE = Gauge(
    "factory_board_issue_snapshot_age_seconds",
    "How long before the last refresh each repo's issue snapshot was received",
    ["repo"],
)
# The incident rooms' outbox (homelab#4063), read only when Matrix is configured. With the
# Operations room it holds the posts about decisions (homelab#4901) and about the factory's stops
# (homelab#4902) too. `reason` is why the last try failed, Synapse's error code or a short name
# (rooms.py has the ones about the Operations room), and empty before one did. A post that is
# given up is `failed`, a day after it was queued.
MATRIX_PENDING = Gauge(
    "factory_board_matrix_outbox_pending",
    "Posts to the incident rooms that are not sent yet, by why the last try failed",
    ["reason"],
)
# 0 with none pending: a rule on its age leaves 0 out.
MATRIX_OLDEST_PENDING = Gauge(
    "factory_board_matrix_outbox_oldest_pending_timestamp_seconds",
    "When the oldest post that is not sent yet was queued",
)
MATRIX_SENT = Gauge("factory_board_matrix_outbox_sent", "Posts sent to the incident rooms, ever")
MATRIX_FAILED = Gauge(
    "factory_board_matrix_outbox_failed",
    "Posts to the incident rooms given up after a day, ever, by why the last try failed",
    ["reason"],
)
LAST_REFRESH = Gauge(
    "factory_board_metrics_refresh_timestamp_seconds",
    "When the item gauges were last read from the database",
)


class TickGauges(Collector):
    """The tick's last status (`report_status`, migrations/0025) as gauges (homelab#4144):
    what a session reads to see why nothing starts. Every one is absent, not 0, before the
    first report, and a window or a seat the snapshot does not hold has no series. No run,
    item or tool name goes into a label."""

    def __init__(self) -> None:
        self._families: tuple[Metric, ...] = ()

    def show(self, tick: TickSnapshot | None) -> None:
        self._families = () if tick is None else _tick_families(tick)

    def collect(self) -> Iterable[Metric]:
        return self._families

    def describe(self) -> Iterable[Metric]:
        # Nothing fixed: what `collect` gives follows the stored snapshot.
        return ()


def _tick_families(tick: TickSnapshot) -> tuple[Metric, ...]:
    """The gauges of one stored snapshot. Its three stamps are the table's own columns; the
    rest is read from the snapshot, which the server checked as a `TickStatus` when it was
    reported. A snapshot that does not read as one leaves only the stamps."""
    at = GaugeMetricFamily(
        "factory_board_tick_status_timestamp_seconds",
        "The time of the tick's last reported pass",
        value=tick.pass_at.timestamp(),
    )
    received = GaugeMetricFamily(
        "factory_board_tick_status_received_timestamp_seconds",
        "When the board received the tick's last status",
        value=tick.received_at.timestamp(),
    )
    gate_since = GaugeMetricFamily(
        "factory_board_dispatch_gate_since_timestamp_seconds",
        "Since which pass the gate that holds the dispatcher, or none, has been the same",
        value=tick.gate_since.timestamp(),
    )
    try:
        status = TickStatus.model_validate_json(json.dumps(tick.snapshot))
    except ValidationError:
        log.warning("the stored tick status is not a TickStatus: only its stamps are exported")
        return (at, received, gate_since)
    decision = GaugeMetricFamily(
        "factory_board_dispatch_decision",
        "1 for what the dispatcher did on the last pass, and the gate that held it (empty "
        "when none did)",
        labels=["action", "gate"],
    )
    decision.add_metric([status.decision.action, status.decision.gate or ""], 1)
    points = GaugeMetricFamily(
        "factory_board_usage_points",
        "The usage window's points, as the tick read them on its last pass",
        labels=["window"],
    )
    resets = GaugeMetricFamily(
        "factory_board_usage_resets_timestamp_seconds",
        "When the usage window resets, as the tick read it on its last pass",
        labels=["window"],
    )
    usage = status.usage
    if usage is not None:
        for name, window in (("w5", usage.w5), ("w7", usage.w7)):
            if window is None:
                continue
            points.add_metric([name], window.points)
            if window.resets_at is not None:
                resets.add_metric([name], window.resets_at.timestamp())
    busy = GaugeMetricFamily(
        "factory_board_seat_busy",
        "1 for each seat whose run was going on the tick's last pass",
        labels=["seat"],
    )
    event_age = GaugeMetricFamily(
        "factory_board_seat_last_event_age_seconds",
        "How long before the tick's last pass the seat's run sent its last event",
        labels=["seat"],
    )
    for entry in status.seats or ():
        busy.add_metric([entry.seat], 1)
        if entry.last_event_age_seconds is not None:
            event_age.add_metric([entry.seat], entry.last_event_age_seconds)
    return (at, received, gate_since, decision, points, resets, busy, event_age)


TICK = TickGauges()
REGISTRY.register(TICK)

REFRESH_SECONDS = 30


def show_outbox(stats: OutboxStats) -> None:
    """Set the outbox gauges from one reading of the database."""
    MATRIX_PENDING.clear()
    MATRIX_FAILED.clear()
    # Always there, so a rule on them never sees "no data".
    MATRIX_PENDING.labels("").set(0)
    MATRIX_FAILED.labels("").set(0)
    for reason, count in stats.pending:
        MATRIX_PENDING.labels(reason).set(count)
    for reason, count in stats.failed:
        MATRIX_FAILED.labels(reason).set(count)
    MATRIX_SENT.set(stats.sent)
    MATRIX_OLDEST_PENDING.set(stats.oldest_pending or 0)


def show(stats: Stats) -> None:
    """Set the item gauges from one reading of the database."""
    OPEN_ITEMS.clear()
    OLDEST_OPEN_ITEM.clear()
    CLOSED_ITEMS.clear()
    ISSUE_OPEN_ITEMS.clear()
    # The operator's plain series is always there, so a rule on it never sees "no data".
    OPEN_ITEMS.labels("operator", "false", "false", "false").set(0)
    for row in stats.open:
        labels = (
            row.assignee,
            str(row.urgent).lower(),
            str(row.deferred).lower(),
            str(row.waiting).lower(),
        )
        OPEN_ITEMS.labels(*labels).set(row.count)
        OLDEST_OPEN_ITEM.labels(*labels).set(row.oldest_created)
    for row in stats.closed:
        CLOSED_ITEMS.labels(row.assignee, row.resolution).set(row.count)
    for row in stats.issues:
        ISSUE_OPEN_ITEMS.labels(row.repo, row.issue).set(row.count)
    ISSUE_DONE_WHEN.clear()
    for row in stats.done_when:
        ISSUE_DONE_WHEN.labels(row.repo, row.issue, row.outcome, row.state, row.kind).set(row.count)
    CLAIMABLE_ITEMS.clear()
    OLDEST_CLAIMABLE_ITEM.clear()
    CLAIMS.clear()
    for stage in QUEUE_STAGES:
        for urgent in ("false", "true"):
            CLAIMABLE_ITEMS.labels(stage, urgent).set(0)
    for row in stats.queue:
        labels = (row.stage, str(row.urgent).lower())
        CLAIMABLE_ITEMS.labels(*labels).set(row.count)
        OLDEST_CLAIMABLE_ITEM.labels(*labels).set(row.oldest_since)
    for row in stats.claims:
        CLAIMS.labels(row.stage, row.ending, row.reason).set(row.count)
    FIX_FORWARD_ISSUES.set(stats.at_fix_forward_limit)
    RECONCILER_PASS.set(stats.reconciler_pass or 0)
    PAUSED.set(1 if stats.paused else 0)
    ISSUE_STATE.clear()
    ISSUE_SNAPSHOT_AGE.clear()
    for row in stats.issue_states:
        ISSUE_STATE.labels(row.repo, row.issue, row.state).set(1)
    for row in stats.snapshot_ages:
        ISSUE_SNAPSHOT_AGE.labels(row.repo).set(row.age_seconds)
    TICK.show(stats.tick)
    LAST_REFRESH.set_to_current_time()
