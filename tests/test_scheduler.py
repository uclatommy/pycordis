"""Tests for `Deferred`, tasks, `ImmediateScheduler`, and the `FakeClock` helper."""

import dataclasses
import logging
import random
import threading
import types
from collections.abc import Callable, Coroutine
from concurrent.futures import CancelledError, Future
from typing import Any

import pytest
from test_invariants import (
    OPS,
    SEEDS,
    Probe,
    build_pool,
    keys_of,
    random_ops,
    run_schedule,
    settle,
    structure,
)

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import Fiber
from pycordis.scheduler import (
    FramePumpScheduler,
    ImmediateScheduler,
    StepKind,
    StepOwner,
    StepReport,
    observe_steps,
    spawn,
)
from pycordis.timer import CLOCK, ManualClock, TimerService

Run = Callable[[Coroutine[Any, Any, Any]], Deferred[Any]]


# Deferred


def test_deferred_resolves_once_and_rejects_a_second_completion() -> None:
    deferred = Deferred[int]()
    with pytest.raises(CordisError, match="DEFERRED_PENDING"):
        deferred.result()

    deferred.resolve(4)

    assert deferred.done()
    assert deferred.result() == 4
    with pytest.raises(CordisError, match="already complete"):
        deferred.reject(ValueError())


@pytest.mark.parametrize("outcome", ["value", "error", "cancelled"])
def test_from_future_follows_the_future(outcome: str) -> None:
    future: Future[int] = Future()
    deferred = Deferred.from_future(future)
    assert not deferred.done()

    if outcome == "value":
        future.set_result(5)
        assert deferred.result() == 5
    elif outcome == "error":
        future.set_exception(KeyError("k"))
        with pytest.raises(KeyError):
            deferred.result()
    else:
        future.cancel()
        with pytest.raises(CancelledError):
            deferred.result()


# Tasks


class _YieldsInt:
    def __await__(self) -> Any:
        return (yield 1)


@types.coroutine
def _bare_yield() -> Any:
    yield 1


@pytest.mark.parametrize(
    "awaitable",
    [lambda: 3, lambda: object(), _YieldsInt, _bare_yield],
    ids=["int", "object", "yields-int", "bare-yield"],
)
def test_awaiting_anything_but_a_deferred_raises_type_error(
    run: Run, awaitable: Callable[[], Any]
) -> None:
    async def body() -> None:
        await awaitable()

    with pytest.raises(TypeError):
        run(body()).result()


def test_task_can_catch_the_type_error_of_a_bad_await(run: Run) -> None:
    async def body() -> str:
        try:
            await _bare_yield()
        except TypeError:
            await Deferred.resolved(None)
            return "recovered"
        return "unreachable"

    assert run(body()).result() == "recovered"


# ImmediateScheduler


def test_run_until_quiet_raises_when_a_task_stays_parked(
    scheduler: ImmediateScheduler,
) -> None:
    async def body() -> None:
        await Deferred[None]()

    spawn(scheduler, body())

    with pytest.raises(TimeoutError, match="1 task"):
        scheduler.run_until_quiet(timeout=0.01)


# FramePumpScheduler


class StepClock:
    """A clock that each step advances by one second, and that counts its reads."""

    def __init__(self) -> None:
        self.now = 0.0
        self.reads = 0

    def __call__(self) -> float:
        self.reads += 1
        return self.now

    def step(self) -> None:
        self.now += 1.0


@pytest.mark.parametrize(
    ("max_steps", "budget", "message"),
    [
        (None, None, "max_steps, budget"),
        (-1, None, "max_steps must not be negative, got -1"),
        (None, -0.5, "budget must be a number of seconds >= 0, got -0.5"),
        (3, float("nan"), "got nan"),
    ],
)
def test_pump_rejects_an_invalid_limit(
    max_steps: int | None, budget: float | None, message: str
) -> None:
    pump = FramePumpScheduler()
    pump.submit(lambda: None)

    with pytest.raises(ValueError, match=message):
        pump.pump(max_steps, budget=budget)
    assert pump.pending == 1


@pytest.mark.parametrize("limit", [{"max_steps": 5}, {"budget": 60.0}])
def test_pump_leaves_later_steps_queued_when_a_step_raises(
    limit: dict[str, Any],
) -> None:
    pump = FramePumpScheduler()
    seen: list[str] = []

    def fail() -> None:
        raise RuntimeError("step failed")

    pump.submit(fail)
    pump.submit(lambda: seen.append("later"))

    with pytest.raises(RuntimeError, match="step failed"):
        pump.pump(**limit)
    assert pump.pending == 1
    assert pump.pump(5) == 1
    assert seen == ["later"]


# Step reports


class Stepper:
    """A built-in scheduler with a counting clock, and a way to run its queue."""

    def __init__(
        self, kind: type[ImmediateScheduler] | type[FramePumpScheduler]
    ) -> None:
        self.clock = StepClock()
        self.scheduler = kind(clock=self.clock)

    def run(self) -> None:
        if isinstance(self.scheduler, FramePumpScheduler):
            self.scheduler.pump(100)
        else:
            with self.scheduler.call():
                pass


@pytest.fixture(params=[ImmediateScheduler, FramePumpScheduler])
def stepper(request: pytest.FixtureRequest) -> Stepper:
    return Stepper(request.param)


def test_a_step_that_raises_reports_before_the_exception_propagates(
    stepper: Stepper,
) -> None:
    scheduler = stepper.scheduler
    reports: list[StepReport] = []
    observe_steps(scheduler, reports.append)
    failure = RuntimeError("step failed")

    def fail() -> None:
        raise failure

    async def body() -> None:
        raise ValueError("task failed")

    with pytest.raises(RuntimeError, match="step failed"):
        with scheduler.call():
            scheduler.submit(fail)
        stepper.run()
    assert [(r.kind, r.error) for r in reports] == [(StepKind.SUBMITTED, failure)]

    task = spawn(scheduler, body())
    stepper.run()
    assert [r.error for r in reports[1:]] == [None]
    with pytest.raises(ValueError, match="task failed"):
        task.result()


def test_a_callback_that_raises_is_logged_and_later_work_runs(
    stepper: Stepper, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[str] = []

    def bad(report: StepReport) -> None:
        raise RuntimeError("observer failed")

    observe_steps(stepper.scheduler, bad)
    observe_steps(stepper.scheduler, lambda report: seen.append("second"))
    stepper.scheduler.submit(lambda: seen.append("a"))
    stepper.scheduler.submit(lambda: seen.append("b"))
    with caplog.at_level(logging.ERROR, logger="pycordis.scheduler"):
        stepper.run()

    assert seen == ["a", "second", "b", "second"]
    assert "a step observer raised" in caplog.text


def test_a_callback_can_submit_and_read_but_not_call_pycordis(
    stepper: Stepper,
) -> None:
    scheduler = stepper.scheduler
    outcome: list[str] = []
    later: list[str] = []
    worker_errors: list[str] = []

    def call_from_worker() -> None:
        try:
            scheduler.assert_owner()
        except CordisError as error:
            worker_errors.append(str(error))

    def observer(report: StepReport) -> None:
        if outcome:
            return
        outcome.append("seen")
        scheduler.submit(lambda: later.append("ran"))
        with pytest.raises(CordisError, match="step observer cannot call"):
            observe_steps(scheduler, lambda r: None)
        with pytest.raises(CordisError, match="step observer cannot call"):
            scheduler.assert_owner()
        # another thread gets the thread error, not the observer error
        worker = threading.Thread(target=call_from_worker)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()

    observe_steps(scheduler, observer)
    scheduler.submit(lambda: None)
    stepper.run()
    stepper.run()

    assert later == ["ran"]
    assert worker_errors == ["WRONG_THREAD"]
    scheduler.assert_owner()  # the owner is restored


def test_a_step_reads_no_clock_when_no_callback_is_registered(
    stepper: Stepper,
) -> None:
    clock = stepper.clock
    stepper.scheduler.submit(lambda: None)
    stepper.run()
    assert clock.reads == 0

    stop = observe_steps(stepper.scheduler, lambda r: None)
    stepper.scheduler.submit(lambda: None)
    stepper.run()
    assert clock.reads == 2
    stop()
    stepper.scheduler.submit(lambda: None)
    stepper.run()
    assert clock.reads == 2


def test_a_step_that_runs_several_timer_callbacks_reports_the_first(
    scheduler: ImmediateScheduler,
) -> None:
    manual = ManualClock()
    root = Context(scheduler)
    root.provide(CLOCK, manual)
    root.use(TimerService)

    def plugin(ctx: Context, config: object) -> None:
        ctx["timeout"](lambda: None, 1.0)
        ctx["interval"](lambda: None, 2.0)

    plugin.inject = ["timer"]  # type: ignore[attr-defined]
    fiber = root.use(plugin)
    reports: list[StepReport] = []
    observe_steps(scheduler, reports.append)

    scheduler.submit(lambda: manual.advance(5.0))

    assert [(r.kind, r.owner, r.label) for r in reports] == [
        (StepKind.SUBMITTED, StepOwner(fiber.name, fiber.uid), "ctx.timeout()")
    ]


def _held(report: StepReport) -> list[object]:
    """Every attribute value of a report and of its owner."""
    values = [getattr(report, f.name) for f in dataclasses.fields(report)]
    if report.owner is not None:
        values += [
            getattr(report.owner, f.name) for f in dataclasses.fields(report.owner)
        ]
    return values


@pytest.mark.contract("LIFE-CONFLUENT")
@pytest.mark.divergence("step-reports")
@pytest.mark.parametrize("seed", SEEDS)
def test_an_observer_that_calls_pycordis_does_not_change_the_lifecycle_result(
    seed: int,
) -> None:
    def execute(observe: bool) -> tuple[Any, list[str], list[str]]:
        rng = random.Random(seed)
        pump = FramePumpScheduler()
        root = Context(pump)
        refused: list[str] = []
        names: list[str] = []

        def observer(report: StepReport) -> None:
            with pytest.raises(CordisError, match="step observer cannot call"):
                root.get("a")
            refused.append("refused")
            assert not any(isinstance(v, Fiber) for v in _held(report))
            if report.owner is not None:
                names.append(report.owner.name)
            if len(refused) == 1:
                pump.submit(lambda: None)

        if observe:
            observe_steps(pump, observer)
        slots = build_pool(Probe())
        run_schedule(root, pump, slots, random_ops(rng, slots, OPS), rng, seed)
        settle(pump, seed)
        return structure(root, keys_of()), refused, names

    plain, _, _ = execute(False)
    observed, refused, names = execute(True)

    assert refused, f"seed {seed}: the observer ran"
    assert names, f"seed {seed}: the observer read a fiber name"
    assert observed == plain, f"seed {seed}"


# FakeClock
