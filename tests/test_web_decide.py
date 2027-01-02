"""Decide as one form (homelab#4907): several answers are filled in, reviewed and sent in one go,
each stored as the operator's `answer` tool stores it, and what is not sent is named with why. A
request without the session's CSRF token, signed out, from outside the group or off the private
route changes nothing.

Each form is read from the page and sent as a browser sends it. Every repo, number and name here
is invented.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from typing import Any, cast

import httpx
import psycopg
import pytest
import test_web
from helpers import NIGHTLY, OPERATOR, REPO, SESSION
from test_web import (
    ESCAPED,
    HOSTILE,
    NOT_PRIVATE,
    PRIVATE,
    PocketId,
    assert_secured,
    choice,
    entry_of,
    get,
    served,
    set_cookies,
    sign_in,
    signed_in,
    step,
    text_of,
    written,
)
from test_web_verbs import MEMBER, as_tool, everything, pages, post_to, stored, token_of

from factory_board.config import ServerSettings
from factory_board.decide import Answer, NotSendable, typed_in
from factory_board.server import Verbs
from factory_board.store import Caller, Item, NewItem, Resolution, Store
from factory_board.web import DECIDE, DECIDE_BYTES, PAGE, REVIEW, SEND, SESSION_COOKIE

settings = test_web.settings
pocket_id = test_web.pocket_id

OPTIONS = ("cool it", "leave it")


class Forms(HTMLParser):
    """The forms of a page by their action, each with the fields a browser would send as they
    stand; and the values that each choice offers."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.fields: dict[str, dict[str, str]] = {}
        self.choices: dict[str, list[str]] = {}
        self._form: dict[str, str] | None = None
        self._area: str | None = None
        self.feed(page)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        given = dict(attrs)
        name, value = given.get("name") or "", given.get("value") or ""
        if tag == "form":
            self._form = self.fields.setdefault(given.get("action") or "", {})
        elif self._form is None:
            return
        elif tag == "textarea":
            self._area = name
            self._form[name] = ""
        elif tag == "input":
            radio = given.get("type") == "radio"
            if radio:
                self.choices.setdefault(name, []).append(value)
            if not radio or "checked" in given:
                self._form[name] = value

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea":
            self._area = None
        elif tag == "form":
            self._form = None

    def handle_data(self, data: str) -> None:
        if self._form is not None and self._area is not None:
            self._form[self._area] += data


def about(item_id: str, typed: dict[str, str]) -> dict[str, str]:
    """Fields of Decide's form about one decision. `fact_2` is the second option's fact."""
    fields: dict[str, str] = {}
    for name, value in typed.items():
        field, _, number = name.partition("_")
        fields[f"{field}.{item_id}.{number}" if number else f"{field}.{item_id}"] = value
    return fields


def on(item: Item, **typed: str) -> dict[str, str]:
    return about(item.id, typed)


async def reviewed(
    client: httpx.AsyncClient, typed: dict[str, str], cookies: dict[str, str]
) -> httpx.Response:
    """Load Decide, fill its form in, and go on to the review."""
    page = await get(client, DECIDE, PRIVATE, cookies)
    assert page.status_code == 200, page.text
    forms = Forms(page.text)
    fields = forms.fields[REVIEW]
    for name, value in typed.items():
        if name.startswith("option."):
            assert value in forms.choices[name]
        else:
            assert fields[name] == ""
    return await shown_after(client, REVIEW, fields | typed, cookies)


async def pressed(
    client: httpx.AsyncClient, page: httpx.Response, action: str, cookies: dict[str, str]
) -> httpx.Response:
    """Send the form of a page that goes to this path, as it stands."""
    return await shown_after(client, action, Forms(page.text).fields[action], cookies)


async def shown_after(
    client: httpx.AsyncClient, path: str, fields: dict[str, str], cookies: dict[str, str]
) -> httpx.Response:
    response = await post_to(client, path, fields, cookies)
    assert_secured(response)
    assert "<script" not in response.text
    return response


def asking(number: int, label: str = "press room") -> NewItem:
    """A decision whose second option asks for a fact (homelab#4899)."""
    new = choice(number, *OPTIONS)
    labels = [{"option": 2, "label": label}]
    return replace(new, fields={**new.fields, "fact_labels": labels})


# --- The form ---------------------------------------------------------------------------


async def test_decide_is_one_form_with_nothing_chosen(
    settings: ServerSettings, store: Store
) -> None:
    advice = {"recommended": 2, "recommended_reason": "It cools by itself"}
    new = choice(101, *OPTIONS)
    first = await written(store, SESSION, replace(new, fields={**new.fields, **advice}))
    second = await written(store, SESSION, asking(102))
    async with pages(settings, store) as client:
        cookies = signed_in()
        page = await get(client, DECIDE, PRIVATE, cookies)
        you = await get(client, PAGE, PRIVATE, cookies)
    forms = Forms(page.text)
    assert forms.choices == {
        f"option.{first.id}": ["1", "2", "none", "open"],
        f"option.{second.id}": ["1", "2", "none", "open"],
    }
    # As it stands it holds nothing: the recommended option is marked, and not chosen.
    empty = on(first, note="", text="") | on(second, fact_2="", note="", text="")
    assert forms.fields == {REVIEW: {"csrf": token_of(cookies)} | empty}
    assert "Recommended" in entry_of(page.text, first)
    assert "None of these" in entry_of(page.text, first)
    # A decision on You leads to it.
    for item in (first, second):
        assert f'href="{DECIDE}#item-{item.id}"' in entry_of(you.text, item)


async def test_a_decision_that_can_t_be_answered_now_has_no_fields(
    settings: ServerSettings, store: Store
) -> None:
    before = await written(store, SESSION, step(101))
    waiting = await written(store, SESSION, choice(102, *OPTIONS, after=(before.id,)))
    nightly = replace(choice(103, *OPTIONS), claimed_by=NIGHTLY.identity)
    held = await written(store, NIGHTLY, nightly)
    ahead = datetime.now(UTC) + timedelta(days=1)
    async with pages(settings, store) as client:
        cookies = signed_in()
        page = (await get(client, DECIDE, PRIVATE, cookies)).text
        # None can be answered, so there is no form at all.
        assert Forms(page).fields == {}
        assert "while it waits on another item" in entry_of(page, waiting)
        assert f"{NIGHTLY.identity} holds it" in entry_of(page, held)

        # A deferred one can be answered.
        later = await written(store, SESSION, choice(104, *OPTIONS, not_before=ahead))
        page = (await get(client, DECIDE, PRIVATE, cookies)).text
        assert list(Forms(page).choices) == [f"option.{later.id}"]

        # One that is answered all the same is told so, before and after it is sent.
        form = {"csrf": token_of(cookies)} | on(waiting, option="1")
        review = await shown_after(client, REVIEW, form, cookies)
        assert "can't be answered now" in unescape(review.text)
        assert SEND not in Forms(review.text).fields
        assert (await shown_after(client, SEND, form, cookies)).status_code == 409
    assert (await stored(store, waiting.id))["resolution"] is None


# --- Review and send --------------------------------------------------------------------


async def test_several_answers_are_sent_in_one_go_after_a_review(
    settings: ServerSettings, store: Store
) -> None:
    answers: list[tuple[dict[str, str], dict[str, Any]]] = [
        ({"option": "2"}, {"option": 2}),
        (
            {"option": "1", "note": " only on\r\nMondays "},
            {"option": 1, "note": "only on\nMondays"},
        ),
        ({"option": "none", "text": "sell the press"}, {"text": "sell the press"}),
        # A text alone, with no tap on "None of these".
        ({"text": "paint the press"}, {"text": "paint the press"}),
    ]
    by_tool: list[Item] = []
    said: list[str] = []
    for number, (_, arguments) in enumerate(answers, 201):
        item = await written(store, SESSION, choice(number, *OPTIONS))
        by_tool.append(item)
        answer = await as_tool(store, "answer", item_id=item.id, **arguments)
        said.append(answer["confirmation"].replace(f"#{number}", f"#{number - 100}"))

    by_page = [
        await written(store, SESSION, choice(number, *OPTIONS))
        for number in range(101, 101 + len(answers))
    ]
    blank = await written(store, SESSION, choice(110, *OPTIONS))
    opened = await written(store, SESSION, choice(111, *OPTIONS))
    noted = await written(store, SESSION, choice(112, *OPTIONS))
    typed: dict[str, str] = on(opened, option="open") | on(noted, note="mind the belt")
    for item, (fields, _) in zip(by_page, answers, strict=True):
        typed |= on(item, **fields)
    before = await everything(store)

    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, typed, cookies)
        assert review.status_code == 200, review.text
        # The review lists them, and nothing is stored yet.
        assert await everything(store) == before
        text = unescape(text_of(review.text))
        assert "Send 4 answers?" in text
        assert "3 decisions stay open." in text
        for item, words in zip(
            by_page,
            ("Option 2: leave it", "Note: only on\nMondays", "sell the press", "paint the press"),
            strict=True,
        ):
            assert words in unescape(text_of(entry_of(review.text, item)))
        # The note alone is not sent, and is not dropped without a word.
        entry = entry_of(review.text, noted)
        assert "Not sent:</strong> no option is chosen" in entry
        assert "mind the belt" in entry
        assert blank.id not in review.text
        going = Forms(review.text).fields[SEND]
        assert not any(item.id in name for item in (blank, opened, noted) for name in going)

        sent = await pressed(client, review, SEND, cookies)
    assert sent.status_code == 200, sent.text
    text = unescape(text_of(sent.text))
    assert "4 answers sent" in text
    assert "Not sent" not in text
    for confirmation in said:
        assert confirmation in text
    for item, twin in zip(by_page, by_tool, strict=True):
        kept = await stored(store, item.id)
        assert kept == await stored(store, twin.id)
        assert (kept["resolution"], kept["closed_by"]) == (Resolution.ANSWERED, MEMBER.identity)
    for item in (blank, opened, noted):
        assert (await stored(store, item.id))["resolution"] is None


async def test_a_decision_closed_meanwhile_is_named_and_the_others_are_stored(
    settings: ServerSettings, store: Store
) -> None:
    first = await written(store, SESSION, choice(101, *OPTIONS))
    gone = await written(store, SESSION, choice(102, *OPTIONS))
    last = await written(store, SESSION, choice(103, *OPTIONS))
    typed = on(first, option="1") | on(gone, option="1", note="at once") | on(last, option="2")
    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, typed, cookies)
        await store.close_item(OPERATOR, gone.id, Resolution.REJECTED, {"reason": "too late"})
        sent = await pressed(client, review, SEND, cookies)
        assert sent.status_code == 200, sent.text
        assert "2 answers sent" in sent.text
        entry = entry_of(sent.text, gone)
        # By what it asks, with why and with what was written.
        assert "<h3>The press runs hot</h3>" in entry
        assert f"Not sent:</strong> item {gone.id} is closed." in entry
        assert "at once" in entry
        for item, option in ((first, 1), (last, 2)):
            assert "Sent:</strong>" in entry_of(sent.text, item)
            kept = await stored(store, item.id)
            assert kept["result"] == {"option": option, "answer": OPTIONS[option - 1]}
        assert (await stored(store, gone.id))["result"] == {"reason": "too late"}

        # The same form again: every one is closed now, and nothing is changed.
        again = await pressed(client, review, SEND, cookies)
        assert again.status_code == 409
        assert "No answer sent" in again.text
        assert again.text.count("is closed.") == 3
        # And a review tells it before anything is sent.
        form = {"csrf": token_of(cookies)} | on(gone, option="2")
        review = await shown_after(client, REVIEW, form, cookies)
        assert "No answer to send" in review.text
        assert "not open any more" in entry_of(review.text, gone)
    assert (await stored(store, first.id))["result"] == {"option": 1, "answer": "cool it"}


async def test_an_option_that_asks_for_a_fact_is_sent_with_it_and_refused_without(
    settings: ServerSettings, store: Store
) -> None:
    by_tool = await written(store, SESSION, asking(201))
    await as_tool(store, "answer", item_id=by_tool.id, option=2, fact="room 7", note="use it")
    item = await written(store, SESSION, asking(101, f"press room {HOSTILE}"))
    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, on(item, option="2"), cookies)
        why = f"option 2 asks for a fact: press room {ESCAPED}."
        assert why in entry_of(review.text, item)
        assert SEND not in Forms(review.text).fields

        # Sent past the review, the verb refuses it as the tool does.
        form = {"csrf": token_of(cookies)} | on(item, option="2")
        refused = await shown_after(client, SEND, form, cookies)
        assert refused.status_code == 409
        assert "asks for a fact, give it in fact" in entry_of(refused.text, item)
        assert (await stored(store, item.id))["resolution"] is None

        # A fact for the option that is not chosen is not dropped without a word.
        review = await reviewed(client, on(item, option="1", fact_2="room 7"), cookies)
        assert "not the chosen one" in entry_of(review.text, item)

        typed = on(item, option="2", fact_2="room 7", note="use it")
        review = await reviewed(client, typed, cookies)
        assert f"<strong>press room {ESCAPED}:</strong> room 7" in review.text
        sent = await pressed(client, review, SEND, cookies)
    assert sent.status_code == 200, sent.text
    assert await stored(store, item.id) == await stored(store, by_tool.id)


async def test_what_was_filled_in_can_be_changed_from_the_review(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, asking(101))
    other = await written(store, SESSION, choice(102, *OPTIONS))
    typed = on(item, option="2", fact_2=f'"room" {HOSTILE}', note="one\r\ntwo")
    typed |= on(other, text="sell it")
    before = await everything(store)
    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, typed, cookies)
        page = await pressed(client, review, DECIDE, cookies)
        assert page.status_code == 200, page.text
        fields = Forms(page.text).fields[REVIEW]
        held = {name: value for name, value in fields.items() if value and name != "csrf"}
        assert held == {name: value.replace("\r\n", "\n") for name, value in typed.items()}
        # It goes on to the review as the first one did.
        again = await pressed(client, page, REVIEW, cookies)
    assert Forms(again.text).fields == Forms(review.text).fields
    assert await everything(store) == before


async def test_what_was_written_is_escaped(settings: ServerSettings, store: Store) -> None:
    item = await written(store, SESSION, choice(101, f"take {HOSTILE}", "leave it"))
    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, on(item, option="1", note=f"now {HOSTILE}"), cookies)
        sent = await pressed(client, review, SEND, cookies)
    for page in (review, sent):
        assert f"take {ESCAPED}" in page.text
        assert f"now {ESCAPED}" in page.text
    result = {"option": 1, "answer": f"take {HOSTILE}", "note": f"now {HOSTILE}"}
    assert (await stored(store, item.id))["result"] == result


ID = "abcdefgh"


@pytest.mark.parametrize(
    ("typed", "answer"),
    [
        ({"option": "2"}, Answer(option=2)),
        ({"option": "2", "note": "x", "fact_2": "y"}, Answer(option=2, note="x", fact="y")),
        ({"option": "none", "text": "x"}, Answer(text="x")),
        ({"text": "x" * 4000}, Answer(text="x" * 4000)),
        ({"option": "none"}, "no text says what instead"),
        ({"note": "x"}, "no option is chosen"),
        ({"fact_1": "x"}, "no option is chosen"),
        ({"note": "x", "text": "y"}, "no option is chosen"),
        ({"option": "1", "text": "x"}, "both an option and a text"),
        ({"option": "1", "fact_2": "x"}, "not the chosen one"),
        ({"option": "open", "note": "x"}, "leave it open"),
        ({"option": "1", "note": "x" * 4001}, "at most 4000 characters"),
        ({"text": "a\0b"}, "no NUL"),
    ],
)
def test_what_is_filled_in_makes_an_answer_or_says_why_not(
    typed: dict[str, str], answer: Answer | str
) -> None:
    (one,) = typed_in(about(ID, typed))
    assert not one.blank
    if isinstance(answer, Answer):
        assert one.answer() == answer
    else:
        with pytest.raises(NotSendable, match=answer):
            one.answer()


@pytest.mark.parametrize(
    "form",
    [
        {f"option.{ID}": "0"},
        {f"option.{ID}": ""},
        {f"option.{ID}": "all"},
        {f"option.{ID}.1": "1"},
        {f"fact.{ID}": "x"},
        {"note.abc": "x"},
        {"verb": "answer"},
    ],
)
def test_a_field_that_is_not_decide_s_is_refused(form: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="not Decide's"):
        typed_in(form)


# --- What is refused changes nothing ----------------------------------------------------


@pytest.mark.parametrize("path", [DECIDE, REVIEW, SEND])
async def test_a_request_that_is_not_a_member_s_own_form_changes_nothing(
    settings: ServerSettings, store: Store, pocket_id: PocketId, path: str
) -> None:
    item = await written(store, SESSION, choice(101, *OPTIONS))
    form = on(item, option="1")
    before = await everything(store)
    cookies = signed_in()
    good = form | {"csrf": token_of(cookies)}
    tampered = {SESSION_COOKIE: f"{cookies[SESSION_COOKIE]}x"}
    no_sessions: list[dict[str, str]] = [{}, tampered]
    pocket_id.claims = {"groups": ["other"]}
    async with pages(settings, store) as client:
        for token in (None, "", "x", token_of(tampered), cookies[SESSION_COOKIE]):
            sent = form if token is None else form | {"csrf": token}
            response = await shown_after(client, path, sent, cookies)
            assert response.status_code == 403, token
            assert "nothing was changed" in response.text

        # A sign-in from outside the group gets no session: it is a signed-out browser.
        assert SESSION_COOKIE not in set_cookies(await sign_in(client, pocket_id))
        for held in no_sessions:
            sent = good if not held else form | {"csrf": token_of(held)}
            response = await shown_after(client, path, sent, held)
            assert response.status_code == 403
            assert "signed out, so nothing was changed" in response.text

        # Off the private route, the public one included.
        for headers in NOT_PRIVATE:
            response = await post_to(client, path, good, cookies, headers=headers)
            assert response.status_code == 404, headers
            assert_secured(response)
            assert response.text == "Not Found"

        # No form of Decide's.
        twice = [*good.items(), (f"option.{item.id}", "2")]
        assert (await post_to(client, path, twice, cookies)).status_code == 400
        other = good | {"verb": "answer"}
        assert (await post_to(client, path, other, cookies)).status_code == 400
        long = good | on(item, note="x" * DECIDE_BYTES)
        assert (await post_to(client, path, long, cookies)).status_code == 413
        response = await post_to(client, path, good, cookies, content_type="text/plain")
        assert response.status_code == 415
        # A link sends nothing: only Decide itself is a page.
        linked = await get(client, path, PRIVATE, cookies)
        assert linked.status_code == (200 if path == DECIDE else 405)
        assert await everything(store) == before

        # The same form, sent as the page sends it, is taken; and only SEND changes something.
        response = await shown_after(client, path, good, cookies)
        assert response.status_code == 200, response.text
        assert (await everything(store) != before) == (path == SEND)

    async with pages(replace(settings, session_key=None), store) as client:
        assert (await post_to(client, path, good, cookies)).status_code == 404


async def test_a_form_with_no_answer_sends_nothing(settings: ServerSettings, store: Store) -> None:
    await written(store, SESSION, choice(101, *OPTIONS))
    before = await everything(store)
    async with pages(settings, store) as client:
        cookies = signed_in()
        review = await reviewed(client, {}, cookies)
        assert "No answer to send" in review.text
        assert "1 decision stays open." in review.text
        assert list(Forms(review.text).fields) == [DECIDE]
        sent = await shown_after(client, SEND, {"csrf": token_of(cookies)}, cookies)
    assert sent.status_code == 409
    assert "The form held no answer." in sent.text
    assert await everything(store) == before


async def test_a_database_that_fails_says_which_answer_may_be_stored(
    settings: ServerSettings,
) -> None:
    asked: list[str] = []

    class Broken:
        async def get_item(self, caller: Caller, item_id: str) -> None:
            asked.append(item_id)
            raise psycopg.OperationalError("connection to widget-db failed")

    cookies = signed_in()
    form = {"csrf": token_of(cookies), f"option.{ID}": "1", "option.hgfedcba": "1"}
    async with served(settings, verbs=Verbs(cast(Store, Broken()), gateway=False)) as client:
        response = await shown_after(client, SEND, form, cookies)
    assert response.status_code == 503
    assert "No answer sent" in response.text
    assert "Not known:</strong>" in response.text
    assert "did not answer the one before it" in response.text
    assert "widget-db" not in response.text
    # The second is not tried.
    assert asked == [ID]


async def test_the_review_names_what_a_decision_is_about(
    settings: ServerSettings, store: Store
) -> None:
    item = await written(store, SESSION, choice(101, *OPTIONS))
    async with pages(settings, store) as client:
        review = await reviewed(client, on(item, option="1"), signed_in())
    entry = entry_of(review.text, item)
    assert "<h3>The press runs hot</h3>" in entry
    assert f'href="https://github.com/{REPO}/issues/101"' in entry
