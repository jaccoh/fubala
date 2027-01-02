"""Counted concurrency slots with project-aware grants."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)

# a slot waiter older than this goes before every urgent/weight rule, except
# that in the test pool urgent waiters and aged normal ones share the grants
SLOT_WAIT_LIMIT_S = 3600.0
# how often short runs may take a slot ahead of one waiting full run
SHORT_OVERTAKES_MAX = 2
# test pool: one in this many contested grants goes to an aged normal waiter
AGED_NORMAL_EVERY = 4


@dataclass
class _SlotWaiter:
    story_id: str
    project_id: str | None
    weight: int
    max_slots: int | None
    urgent: bool
    seq: int
    future: asyncio.Future[None]
    enqueued_at: float
    aged_from: float  # enqueued_at minus the start wait brought along
    landing: bool = False  # its story is in `landing`; only the test pool
    reported: bool = False  # its long wait was handed out for a note
    short: bool = False  # runs named test files only; only the test pool
    overtaken: int = 0  # grants lost to short waiters
    turn: float | None = None  # Story.resumed_turn: in flight at a restart
    parked: bool = False  # gave its slot up until its pod can be made


class SlotPool:
    """A counted pool of concurrency slots with project-aware grants.

    Waiters sit in an explicit list of records (not an asyncio.Semaphore).
    Every grant (acquire, release, resize, cancel) runs the same rule:
    1. candidates are live waiters whose project holds fewer than its
       `max_slots` slots in THIS pool (capped waiters are skipped, urgent or
       not, and the scan continues past them);
    2. if any candidate is landing (its story is in status `landing`), the one
       of those that has waited longest wins (`waited_s` counts; tie: lowest
       sequence number), ahead of aged ones too; rules 3-8 are skipped;
    3. if any candidate was in flight at a restart (`turn` set), urgent ones of
       those go first, then the earliest turn wins; rules 4-8 are skipped;
    4. test pool only (`aged_normal_every` set): if the candidates include
       both an urgent one and a normal one that has waited SLOT_WAIT_LIMIT_S
       or longer, the aged normal one that has waited longest wins when at
       least `aged_normal_every` - 1 urgent grants were made since the last
       normal grant, else the urgent one that has waited longest, aged or not
       (tie: lowest sequence number); rules 5-8 are skipped. Every grant to a
       waiter counts, except to a landing or `turn` one; grants without
       waiting (the `acquire` fast path, `try_acquire`) do not;
    5. if any candidate has waited SLOT_WAIT_LIMIT_S or longer (the start wait
       it brought along, `waited_s`, counts), urgent ones of those go first,
       then the one that has waited longest wins (tie: lowest sequence
       number); rules 6-8 are skipped;
    6. if any candidate is urgent, only urgent candidates compete;
    7. the lowest held/weight ratio wins (cross-multiplied, no floats);
    8. a tie goes to the lowest sequence number, i.e. the longest wait;
    9. if the winner is neither landing nor short and was overtaken fewer
       than SHORT_OVERTAKES_MAX times, the short candidate (urgent only, if
       the winner is urgent) that has waited longest takes the slot instead,
       and the winner counts one more overtake. This holds for a restart or
       aged winner too.
    Within one project that is plain FIFO, landing stories and short runs
    aside.
    Only the test pool receives landing waiters; the model pool never does.
    Landing first cannot starve the others for ever: each story has at most
    MAX_CONFLICT_ROUNDS counted conflict rounds, each with a finite number of
    slot uses; a round repeated after a restart, provider hold or landing
    pause is not counted, but each repeat needs a new such event; and new
    landing stories only come from code approvals, so their supply is finite.
    The pool records which story (and project) holds each slot. `resize()`
    (called every tick) never interrupts a holder; a smaller size only blocks
    new grants.
    A holder whose worker pod cannot be made yet may `park()`: it gives the
    slot up but keeps its record (place, age, overtakes), is skipped by grants
    and still counts as waiting, until it `resume()`s or `leave()`s. Parked
    stories and a holder that wants a new pod share one line for pod room,
    ranked by rules 1-8 (`room_leader`); only its first may try."""

    def __init__(
        self,
        name: str,
        size: int,
        on_change: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        aged_normal_every: int | None = None,
    ) -> None:
        self.clock = clock
        self.name = name
        self.aged_normal_every = aged_normal_every
        # urgent grants since the last normal one (rule 4)
        self._urgent_run = 0
        self.size = max(1, int(size))
        self.on_change = on_change
        self._holders: list[tuple[str, str | None]] = []
        self._waiters: list[_SlotWaiter] = []
        self._records: dict[str, _SlotWaiter] = {}  # one per holder
        self._seq = 0
        # drain: holders keep their slots, nobody new is granted one
        self.paused = False

    def holders(self) -> list[str]:
        return [sid for sid, _ in self._holders]

    def waiting(self) -> list[str]:
        return [w.story_id for w in self._waiters if not w.future.done()]

    def resize(self, size: int) -> None:
        size = max(1, int(size))
        if size != self.size:
            self.size = size
            self._grant()

    def _held(self, project_id: str | None, excluding: tuple[str, ...] = ()) -> int:
        return sum(
            1 for sid, pid in self._holders if pid == project_id and sid not in excluding
        )

    async def acquire(
        self,
        story_id: str,
        *,
        project_id: str | None = None,
        weight: int = 1,
        max_slots: int | None = None,
        urgent: bool = False,
        waited_s: float = 0.0,
        landing: bool = False,
        short: bool = False,
        turn: float | None = None,
    ) -> None:
        free = (
            not self.paused
            and not any(not w.future.done() for w in self._waiters)
            and len(self._holders) < self.size
            and (max_slots is None or self._held(project_id) < max_slots)
        )
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._seq += 1
        now = self.clock()
        record = _SlotWaiter(
            story_id,
            project_id,
            weight,
            max_slots,
            urgent,
            self._seq,
            fut,
            enqueued_at=now,
            aged_from=now - waited_s,
            landing=landing,
            short=short,
            turn=turn,
        )
        if free:
            fut.set_result(None)
            self._records[story_id] = record
            self._holders.append((story_id, project_id))
            self._changed()
            return
        self._waiters.append(record)
        # a new waiter can be eligible even when every earlier one is capped
        self._grant()
        await self._await_grant(story_id, fut)

    async def _await_grant(self, story_id: str, fut: asyncio.Future[None]) -> None:
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # granted in the same step as the cancel: hand it back
                self.release(story_id)
            else:
                fut.cancel()
                self._waiters = [w for w in self._waiters if w.future is not fut]
                self._grant()
            raise

    def park(self, story_id: str) -> None:
        """Give the holder's slot up and put its record back in its place."""
        record = self._records.pop(story_id)
        self._drop_holder(story_id)
        record.parked = True
        record.future = asyncio.get_running_loop().create_future()
        at = next(
            (i for i, w in enumerate(self._waiters) if w.seq > record.seq),
            len(self._waiters),
        )
        self._waiters.insert(at, record)
        self._grant()

    async def resume(self, story_id: str) -> None:
        """A parked story wants a slot again, by the usual grant rules."""
        record = next(w for w in self._waiters if w.story_id == story_id and w.parked)
        record.parked = False
        self._grant()
        await self._await_grant(story_id, record.future)

    def leave(self, story_id: str) -> None:
        """Remove the story's parked record, when it has one."""
        for w in self._waiters:
            if w.story_id == story_id and w.parked:
                self._waiters.remove(w)
                w.future.cancel()
                self._grant()
                return

    def room_leader(self, story_id: str) -> str | None:
        """Who is first in the line for pod room when `story_id` asks: the
        parked stories and the asker. A slot the asker holds is not counted."""
        line = [w for w in self._waiters if w.parked and not w.future.done()]
        own = self._records.get(story_id)
        if own is not None:
            line.append(own)
        held: dict[str | None, int] = {}
        for sid, pid in self._holders:
            if sid != story_id:
                held[pid] = held.get(pid, 0) + 1
        picked = self._pick(line, held)
        return picked[0].story_id if picked else None

    def turn_order(self) -> list[str]:
        """The live, unparked waiters, next turn first, by the current held
        counts; those at their project's cap come last. Changes nothing."""
        held: dict[str | None, int] = {}
        for _, pid in self._holders:
            held[pid] = held.get(pid, 0) + 1
        line = [w for w in self._waiters if not (w.parked or w.future.done())]
        order: list[str] = []
        while (picked := self._pick(line, held)) is not None:
            order.append(picked[0].story_id)
            line.remove(picked[0])
        line.sort(key=lambda w: (w.aged_from, w.seq))
        return order + [w.story_id for w in line]

    def _pick(
        self, waiters: list[_SlotWaiter], held: dict[str | None, int]
    ) -> tuple[_SlotWaiter, list[_SlotWaiter]] | None:
        """(best candidate by rules 1-8, all candidates of rule 1); None when
        every waiter's project is at its cap. Changes nothing."""
        cands = [
            w
            for w in waiters
            if w.max_slots is None or held.get(w.project_id, 0) < w.max_slots
        ]
        if not cands:
            return None
        eligible = cands
        now = self.clock()
        landing = [w for w in cands if w.landing]
        marked = [w for w in cands if w.turn is not None]
        aged = [w for w in cands if now - w.aged_from >= SLOT_WAIT_LIMIT_S]
        urgent = [w for w in cands if w.urgent]
        aged_normal = [w for w in aged if not w.urgent]
        if landing:
            cands = [min(landing, key=lambda w: (w.aged_from, w.seq))]
        elif marked:
            cands = [min(marked, key=lambda w: (not w.urgent, w.turn, w.seq))]
        elif self.aged_normal_every is not None and urgent and aged_normal:
            due = self._urgent_run >= self.aged_normal_every - 1
            group = aged_normal if due else urgent
            cands = [min(group, key=lambda w: (w.aged_from, w.seq))]
        elif aged:
            cands = [min(aged, key=lambda w: (not w.urgent, w.aged_from, w.seq))]
        elif urgent:
            cands = urgent
        best = cands[0]
        for w in cands[1:]:
            # held_w/weight_w < held_best/weight_best, cross-multiplied
            lhs = held.get(w.project_id, 0) * best.weight
            rhs = held.get(best.project_id, 0) * w.weight
            if lhs < rhs or (lhs == rhs and w.seq < best.seq):
                best = w
        return best, eligible

    def free(self) -> bool:
        """Whether `try_acquire` would give a slot now; takes nothing."""
        return not (self.paused or self.waiting() or len(self._holders) >= self.size)

    def try_acquire(self, story_id: str) -> bool:
        """A slot only when one is free and nobody waits; never queues."""
        if not self.free():
            return False
        self._holders.append((story_id, None))
        self._changed()
        return True

    def release(self, story_id: str) -> None:
        self._records.pop(story_id, None)
        self._drop_holder(story_id)
        self._grant()

    def _drop_holder(self, story_id: str) -> None:
        for i, (sid, _) in enumerate(self._holders):
            if sid == story_id:
                del self._holders[i]
                break

    def _grant(self) -> None:
        self._waiters = [w for w in self._waiters if not w.future.done()]
        while not self.paused and len(self._holders) < self.size:
            held: dict[str | None, int] = {}
            for _, pid in self._holders:
                held[pid] = held.get(pid, 0) + 1
            picked = self._pick([w for w in self._waiters if not w.parked], held)
            if picked is None:
                break
            best, eligible = picked
            if not (best.landing or best.short) and best.overtaken < SHORT_OVERTAKES_MAX:
                shorts = [w for w in eligible if w.short and (w.urgent or not best.urgent)]
                if shorts:
                    best.overtaken += 1
                    best = min(shorts, key=lambda w: (w.aged_from, w.seq))
            if not (best.landing or best.turn is not None):
                self._urgent_run = self._urgent_run + 1 if best.urgent else 0
            self._waiters.remove(best)
            self._records[best.story_id] = best
            self._holders.append((best.story_id, best.project_id))
            best.future.set_result(None)
        self._changed()

    def take_long_waits(self) -> list[tuple[str, float]]:
        """(story_id, waited_s) of the live waiters at or past the limit that
        were not returned before."""
        now = self.clock()
        out: list[tuple[str, float]] = []
        for w in self._waiters:
            waited = now - w.enqueued_at
            if not w.future.done() and not w.reported and waited >= SLOT_WAIT_LIMIT_S:
                w.reported = True
                out.append((w.story_id, waited))
        return out

    def _changed(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception:  # noqa: BLE001 - a listener never breaks a grant
                log.exception("slot pool %s change listener failed", self.name)
