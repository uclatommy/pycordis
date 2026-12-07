"""Contract properties under seeded random schedules.

Each test builds a small pool of components with dependencies, applies a random list of
`use`, `dispose`, and `replace` calls to a `FramePumpScheduler` context, and pumps a
random number of steps between the calls. The seed is part of every assertion message.
"""

import itertools
import random
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import check_well_formed, hook_snapshot

from pycordis.context import Context, restrict
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import Fiber, FiberState
from pycordis.scheduler import FramePumpScheduler

SEEDS = range(30)
OPS = 30
QUIESCENCE_LIMIT = 10_000
EVENT = "custom-event"

type Op = tuple[str, int]
type Token = tuple[str, int]


@dataclass
class Probe:
    """What the components record about their own setup and teardown."""

    installed: dict[object, tuple[Token, ...]] = field(default_factory=dict)
    violations: list[str] = field(default_factory=list)
    reads: dict[int, set[tuple[Token, ...]]] = field(default_factory=dict)
    serial: itertools.count = field(default_factory=itertools.count)

    def uninstall(self, marker: object) -> None:
        del self.installed[marker]


@dataclass
class Slot:
    """One component of the pool, and the calls that the model made for it."""

    name: str
    variants: list[Any]
    live: bool = False
    replaced: bool = False
    fiber: Fiber | None = None
    config: Any = None
    provides: bool = False

    @property
    def current(self) -> Any:
        return self.variants[1 if self.replaced else 0]


def provider(
    probe: Probe, name: str, key: str, deps: tuple[str, ...] = ()
) -> SimpleNamespace:
    """A component that provides `key` and reads the keys in `deps`."""

    def apply(ctx: Context, config: object) -> Callable[[], None]:
        token = (name, next(probe.serial))
        for dep in deps:
            ctx[dep]
        ctx.provide(key, token)
        ctx.on(EVENT, lambda: None)

        def revert() -> None:
            if any(token in tokens for tokens in probe.installed.values()):
                probe.violations.append(
                    f"{name} reverted while a dependent was installed"
                )

        return revert

    return SimpleNamespace(name=name, inject=list(deps), apply=apply)


def dependent(
    probe: Probe, name: str, deps: tuple[str, ...], fail_on: str | None = None
) -> SimpleNamespace:
    """A component whose load has two iterations, each one reading `deps`.

    It raises `ValueError` when `fail_on` is a key of its config that is true.
    """

    async def apply(ctx: Context, config: dict[str, bool] | None) -> AsyncIterator[Any]:
        run = next(probe.serial)
        for _ in range(2):
            marker = object()
            tokens = tuple(ctx[dep] for dep in deps)
            probe.reads.setdefault(run, set()).add(tokens)
            probe.installed[marker] = tokens
            yield partial(probe.uninstall, marker)
            if fail_on is not None and config and config.get(fail_on):
                raise ValueError(f"{name} failed")
            await Deferred.resolved(None)

    return SimpleNamespace(name=name, inject=list(deps), apply=apply)


def restricted_provide_violator(name: str) -> SimpleNamespace:
    """A component whose own restriction forbids the service it tries to provide."""

    def apply(ctx: Context, config: object) -> None:
        restrict(ctx, provide=["allowed"]).provide("blocked", 1)

    return SimpleNamespace(name=name, inject=[], apply=apply)


def plain(name: str, child: Any = None) -> SimpleNamespace:
    """A component with no dependencies. It can start one child component."""

    def apply(ctx: Context, config: object) -> None:
        ctx.on(EVENT, lambda: None)
        if child is not None:
            ctx.use(child)

    return SimpleNamespace(name=name, inject=[], apply=apply)


def build_pool(probe: Probe, prefix: str = "") -> list[Slot]:
    """Return the slots in listing order: dependents before the providers they need."""
    a, b = f"{prefix}a", f"{prefix}b"
    leaf = plain(f"{prefix}leaf")
    parent = dependent(probe, f"{prefix}parent", (a,))
    parent_apply = parent.apply

    async def parent_with_child(ctx: Context, config: object) -> AsyncIterator[Any]:
        ctx.use(leaf)
        async for effect in parent_apply(ctx, config):
            yield effect

    parent.apply = parent_with_child
    pool = [
        Slot(f"{prefix}c2", [dependent(probe, f"{prefix}c2", (a, b))]),
        Slot(f"{prefix}c1", [dependent(probe, f"{prefix}c1", (a,))]),
        Slot(f"{prefix}parent", [parent]),
        Slot(
            f"{prefix}b",
            [
                provider(probe, f"{prefix}b", b, (a,)),
                provider(probe, f"{prefix}b2", b, (a,)),
            ],
        ),
        Slot(
            f"{prefix}a",
            [provider(probe, f"{prefix}a", a), provider(probe, f"{prefix}a2", a)],
        ),
        Slot(f"{prefix}plain", [plain(f"{prefix}plain")]),
    ]
    for slot in pool:
        slot.provides = len(slot.variants) > 1
    return pool


def keys_of(prefix: str = "") -> list[str]:
    return [f"{prefix}a", f"{prefix}b"]


def random_ops(
    rng: random.Random, slots: list[Slot], count: int, first: tuple[Op, ...] = ()
) -> list[Op]:
    """Return calls that are valid for the model, whatever the schedule does.

    The calls in `first` come first. They must use slots that are not live.
    """
    ops: list[Op] = list(first)
    live = [False] * len(slots)
    replaced = [False] * len(slots)
    for _, index in first:
        live[index] = True
    for _ in range(count):
        index = rng.randrange(len(slots))
        if not live[index]:
            ops.append(("use", index))
            live[index] = True
        elif (
            len(slots[index].variants) > 1
            and not replaced[index]
            and rng.random() < 0.4
        ):
            ops.append(("replace", index))
            replaced[index] = True
        else:
            ops.append(("dispose", index))
            live[index] = False
    return ops


def apply_op(
    ctx: Context, pump: FramePumpScheduler, slots: list[Slot], op: Op, seed: int
) -> None:
    """Make one call.

    A realm has one provider for a key. After a provider is disposed, the schedule runs
    to quiescence, so that a later `use` of a provider of the same key does not conflict
    with a provider that is still unloading.
    """
    kind, index = op
    slot = slots[index]
    if kind == "use":
        slot.fiber = ctx.use(slot.current, slot.config)
        slot.live = True
    elif kind == "dispose":
        assert slot.fiber is not None
        slot.fiber.dispose()
        slot.live = False
        if slot.provides:
            settle(pump, seed)
    else:
        ctx.registry.replace(slot.variants[0], slot.variants[1])
        slot.replaced = True


def settle(pump: FramePumpScheduler, seed: int) -> None:
    steps = pump.pump(QUIESCENCE_LIMIT)
    assert steps < QUIESCENCE_LIMIT, f"seed {seed}: no quiescence"


def settle_by_budget(pump: FramePumpScheduler, rng: random.Random, seed: int) -> None:
    """Run budget frames until nothing is queued. A budget can allow only one step."""
    for _ in range(QUIESCENCE_LIMIT):
        if not pump.pending:
            return
        pump.pump(budget=rng.choice([0, 0.3, 1.0, 2.5]))
    raise AssertionError(f"seed {seed}: no quiescence")


def run_schedule(
    root: Context,
    pump: FramePumpScheduler,
    slots: list[Slot],
    ops: list[Op],
    rng: random.Random,
    seed: int,
    finish: Callable[[], None] | None = None,
) -> None:
    """Make each call, and pump single steps between calls. Check after each step.

    `finish` settles the schedule at the end. The default runs one large pump.
    """
    for op in ops:
        apply_op(root, pump, slots, op, seed)
        check_well_formed(root, seed)
        for _ in range(rng.randrange(4)):
            pump.pump(1)
            check_well_formed(root, seed)
    if finish is None:
        settle(pump, seed)
    else:
        finish()


def structure(root: Context, keys: list[str]) -> tuple[Any, dict[str, str | None]]:
    """The observable state: the fiber tree, and the provider of each key."""

    def node(fiber: Fiber) -> Any:
        return (
            fiber.name,
            fiber.state.name,
            tuple(effect.label for effect in fiber.get_effects()),
            tuple(sorted(node(child) for child in fiber.children)),
        )

    providers = {
        key: (None if (token := root.get(key, strict=False)) is None else token[0])
        for key in keys
    }
    return node(root.fiber), providers


def new_root(
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Context, FramePumpScheduler, Probe]:
    pump = FramePumpScheduler(clock=clock)
    return Context(pump), pump, Probe()


def static_structure(slots: list[Slot], prefix: str = "") -> Any:
    """Load the live slots in listing order, with no schedule, and observe."""
    root, pump, _ = new_root()
    for slot in slots:
        if slot.live:
            root.use(slot.current, slot.config)
    settle(pump, -1)
    return structure(root, keys_of(prefix))


NOTIFICATIONS = (
    "internal/plugin",
    "internal/replace",
    "internal/status",
    "internal/service",
    "internal/effect",
    "internal/commit",
    "internal/dispatch",
)


def watch_notifications(root: Context, armed: bool) -> None:
    """Start a plugin `watcher` with a listener on every notification event.

    When `armed` is true, each listener raises `RuntimeError`.
    """

    def apply(ctx: Context, config: object) -> None:
        def listener(*_: Any) -> None:
            if armed:
                raise RuntimeError("listener bug")

        for name in NOTIFICATIONS:
            ctx.on(name, listener)  # type: ignore[arg-type]

    root.use(SimpleNamespace(name="watcher", inject=[], apply=apply))


def effect_labels(fiber: Fiber) -> tuple[str, ...]:
    return tuple(effect.label for effect in fiber.get_effects())


def watch_effects(root: Context) -> dict[Fiber, tuple[str, ...]]:
    """Start a plugin `watcher` that records what the last `internal/effect` read.

    The root pushes the `ctx.use()` entry of the watcher before the watcher has a
    listener, so the watcher records the list of the root when it registers one.
    """
    last: dict[Fiber, tuple[str, ...]] = {}

    def apply(ctx: Context, config: object) -> None:
        def listener(fiber: Fiber) -> None:
            last[fiber] = effect_labels(fiber)

        ctx.on("internal/effect", listener)
        last[root.fiber] = effect_labels(root.fiber)

    root.use(SimpleNamespace(name="watcher", inject=[], apply=apply))
    return last


def live_fibers(fiber: Fiber) -> list[Fiber]:
    return [fiber, *(item for child in fiber.children for item in live_fibers(child))]


@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize("seed", SEEDS)
def test_the_last_effect_event_of_each_fiber_read_its_current_effects(
    seed: int,
) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    last = watch_effects(root)
    settle(pump, seed)
    slots = build_pool(probe)

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)

    for fiber in live_fibers(root.fiber):
        assert last.get(fiber, ()) == effect_labels(fiber), f"seed {seed}: {fiber.name}"


@pytest.mark.contract("LIFE-PROGRESS")
@pytest.mark.contract("LIFE-FAILURE")
@pytest.mark.divergence("notification-errors")
@pytest.mark.parametrize("seed", SEEDS)
def test_a_raising_notification_listener_does_not_change_any_fiber(seed: int) -> None:
    results = []
    for armed in (False, True):
        root, pump, probe = new_root()
        watch_notifications(root, armed)
        slots = build_pool(probe)
        run_schedule(
            root,
            pump,
            slots,
            random_ops(random.Random(seed), slots, OPS),
            random.Random(seed),
            seed,
        )
        results.append(structure(root, keys_of()))
        assert probe.violations == [], f"seed {seed}"

    assert results[0] == results[1], f"seed {seed}"
    # the unarmed run is the reference: it has no failed fiber
    assert "FAILED" not in repr(results[1]), f"seed {seed}"


@pytest.mark.contract("EFF-REVERT")
@pytest.mark.divergence("notification-errors")
@pytest.mark.parametrize("raising", [False, True])
@pytest.mark.parametrize("seed", SEEDS)
def test_disposing_every_fiber_restores_the_tables(
    seed: int, raising: bool, caplog: pytest.LogCaptureFixture
) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    if raising:
        watch_notifications(root, armed=True)
        settle(pump, seed)
    before = hook_snapshot(root)
    slots = build_pool(probe)

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)
    for slot in slots:
        if slot.live:
            apply_op(root, pump, slots, ("dispose", slots.index(slot)), seed)
    settle(pump, seed)

    assert hook_snapshot(root) == before, f"seed {seed}"
    assert all(root.get(key, strict=False) is None for key in keys_of()), f"seed {seed}"
    expected = ["watcher"] if raising else []
    assert [child.name for child in root.fiber.children] == expected, f"seed {seed}"
    assert probe.installed == {}, f"seed {seed}"
    logged = any(r.name == "pycordis.watcher" for r in caplog.records)
    assert logged == raising, f"seed {seed}"


@pytest.mark.contract("LIFE-ORDER")
@pytest.mark.parametrize("seed", SEEDS)
def test_a_provider_never_reverts_under_an_installed_dependent(seed: int) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    slots = build_pool(probe)

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)

    assert probe.violations == [], f"seed {seed}"


@pytest.mark.contract("LIFE-PROGRESS")
@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize("driver", ["steps", "budget"])
@pytest.mark.parametrize("seed", SEEDS)
def test_every_schedule_reaches_quiescence_with_each_fiber_in_its_right_state(
    seed: int, driver: str
) -> None:
    rng = random.Random(seed)
    time_rng = random.Random(seed + 1000)
    now = 0.0

    def seeded_clock() -> float:
        nonlocal now
        now += time_rng.random()
        return now

    root, pump, probe = new_root(seeded_clock)
    slots = build_pool(probe)
    finish = (
        None if driver == "steps" else lambda: settle_by_budget(pump, time_rng, seed)
    )

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed, finish)

    for slot in slots:
        if not slot.live:
            continue
        assert slot.fiber is not None
        ready = all(
            root.get(dep, strict=False) is not None for dep in slot.fiber.inject
        )
        expected = FiberState.ACTIVE if ready else FiberState.PENDING
        assert slot.fiber.state == expected, f"seed {seed}: {slot.name}"
        assert bool(slot.fiber.unresolved) == (expected == FiberState.PENDING), (
            f"seed {seed}: {slot.name}"
        )


@pytest.mark.contract("LIFE-CONFLUENT")
@pytest.mark.parametrize("seed", SEEDS)
def test_a_schedule_ends_where_a_static_load_of_the_same_components_ends(
    seed: int,
) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    slots = build_pool(probe)

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)

    assert structure(root, keys_of()) == static_structure(slots), f"seed {seed}"


def watch_status(root: Context, attempts: list[str]) -> None:
    """Register a restricted `internal/status` listener that disposes its fibers.

    The host owns every fiber, so each call raises `CordisError`, which the listener
    catches. A call that succeeded would change the structure.
    """

    def on_status(fiber: Any, *_: Any) -> None:
        attempts.append(fiber.name)
        try:
            fiber.dispose()
        except CordisError:
            pass

    restrict(root, inject=["unused"]).on("internal/status", on_status)


@pytest.mark.contract("LIFE-CONFLUENT")
@pytest.mark.parametrize("seed", SEEDS)
def test_a_restricted_status_listener_that_disposes_foreign_fibers_changes_nothing(
    seed: int,
) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    slots = build_pool(probe)
    attempts: list[str] = []
    watch_status(root, attempts)

    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)

    static_root, static_pump, _ = new_root()
    watch_status(static_root, [])
    for slot in slots:
        if slot.live:
            static_root.use(slot.current, slot.config)
    settle(static_pump, -1)
    assert structure(root, keys_of()) == structure(static_root, keys_of()), (
        f"seed {seed}"
    )
    assert attempts or not any(slot.live for slot in slots), f"seed {seed}"


@pytest.mark.contract("EFF-ISOLATE")
@pytest.mark.parametrize("seed", SEEDS)
def test_components_at_different_keys_interleave_as_they_run_one_after_the_other(
    seed: int,
) -> None:
    rng = random.Random(seed)
    probe = Probe()
    group_x, group_y = build_pool(probe, "x"), build_pool(probe, "y")
    ops_x = random_ops(rng, group_x, OPS)
    ops_y = random_ops(rng, group_y, OPS)

    def run(order: list[tuple[list[Slot], Op]], pumps: random.Random | None) -> Any:
        root, pump, _ = new_root()
        for slots, op in order:
            apply_op(root, pump, slots, op, seed)
            if pumps is not None:
                pump.pump(pumps.randrange(4))
        settle(pump, seed)
        return structure(root, keys_of("x") + keys_of("y"))

    sequential = [(group_x, op) for op in ops_x] + [(group_y, op) for op in ops_y]
    merged: list[tuple[list[Slot], Op]] = []
    pending = {id(group_x): list(ops_x), id(group_y): list(ops_y)}
    groups = {id(group_x): group_x, id(group_y): group_y}
    while any(pending.values()):
        gid = rng.choice([g for g, queue in pending.items() if queue])
        merged.append((groups[gid], pending[gid].pop(0)))

    interleaved_result = run(merged, random.Random(seed))
    for slots in (group_x, group_y):
        for slot in slots:
            slot.live = slot.replaced = False
            slot.fiber = None
    sequential_result = run(sequential, None)

    assert interleaved_result == sequential_result, f"seed {seed}"


@pytest.mark.contract("REG-WELLFORMED")
@pytest.mark.parametrize("seed", SEEDS)
def test_the_registry_is_well_formed_after_every_step(seed: int) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    slots = build_pool(probe)

    # `run_schedule` checks the registry after each call and each single step
    run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)
    check_well_formed(root, seed)


@pytest.mark.contract("LIFE-COHERENT")
@pytest.mark.parametrize("seed", SEEDS)
def test_every_iteration_of_a_load_reads_one_resolution(seed: int) -> None:
    rng = random.Random(seed)
    root, pump, probe = new_root()
    slots = build_pool(probe)

    # a dependent and its provider load first, so that every seed has loads to check
    first = (("use", 1), ("use", 4))
    ops = random_ops(rng, slots, OPS, first)
    for op in first:
        apply_op(root, pump, slots, op, seed)
    settle(pump, seed)
    run_schedule(root, pump, slots, ops[len(first) :], rng, seed)

    assert probe.reads
    assert all(len(resolutions) == 1 for resolutions in probe.reads.values()), (
        f"seed {seed}"
    )


@pytest.mark.contract("LIFE-FAILURE")
@pytest.mark.parametrize("seed", SEEDS)
def test_a_failed_fiber_leaves_its_siblings_unchanged_and_update_recovers_it(
    seed: int,
) -> None:
    rng = random.Random(seed)
    probe = Probe()
    slots = build_pool(probe)
    failing = Slot("failing", [dependent(probe, "failing", ("a",), fail_on="fail")])
    failing.config = {"fail": True}
    restricted_failing = Slot(
        "restricted_failing", [restricted_provide_violator("restricted_failing")]
    )
    extras = [failing, restricted_failing]
    ops = random_ops(rng, slots + extras, OPS)

    def run(with_extras: bool) -> tuple[Context, FramePumpScheduler, list[Slot]]:
        root, pump, _ = new_root()
        pool = [*build_pool(probe), *extras] if with_extras else build_pool(probe)
        for extra in extras:
            extra.live = extra.replaced = False
            extra.fiber = None
        run_schedule(
            root,
            pump,
            pool,
            [op for op in ops if with_extras or op[1] < len(slots)],
            random.Random(seed),
            seed,
        )
        return root, pump, pool

    root, pump, _ = run(True)
    if failing.live and root.get("a", strict=False) is not None:
        assert failing.fiber is not None
        assert failing.fiber.state == FiberState.FAILED, f"seed {seed}"
        assert isinstance(failing.fiber.error, ValueError), f"seed {seed}"
        assert failing.fiber.get_effects() == [], f"seed {seed}"
    if restricted_failing.live:
        assert restricted_failing.fiber is not None
        assert restricted_failing.fiber.state == FiberState.FAILED, f"seed {seed}"
        assert isinstance(restricted_failing.fiber.error, CordisError), f"seed {seed}"
        assert restricted_failing.fiber.get_effects() == [], f"seed {seed}"
    with_failure = structure(root, keys_of())
    # the failed fibers are outside the comparison: remove them, then compare the rest
    for extra in extras:
        if extra.live:
            assert extra.fiber is not None
            extra.fiber.dispose()
    if any(extra.live for extra in extras):
        settle(pump, seed)
    after_removal = structure(root, keys_of())
    reference_root, _, _ = run(False)

    assert after_removal == structure(reference_root, keys_of()), f"seed {seed}"
    assert with_failure[1] == after_removal[1], f"seed {seed}"
    assert probe.violations == [], f"seed {seed}"
