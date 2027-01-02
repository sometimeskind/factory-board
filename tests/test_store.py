"""The store, as each tier, against a real Postgres through board_app."""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from typing import Any

import psycopg
import pytest
from helpers import (
    DISPATCHER,
    NIGHTLY,
    OPERATOR,
    OTHER_SESSION,
    RECONCILER,
    REPO,
    RUN,
    SESSION,
    SHA_A,
    SHA_B,
    insert_stage_row,
    issue,
    keyed,
    manual,
    pr,
    pr_approve,
    stage,
)
from psycopg import errors
from psycopg.types.json import Jsonb

from factory_board import metrics
from factory_board.store import (
    ID_ALPHABET,
    Caller,
    InvalidItem,
    Item,
    ItemClosed,
    ItemNotFound,
    ItemWaiting,
    MarkRefused,
    NewItem,
    NotClaimHolder,
    NotPermitted,
    Pool,
    Resolution,
    Stats,
    Store,
    StoreError,
    Subject,
    Tier,
    make_pool,
    new_item_id,
)

EVERY_CALLER = [OPERATOR, SESSION, RUN, RECONCILER]


async def count(pool: Pool) -> int:
    """Rows in items, counted as the operator on the pool's one connection."""
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SET LOCAL ROLE board_operator")
        row = await (await conn.execute("SELECT count(*) FROM items")).fetchone()
    assert row is not None
    return row[0]


# Callers and IDs


def test_an_identity_must_fit_its_tier() -> None:
    for tier, identity in [
        (Tier.OPERATOR, "session:0a1b2c3d"),
        (Tier.AGENT, "human:operator"),
        (Tier.AGENT, "process:reconciler"),
        (Tier.PROCESS, "run:20260101-work-01"),
        (Tier.PROCESS, "reconciler"),
    ]:
        with pytest.raises(ValueError, match="identity starts with"):
            Caller(tier, identity)


def test_a_new_id_is_eight_characters_without_look_alikes() -> None:
    ids = {new_item_id() for _ in range(500)}
    assert len(ids) == 500
    assert all(re.fullmatch(r"[a-hjkmnp-z2-9]{8}", item_id) for item_id in ids)
    assert not set("01ilo") & set(ID_ALPHABET)
    assert len(set(ID_ALPHABET)) == len(ID_ALPHABET) == 31


# Create, get and list


async def test_create_then_get(store: Store) -> None:
    new = NewItem(
        assignee="operator",
        kind="manual",
        subject=issue(101),
        fields={"command": "make widgets"},
        machine="workstation",
        claimed_by=OPERATOR.identity,
        urgent=True,
        operator_typed=True,
    )
    created = await store.create_item(SESSION, new)
    assert created.existing is False
    item = created.item
    assert re.fullmatch(r"[a-hjkmnp-z2-9]{8}", item.id)
    assert item.subject == Subject("issue", "101", "example/repo")
    assert (item.assignee, item.kind, item.machine) == ("operator", "manual", "workstation")
    assert item.fields == {"command": "make widgets"}
    assert item.claimed_by == "human:operator"
    assert item.created_by == "session:0a1b2c3d"
    assert (item.created_run, item.operator_typed, item.urgent) == ("0a1b2c3d", True, True)
    assert item.is_open and item.resolution is None and item.result is None
    assert (item.expiries, item.releases, item.reasons, item.input_hash) == (0, 0, (), None)
    assert item.head_sha_moves == ()
    assert (item.holds, item.after, item.waiting_on) == (True, (), ())
    assert item.claim_expires is None and item.not_before is None
    assert abs(datetime.now(UTC) - item.created_at) < timedelta(minutes=1)
    for caller in EVERY_CALLER:
        assert await store.get_item(caller, item.id) == item


async def test_get_of_a_missing_item(store: Store) -> None:
    with pytest.raises(ItemNotFound):
        await store.get_item(OPERATOR, "zzzzzzzz")


@pytest.mark.parametrize(
    "new",
    [
        NewItem(assignee="somebody", kind="manual", subject=issue(101)),
        NewItem(assignee="operator", kind="wish", subject=issue(101)),
        NewItem(assignee="operator", kind="manual", subject=issue(101), claimed_by="operator"),
        replace(manual(), machine="toaster"),
        replace(manual(), subject=None),
        # The operator's item is held by a person or a process, never by its writer.
        NewItem(assignee="operator", kind="manual", subject=issue(101)),
        NewItem(
            assignee="operator", kind="manual", subject=issue(101), claimed_by=SESSION.identity
        ),
    ],
)
async def test_create_of_a_bad_item_is_refused(store: Store, pool: Pool, new: NewItem) -> None:
    with pytest.raises(InvalidItem, match="refused by items_"):
        await store.create_item(SESSION, new)
    assert await count(pool) == 0


async def test_provenance_comes_from_the_caller(store: Store) -> None:
    """An agent's item carries its own run or session; it can't name another."""
    by_session = (await store.create_item(SESSION, manual(101))).item
    by_run = (await store.create_item(RUN, manual(102))).item
    by_process = (await store.create_item(RECONCILER, manual(103))).item
    by_operator = (await store.create_item(OPERATOR, manual(104))).item
    assert (by_session.created_by, by_session.created_run) == ("session:0a1b2c3d", "0a1b2c3d")
    assert (by_run.created_by, by_run.created_run) == ("run:20260101-work-01", "20260101-work-01")
    assert (by_process.created_by, by_process.created_run) == ("process:reconciler", None)
    assert (by_operator.created_by, by_operator.created_run) == ("human:operator", None)
    with pytest.raises(NotPermitted):
        await store.create_item(SESSION, replace(manual(105), created_run="9z8y7x6w"))
    with pytest.raises(NotPermitted):
        await store.create_item(RECONCILER, replace(manual(105), operator_typed=True))


async def test_a_bad_id_is_refused(pool: Pool) -> None:
    with pytest.raises(InvalidItem, match="items_id_format"):
        await Store(pool, new_id=lambda: "NOT-AN-ID").create_item(SESSION, manual())


async def test_an_id_collision_is_retried(pool: Pool) -> None:
    ids = chain(["aaaaaaaa", "aaaaaaaa", "aaaaaaaa", "bbbbbbbb"], repeat("cccccccc"))
    store = Store(pool, new_id=lambda: next(ids))
    first = await store.create_item(OPERATOR, manual(101))
    second = await store.create_item(OPERATOR, manual(102))
    assert (first.item.id, first.existing) == ("aaaaaaaa", False)
    assert (second.item.id, second.existing) == ("bbbbbbbb", False)
    assert second.item.subject == issue(102)
    assert await store.get_item(OPERATOR, "aaaaaaaa") == first.item


async def test_an_id_that_never_frees_gives_up(pool: Pool) -> None:
    store = Store(pool, new_id=lambda: "aaaaaaaa")
    await store.create_item(OPERATOR, manual(101))
    with pytest.raises(StoreError, match="no free item ID"):
        await store.create_item(OPERATOR, manual(102))
    assert await count(pool) == 1


async def test_list_open(store: Store) -> None:
    later = datetime.now(UTC) + timedelta(days=3)
    earlier = datetime.now(UTC) - timedelta(days=3)
    first = (await store.create_item(SESSION, manual(101))).item
    urgent = (await store.create_item(SESSION, replace(manual(102), urgent=True))).item
    deferred = (await store.create_item(SESSION, replace(manual(103), not_before=later))).item
    due = (await store.create_item(SESSION, replace(manual(104), not_before=earlier))).item
    closed = (await store.create_item(SESSION, manual(105))).item
    work = (await store.create_item(SESSION, stage("work", 101))).item
    await store.close_item(OPERATOR, closed.id, Resolution.DONE)

    # The close of issue 105's last item woke assess for it.
    (woken,) = await store.list_open(SESSION, assignee="assess")
    # Urgent first, then the oldest; nothing deferred, nothing closed.
    assert await store.list_open(OPERATOR) == [urgent, first, due, work, woken]
    assert await store.list_open(RECONCILER, assignee="operator") == [urgent, first, due]
    assert await store.list_open(SESSION, assignee="work") == [work]
    assert await store.list_open(SESSION, assignee="review") == []
    assert await store.list_open(OPERATOR, assignee="operator", include_deferred=True) == [
        urgent,
        first,
        deferred,
        due,
    ]
    everything = await store.list_open(OPERATOR, include_deferred=True)
    assert closed.id not in [item.id for item in everything]
    assert len(everything) == 6


# The uniqueness rules: a create is safe to run twice


async def test_the_operator_gets_several_items_on_one_issue(store: Store, pool: Pool) -> None:
    first = await store.create_item(SESSION, manual(101))
    second = await store.create_item(SESSION, manual(101))
    third = await store.create_item(
        OTHER_SESSION,
        NewItem(
            assignee="operator",
            kind="decision",
            subject=issue(101),
            fields={"options": []},
            claimed_by=OPERATOR.identity,
        ),
    )
    assert [c.existing for c in (first, second, third)] == [False, False, False]
    assert len({first.item.id, second.item.id, third.item.id}) == 3
    assert await count(pool) == 3


async def test_a_second_open_stage_item_returns_the_first(store: Store, pool: Pool) -> None:
    first = await store.create_item(RECONCILER, stage("assess", 101))
    again = await store.create_item(
        SESSION, replace(stage("assess", 101), urgent=True, reasons=("edited",), input_hash="h2")
    )
    assert again.existing is True
    # The item that was there, untouched by the second create.
    assert again.item == first.item
    assert again.item.created_by == "process:reconciler"
    assert await count(pool) == 1
    # Another stage, another issue and another repo are not in its way.
    for other in (
        stage("work", 101),
        stage("assess", 102),
        replace(stage("assess", 101), subject=issue(101, "example/other")),
    ):
        assert (await store.create_item(RECONCILER, other)).existing is False
    assert await count(pool) == 4


async def test_a_stage_item_can_follow_a_closed_one(store: Store) -> None:
    first = await store.create_item(RECONCILER, stage("assess", 101, held_by=RUN.identity))
    await store.close_item(RUN, first.item.id, Resolution.DONE, {"outcome": "work"})
    second = await store.create_item(RECONCILER, stage("assess", 101))
    assert second.existing is False
    assert second.item.id != first.item.id


async def test_a_second_open_pr_item_returns_the_first(store: Store, pool: Pool) -> None:
    first = await store.create_item(SESSION, pr_approve(202))
    again = await store.create_item(OTHER_SESSION, pr_approve(202))
    assert (again.existing, again.item) == (True, first.item)
    # One open item of either kind per PR.
    as_merge = await store.create_item(RECONCILER, pr_approve(202, kind="pr-merge"))
    assert (as_merge.existing, as_merge.item) == (True, first.item)
    assert await count(pool) == 1
    assert (await store.create_item(SESSION, pr_approve(203))).existing is False
    other_repo = replace(pr_approve(202), subject=pr(202, "example/other"))
    assert (await store.create_item(SESSION, other_repo)).existing is False


@pytest.mark.parametrize("caller", [SESSION, RECONCILER], ids=lambda c: c.identity)
async def test_a_second_pr_item_with_a_new_head_moves_the_sha_only(
    store: Store, pool: Pool, caller: Caller
) -> None:
    """A second push: the open item the operator holds gets the new head, and nothing else."""
    first = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    newer = replace(
        pr_approve(202, SHA_B),
        fields={"head_sha": SHA_B, "why": "a different reason"},
        urgent=True,
        machine="workstation",
    )
    again = await store.create_item(caller, newer)
    assert again.existing is True
    moves = again.item.head_sha_moves
    assert [(m["from"], m["to"], m["by"]) for m in moves] == [(SHA_A, SHA_B, caller.identity)]
    assert again.item == replace(
        first, fields={**first.fields, "head_sha": SHA_B}, head_sha_moves=moves
    )
    assert await store.get_item(OPERATOR, first.id) == again.item
    assert await count(pool) == 1


async def test_the_operator_s_second_pr_item_moves_nothing(store: Store) -> None:
    """The operator does not push, and the function is not theirs to call."""
    first = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    again = await store.create_item(OPERATOR, pr_approve(202, SHA_B))
    assert (again.existing, again.item) == (True, first)


async def test_a_pr_item_can_follow_a_closed_one(store: Store) -> None:
    first = await store.create_item(SESSION, pr_approve(202, SHA_A))
    await store.close_item(OPERATOR, first.item.id, Resolution.SUPERSEDED)
    second = await store.create_item(SESSION, pr_approve(202, SHA_B))
    assert second.existing is False
    assert second.item.fields["head_sha"] == SHA_B
    assert (await store.get_item(SESSION, first.item.id)).fields["head_sha"] == SHA_A


async def test_a_second_open_item_per_key_returns_the_first(store: Store, pool: Pool) -> None:
    first = await store.create_item(NIGHTLY, keyed("finding:widget-press-hot"))
    again = await store.create_item(
        NIGHTLY, replace(keyed("finding:widget-press-hot"), fields={"options": ["other"]})
    )
    assert (again.existing, again.item) == (True, first.item)
    assert first.item.subject is None
    assert (await store.create_item(NIGHTLY, keyed("finding:widget-press-cold"))).existing is False
    assert await count(pool) == 2

    await store.close_item(OPERATOR, first.item.id, Resolution.ANSWERED, {"answer": "cool it"})
    after = await store.create_item(NIGHTLY, keyed("finding:widget-press-hot"))
    assert after.existing is False
    assert after.item.id != first.item.id
    assert await count(pool) == 3


async def test_two_creates_at_once_make_one_item(migrated: None, app_url: str) -> None:
    """Two connections insert the same stage item together: one wins, the other gets it back."""
    async with make_pool(app_url, min_size=4, max_size=4) as several:
        store = Store(several)
        created = await asyncio.gather(
            *(store.create_item(RECONCILER, stage("assess", 101)) for _ in range(8))
        )
        assert sorted(c.existing for c in created) == [False] + [True] * 7
        assert len({c.item.id for c in created}) == 1
        assert await count(several) == 1


# Close: an item is closed by its claim holder


@pytest.mark.parametrize(
    ("closer", "holder", "allowed"),
    [
        (OPERATOR, "human:operator", True),
        (OPERATOR, "process:reconciler", True),
        (OPERATOR, "session:0a1b2c3d", True),
        (OPERATOR, None, True),
        (SESSION, "session:0a1b2c3d", True),
        (SESSION, "session:9z8y7x6w", False),
        (SESSION, "run:20260101-work-01", False),
        (SESSION, None, False),
        (SESSION, "human:operator", False),
        (SESSION, "process:reconciler", False),
        (RUN, "run:20260101-work-01", True),
        (RUN, "session:0a1b2c3d", False),
        (RUN, "human:operator", False),
        (RECONCILER, "process:reconciler", True),
        (RECONCILER, "process:nightly", False),
        (RECONCILER, "human:operator", False),
        (RECONCILER, "session:0a1b2c3d", False),
        # The reconciler closes a stage item nobody holds; no other process does.
        (RECONCILER, None, True),
        (NIGHTLY, None, False),
        (NIGHTLY, "process:nightly", True),
        (NIGHTLY, "process:reconciler", False),
    ],
    ids=lambda v: v.identity if isinstance(v, Caller) else str(v),
)
async def test_who_may_close_whose_item(
    store: Store, closer: Caller, holder: str | None, allowed: bool
) -> None:
    """An item is closed by its claim holder, or by the operator."""
    if holder is not None and holder.startswith(("human:", "process:")):
        new = manual(101, held_by=holder)
    else:
        new = stage("work", 101, held_by=holder)
    item = (await store.create_item(RECONCILER, new)).item
    if not allowed:
        with pytest.raises(NotClaimHolder, match=f"item {item.id} is held by {holder or 'nobody'}"):
            await store.close_item(closer, item.id, Resolution.DONE, {"note": "widgets made"})
        assert await store.get_item(OPERATOR, item.id) == item
        return
    closed = await store.close_item(closer, item.id, Resolution.DONE, {"note": "widgets made"})
    assert closed.closed_at is not None and not closed.is_open
    assert closed.resolution is Resolution.DONE
    assert closed.result == {"note": "widgets made"}
    # The board writes who closed it: the closer, whoever held it (migrations/0026).
    assert closed == replace(
        item,
        closed_at=closed.closed_at,
        resolution=Resolution.DONE,
        result=closed.result,
        closed_by=closer.identity,
    )
    assert await store.get_item(SESSION, item.id) == closed


@pytest.mark.parametrize("resolution", list(Resolution))
async def test_close_with_each_resolution(store: Store, resolution: Resolution) -> None:
    item = (await store.create_item(SESSION, manual())).item
    closed = await store.close_item(OPERATOR, item.id, resolution)
    assert (closed.resolution, closed.result) == (resolution, None)


def test_there_are_five_resolutions() -> None:
    assert sorted(Resolution) == ["answered", "done", "rejected", "replied", "superseded"]


async def test_close_of_a_missing_item(store: Store) -> None:
    with pytest.raises(ItemNotFound):
        await store.close_item(OPERATOR, "zzzzzzzz", Resolution.DONE)


async def test_a_closed_item_stays_as_it_is(store: Store) -> None:
    """There is no undo: every write on a closed item is refused, for every tier."""
    item = (await store.create_item(SESSION, pr_approve(202))).item
    closed = await store.close_item(OPERATOR, item.id, Resolution.DONE, {"note": "approved"})
    for caller in (OPERATOR, SESSION, RECONCILER):
        with pytest.raises(ItemClosed):
            await store.close_item(caller, item.id, Resolution.REJECTED, {"note": "no"})
    with pytest.raises(ItemClosed):
        await store.set_urgent(OPERATOR, item.id, True)
    with pytest.raises(ItemClosed):
        await store.set_not_before(OPERATOR, item.id, datetime.now(UTC))
    for caller in (SESSION, RECONCILER):
        with pytest.raises(ItemClosed):
            await store.set_head_sha(caller, item.id, pr(202), SHA_B)
    assert await store.get_item(OPERATOR, item.id) == closed


async def test_the_trigger_s_refusal_is_a_closed_item(store: Store) -> None:
    """A write that gets past the store's own `closed_at IS NULL` still ends as ItemClosed."""
    item = (await store.create_item(RECONCILER, stage("work", 101, held_by=SESSION.identity))).item
    await store.close_item(SESSION, item.id, Resolution.DONE)
    with pytest.raises(ItemClosed, match="is closed and cannot be changed"):
        async with store._as(SESSION) as conn:  # pyright: ignore[reportPrivateUsage]
            await conn.execute("UPDATE items SET result = '{}' WHERE id = %s", (item.id,))


# After: an item waits while an item it is after is open


async def after(store: Store, new: NewItem, *before: str, by: Caller = SESSION) -> str:
    """Create an item after the items named, and return its ID."""
    return (await store.create_item(by, replace(new, after=before))).item.id


async def test_an_item_carries_what_it_is_after_and_waits_on_it(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = (await store.create_item(RECONCILER, manual(102))).item
    created = await store.create_item(SESSION, replace(manual(103), after=(second.id, first.id)))
    third = created.item
    both = tuple(sorted([first.id, second.id]))
    assert created.existing is False
    assert (third.after, third.waiting_on) == (both, both)
    assert third.is_open
    for caller in EVERY_CALLER:
        assert await store.get_item(caller, third.id) == third
    # What it is after says nothing about the items before it.
    assert await store.get_item(OPERATOR, first.id) == first
    assert (first.after, first.waiting_on) == ((), ())


async def test_an_item_after_two_waits_for_both(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = (await store.create_item(SESSION, manual(102))).item
    third = await after(store, manual(103), first.id, second.id)
    both = tuple(sorted([first.id, second.id]))

    await store.close_item(OPERATOR, first.id, Resolution.DONE)
    waiting = await store.get_item(OPERATOR, third)
    assert (waiting.after, waiting.waiting_on) == (both, (second.id,))
    with pytest.raises(ItemWaiting):
        await store.close_item(OPERATOR, third, Resolution.DONE)

    await store.close_item(OPERATOR, second.id, Resolution.DONE)
    free = await store.get_item(OPERATOR, third)
    # The edges stay; nothing on them is open any more.
    assert (free.after, free.waiting_on, free.is_open) == (both, (), True)
    assert (await store.close_item(OPERATOR, third, Resolution.DONE)).resolution is Resolution.DONE


@pytest.mark.parametrize(
    "resolution", [Resolution.DONE, Resolution.ANSWERED, Resolution.SUPERSEDED]
)
async def test_a_success_lets_go_of_what_waits_and_closes_nothing(
    store: Store, resolution: Resolution
) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = await after(store, manual(102), first.id)
    third = await after(store, manual(103), second)
    await store.close_item(OPERATOR, first.id, resolution)
    assert await store.list_cascaded(OPERATOR, first.id) == []
    released = await store.get_item(OPERATOR, second)
    assert (released.is_open, released.after, released.waiting_on) == (True, (first.id,), ())
    still = await store.get_item(OPERATOR, third)
    assert (still.is_open, still.waiting_on) == (True, (second,))
    listed = await store.list_open(OPERATOR, assignee="operator")
    assert [item.id for item in listed] == [second, third]


async def test_waiting_items_are_listed_last(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    waiting = await after(store, manual(102), first.id)
    waiting_urgent = await after(store, replace(manual(103), urgent=True), first.id)
    plain = (await store.create_item(SESSION, manual(104))).item
    urgent = (await store.create_item(SESSION, replace(manual(105), urgent=True))).item
    # Not hidden: after the others, and among themselves urgent first, then the oldest.
    listed = [item.id for item in await store.list_open(OPERATOR)]
    assert listed == [urgent.id, first.id, plain.id, waiting_urgent, waiting]

    await store.close_item(OPERATOR, first.id, Resolution.DONE)
    listed = [item.id for item in await store.list_open(OPERATOR, assignee="operator")]
    assert listed == [waiting_urgent, urgent.id, waiting, plain.id]


@pytest.mark.parametrize("resolution", [Resolution.DONE, Resolution.ANSWERED])
async def test_a_waiting_item_is_not_closed_as_a_success(
    store: Store, resolution: Resolution
) -> None:
    """Not by the operator and not by its holder: what it waits on has not happened."""
    first = (await store.create_item(SESSION, manual(101))).item
    theirs = await after(store, manual(102), first.id)
    held = await after(store, stage("work", 103, held_by=RUN.identity), first.id)
    for closer, item_id in [(OPERATOR, theirs), (OPERATOR, held), (RUN, held)]:
        before = await store.get_item(OPERATOR, item_id)
        with pytest.raises(
            ItemWaiting, match=f"item {item_id} waits on {first.id} and cannot be closed"
        ):
            await store.close_item(closer, item_id, resolution, {"note": "widgets made"})
        assert await store.get_item(OPERATOR, item_id) == before
    # Whoever may not close it at all is told that, as before.
    with pytest.raises(NotClaimHolder):
        await store.close_item(SESSION, held, resolution)


async def test_a_waiting_item_can_be_superseded(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = await after(store, manual(102), first.id)
    third = await after(store, manual(103), second)
    closed = await store.close_item(OPERATOR, second, Resolution.SUPERSEDED)
    # A closed item waits on nothing, whatever is still open before it.
    assert (closed.resolution, closed.after, closed.waiting_on) == (
        Resolution.SUPERSEDED,
        (first.id,),
        (),
    )
    # Superseded is no failure: the item after it is let go, and the one before is untouched.
    assert (await store.get_item(OPERATOR, third)).waiting_on == ()
    assert (await store.get_item(OPERATOR, first.id)) == first


@pytest.mark.parametrize(
    ("closer", "holders"),
    [
        (OPERATOR, ("human:operator", "run:20260101-work-01", "process:nightly")),
        # A process and a run may close only what they hold; the rest is the board's act.
        (RECONCILER, ("process:reconciler", "run:20260101-work-01", "human:operator")),
        (RUN, ("run:20260101-work-01", None, "human:operator")),
    ],
    ids=lambda v: v.identity if isinstance(v, Caller) else None,
)
async def test_a_reject_closes_the_whole_chain_after_it(
    store: Store, closer: Caller, holders: tuple[str | None, ...]
) -> None:
    def held_by(number: int, holder: str | None) -> NewItem:
        if holder is not None and holder.startswith(("human:", "process:")):
            return manual(number, held_by=holder)
        return stage("work", number, held_by=holder)

    first = (await store.create_item(RECONCILER, held_by(101, holders[0]))).item
    second = await after(store, held_by(102, holders[1]), first.id, by=RECONCILER)
    third = await after(store, held_by(103, holders[2]), second, by=RECONCILER)
    done = (await store.create_item(RECONCILER, manual(104))).item
    await store.close_item(OPERATOR, done.id, Resolution.DONE)
    beside = await after(store, manual(105), done.id)
    other = (await store.create_item(SESSION, manual(106))).item
    if closer is not OPERATOR:
        for item_id in (second, third):
            with pytest.raises(NotClaimHolder):
                await store.close_item(closer, item_id, Resolution.SUPERSEDED)

    rejected = await store.close_item(closer, first.id, Resolution.REJECTED, {"reason": "no"})
    assert (rejected.resolution, rejected.result) == (Resolution.REJECTED, {"reason": "no"})
    cascaded = await store.list_cascaded(closer, first.id)
    assert [item.id for item in cascaded] == [second, third]
    for item in cascaded:
        assert item == await store.get_item(OPERATOR, item.id)
        assert (item.resolution, item.closed_at) == (Resolution.SUPERSEDED, rejected.closed_at)
        # The third names the first, whose close started it, and not the second.
        assert item.result == {"cause": "after", "item": first.id, "resolution": "rejected"}
    # Nothing else is touched: not what waits on an item that was done, not a bystander.
    listed = await store.list_open(OPERATOR, assignee="operator")
    assert [item.id for item in listed] == [beside, other.id]
    assert await store.list_cascaded(OPERATOR, done.id) == []
    assert await store.list_cascaded(OPERATOR, second) == []


async def test_a_reply_that_closes_cascades_like_a_reject(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = await after(store, stage("work", 102, held_by=RUN.identity), first.id)
    third = await after(store, manual(103), second)
    _, replied = await store.reply_and_close(OPERATOR, first.id, "did it another way")
    assert replied.resolution is Resolution.REPLIED
    cascaded = await store.list_cascaded(OPERATOR, first.id)
    assert [(item.id, item.resolution) for item in cascaded] == [
        (second, Resolution.SUPERSEDED),
        (third, Resolution.SUPERSEDED),
    ]
    assert cascaded[1].result == {"cause": "after", "item": first.id, "resolution": "replied"}
    # A reply that does not close is no close: nothing cascades.
    fourth = (await store.create_item(SESSION, manual(104))).item
    fifth = await after(store, manual(105), fourth.id)
    await store.add_reply(OPERATOR, fourth.id, "use the spare press")
    assert (await store.get_item(OPERATOR, fifth)).waiting_on == (fourth.id,)


@pytest.mark.parametrize("resolution", [Resolution.REJECTED, Resolution.REPLIED])
async def test_a_failed_waiting_item_takes_what_waits_on_it(
    store: Store, resolution: Resolution
) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = await after(store, manual(102), first.id)
    third = await after(store, manual(103), second)
    await store.close_item(OPERATOR, second, resolution)
    assert [item.id for item in await store.list_cascaded(OPERATOR, second)] == [third]
    assert await store.get_item(OPERATOR, first.id) == first


async def test_an_item_with_two_before_it_closes_when_one_is_rejected(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = (await store.create_item(SESSION, manual(102))).item
    third = await after(store, manual(103), first.id, second.id)
    fourth = await after(store, manual(104), third, second.id)
    await store.close_item(OPERATOR, first.id, Resolution.REJECTED)
    assert [item.id for item in await store.list_cascaded(OPERATOR, first.id)] == [third, fourth]
    assert await store.get_item(OPERATOR, second.id) == second


async def test_a_forged_result_is_not_a_cascade(store: Store) -> None:
    """A closer writes its own result; only the close's own moment makes it the cascade's."""
    first = (await store.create_item(SESSION, manual(101))).item
    forged = (await store.create_item(SESSION, manual(102))).item
    await store.close_item(
        OPERATOR,
        forged.id,
        Resolution.SUPERSEDED,
        {"cause": "after", "item": first.id, "resolution": "rejected"},
    )
    await store.close_item(OPERATOR, first.id, Resolution.REJECTED)
    assert await store.list_cascaded(OPERATOR, first.id) == []


@pytest.mark.parametrize("resolution", list(Resolution))
async def test_an_item_can_follow_a_success_but_not_a_failure(
    store: Store, pool: Pool, resolution: Resolution
) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    await store.close_item(OPERATOR, first.id, resolution)
    if resolution in (Resolution.REJECTED, Resolution.REPLIED):
        with pytest.raises(
            InvalidItem, match=f"item {first.id} was closed as {resolution.value}, so nothing"
        ):
            await store.create_item(SESSION, replace(manual(102), after=(first.id,)))
        # The item, and the assess item its close woke.
        assert await count(pool) == 2
        return
    second = (await store.create_item(SESSION, replace(manual(102), after=(first.id,)))).item
    # The edge is kept and already met.
    assert (second.after, second.waiting_on) == ((first.id,), ())


async def test_an_item_cannot_follow_one_the_cascade_closed(store: Store, pool: Pool) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    second = (await store.create_item(SESSION, replace(manual(102), after=(first.id,)))).item
    await store.close_item(OPERATOR, first.id, Resolution.REJECTED)
    with pytest.raises(
        InvalidItem, match=f"item {second.id} was closed as superseded by a cascade, so nothing"
    ):
        await store.create_item(SESSION, replace(manual(103), after=(second.id,)))
    # The two items, and the assess item each one's close woke.
    assert await count(pool) == 4


async def test_what_an_item_is_after_must_be_other_items_and_few(pool: Pool) -> None:
    ids = iter("abcdefghjkmnpqrstuvwxyz")
    store = Store(pool, new_id=lambda: next(ids) * 8)
    eleven = [(await store.create_item(SESSION, manual(100 + n))).item.id for n in range(11)]
    assert eleven[0] == "aaaaaaaa"
    with pytest.raises(ItemNotFound, match="no item zzzzzzzz"):
        await store.create_item(SESSION, replace(manual(201), after=(eleven[0], "zzzzzzzz")))
    # Itself, should a caller ever guess the ID the new item is about to get.
    with pytest.raises(InvalidItem, match="refused by item_after_not_itself"):
        await Store(pool, new_id=lambda: "ssssssss").create_item(
            SESSION, replace(manual(201), after=("ssssssss",))
        )
    with pytest.raises(InvalidItem, match="twice"):
        await store.create_item(SESSION, replace(manual(201), after=(eleven[0], eleven[0])))
    with pytest.raises(InvalidItem, match="at most 10"):
        await store.create_item(SESSION, replace(manual(201), after=tuple(eleven)))
    # A refused create leaves no item behind.
    assert await count(pool) == 11
    ten = (await store.create_item(SESSION, replace(manual(201), after=tuple(eleven[:10])))).item
    assert ten.after == tuple(eleven[:10])


async def test_an_open_twin_is_returned_without_the_new_edges(store: Store, pool: Pool) -> None:
    other = (await store.create_item(SESSION, manual(101))).item
    first = await store.create_item(RECONCILER, stage("assess", 102))
    again = await store.create_item(RECONCILER, replace(stage("assess", 102), after=(other.id,)))
    assert (again.existing, again.item) == (True, first.item)
    assert again.item.after == ()
    assert await count(pool) == 2


async def test_holds_is_true_unless_an_operator_s_item_on_an_issue_says_not(
    store: Store, pool: Pool
) -> None:
    assert (await store.create_item(SESSION, manual(101))).item.holds is True
    assert (await store.create_item(RECONCILER, stage("work", 101))).item.holds is True
    loose = (await store.create_item(SESSION, replace(manual(102), holds=False))).item
    assert loose.holds is False
    assert (await store.get_item(OPERATOR, loose.id)).holds is False
    for new in (stage("work", 103), keyed(), pr_approve(202)):
        with pytest.raises(InvalidItem, match="refused by items_holds_false_on_operator_issue"):
            await store.create_item(RECONCILER, replace(new, holds=False))
    assert await count(pool) == 3


async def test_the_stats_count_the_waiting_apart(store: Store) -> None:
    first = (await store.create_item(SESSION, manual(101))).item
    await after(store, manual(102), first.id)
    await after(store, replace(manual(103), urgent=True), first.id)
    await after(store, manual(104), first.id)
    await after(store, stage("work", 105), first.id)

    def counts(stats: Stats) -> dict[tuple[str, bool, bool, bool], int]:
        return {(o.assignee, o.urgent, o.deferred, o.waiting): o.count for o in stats.open}

    assert counts(await store.stats(RECONCILER)) == {
        ("operator", False, False, False): 1,
        ("operator", False, False, True): 2,
        ("operator", True, False, True): 1,
        ("work", False, False, True): 1,
    }
    await store.close_item(OPERATOR, first.id, Resolution.DONE)
    # Issue 101's last item closed, which woke assess for it.
    assert counts(await store.stats(RECONCILER)) == {
        ("operator", False, False, False): 2,
        ("operator", True, False, False): 1,
        ("work", False, False, False): 1,
        ("assess", False, False, False): 1,
    }


async def test_the_stats_count_per_issue_the_operators_items_that_hold(store: Store) -> None:
    def per_issue(stats: Stats) -> dict[tuple[str, str], int]:
        return {(i.repo, i.issue): i.count for i in stats.issues}

    first = (await store.create_item(SESSION, manual(101))).item
    # Waiting and deferred items count: the issue is the operator's either way.
    await after(store, manual(101), first.id)
    later = (await store.create_item(SESSION, manual(102))).item
    await store.set_not_before(OPERATOR, later.id, datetime.now(UTC) + timedelta(days=2))
    # These don't: an item that doesn't hold, a stage's item, a PR's, one with no issue.
    await store.create_item(SESSION, replace(manual(103), holds=False))
    await store.create_item(RECONCILER, stage("work", 104))
    await store.create_item(RECONCILER, pr_approve(202))
    await store.create_item(NIGHTLY, keyed())
    assert per_issue(await store.stats(RECONCILER)) == {(REPO, "101"): 2, (REPO, "102"): 1}

    await store.close_item(OPERATOR, first.id, Resolution.DONE)
    await store.close_item(OPERATOR, later.id, Resolution.DONE)
    assert per_issue(await store.stats(RECONCILER)) == {(REPO, "101"): 1}


def done_when_row(state: str, kind: str | None = None) -> dict[str, Any]:
    """A done-when row of an assess close, as close_my_item stores it."""
    return {"item": "1", "kind": kind, "probe": None, "state": state, "evidence": "the CI run"}


async def assessed(
    store: Store,
    conn: psycopg.Connection,
    subject: Subject,
    outcome: str,
    rows: list[dict[str, Any]],
    *,
    days_ago: int = 0,
) -> None:
    """An assess item on the issue, closed `days_ago` days ago with these done-when rows."""
    new = NewItem(assignee="assess", kind="assess", subject=subject)
    item = (await store.create_item(RECONCILER, new)).item
    conn.execute(
        "UPDATE items SET closed_at = now() - make_interval(days => %s), resolution = 'done', "
        "result = %s WHERE id = %s",
        (days_ago, Jsonb({"kind": "assess", "outcome": outcome, "done_when": rows}), item.id),
    )


async def test_the_stats_count_each_issue_s_last_assess_close_by_done_when_state(
    store: Store, conn: psycopg.Connection
) -> None:
    other = "example/other"
    # Only the last close of an issue counts: 101's earlier one says nothing.
    await assessed(store, conn, issue(101), "work", [done_when_row("unmet", "ci")], days_ago=3)
    met = [done_when_row("met", "ci"), done_when_row("met", "ci"), done_when_row("met", "probe")]
    await assessed(store, conn, issue(101), "close", [*met, done_when_row("met")])
    # Counts by state, a row without a kind under an empty one.
    rows = [done_when_row("met"), done_when_row("unmet"), done_when_row("unmet")]
    await assessed(store, conn, issue(102), "operator", rows)
    # A close older than the window, and one with no rows, have no series.
    await assessed(store, conn, issue(103), "close", [done_when_row("met", "ci")], days_ago=8)
    await assessed(store, conn, issue(104), "none", [])
    await assessed(store, conn, issue(105, other), "close", [done_when_row("met", "ci")])
    # An open assess item is no close.
    await store.create_item(RECONCILER, stage("assess", 106))

    def done_when(stats: Stats) -> dict[tuple[str, str, str, str, str], int]:
        return {(d.repo, d.issue, d.outcome, d.state, d.kind): d.count for d in stats.done_when}

    expected = {
        (REPO, "101", "close", "met", "ci"): 2,
        (REPO, "101", "close", "met", "probe"): 1,
        (REPO, "101", "close", "met", ""): 1,
        (REPO, "102", "operator", "met", ""): 1,
        (REPO, "102", "operator", "unmet", ""): 2,
        (other, "105", "close", "met", "ci"): 1,
    }
    assert done_when(await store.stats(RECONCILER)) == expected

    def series() -> dict[tuple[str, ...], float]:
        (family,) = metrics.ISSUE_DONE_WHEN.collect()
        names = ("repo", "issue", "outcome", "state", "kind")
        return {tuple(s.labels[n] for n in names): s.value for s in family.samples}

    metrics.show(await store.stats(RECONCILER))
    assert series() == expected

    # The gauge is rewritten on each reading: 102's new last close has no rows.
    await assessed(store, conn, issue(102), "none", [])
    metrics.show(await store.stats(RECONCILER))
    assert series() == {key: count for key, count in expected.items() if key[1] != "102"}


async def test_a_pr_is_the_issue_s_whose_last_work_run_closed_on_it(
    store: Store, conn: psycopg.Connection
) -> None:
    async def worked(subject: Subject, number: int, days_ago: int, kind: str = "work") -> None:
        new = NewItem(assignee=kind, kind=kind, subject=subject)
        item = (await store.create_item(RECONCILER, new)).item
        conn.execute(
            "UPDATE items SET closed_at = now() - make_interval(days => %s), resolution = 'done', "
            "result = %s WHERE id = %s",
            (days_ago, Jsonb({"pr": {"repo": REPO, "number": number}}), item.id),
        )

    await worked(issue(102), 202, 1)
    await worked(issue(101), 202, 2)
    # The issue may be in another repo than its pull request.
    await worked(issue(7, "example/other"), 203, 1)
    # A continuation's item is about the pull request itself, and only a work run opens one.
    await worked(pr(204), 204, 1)
    await worked(issue(103), 205, 1, kind="assess")
    await store.create_item(RECONCILER, stage("work", 104))

    asked = [(REPO, number) for number in (202, 203, 204, 205, 206)]
    assert await store.issues_of_prs(OPERATOR, asked) == {
        (REPO, 202): (REPO, 102),
        (REPO, 203): ("example/other", 7),
    }
    # The same number in another repo is another pull request.
    assert await store.issues_of_prs(OPERATOR, [("example/other", 202)]) == {}
    assert await store.issues_of_prs(OPERATOR, []) == {}


# Deferring and bumping are the operator's


async def test_set_not_before_and_urgent(store: Store) -> None:
    item = (await store.create_item(SESSION, manual())).item
    when = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    deferred = await store.set_not_before(OPERATOR, item.id, when)
    assert deferred == replace(item, not_before=when)
    assert await store.list_open(OPERATOR) == []
    bumped = await store.set_urgent(OPERATOR, item.id, True)
    assert bumped == replace(deferred, urgent=True)
    back = await store.set_not_before(OPERATOR, item.id, None)
    assert back == replace(item, urgent=True)
    assert await store.list_open(OPERATOR) == [back]
    with pytest.raises(ItemNotFound):
        await store.set_urgent(OPERATOR, "zzzzzzzz", True)


async def test_bump_makes_urgent_and_wakes_only_an_item_deferred_ahead(store: Store) -> None:
    """homelab#4112: a bump brings a future not_before to now in the same update."""
    now = datetime.now(UTC).replace(microsecond=0)
    ahead, past = now + timedelta(days=2), now - timedelta(hours=1)
    asleep, due, plain = [
        (await store.create_item(RECONCILER, replace(stage("assess", n), not_before=when))).item
        for n, when in ((101, ahead), (102, past), (103, None))
    ]

    woken, woke_from = await store.bump(OPERATOR, asleep.id)
    assert woke_from == ahead
    assert woken.urgent
    assert woken.not_before is not None and woken.not_before <= datetime.now(UTC)
    assert woken == replace(asleep, urgent=True, not_before=woken.not_before)
    for item in (due, plain):
        assert await store.bump(OPERATOR, item.id) == (replace(item, urgent=True), None)
    claimable = {entry.item.id for entry in await store.list_claimable(OPERATOR)}
    assert claimable == {asleep.id, due.id, plain.id}

    # Bumped again, it is not deferred any more: nothing to wake.
    assert (await store.bump(OPERATOR, asleep.id))[1] is None
    with pytest.raises(ItemNotFound):
        await store.bump(OPERATOR, "zzzzzzzz")
    await store.close_item(OPERATOR, plain.id, Resolution.REJECTED, {"reason": "no"})
    with pytest.raises(ItemClosed):
        await store.bump(OPERATOR, plain.id)


@pytest.mark.parametrize("caller", [SESSION, RUN, RECONCILER], ids=lambda c: c.identity)
async def test_no_other_tier_defers_or_bumps(store: Store, caller: Caller) -> None:
    """Not the operator's item, and not even the caller's own."""
    theirs = (await store.create_item(SESSION, manual())).item
    own = (await store.create_item(RECONCILER, stage("work", 102, held_by=caller.identity))).item
    for item in (theirs, own):
        with pytest.raises(NotPermitted):
            await store.set_urgent(caller, item.id, True)
        with pytest.raises(NotPermitted):
            await store.bump(caller, item.id)
        with pytest.raises(NotPermitted):
            await store.set_not_before(caller, item.id, datetime.now(UTC))
        assert await store.get_item(OPERATOR, item.id) == item


# Marking as next is the operator's too (homelab#4980)


async def queued(store: Store, new: NewItem) -> Item:
    return (await store.create_item(RECONCILER, new)).item


async def queue(store: Store) -> list[str]:
    return [entry.item.id for entry in await store.list_claimable(DISPATCHER)]


async def test_a_marked_item_comes_before_the_older_ones_of_its_stage_only(store: Store) -> None:
    older = await queued(store, stage("work", 101))
    marked = await queued(store, stage("work", 102))
    plan = await queued(store, stage("plan", 103))
    urgent = await queued(store, replace(stage("work", 104), urgent=True))
    assert await queue(store) == [urgent.id, plan.id, older.id, marked.id]

    after = await store.mark_next(OPERATOR, marked.id)
    assert await queue(store) == [urgent.id, plan.id, marked.id, older.id]
    # Nothing but the mark changes: not its urgency, not when it is due.
    assert after.next_at is not None
    assert after == replace(marked, next_at=after.next_at)
    assert (after.urgent, after.not_before) == (False, None)


async def test_the_item_marked_last_is_first_and_without_marks_age_decides(store: Store) -> None:
    first = await queued(store, stage("work", 101))
    second = await queued(store, stage("work", 102))
    third = await queued(store, stage("work", 103))
    await store.mark_next(OPERATOR, third.id)
    await store.mark_next(OPERATOR, second.id)
    assert await queue(store) == [second.id, third.id, first.id]
    # Marked again, it is the one marked last.
    await store.mark_next(OPERATOR, third.id)
    assert await queue(store) == [third.id, second.id, first.id]

    assert await store.unmark_next(OPERATOR, third.id) == third
    assert await queue(store) == [second.id, first.id, third.id]
    await store.unmark_next(OPERATOR, second.id)
    assert await queue(store) == [first.id, second.id, third.id]


async def test_a_mark_leaves_the_due_time_and_does_not_count_once_urgent(store: Store) -> None:
    past = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    oldest = await queued(store, replace(stage("work", 101), urgent=True))
    due = await queued(store, replace(stage("work", 102), not_before=past))
    marked = await store.mark_next(OPERATOR, due.id)
    assert (marked.urgent, marked.not_before) == (False, past)

    bumped, _ = await store.bump(OPERATOR, due.id)
    assert bumped == replace(marked, urgent=True)
    assert await queue(store) == [oldest.id, due.id]
    # The mark can still be taken away.
    assert (await store.unmark_next(OPERATOR, due.id)).next_at is None


async def test_a_mark_outlives_a_released_claim_and_ends_with_its_item(store: Store) -> None:
    older = await queued(store, replace(stage("review"), subject=pr(202)))
    marked = await queued(store, replace(stage("review"), subject=pr(203)))
    mark = (await store.mark_next(OPERATOR, marked.id)).next_at
    await store.claim_item(
        DISPATCHER, marked.id, "20260101-review-01", 30, seat="tokyo", seat_type="normal"
    )
    assert await queue(store) == [older.id]
    released = await store.release_claim(DISPATCHER, marked.id, "usage-limit")
    assert released.next_at == mark
    assert await queue(store) == [marked.id, older.id]

    await store.close_item(OPERATOR, marked.id, Resolution.REJECTED, {"reason": "no"})
    replacing = await queued(store, replace(stage("review"), subject=pr(203)))
    assert replacing.id != marked.id
    assert replacing.next_at is None
    assert await queue(store) == [older.id, replacing.id]


async def test_what_a_mark_is_refused_for(store: Store, conn: psycopg.Connection) -> None:
    plain = await queued(store, stage("work", 101))
    urgent = await queued(store, replace(stage("work", 102), urgent=True))
    merging = await queued(store, replace(stage("merge"), subject=pr(202)))
    step = (await store.create_item(SESSION, manual(103))).item
    page = "0" * 16
    alert = {"subject_type": "alert", "subject_repo": None, "subject_ref": page}
    insert_stage_row(conn, "aaaaaaaa", assignee="incident", key=f"alert:{page}", **alert)
    incident = await store.get_item(OPERATOR, "aaaaaaaa")

    with pytest.raises(MarkRefused, match="is urgent"):
        await store.mark_next(OPERATOR, urgent.id)
    for item in (merging, step, incident):
        with pytest.raises(MarkRefused, match=f"it is for {item.assignee}"):
            await store.mark_next(OPERATOR, item.id)
        # The database holds the same rule.
        with pytest.raises(errors.CheckViolation, match="items_next_in_a_stage_s_queue"):
            conn.execute("UPDATE items SET next_at = now() WHERE id = %s", (item.id,))
    with pytest.raises(MarkRefused, match="is not marked"):
        await store.unmark_next(OPERATOR, plain.id)
    for item in (plain, urgent, merging, step, incident):
        assert await store.get_item(OPERATOR, item.id) == item

    await store.close_item(OPERATOR, plain.id, Resolution.REJECTED, {"reason": "no"})
    for change in (store.mark_next, store.unmark_next):
        with pytest.raises(ItemClosed):
            await change(OPERATOR, plain.id)
        with pytest.raises(ItemNotFound):
            await change(OPERATOR, "zzzzzzzz")


@pytest.mark.parametrize("caller", [SESSION, RUN, RECONCILER], ids=lambda c: c.identity)
async def test_no_other_tier_marks_an_item_or_takes_a_mark_away(
    store: Store, caller: Caller
) -> None:
    """Not an item in the queue, and not even the one the caller holds."""
    free = await queued(store, stage("work", 101))
    own = await queued(store, stage("work", 102, held_by=caller.identity))
    for item in (free, own):
        with pytest.raises(NotPermitted):
            await store.mark_next(caller, item.id)
        assert await store.get_item(OPERATOR, item.id) == item
        marked = await store.mark_next(OPERATOR, item.id)
        with pytest.raises(NotPermitted):
            await store.unmark_next(caller, item.id)
        assert await store.get_item(OPERATOR, item.id) == marked


# The head SHA of a PR item


@pytest.mark.parametrize("caller", [SESSION, RUN, RECONCILER], ids=lambda c: c.identity)
async def test_set_head_sha_changes_the_sha_and_records_the_move(
    store: Store, caller: Caller
) -> None:
    item = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    assert item.claimed_by == "human:operator"
    before = datetime.now(UTC) - timedelta(minutes=1)
    moved = await store.set_head_sha(caller, item.id, pr(202), SHA_B)
    (move,) = moved.head_sha_moves
    assert (move["from"], move["to"], move["by"]) == (SHA_A, SHA_B, caller.identity)
    assert datetime.fromisoformat(move["at"]) > before
    assert moved == replace(item, fields={**item.fields, "head_sha": SHA_B}, head_sha_moves=(move,))
    # The operator sees the move on the item.
    assert await store.get_item(OPERATOR, item.id) == moved
    assert (await store.list_open(OPERATOR))[0].head_sha_moves == (move,)
    # The same SHA again is no move.
    assert await store.set_head_sha(caller, item.id, pr(202), SHA_B) == moved


@pytest.mark.parametrize("caller", [SESSION, RUN, RECONCILER], ids=lambda c: c.identity)
async def test_moving_the_head_sha_is_not_a_way_to_close(store: Store, caller: Caller) -> None:
    item = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    moved = await store.set_head_sha(caller, item.id, pr(202), SHA_B)
    with pytest.raises(NotClaimHolder):
        await store.close_item(caller, item.id, Resolution.DONE)
    assert await store.get_item(OPERATOR, item.id) == moved
    assert moved.is_open


@pytest.mark.parametrize("caller", [SESSION, RECONCILER], ids=lambda c: c.identity)
async def test_set_head_sha_needs_the_item_s_own_pr(store: Store, caller: Caller) -> None:
    item = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    other_pr = (await store.create_item(SESSION, pr_approve(203, SHA_A))).item
    other = (await store.create_item(SESSION, manual(101))).item
    for item_id, named in [
        (item.id, pr(203)),
        (item.id, pr(202, "example/other")),
        (other_pr.id, pr(202)),
        (other.id, pr(202)),
        (other.id, pr(101)),
    ]:
        with pytest.raises(InvalidItem, match="is not a pr-approve or pr-merge item on example/"):
            await store.set_head_sha(caller, item_id, named, SHA_B)
    with pytest.raises(ItemNotFound):
        await store.set_head_sha(caller, "zzzzzzzz", pr(202), SHA_B)
    for bad in ("", "abc", "A" * 40, "a" * 41):
        with pytest.raises(InvalidItem, match="40 lower-case hex"):
            await store.set_head_sha(caller, item.id, pr(202), bad)
    for unchanged in (item, other_pr, other):
        assert await store.get_item(OPERATOR, unchanged.id) == unchanged


async def test_the_operator_tier_does_not_move_a_head_sha(store: Store) -> None:
    item = (await store.create_item(SESSION, pr_approve(202, SHA_A))).item
    with pytest.raises(NotPermitted):
        await store.set_head_sha(OPERATOR, item.id, pr(202), SHA_B)
    assert await store.get_item(OPERATOR, item.id) == item


# Replies


async def test_replies(store: Store) -> None:
    item = (await store.create_item(SESSION, stage("work", 101, held_by=RUN.identity))).item
    first = await store.add_reply(OPERATOR, item.id, "use the spare press")
    second = await store.add_reply(OPERATOR, item.id, "and oil it first")
    assert (first.item_id, first.author, first.body) == (
        item.id,
        "human:operator",
        "use the spare press",
    )
    assert first.id != second.id
    for caller in EVERY_CALLER:
        assert await store.list_replies(caller, item.id) == [first, second]
    assert await store.list_replies(OPERATOR, "zzzzzzzz") == []
    # A reply is not a change to the item.
    assert await store.get_item(OPERATOR, item.id) == item


@pytest.mark.parametrize("caller", [SESSION, RUN, RECONCILER], ids=lambda c: c.identity)
async def test_only_the_operator_replies(store: Store, caller: Caller) -> None:
    item = (await store.create_item(SESSION, stage("work", 101, held_by=caller.identity))).item
    with pytest.raises(NotPermitted):
        await store.add_reply(caller, item.id, "done already")
    assert await store.list_replies(OPERATOR, item.id) == []


async def test_a_reply_needs_an_item_and_a_text(store: Store) -> None:
    with pytest.raises(ItemNotFound):
        await store.add_reply(OPERATOR, "zzzzzzzz", "use the spare press")
    item = (await store.create_item(SESSION, manual())).item
    with pytest.raises(InvalidItem, match="replies_body_not_empty"):
        await store.add_reply(OPERATOR, item.id, "")


# The pooled connection: neither the role nor the actor outlives its transaction


async def test_the_store_connects_as_the_app_login_not_the_owner(
    store: Store, pool: Pool, conn: psycopg.Connection
) -> None:
    await store.create_item(SESSION, manual())
    async with pool.connection() as pooled:
        row = await (await pooled.execute("SELECT session_user, current_user")).fetchone()
    assert row == ("board_app", "board_app")
    owner = conn.execute("SELECT pg_get_userbyid(relowner) FROM pg_class WHERE relname = 'items'")
    assert owner.fetchone() == ("board_owner",)


async def test_the_role_and_the_actor_do_not_leak_to_the_next_transaction(
    store: Store, pool: Pool
) -> None:
    assert pool.max_size == 1  # every call below is on the same connection
    item = (await store.create_item(OPERATOR, manual())).item
    async with pool.connection() as pooled:
        row = await (
            await pooled.execute(
                "SELECT pg_backend_pid(), current_user, current_setting('board.actor', true)"
            )
        ).fetchone()
        assert row is not None
        backend, role, actor = row
        assert role == "board_app"
        assert not actor
        with pytest.raises(errors.InsufficientPrivilege):
            await pooled.execute("SELECT count(*) FROM items")
        await pooled.rollback()

    # The operator's role is gone: on the same connection an agent is refused again.
    with pytest.raises(NotClaimHolder):
        await store.close_item(SESSION, item.id, Resolution.DONE)
    # And the operator's again right after an agent's call is the operator's.
    await store.set_urgent(OPERATOR, item.id, True)

    # The actor is gone too: one process's identity does not carry over to the next.
    mine = (
        await store.create_item(RECONCILER, stage("merge", 101, held_by="process:reconciler"))
    ).item
    with pytest.raises(NotClaimHolder):
        await store.close_item(NIGHTLY, mine.id, Resolution.DONE)
    await store.close_item(RECONCILER, mine.id, Resolution.DONE)

    async with pool.connection() as pooled:
        row = await (
            await pooled.execute(
                "SELECT pg_backend_pid(), current_user, current_setting('board.actor', true)"
            )
        ).fetchone()
    assert row is not None
    assert row[0] == backend
    assert (row[1], row[2] or "") == ("board_app", "")


async def test_a_failed_call_leaves_no_role_behind(store: Store, pool: Pool) -> None:
    with pytest.raises(InvalidItem):
        await store.create_item(OPERATOR, NewItem(assignee="somebody", kind="manual"))
    async with pool.connection() as pooled:
        row = await (await pooled.execute("SELECT current_user")).fetchone()
        assert row == ("board_app",)
