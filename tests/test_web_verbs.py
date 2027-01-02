"""The operator's verbs on the overview pages (homelab#4907): each form, sent as a browser sends
it, stores what the operator's tool of that name stores; and a request without the session's
CSRF token, signed out, from outside the group or off the private route changes nothing.

The pages, the stub Pocket ID and the items are test_web.py's. Every repo, number, run and name
here is invented.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from html import unescape
from typing import Any, cast
from urllib.parse import urlencode

import httpx
import psycopg
import pytest
import test_web
from fastmcp import Client
from helpers import NIGHTLY, OPERATOR, RECONCILER, REPO, SESSION, manual, stage
from test_incident_fold import HOLDER, held_page
from test_web import (
    ESCAPED,
    HOSTILE,
    NOT_PRIVATE,
    PRIVATE,
    SESSION_KEY,
    PocketId,
    assert_secured,
    by_the_book,
    choice,
    entry_of,
    get,
    group_of,
    merge,
    restart,
    running,
    served,
    set_cookies,
    shown,
    sign_in,
    signed_in,
    step,
    text_of,
    written,
)

from factory_board import overview
from factory_board.auth import Identity
from factory_board.config import ServerSettings
from factory_board.server import Verbs, build_server
from factory_board.store import (
    Caller,
    Item,
    NewGrant,
    NewItem,
    Resolution,
    Store,
    Tier,
)
from factory_board.web import (
    DECIDE,
    FACTORY,
    FLOOR,
    FORM_BYTES,
    FORM_TYPE,
    PAGE,
    PAGES,
    SESSION_COOKIE,
    SESSION_SECONDS,
    VERBS,
    Signer,
)

settings = test_web.settings
pocket_id = test_web.pocket_id

MEMBER = Caller(Tier.OPERATOR, "human:olive")
GATEWAY = Caller(Tier.PROCESS, "process:gateway")
RUN = "20260101-review-01"
GRANT = "press-restart-1"
UNDO = "The press goes back to 3 replicas."
LATER = "2099-01-02T03:04"


def pages(
    settings: ServerSettings, store: Store, *, gateway: bool = True
) -> AbstractAsyncContextManager[httpx.AsyncClient]:
    """The pages over this store, and the verbs they change it with."""
    return served(settings, read=partial(overview.read, store), verbs=Verbs(store, gateway))


def token_of(cookies: dict[str, str]) -> str:
    return Signer(SESSION_KEY).csrf(cookies[SESSION_COOKIE])


async def post(
    client: httpx.AsyncClient,
    verb: str,
    form: dict[str, str] | list[tuple[str, str]] | str,
    cookies: dict[str, str] | None = None,
    *,
    headers: list[tuple[str, str]] | None = None,
    content_type: str = FORM_TYPE,
) -> httpx.Response:
    """A form sent to a verb's path, with exactly these cookies and headers."""
    path = f"/board/verbs/{verb}"
    return await post_to(client, path, form, cookies, headers=headers, content_type=content_type)


async def post_to(
    client: httpx.AsyncClient,
    path: str,
    form: dict[str, str] | list[tuple[str, str]] | str,
    cookies: dict[str, str] | None = None,
    *,
    headers: list[tuple[str, str]] | None = None,
    content_type: str = FORM_TYPE,
) -> httpx.Response:
    """A form sent to a path, with exactly these cookies and headers."""
    client.cookies.clear()
    sent = [*(PRIVATE.items() if headers is None else headers), ("Content-Type", content_type)]
    if cookies:
        sent.append(("Cookie", "; ".join(f"{name}={value}" for name, value in cookies.items())))
    body = form if isinstance(form, str) else urlencode(form)
    return await client.post(path, content=body, headers=sent)


def forms_of(html: str) -> list[str]:
    """The verbs that this part of a page has a form for, in its order."""
    return re.findall(r'<form method="post" action="/board/verbs/([a-z]+)">', html)


async def tap(
    client: httpx.AsyncClient, path: str, verb: str, on: str | None = None, **typed: str
) -> httpx.Response:
    """Load a page, fill in a verb's form and send it, as a browser does. `on` is the ID the
    form is about: an item's or a grant's."""
    cookies = signed_in()
    page = await get(client, path, PRIVATE, cookies)
    assert page.status_code == 200, page.text
    for part in page.text.split(f'action="/board/verbs/{verb}">')[1:]:
        form = part.split("</form>", 1)[0]
        hidden = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', form))
        if on is None or on in hidden.values():
            fields = re.findall(r'<(?:textarea|input type="(?!hidden)[\w-]+") name="(\w+)"', form)
            assert set(fields) == set(typed)
            return await post(client, verb, hidden | typed, cookies)
    raise AssertionError(f"{path} has no {verb} form for {on}")


async def as_tool(store: Store, verb: str, **arguments: Any) -> dict[str, Any]:
    """The operator's tool of this name, called by the same member through the connector."""

    async def who() -> Identity:
        return Identity(MEMBER, operator_typed=True)

    async with Client(build_server(store, who, "operator", gateway=True)) as client:
        return (await client.call_tool(verb, arguments)).data


async def stored(store: Store, item_id: str) -> dict[str, Any]:
    """What a verb may change of an item."""
    item = await store.get_item(OPERATOR, item_id)
    ahead = item.not_before is not None and item.not_before > datetime.now(UTC)
    run = item.gateway_run
    return {
        "resolution": item.resolution,
        "result": item.result,
        "closed_by": item.closed_by,
        "urgent": item.urgent,
        "deferred until": item.not_before if ahead else None,
        "run": None if run is None else (run.state, run.requested_by),
        "replies": [
            (reply.author, reply.body) for reply in await store.list_replies(OPERATOR, item_id)
        ],
    }


async def everything(store: Store) -> tuple[Any, ...]:
    """All that the verbs can change, whole: nothing changed when it reads the same."""
    items = await store.list_open(OPERATOR, include_deferred=True)
    return (
        items,
        [await store.list_replies(OPERATOR, item.id) for item in items],
        await store.pause_state(OPERATOR),
        await store.standing_grants(OPERATOR),
    )


async def granted(store: Store, grant: str = GRANT, **change: Any) -> None:
    """A grant of the run RUN, which has to have claimed an item."""
    values: dict[str, Any] = {
        "id": grant,
        "run": RUN,
        "capability": "rollout-restart",
        "target": "widgets/deployment/press",
        "justification": "The press did not take its new config.",
        "granted_by": "policy: rollout-restart",
        "expires_at": datetime.now(UTC) + timedelta(hours=6),
    }
    await store.record_grant(GATEWAY, NewGrant(**(values | change)), OPERATOR.identity)


# --- Each verb does what its tool does --------------------------------------------------


@pytest.mark.parametrize(
    ("verb", "make", "typed", "arguments"),
    [
        ("done", step, {}, {}),
        ("reply", step, {"text": "the press broke"}, {"text": "the press broke"}),
        ("reject", step, {"reason": "no press"}, {"reason": "no press"}),
        ("defer", step, {"until": LATER}, {"until": f"{LATER}:00+00:00"}),
        ("bump", step, {}, {}),
        ("wake", partial(step, not_before=datetime(2099, 1, 1, tzinfo=UTC)), {}, {}),
        ("run", restart, {}, {}),
    ],
)
async def test_a_verb_on_an_item_stores_what_its_tool_stores(
    settings: ServerSettings,
    store: Store,
    verb: str,
    make: Callable[[int], NewItem],
    typed: dict[str, str],
    arguments: dict[str, str],
) -> None:
    by_tool = await written(store, SESSION, make(101))
    by_page = await written(store, SESSION, make(102))
    before = await stored(store, by_page.id)
    answer = await as_tool(store, verb, item_id=by_tool.id, **arguments)
    async with pages(settings, store) as client:
        response = await tap(client, PAGE, verb, by_page.id, **typed)
    assert response.status_code == 200, response.text
    assert_secured(response)

    kept = await stored(store, by_page.id)
    assert kept == await stored(store, by_tool.id)
    assert kept != before
    # The page says what the tool says: what came of it, and the subject and the command.
    text = unescape(text_of(response.text))
    assert f"{verb}: {answer['status']}" in text
    assert f"issue {REPO}#102" in text
    assert answer["confirmation"].replace("#101", "#102") in text
    if "note" in answer:
        assert answer["note"] in text


async def test_pause_and_resume_do_what_their_tools_do(
    settings: ServerSettings, store: Store
) -> None:
    async with pages(settings, store) as client:
        response = await tap(client, FACTORY, "pause", reason=f"The press is on fire {HOSTILE}")
        assert response.status_code == 200, response.text
        # What was typed is shown back, escaped.
        assert f"The press is on fire {ESCAPED}" in response.text
        assert "<script" not in response.text
        standing = await store.pause_state(OPERATOR)
        assert standing is not None
        assert standing.paused_by == MEMBER.identity
        assert standing.reason == f"The press is on fire {HOSTILE}"

        # It can be lifted now, and not set again.
        page = await get(client, FACTORY, PRIVATE, signed_in())
        assert forms_of(page.text) == ["resume"]
        response = await tap(client, FACTORY, "resume")
        assert response.status_code == 200, response.text
        assert "<strong>resume</strong>: resumed" in response.text
        assert await store.pause_state(OPERATOR) is None
        page = await get(client, FACTORY, PRIVATE, signed_in())
        assert forms_of(page.text) == ["pause"]

        # A page that is out of date: the verb says so, as the tool does.
        cookies = signed_in()
        late = await post(client, "resume", {"csrf": token_of(cookies)}, cookies)
    assert late.status_code == 200
    assert "not-paused" in late.text
    assert await as_tool(store, "resume") == {"status": "not-paused"}


async def test_the_operator_can_take_an_incident_s_pause_over(
    settings: ServerSettings, store: Store, conn: psycopg.Connection
) -> None:
    held = await held_page(store, conn)
    await store.pause_for_incident(HOLDER, held.id, REPO, 202, "The merge broke it")
    async with pages(settings, store) as client:
        response = await tap(client, FACTORY, "pause", reason="Mine now")
    assert response.status_code == 200, response.text
    standing = await store.pause_state(OPERATOR)
    assert standing is not None
    assert (standing.paused_by, standing.incidents) == (MEMBER.identity, ())


async def test_a_grant_the_page_lists_can_be_revoked(
    settings: ServerSettings, store: Store
) -> None:
    item = await running(store, RUN, "tokyo", 202)
    await granted(store)
    await granted(store, "press-scale-1", capability="scale-to-zero", undo=UNDO)
    async with pages(settings, store) as client:
        page = await get(client, FACTORY, PRIVATE, signed_in())
        listed = group_of(page.text, "Grants")
        assert forms_of(listed) == ["revoke", "revoke"]
        for text in ("rollout-restart", "widgets/deployment/press", RUN, UNDO):
            assert text in listed
        for grant in (GRANT, "press-scale-1"):
            response = await tap(client, FACTORY, "revoke", grant)
            assert response.status_code == 200, response.text
            assert "<strong>revoke</strong>: revoked" in response.text
            assert f"{grant}: " in response.text

        # The one whose change is still to be undone stays listed, and is not revoked twice.
        page = await get(client, FACTORY, PRIVATE, signed_in())
    listed = group_of(page.text, "Grants")
    assert GRANT not in listed
    assert "press-scale-1" in listed
    assert f"Revoked by {MEMBER.identity}" in listed
    assert forms_of(listed) == []
    kept = (await store.list_grants(OPERATOR, [item.id]))[item.id]
    assert {grant.revoked_by for grant in kept} == {MEMBER.identity}
    assert await store.open_revokes(GATEWAY) == [GRANT, "press-scale-1"]


async def test_a_stage_s_item_is_changed_from_the_factory_page(
    settings: ServerSettings, store: Store
) -> None:
    queued = await written(store, RECONCILER, stage("work", 101))
    ahead = datetime.now(UTC) + timedelta(days=2, hours=1)
    deferred = await written(store, RECONCILER, replace(stage("work", 102), not_before=ahead))
    going = await running(store, RUN, "tokyo", 202)
    async with pages(settings, store) as client:
        page = await get(client, FACTORY, PRIVATE, signed_in())
        assert forms_of(group_of(page.text, "Seats")) == ["reply", "reject", "bump"]
        assert forms_of(entry_of(page.text, queued)) == ["reply", "reject", "next", "bump"]
        resting = group_of(page.text, "Not ready for a run")
        assert deferred.id in resting
        assert queued.id not in resting
        assert going.id not in resting
        assert "UTC (in 2 d)" in resting
        assert forms_of(resting) == ["reply", "reject", "wake", "bump"]

        response = await tap(client, FACTORY, "reply", queued.id, text="Mind the belt")
        assert "the item stays open with nobody" in response.text
        await tap(client, FACTORY, "bump", queued.id)
        await tap(client, FACTORY, "wake", deferred.id)
        await tap(client, FACTORY, "reject", going.id, reason="Stop this")

    after = await stored(store, queued.id)
    assert after["resolution"] is None
    assert after["urgent"] is True
    assert after["replies"] == [(MEMBER.identity, "Mind the belt")]
    after = await stored(store, deferred.id)
    assert (after["deferred until"], after["urgent"]) == (None, False)
    after = await stored(store, going.id)
    assert (after["resolution"], after["result"]) == (
        Resolution.REJECTED,
        {"reason": "Stop this"},
    )


async def test_a_queued_item_is_marked_as_next_and_the_mark_taken_away(
    settings: ServerSettings, store: Store
) -> None:
    """homelab#4980: the page lists the queue in the order the dispatcher takes it."""
    older = await written(store, RECONCILER, stage("work", 101))
    newer = await written(store, RECONCILER, stage("work", 102))
    urgent = await written(store, RECONCILER, replace(stage("work", 103), urgent=True))

    async def queue(client: httpx.AsyncClient) -> tuple[str, str]:
        """The factory page and Floor, once both list the queue as it is taken."""
        taken = [entry.item.id for entry in await store.list_claimable(OPERATOR)]
        factory = (await get(client, FACTORY, PRIVATE, signed_in())).text
        floor = (await get(client, FLOOR, PRIVATE, signed_in())).text
        assert shown(factory) == taken
        assert shown(floor) == taken
        return factory, floor

    async with pages(settings, store) as client:
        factory, floor = await queue(client)
        assert shown(factory) == [urgent.id, older.id, newer.id]
        assert "[next]" not in factory + floor
        assert forms_of(entry_of(factory, newer)) == ["reply", "reject", "next", "bump"]
        # It comes first already.
        assert forms_of(entry_of(factory, urgent)) == ["reply", "reject"]

        response = await tap(client, FACTORY, "next", newer.id)
        assert response.status_code == 200, response.text
        assert_secured(response)
        text = unescape(text_of(response.text))
        assert "next: marked" in text
        assert f"issue {REPO}#102" in text

        factory, floor = await queue(client)
        assert shown(factory) == [urgent.id, newer.id, older.id]
        for page in (factory, floor):
            assert "[next]" in entry_of(page, newer)
            assert "[next]" not in entry_of(page, older)
        assert forms_of(entry_of(factory, newer)) == ["reply", "reject", "unmark", "bump"]
        assert (await store.get_item(OPERATOR, newer.id)).urgent is False

        response = await tap(client, FACTORY, "unmark", newer.id)
        assert response.status_code == 200, response.text
        factory, floor = await queue(client)
        assert shown(factory) == [urgent.id, older.id, newer.id]
        assert "[next]" not in factory + floor
    assert await store.get_item(OPERATOR, newer.id) == newer


# --- What an item offers ----------------------------------------------------------------


async def test_an_item_on_you_offers_the_verbs_that_apply_to_it(
    settings: ServerSettings, store: Store
) -> None:
    ahead = datetime.now(UTC) + timedelta(days=1)
    plain = await written(store, SESSION, step(101))
    offered: list[tuple[Item, list[str]]] = [
        (plain, ["done", "reply", "reject", "defer", "bump"]),
        (
            await written(store, SESSION, step(102, urgent=True)),
            ["done", "reply", "reject", "defer"],
        ),
        (
            await written(store, SESSION, step(103, not_before=ahead)),
            ["done", "reply", "reject", "defer", "wake", "bump"],
        ),
        # It can't be done yet.
        (
            await written(store, SESSION, step(104, after=(plain.id,))),
            ["reply", "reject", "defer", "bump"],
        ),
        # A decision is closed with an answer, which is Decide's form.
        (
            await written(store, SESSION, choice(105, "cool it", "leave it")),
            ["reply", "reject", "defer", "bump"],
        ),
        (
            await written(store, SESSION, restart(106)),
            ["run", "done", "reply", "reject", "defer", "bump"],
        ),
        (
            await written(store, SESSION, merge(202)),
            ["done", "reply", "reject", "defer", "bump"],
        ),
    ]
    # A process holds it, and closes it itself.
    nightly = await written(store, NIGHTLY, replace(step(107), claimed_by=NIGHTLY.identity))
    offered.append((nightly, ["reply", "reject", "bump"]))
    async with pages(settings, store) as client:
        page = (await get(client, PAGE, PRIVATE, signed_in())).text
    assert {item.id: forms_of(entry_of(page, item)) for item, _ in offered} == {
        item.id: verbs for item, verbs in offered
    }
    assert "it stays open" in entry_of(page, nightly)
    assert "which closes it" in entry_of(page, offered[-2][0])
    # A page shows a form, and never sends one for the operator or fills one in.
    assert "checked" not in page
    assert "selected" not in page


async def test_a_run_is_offered_once_and_only_with_a_gateway(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, restart(101))
    cookies = signed_in()
    async with pages(settings, store, gateway=False) as client:
        page = await get(client, PAGE, PRIVATE, cookies)
        assert "run" not in forms_of(page.text)
        form = {"csrf": token_of(cookies), "item": item.id}
        refused = await post(client, "run", form, cookies)
    assert refused.status_code == 409
    assert "the tool gateway is not set up" in refused.text
    assert (await stored(store, item.id))["run"] is None

    async with pages(settings, store) as client:
        assert (await tap(client, PAGE, "run", item.id)).status_code == 200
        entry = entry_of((await get(client, PAGE, PRIVATE, cookies)).text, item)
        assert "run" not in forms_of(entry)
        assert "<strong>requested</strong>" in entry
        await store.take_runs(GATEWAY)
        await store.record_run(GATEWAY, item.id, 1, (f"no such press {HOSTILE}",))
        entry = entry_of((await get(client, PAGE, PRIVATE, cookies)).text, item)
    # How it failed is on the page, and the operator closes it.
    assert "<strong>failed</strong>" in entry
    assert "with exit status 1" in entry
    assert f"no such press {ESCAPED}" in entry
    assert "done" in forms_of(entry)


@pytest.mark.parametrize(
    ("verb", "typed", "button", "resolution", "result"),
    [
        ("done", {}, "It worked", Resolution.DONE, None),
        ("reply", {"text": "it jammed"}, "It didn't work", Resolution.REPLIED, None),
        (
            "reject",
            {"reason": "no oil"},
            "Not doing it",
            Resolution.REJECTED,
            {"reason": "no oil"},
        ),
    ],
)
async def test_a_step_by_hand_ends_in_one_of_three_ways(
    settings: ServerSettings,
    store: Store,
    verb: str,
    typed: dict[str, str],
    button: str,
    resolution: Resolution,
    result: dict[str, str] | None,
) -> None:
    item = await written(store, SESSION, by_the_book(101, "Oil the press"))
    async with pages(settings, store) as client:
        entry = entry_of((await get(client, PAGE, PRIVATE, signed_in())).text, item)
        assert "How did it end?" in entry
        form = entry.split(f'action="/board/verbs/{verb}">', 1)[1].split("</form>", 1)[0]
        assert f"<button>{button}</button>" in unescape(form)
        response = await tap(client, PAGE, verb, item.id, **typed)
    assert response.status_code == 200, response.text
    # It has no command: the confirmation says where its steps are.
    text = unescape(text_of(response.text))
    for part in (f"issue {REPO}#101", "docs/press.md", "Oil the press"):
        assert part in text
    after = await stored(store, item.id)
    assert (after["resolution"], after["result"]) == (resolution, result)
    assert after["closed_by"] == MEMBER.identity
    said = [(MEMBER.identity, typed["text"])] if verb == "reply" else []
    assert after["replies"] == said


async def test_what_closes_with_an_item_is_named(settings: ServerSettings, store: Store) -> None:
    first = await written(store, SESSION, step(101))
    second = await written(store, SESSION, step(102, after=(first.id,)))
    async with pages(settings, store) as client:
        response = await tap(client, PAGE, "reject", first.id, reason="no widgets")
    assert "rejected; 1 item that waited on it is closed too" in response.text
    assert f"<li>{second.id}: " in response.text
    assert (await stored(store, second.id))["resolution"] == Resolution.SUPERSEDED


async def test_an_item_that_does_not_fit_its_kind_can_be_closed(
    settings: ServerSettings, store: Store
) -> None:
    misfit = await written(store, SESSION, manual(101))
    async with pages(settings, store) as client:
        response = await tap(client, PAGE, "done", misfit.id)
    # It is closed, and the answer does not read as a refusal.
    assert response.status_code == 200, response.text
    assert f"issue {REPO}#101" in response.text
    assert (await stored(store, misfit.id))["resolution"] == Resolution.DONE


async def test_a_text_is_stored_with_the_line_ends_it_was_typed_with(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, step(101))
    async with pages(settings, store) as client:
        await tap(client, PAGE, "reply", item.id, text=" it jammed\r\nand smoked é \r\n")
    assert (await stored(store, item.id))["replies"] == [
        (MEMBER.identity, "it jammed\nand smoked é")
    ]


# --- What is refused changes nothing ----------------------------------------------------


async def test_a_refusal_says_why_and_changes_nothing(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, step(101))
    closed = await written(store, SESSION, step(102, holds=False))
    await store.close_item(OPERATOR, closed.id, Resolution.DONE)
    decision = await written(store, SESSION, choice(103, "cool it", "leave it"))
    waiting = await written(store, SESSION, step(104, after=(item.id,)))
    queued = await written(store, RECONCILER, stage("work", 105))
    before = await everything(store)
    cookies = signed_in()
    refusals: list[tuple[str, dict[str, str], str]] = [
        ("done", {"item": closed.id}, f"item {closed.id} is closed"),
        ("done", {"item": decision.id}, "closed with answer, not done"),
        ("done", {"item": waiting.id}, "wait"),
        ("done", {"item": queued.id}, "done works on an item you hold"),
        ("done", {"item": "zzzzzzzz"}, "no item zzzzzzzz"),
        ("done", {"item": HOSTILE}, "item has to be an item's ID"),
        ("done", {}, "item has to be an item's ID"),
        ("reply", {"item": item.id}, "text has to be 1 to 4000 characters"),
        ("reply", {"item": item.id, "text": " \r\n "}, "text has to be 1 to 4000"),
        ("reply", {"item": item.id, "text": "a\0b"}, "text has to be 1 to 4000"),
        ("reply", {"item": item.id, "text": "x" * 4001}, "text has to be 1 to 4000"),
        ("reject", {"item": item.id, "reason": ""}, "reason has to be 1 to 4000"),
        ("defer", {"item": item.id, "until": "soon"}, "until has to be a date and a time"),
        ("defer", {"item": item.id, "until": "2020-01-01T08:00"}, "not ahead of now"),
        ("wake", {"item": item.id}, "is not deferred"),
        ("next", {"item": item.id}, "a mark does not move"),
        ("unmark", {"item": queued.id}, "is not marked as next"),
        ("run", {"item": item.id}, "kubectl"),
        ("revoke", {"grant": "no-such-grant"}, "no grant no-such-grant"),
        ("revoke", {"grant": HOSTILE}, "grant has to be a grant's ID"),
        ("pause", {"reason": "x" * 501}, "reason has to be 1 to 500 characters"),
    ]
    async with pages(settings, store) as client:
        for verb, form, why in refusals:
            response = await post(client, verb, {"csrf": token_of(cookies)} | form, cookies)
            assert response.status_code == 409, (verb, form, response.text)
            assert_secured(response)
            assert "Nothing was changed" in response.text
            assert why in unescape(response.text), (verb, form)
            assert "<script" not in response.text
    assert await everything(store) == before


async def seeded(store: Store) -> dict[str, dict[str, str]]:
    """A board on which every verb has something to change, and for each what its form holds."""
    plain = (await written(store, SESSION, step(101))).id
    ahead = datetime.now(UTC) + timedelta(days=1)
    deferred = (await written(store, SESSION, step(102, not_before=ahead))).id
    command = (await written(store, SESSION, restart(103))).id
    queued = (await written(store, RECONCILER, stage("work", 104))).id
    marked = (await written(store, RECONCILER, stage("work", 105))).id
    await store.mark_next(OPERATOR, marked)
    await running(store, RUN, "tokyo", 202)
    await granted(store)
    return {
        "next": {"item": queued},
        "unmark": {"item": marked},
        "done": {"item": plain},
        "reply": {"item": plain, "text": "it jammed"},
        "defer": {"item": plain, "until": LATER},
        "reject": {"item": plain, "reason": "no oil"},
        "bump": {"item": plain},
        "wake": {"item": deferred},
        "run": {"item": command},
        "revoke": {"grant": GRANT},
        "pause": {"reason": "The press is on fire"},
        "resume": {},
    }


@pytest.mark.parametrize("verb", VERBS)
async def test_a_request_that_is_not_a_member_s_own_form_changes_nothing(
    settings: ServerSettings, store: Store, pocket_id: PocketId, verb: str
) -> None:
    form = (await seeded(store))[verb]
    if verb == "resume":
        await store.set_pause(OPERATOR, "The press is on fire")
    before = await everything(store)
    cookies = signed_in()
    good = form | {"csrf": token_of(cookies)}
    signer = Signer(SESSION_KEY)
    now = int(time.time())
    others = {"username": "olive", "exp": now + SESSION_SECONDS + 60}
    other = {SESSION_COOKIE: signer.sign("session", others)}
    expired = {SESSION_COOKIE: signer.sign("session", others | {"exp": now - 1})}
    tampered = {SESSION_COOKIE: f"{cookies[SESSION_COOKIE]}x"}
    no_sessions: list[dict[str, str]] = [{}, {SESSION_COOKIE: ""}, expired, tampered]
    pocket_id.claims = {"groups": ["other"]}

    async with pages(settings, store) as client:
        # No token, or one that is not this session's: another's, or the cookie's own parts.
        payload, mac = cookies[SESSION_COOKIE].split(".")
        for token in (None, "", "x", token_of(other), payload, mac, cookies[SESSION_COOKIE]):
            sent = form if token is None else form | {"csrf": token}
            response = await post(client, verb, sent, cookies)
            assert response.status_code == 403, token
            assert_secured(response)
            assert "nothing was changed" in response.text

        # A sign-in from outside the group gets no session, so it sends what a signed-out
        # browser does: each with the token that goes with what it sends as its session.
        assert SESSION_COOKIE not in set_cookies(await sign_in(client, pocket_id))
        for held in no_sessions:
            sent = good if not held else form | {"csrf": token_of(held)}
            response = await post(client, verb, sent, held)
            assert response.status_code == 403, held
            assert_secured(response)
            assert "signed out, so nothing was changed" in response.text

        # Off the private route, the public one included.
        for headers in NOT_PRIVATE:
            response = await post(client, verb, good, cookies, headers=headers)
            assert response.status_code == 404, headers
            assert_secured(response)
            assert response.text == "Not Found"

        # No form of the page's.
        twice = [*good.items(), ("csrf", good["csrf"])]
        assert (await post(client, verb, twice, cookies)).status_code == 400
        assert (await post(client, verb, "csrf=%ff", cookies)).status_code == 400
        many = "&".join(f"f{number}=x" for number in range(50))
        assert (await post(client, verb, many, cookies)).status_code == 400
        long = good | {"more": "x" * FORM_BYTES}
        assert (await post(client, verb, long, cookies)).status_code == 413
        for other_type in ("text/plain", "application/json", "multipart/form-data; boundary=x"):
            response = await post(client, verb, good, cookies, content_type=other_type)
            assert response.status_code == 415, other_type
        # And a link is no form: a GET is not taken.
        linked = await get(client, f"/board/verbs/{verb}?{urlencode(good)}", PRIVATE, cookies)
        assert linked.status_code == 405
        assert await everything(store) == before

        # The same form, sent as the page sends it, changes something.
        response = await post(client, verb, good, cookies)
        assert response.status_code == 200, response.text
        assert await everything(store) != before


async def test_the_verbs_are_404_with_the_session_key_unset(
    settings: ServerSettings, store: Store
) -> None:
    forms = await seeded(store)
    before = await everything(store)
    cookies = signed_in()
    async with pages(replace(settings, session_key=None), store) as client:
        for verb in VERBS:
            form = forms[verb] | {"csrf": token_of(cookies)}
            assert (await post(client, verb, form, cookies)).status_code == 404
    assert await everything(store) == before


async def test_only_you_and_the_factory_have_the_verbs_forms(
    settings: ServerSettings, store: Store
) -> None:
    await seeded(store)
    await written(store, SESSION, choice(104, "cool it", "leave it"))
    async with pages(settings, store) as client:
        found = {
            path: set(forms_of((await get(client, path, PRIVATE, signed_in())).text))
            for path in PAGES
        }
    # Between them the two have every verb but resume, which a standing pause offers.
    assert {path for path, verbs in found.items() if verbs} == {PAGE, FACTORY}
    assert found[PAGE] | found[FACTORY] == set(VERBS) - {"resume"}
    # Decide has a form of its own (test_web_decide.py).
    assert found[DECIDE] == set()


async def test_a_database_that_fails_is_a_503_that_does_not_say_what_is_stored(
    settings: ServerSettings,
) -> None:
    class Broken:
        async def bump(self, caller: Caller, item_id: str) -> None:
            raise psycopg.OperationalError("connection to widget-db failed")

    cookies = signed_in()
    async with served(settings, verbs=Verbs(cast(Store, Broken()), gateway=False)) as client:
        form = {"csrf": token_of(cookies), "item": "abcdefgh"}
        response = await post(client, "bump", form, cookies)
    assert response.status_code == 503
    assert_secured(response)
    assert "may not be stored" in response.text
    assert "widget-db" not in response.text
