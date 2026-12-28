"""The Alertmanager hook: `POST /alertmanager` on a port of its own.

A paging alert wakes the factory. Alertmanager's webhook (the version 4 body) brings one
notification group at a time, and the hook writes one item per group, of the stage
the board's setting names (FACTORY_BOARD_ALERT_STAGE): `assess` by default, or `incident`
(homelab#3696), which owns the page while runs work it one after another.

- **Firing**, with no item open under the group's key (`alert:` and the first 16 hex
  characters of the SHA-256 of `groupKey`): an item about the alert, due five minutes
  after the notification and held by nobody; an `assess` item has the reason `alert`. It is
  urgent when the group's `severity` is `critical` or the alerts share none, and not urgent
  for any other severity (factory-board#71). Its
  fields name the group only: its key and, of `commonLabels`, `alertname`, `namespace` and
  `severity`. No annotation, no other label and no alert's own value: item text reaches
  claude.ai, and the run reads the rest through the Grafana gate. An item open under the key
  is the group's, whichever of the two stages it is.
- **Firing again** while that item is open does nothing, whatever changed in the group: the
  run reads the group's live state. Once the item has closed, a firing notification writes
  a new one, unless an incident run folded the group into its incident (`fold_page`) and
  that incident is still open: the board then writes a `fold` entry on the incident
  (`folded`), and no item.
- **Resolved**: the open item is closed as superseded (`{"cause": "alert-resolved"}`) while
  no run holds it; while a run does, the resolve is recorded on the item, which `my_item`
  shows as `resolved_at`, and the run finishes.
- **Either way** the board keeps whether the group last fired or resolved, and since when,
  whatever is open under its key: an incident's pause is lifted only once its pages are quiet
  (migrations/0050_incident_pause_lift.sql).

With Matrix configured, each of these also queues a post to the group's incident room, in the
same transaction (migrations/0037_incident_room_posts.sql); factory_board/rooms.py sends it.
The hook itself never calls Matrix, and answers the same whatever Matrix does.

The listener is not the MCP's: it serves this one route, on FACTORY_BOARD_HOOK_PORT (9091),
which no gateway route reaches. Its token is a static bearer token, configured as a SHA-256
hash like the others, and its caller is `process:alertmanager`. A missing or wrong token is
401 (and counted in `factory_board_static_token_refused_total{token="alertmanager"}`), a
body that is not a version 4 payload 400, and everything else 2xx: Alertmanager retries the
rest.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from factory_board import metrics
from factory_board.auth import ALERTMANAGER_IDENTITY
from factory_board.kinds import (
    ALERT_LABELS,
    ALERT_STAGES,
    AlertGroup,
    Assess,
    AssessReason,
    GroupKey,
    Incident,
    LabelValue,
    StageKind,
    SubjectType,
)
from factory_board.store import Caller, NewItem, Store, Subject, Tier

log = logging.getLogger(__name__)

PATH = "/alertmanager"
# The token's name in factory_board_static_token_refused_total.
TOKEN_NAME = "alertmanager"
CALLER = Caller(Tier.PROCESS, ALERTMANAGER_IDENTITY)
# A group that resolves this soon closes its item before a run is started on it.
DUE_AFTER = timedelta(minutes=5)


def urgent_for(group: AlertGroup) -> bool:
    """Whether a group's item is urgent: a `critical` page, or one whose alerts share no
    severity (factory-board#71). A `warning` that Alertmanager pushes was already pushed
    once; an urgent item would page the operator again, as critical, from the board.
    `incident` items rank first in `claimable` whether or not they are urgent."""
    severity = group.labels.get("severity")
    return severity is None or severity == "critical"


class Notification(BaseModel):
    """What the hook reads of Alertmanager's webhook body, version 4. The rest is not read."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    version: Literal["4"]
    group_key: GroupKey = Field(alias="groupKey")
    status: Literal["firing", "resolved"]
    common_labels: dict[str, str] = Field(alias="commonLabels")
    alerts: list[dict[str, Any]]


_LABEL_VALUE: TypeAdapter[str] = TypeAdapter(LabelValue)


def group_of(notification: Notification) -> AlertGroup:
    """The group as its item names it. A label whose value no item may carry (more than one
    line, or long) is left out: the run reads the group's labels through the Grafana gate."""
    labels: dict[str, str] = {}
    for name in ALERT_LABELS:
        value = notification.common_labels.get(name)
        if value is None:
            continue
        try:
            labels[name] = _LABEL_VALUE.validate_python(value)
        except ValidationError:
            continue
    return AlertGroup.model_validate({"group_key": notification.group_key, "labels": labels})


def _bearer(request: Request) -> str | None:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        return None
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _accepted(token: str | None, token_sha256: str | None) -> bool:
    if token is None or token_sha256 is None:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    return hmac.compare_digest(digest, token_sha256.lower())


async def take(
    store: Store, notification: Notification, stage: str = StageKind.ASSESS.value
) -> tuple[str, str | None]:
    """Act on one notification: what was done (`written`, `repeat`, `folded`, `closed`,
    `held`) and the item it was done to, if any. A firing group's new item is of `stage`, one of
    ALERT_STAGES; a resolve acts on the open item under the key, of either."""
    if stage not in ALERT_STAGES:
        raise ValueError(f"an alert-born item goes to {' or '.join(ALERT_STAGES)}, not {stage}")
    group = group_of(notification)
    if notification.status == "resolved":
        done, item_id = await store.resolve_alert(CALLER, group.key)
        # A resolve that finds no open item changes nothing, as a repeat does not.
        return ("repeat" if done == "none" else done), item_id
    # A page folded into an open incident goes there, as a `fold` entry, and writes no item.
    folded_into = await store.fold_firing(CALLER, group.key)
    if folded_into is not None:
        return "folded", folded_into
    if stage == StageKind.INCIDENT.value:
        fields = Incident(alert=group).model_dump(mode="json")
        reasons: tuple[str, ...] = ()
    else:
        fields = Assess(alert=group).model_dump(mode="json")
        reasons = (AssessReason.ALERT.value,)
    created = await store.create_item(
        CALLER,
        NewItem(
            assignee=stage,
            kind=stage,
            subject=Subject(SubjectType.ALERT.value, group.ref),
            key=group.key,
            fields=fields,
            not_before=datetime.now(UTC) + DUE_AFTER,
            urgent=urgent_for(group),
            reasons=reasons,
        ),
        notify=True,
    )
    return ("repeat" if created.existing else "written"), created.item.id


def build_app(
    store: Store, token_sha256: str | None, stage: str = StageKind.ASSESS.value
) -> Starlette:
    """The hook's app: the one route. With no token configured it refuses every request.
    `stage` is the stage a firing group's new item goes to (FACTORY_BOARD_ALERT_STAGE)."""
    if stage not in ALERT_STAGES:
        raise ValueError(f"an alert-born item goes to {' or '.join(ALERT_STAGES)}, not {stage}")

    async def alertmanager(request: Request) -> Response:
        if not _accepted(_bearer(request), token_sha256):
            metrics.STATIC_TOKEN_REFUSED.labels(TOKEN_NAME).inc()
            log.warning("the Alertmanager hook refused a request without its token")
            return JSONResponse(
                {"error": "a bearer token is needed, and this one is not the hook's"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            notification = Notification.model_validate_json(await request.body())
        except ValidationError:
            return JSONResponse(
                {"error": "the body is not an Alertmanager webhook payload, version 4"},
                status_code=400,
            )
        action, item_id = await take(store, notification, stage)
        metrics.ALERT_NOTIFICATIONS.labels(notification.status, action).inc()
        log.info(
            "[BOARD] item=%s kind=%s verb=alert-%s actor=%s",
            item_id or "-",
            # A folded firing went to an incident, whatever the setting.
            StageKind.INCIDENT.value if action == "folded" else stage,
            action,
            ALERTMANAGER_IDENTITY,
        )
        return JSONResponse({"status": notification.status, "action": action})

    return Starlette(routes=[Route(PATH, alertmanager, methods=["POST"])])
