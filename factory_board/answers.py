"""The reader of the Operations room (homelab#4901): the operator answers a decision there, and
the board records it with the `answer` verb. No other verb is taken from the room.

It is one task beside the server, started only when the Operations room is configured
(`reader_for`). It reads that room only, once the room is right as the sender checks it
(`operations_room` in rooms.py), and only the messages of the operator's account.

- **A reply to a decision's post, or a message in its thread**, answers it when its text is one of
  the forms of an option: `1`, or `1, but ...`, `1 but ...` and `1: ...`, where the rest is the note.
- **`answer <id> ...`**, anywhere in the room, takes the same forms and also a text alone.
- **Everything else is conversation**: nothing is recorded and nothing is said.
- **What became of an answer** is queued for the decision's thread: what was recorded, or why
  nothing was.
- **A message is done with once.** The database keeps how far the room is read. It moves past a
  message in the transaction that queues what the room is told of it
  (migrations/0062_operations_answers.sql). A reader that stopped between the answer and that
  comes to the message again, finds the decision answered so, and says that.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

from fastmcp.exceptions import ToolError

from factory_board.auth import Identity
from factory_board.config import OperationsRoom, ServerSettings
from factory_board.matrix import Matrix, MatrixError, Message
from factory_board.rooms import (
    CALLER,
    ERROR_SECONDS,
    MAX_WAIT_SECONDS,
    POLL_SECONDS,
    operations_room,
)
from factory_board.server import MAX_TEXT, FactMissing, Verbs
from factory_board.store import (
    ID_ALPHABET,
    ID_LENGTH,
    Caller,
    Item,
    Resolution,
    Store,
    StoreError,
    Tier,
)

log = logging.getLogger(__name__)

# How many messages one pass reads at most.
MAX_MESSAGES = 100

# An option, alone or with a note. The note keeps its `but`. A `:` needs a space after it, so that
# a time of day is no answer.
_OPTION = re.compile(
    r"(?P<option>[0-9]{1,9})(?:(?::\s+|[\s,]+(?=but\s))(?P<note>\S.*))?", re.IGNORECASE | re.DOTALL
)
_COMMAND = re.compile(
    rf"answer\s+(?P<item>[{ID_ALPHABET}]{{{ID_LENGTH}}})\s+(?P<rest>\S.*)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class Answer:
    """An answer as a message gives it: an option, with a note or none, or a text alone."""

    item: str
    option: int | None = None
    note: str | None = None
    text: str | None = None


def option_in(item: str, text: str) -> Answer | None:
    """The option a text picks for `item`, or None for a text in none of the forms."""
    given = _OPTION.fullmatch(text.strip())
    return None if given is None else Answer(item, int(given["option"]), given["note"])


def command_in(text: str) -> Answer | None:
    """What `answer <id> ...` gives, or None for a text that is no such command."""
    given = _COMMAND.fullmatch(text.strip())
    if given is None:
        return None
    item, rest = given["item"].lower(), given["rest"]
    return option_in(item, rest) or Answer(item, text=rest)


def _refused(why: object) -> str:
    return f"Not recorded: {why}"


def _recorded(item: Item) -> str:
    """What the room is told of an answered decision, from what the board holds."""
    result = item.result or {}
    option, note = result.get("option"), result.get("note")
    return (
        f"Recorded: decision {item.id} is answered with "
        + ("" if option is None else f"{option}. ")
        + f"{result.get('answer')}"
        + ("" if note is None else f" (note: {note})")
    )


class RoomReader:
    def __init__(
        self,
        store: Store,
        matrix: Matrix,
        operations: OperationsRoom,
        verbs: Verbs,
        operator: str,
        account: str,
    ) -> None:
        """`operator` is the operator's username on the board, and `account` their Matrix ID."""
        self._store = store
        self._matrix = matrix
        self._operations = operations
        self._verbs = verbs
        self._identity = Identity(Caller(Tier.OPERATOR, f"human:{operator}"), operator_typed=True)
        self._account = account
        # Why the last pass failed, so that one reason is logged once.
        self._failing: str | None = None

    async def run(self) -> None:
        """Read what is new, for as long as the server runs."""
        log.info("the reader of the Operations room started")
        while True:
            try:
                wait = await self.read_due()
            except Exception:
                log.exception("the reader of the Operations room failed")
                wait = ERROR_SECONDS
            await asyncio.sleep(max(wait, POLL_SECONDS))

    async def read_due(self) -> float:
        """One pass: every new message of the operator's. Answers how many seconds to wait
        before the next, 0 for no longer than usual."""
        try:
            await self._read()
        except MatrixError as exc:
            if exc.code != self._failing:
                log.warning("[MATRIX] room=operations verb=read-failed reason=%s", exc.code)
            self._failing = exc.code
            return min(max(exc.retry_after or 0.0, ERROR_SECONDS), MAX_WAIT_SECONDS)
        self._failing = None
        return 0.0

    async def _read(self) -> None:
        room = await operations_room(self._matrix, self._operations)
        position = await self._store.read_position(CALLER, room)
        if position is None:
            # What was written before the board read the room is no answer to it.
            await self._store.read_to(CALLER, room, None, await self._matrix.end_of(room))
            return
        for _ in range(MAX_MESSAGES):
            read = await self._matrix.read_on(room, position, self._account)
            if read is None:
                return
            answer = None if read.message is None else await self._answer_in(room, read.message)
            if answer is None:
                moved = await self._store.read_to(CALLER, room, position, read.position)
            else:
                said = await self._record(answer)
                moved = await self._store.read_to(
                    CALLER, room, position, read.position, answer.item, said
                )
            if not moved:
                # Another process is done with the message: a rollout's old or new one.
                return
            position = read.position

    async def _answer_in(self, room: str, message: Message) -> Answer | None:
        """The answer a message gives, or None for conversation. The server was asked for the
        operator's messages only, and it is checked here all the same."""
        # The database takes no NUL, so a text with one could never be recorded.
        if message.sender != self._account or "\0" in message.text:
            return None
        command = command_in(message.text)
        if command is not None or message.about is None:
            return command
        # Looked up for a text that picks an option only. The item is the one the post itself
        # names, which the board wrote: the count of decisions names none.
        if option_in("", message.text) is None:
            return None
        told = await self._matrix.told_in(room, message.about)
        if told is None or told.get("kind") != "decision" or "item" not in told:
            return None
        return option_in(told["item"], message.text)

    async def _record(self, answer: Answer) -> str:
        """Answer the decision, and say what became of it."""
        if answer.text is not None and answer.text[0] in "0123456789":
            # It may be an option in a form the board does not know, and a close is final.
            return _refused(
                "a text that starts with a number may be meant as an option. Give the number "
                "alone or as `1, but ...` or `1: ...`, or start the text with a word"
            )
        if len(answer.text or answer.note or "") > MAX_TEXT:
            return _refused(f"a text or a note has at most {MAX_TEXT} characters")
        try:
            await self._verbs.answer(
                self._identity, answer.item, answer.option, answer.text, answer.note
            )
        except FactMissing as exc:
            return _refused(
                f"option {exc.option} asks for a fact, which can't be given in this room: "
                f"{exc.label}. Answer it with the board's answer tool"
            )
        except (ToolError, StoreError) as exc:
            if not await self._stands(answer):
                return _refused(exc)
        return _recorded(await self._store.get_item(self._identity.caller, answer.item))

    async def _stands(self, answer: Answer) -> bool:
        """Whether the operator has given the decision this very answer: this message's own, when
        the reader stopped before it was done with it."""
        try:
            item = await self._store.get_item(self._identity.caller, answer.item)
        except StoreError:
            return False
        result = item.result or {}
        return (
            item.resolution is Resolution.ANSWERED
            and item.closed_by == self._identity.caller.identity
            and (result.get("option"), result.get("note")) == (answer.option, answer.note)
            and answer.text in (None, result.get("answer"))
        )


def reader_for(
    settings: ServerSettings, store: Store, matrix: Matrix, verbs: Verbs
) -> RoomReader | None:
    """The reader of the Operations room, or None while that room is not configured: the board
    then reads no message."""
    account = settings.matrix_operator()
    if settings.matrix is None or settings.matrix.operations is None or account is None:
        return None
    return RoomReader(store, matrix, settings.matrix.operations, verbs, settings.operator, account)
