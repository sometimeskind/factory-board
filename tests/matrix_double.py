"""A Synapse in memory behind the `Matrix` protocol, with what the sender relies on: a send is
one message per transaction ID, a room creation is not repeatable, and a room the bot is not
in answers 403. Every ID is invented."""

from __future__ import annotations

from dataclasses import dataclass, field

from factory_board.matrix import MatrixError, Message, Read

DOWN = MatrixError("Synapse could not be reached", "unreachable")
BOT = "@factory:example.test"


@dataclass(frozen=True)
class Sent:
    """A message as it was sent: its event's ID, and how it was sent."""

    id: str
    text: str
    notice: bool = False
    thread: str | None = None
    event: dict[str, str] | None = None


@dataclass
class Room:
    name: str
    key: str
    space: str | None = None
    messages: list[str] = field(default_factory=list[str])
    # The same messages, with how each was sent.
    sent: list[Sent] = field(default_factory=list[Sent])
    # What others wrote in it.
    written: list[Message] = field(default_factory=list[Message])
    # Who made it, and whether the bot is in it.
    maker: str = BOT
    joined: bool = True
    children: set[str] = field(default_factory=set[str])
    # The operator's membership, and how many invites they got.
    operator: str = "invite"
    invites: int = 1


class FakeMatrix:
    def __init__(self) -> None:
        self.rooms: dict[str, Room] = {}
        # The room each alias names.
        self.aliases: dict[str, str] = {}
        # Every call, by name.
        self.calls: list[str] = []
        # Raised by a call of this name, instead of doing it ("*": by every call).
        self.refuse: dict[str, Exception] = {}
        # Raised by the next call of this name, after it was done: the answer was lost.
        self.lose: dict[str, Exception] = {}
        self._made = 0
        self._sent: dict[tuple[str, str], str] = {}

    def _call(self, name: str) -> None:
        self.calls.append(name)
        for refused in (name, "*"):
            if refused in self.refuse:
                raise self.refuse[refused]

    def _done(self, name: str) -> None:
        if name in self.lose:
            raise self.lose.pop(name)

    def _in(self, room: str) -> Room:
        if room not in self.rooms or not self.rooms[room].joined:
            raise MatrixError("the bot is not in the room", "M_FORBIDDEN", 403)
        return self.rooms[room]

    def incidents(self) -> list[Room]:
        """The rooms that are no Space."""
        return [room for room in self.rooms.values() if room.key != "space:incidents"]

    def only(self) -> Room:
        (room,) = self.incidents()
        return room

    def write(
        self,
        room: str,
        sender: str,
        text: str,
        about: str | None = None,
        replied_to: str | None = None,
    ) -> None:
        """Somebody writes in a room: in the thread of `about`, and there as a reply to
        `replied_to` when it is given. A reply outside a thread names one message as both."""
        written = self.rooms[room].written
        written.append(Message(f"$written{len(written)}", sender, text, about, replied_to))

    async def whoami(self) -> str:
        self._call("whoami")
        return BOT

    async def create_room(self, name: str, key: str, space: str | None = None) -> str:
        self._call("create_room")
        self._made += 1
        room = f"!room{self._made}"
        self.rooms[room] = Room(name, key, space)
        self._done("create_room")
        return room

    async def create_space(self, name: str, key: str) -> str:
        self._call("create_space")
        self._made += 1
        room = f"!space{self._made}"
        self.rooms[room] = Room(name, key)
        self._done("create_space")
        return room

    async def joined_rooms(self) -> list[str]:
        self._call("joined_rooms")
        return [room for room, there in self.rooms.items() if there.joined]

    async def key_of(self, room: str) -> str | None:
        self._call("key_of")
        return self._in(room).key

    async def ensure_invited(self, room: str) -> None:
        self._call("ensure_invited")
        there = self._in(room)
        if there.operator not in ("join", "invite"):
            there.operator = "invite"
            there.invites += 1
        self._done("ensure_invited")

    async def add_to_space(self, space: str, room: str) -> str:
        self._call("add_to_space")
        self._in(space).children.add(room)
        self._done("add_to_space")
        return "$child"

    async def room_of(self, alias: str) -> str | None:
        self._call("room_of")
        return self.aliases.get(alias)

    async def maker_of(self, room: str) -> str | None:
        self._call("maker_of")
        return self._in(room).maker

    async def send(
        self,
        room: str,
        txn_id: str,
        text: str,
        *,
        notice: bool = False,
        thread: str | None = None,
        event: dict[str, str] | None = None,
    ) -> str:
        self._call("send")
        there = self._in(room)
        if (room, txn_id) not in self._sent:
            sent = f"$message{len(self._sent)}"
            there.messages.append(text)
            there.sent.append(Sent(sent, text, notice, thread, event))
            self._sent[room, txn_id] = sent
        self._done("send")
        return self._sent[room, txn_id]

    async def end_of(self, room: str) -> str:
        self._call("end_of")
        return f"t{len(self._in(room).written)}"

    async def read_on(self, room: str, position: str, sender: str) -> Read | None:
        """Everybody's messages, as from a server that pays the sender no heed."""
        self._call("read_on")
        written, at = self._in(room).written, int(position[1:])
        return Read(f"t{at + 1}", written[at]) if at < len(written) else None

    async def told_in(self, room: str, event: str) -> dict[str, str] | None:
        self._call("told_in")
        return next((one.event for one in self._in(room).sent if one.id == event), None)
