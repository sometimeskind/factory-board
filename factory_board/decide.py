"""The form on Decide: what it holds about each decision, and which answer that makes.

One form has every open decision (homelab#4907), and it is sent three ways: to be reviewed, to
be changed again, and, from the review, to be stored. Each time this module reads it. It stores
nothing: factory_board/web.py sends each answer with the `answer` verb, whose rules decide.

The fields, each with the decision's ID in its name:

- `option.<id>`: an option's number from 1, `NONE` for none of them, or `OPEN` to leave the
  decision open, which takes a tap on an option back without a script;
- `note.<id>`: the note that goes with the chosen option;
- `text.<id>`: the answer in the operator's own words, when no option fits;
- `fact.<id>.<number>`: the fact that this option asks for.

What was typed and can't be sent with the answer is never dropped without a word: the decision is
then not sent, and the review says why.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from factory_board.overview import OperatorEntry, Overview
from factory_board.server import MAX_TEXT

NONE = "none"
OPEN = "open"

_FIELD = re.compile(r"(option|note|text|fact)\.([a-z0-9]{8})(?:\.([1-9][0-9]?))?")
_OPTION = re.compile(rf"{NONE}|{OPEN}|[1-9][0-9]?")


class NotSendable(Exception):
    """What the form holds about a decision makes no answer, and why."""


@dataclass(frozen=True)
class Answer:
    """An answer as the `answer` verb takes it."""

    option: int | None = None
    text: str | None = None
    note: str | None = None
    fact: str | None = None


@dataclass(frozen=True)
class Typed:
    """What the form holds about one decision."""

    item: str
    # By the field's name in the form, without the fields that are blank.
    fields: Mapping[str, str]

    @property
    def option(self) -> str:
        """The choice: an option's number, `NONE`, `OPEN`, or empty while nothing is chosen."""
        return self.fields.get(f"option.{self.item}", "")

    @property
    def note(self) -> str:
        return self.fields.get(f"note.{self.item}", "")

    @property
    def text(self) -> str:
        return self.fields.get(f"text.{self.item}", "")

    def fact(self, option: int) -> str:
        return self.fields.get(f"fact.{self.item}.{option}", "")

    @property
    def words(self) -> tuple[str, ...]:
        """All that was written, and not chosen."""
        return tuple(value for name, value in self.fields.items() if not name.startswith("option."))

    @property
    def blank(self) -> bool:
        """Whether the decision was left alone, or chosen to stay open with nothing written."""
        return self.option in ("", OPEN) and not self.words

    def answer(self) -> Answer:
        """The answer it makes, or NotSendable."""
        if any(len(written) > MAX_TEXT or "\0" in written for written in self.words):
            # Postgres stores no text with a NUL.
            raise NotSendable(
                f"a note, a text and a fact each have at most {MAX_TEXT} characters, and no NUL"
            )
        if self.option == OPEN:
            raise NotSendable("you chose to leave it open")
        facts = {
            int(name.rpartition(".")[2]): value
            for name, value in self.fields.items()
            if name.startswith("fact.")
        }
        if self.option in ("", NONE):
            if self.note or facts:
                raise NotSendable("no option is chosen, and a note or a fact goes with an option")
            if not self.text:
                raise NotSendable("none of the options is chosen, and no text says what instead")
            return Answer(text=self.text)
        number = int(self.option)
        if self.text:
            raise NotSendable("it has both an option and a text of your own: keep one of them")
        if facts.keys() - {number}:
            raise NotSendable("a fact is written for an option that is not the chosen one")
        return Answer(option=number, note=self.note or None, fact=facts.get(number))


@dataclass(frozen=True)
class Line:
    """A decision on the review."""

    typed: Typed
    # None when it is not open any more.
    entry: OperatorEntry | None
    # What is sent, or why nothing is.
    answer: Answer | None
    why: str | None = None


def typed_in(form: Mapping[str, str]) -> tuple[Typed, ...]:
    """What the form holds, by decision and in its order, each value without the blanks around it
    and with the line ends a browser sends as CRLF put back. A ValueError for a field that
    Decide's form does not have."""
    found: dict[str, dict[str, str]] = {}
    for name, sent in form.items():
        named = _FIELD.fullmatch(name)
        if named is None or (named[1] == "fact") != (named[3] is not None):
            raise ValueError("a field that is not Decide's")
        value = sent.replace("\r\n", "\n").strip()
        if named[1] == "option" and not _OPTION.fullmatch(value):
            raise ValueError("a choice that is not Decide's")
        fields = found.setdefault(named[2], {})
        if value:
            fields[name] = value
    return tuple(Typed(item, fields) for item, fields in found.items())


def _checked(typed: Typed, entry: OperatorEntry | None) -> Answer:
    """The answer, held against the decision as the board has it now. It spares the operator a
    refusal, and is no rule: the verb checks again when the answer is sent."""
    if entry is None:
        raise NotSendable("this decision is not open any more")
    if "answer" not in entry.verbs:
        raise NotSendable("this decision can't be answered now")
    answer = typed.answer()
    if answer.option is not None:
        if answer.option > len(entry.options):
            raise NotSendable(f"it has {len(entry.options)} options")
        label = entry.fact_labels[answer.option - 1]
        if label is not None and answer.fact is None:
            raise NotSendable(f"option {answer.option} asks for a fact: {label}")
        if label is None and answer.fact is not None:
            raise NotSendable(f"option {answer.option} asks for no fact")
    return answer


def lines_of(typed: Sequence[Typed], overview: Overview) -> tuple[Line, ...]:
    """The review: every decision that was not left blank, with the answer that would be sent for it or why
    there is none."""
    entries = {entry.id: entry for stream in overview.streams for entry in stream.decisions}
    lines: list[Line] = []
    for one in typed:
        if one.blank:
            continue
        entry = entries.get(one.item)
        try:
            lines.append(Line(one, entry, _checked(one, entry)))
        except NotSendable as exc:
            lines.append(Line(one, entry, None, str(exc)))
    return tuple(lines)
