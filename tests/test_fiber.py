"""Fiber lifecycle: inertia, failure, disposal states, and config validation on load."""

import copy
import dataclasses
import logging
import pickle
from collections.abc import Callable, Coroutine
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeClock, Recorder, event

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.errors import Issue, ValidationError
from pycordis.events import EventOptions
from pycordis.fiber import EffectMeta, Fiber, FiberState
from pycordis.service import Service


def errors(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def record_status(ctx: Context, fiber: Fiber) -> list[tuple[FiberState, FiberState]]:
    """Return a list that gets each `(old, new)` state change of `fiber`."""
    transitions: list[tuple[FiberState, FiberState]] = []

    def listen(current: Fiber, old: FiberState) -> None:
        if current is fiber:
            transitions.append((old, current.state))

    ctx.on("internal/status", listen)
    return transitions


def slow_component(clock: FakeClock) -> Callable[[Context], Any]:
    """A component that needs 1000 ms to load and 1000 ms to unload."""

    async def apply(ctx: Context) -> Callable[[], Deferred[None]]:
        await clock.sleep(1000)
        return lambda: clock.sleep(1000)

    return apply


@pytest.mark.upstream("fiber.spec.ts::Fiber::inertia lock 1")
def test_a_provider_that_returns_during_unload_is_used_after_the_unload(
    root: Context, clock: FakeClock
) -> None:
    dispose = root.provide("foo", 1)
    fiber = root.inject(["foo"], slow_component(clock))
    clock.advance(400)
    assert fiber.state == FiberState.LOADING
    dispose()
    clock.advance(400)
    assert fiber.state == FiberState.LOADING
    clock.advance(400)
    assert fiber.state == FiberState.UNLOADING
    root.provide("foo", 1)
    clock.advance(1000)
    assert fiber.state == FiberState.LOADING
    clock.advance(1000)
    assert fiber.state == FiberState.ACTIVE


@pytest.mark.upstream("fiber.spec.ts::Fiber::inertia lock 2")
def test_a_new_binding_supersedes_the_running_load(
    root: Context, clock: FakeClock
) -> None:
    dispose = root.provide("foo", 1)
    fiber = root.inject(["foo"], slow_component(clock))
    clock.advance(400)
    assert fiber.state == FiberState.LOADING
    dispose()
    clock.advance(400)
    assert fiber.state == FiberState.LOADING
    root.provide("foo", 2)
    clock.advance(400)
    assert fiber.state == FiberState.UNLOADING
    clock.advance(1000)
    assert fiber.state == FiberState.LOADING
    clock.advance(1000)
    assert fiber.state == FiberState.ACTIVE
    assert fiber.ctx["foo"] == 2


@pytest.mark.upstream("fiber.spec.ts::Fiber::inertia lock 3")
def test_a_fiber_parks_at_pending_when_its_provider_is_disposed(
    root: Context, clock: FakeClock
) -> None:
    class Foo(Service):
        def __init__(self, ctx: Context, config: object = None) -> None:
            super().__init__(ctx, "foo")

    provider = root.use(Foo)
    fiber = root.inject(["foo"], slow_component(clock))
    clock.advance(400)
    assert fiber.state == FiberState.LOADING
    clock.advance(600)
    assert fiber.state == FiberState.ACTIVE

    provider.dispose()
    clock.advance(1000)

    assert fiber.state == FiberState.PENDING


@pytest.mark.upstream("fiber.spec.ts::Fiber::component error")
def test_a_failed_component_leaves_its_sibling_and_its_listeners_alone(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    callback = Recorder()

    def apply(ctx: Context, config: dict[str, bool] | None) -> None:
        ctx.on(event, callback)
        if not (config and config.get("foo")):
            raise RuntimeError("component error")

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber1 = root.use(apply)
        fiber2 = root.use(apply, {"foo": True})

    assert (fiber1.state, fiber2.state) == (FiberState.FAILED, FiberState.ACTIVE)
    assert str(fiber1.error) == "component error"
    assert len(errors(caplog)) == 1
    root.emit(event)
    assert len(callback.calls) == 1


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::failed fiber does not re-enter on dependency refresh"
)
def test_a_failed_fiber_does_not_load_again_when_its_provider_changes(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    apply = Recorder(lambda ctx: 1 / 0)
    dispose = root.provide("foo", 1)

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = root.inject(["foo"], apply)
        assert fiber.state == FiberState.FAILED
        dispose()
        root.provide("foo", 2)

    assert len(apply.calls) == 1
    assert fiber.state == FiberState.FAILED


@pytest.mark.upstream("fiber.spec.ts::Fiber::dispose error")
def test_an_error_in_a_disposer_is_logged_and_the_dispose_completes(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    def boom() -> None:
        raise RuntimeError("test")

    revert = Recorder(boom)
    fiber = root.use(lambda ctx, config: revert)
    assert len(revert.calls) == 0

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        result = fiber.dispose()

    assert result.result() is None
    assert len(revert.calls) == 1
    assert len(errors(caplog)) == 1


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::settles a pending fiber to DISPOSED on dispose"
)
@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::settles a failed fiber to DISPOSED on dispose"
)
@pytest.mark.upstream("fiber.spec.ts::Fiber::keeps the active dispose sequence stable")
@pytest.mark.parametrize(
    ("setup", "before", "expected"),
    [
        (
            lambda root: root.inject(["never-provided"], lambda ctx: None),
            FiberState.PENDING,
            [(FiberState.PENDING, FiberState.DISPOSED)],
        ),
        (
            lambda root: root.use(lambda ctx, config: 1 / 0),
            FiberState.FAILED,
            [(FiberState.FAILED, FiberState.DISPOSED)],
        ),
        (
            lambda root: root.use(lambda ctx, config: None),
            FiberState.ACTIVE,
            [
                (FiberState.ACTIVE, FiberState.UNLOADING),
                (FiberState.UNLOADING, FiberState.DISPOSED),
            ],
        ),
    ],
    ids=["pending", "failed", "active"],
)
def test_dispose_settles_a_fiber_to_disposed_in_one_sequence(
    root: Context,
    caplog: pytest.LogCaptureFixture,
    setup: Callable[[Context], Fiber],
    before: FiberState,
    expected: list[tuple[FiberState, FiberState]],
) -> None:
    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = setup(root)
        transitions = record_status(root, fiber)
        assert fiber.state == before

        fiber.dispose().result()

    assert fiber.uid is None
    assert fiber.state == FiberState.DISPOSED
    assert transitions == expected


@pytest.mark.divergence("creation-dispose")
@pytest.mark.contract("LIFE-CONFLUENT")
@pytest.mark.contract("EFF-REVERT")
@pytest.mark.parametrize(
    "event_name", ["internal/plugin", "internal/status", "internal/effect"]
)
def test_a_dispose_during_creation_ends_the_fiber_before_use_returns(
    root: Context, event_name: str
) -> None:
    ran: list[str] = []
    reverted: list[str] = []
    requests: list[Deferred[None]] = []

    def component(ctx: Context, config: object) -> None:
        ran.append("run")
        ctx.effect(lambda: lambda: reverted.append("revert"), "demo")

    def listen(source: Fiber, *rest: object) -> None:
        fiber: Fiber | None = source
        if event_name == "internal/effect":
            # the parent reports the new `ctx.use()` entry, which names the child
            entries = source.get_effects()
            fiber = entries[-1].fiber if entries else None
        if fiber is None or fiber.runtime is None:
            return
        if fiber.runtime.callback is component and fiber.uid is not None:
            if not requests:
                requests.extend([fiber.dispose(), fiber.dispose()])

    root.on(event_name, listen)
    fiber = root.use(component)

    assert fiber.state == FiberState.DISPOSED
    assert fiber.uid is None
    assert fiber not in root.fiber.children
    assert fiber.get_effects() == []
    assert reverted == ran
    assert requests[0] is requests[1]
    assert requests[0].done()
    assert requests[0].result() is None


def test_a_restart_from_a_plugin_listener_loads_the_fiber_once(root: Context) -> None:
    ran: list[str] = []

    def component(ctx: Context, config: object) -> None:
        ran.append("run")

    def listen(fiber: Fiber) -> None:
        if fiber.uid is not None and fiber.state == FiberState.PENDING:
            fiber.restart()

    root.on("internal/plugin", listen)
    fiber = root.use(component)

    assert fiber.state == FiberState.ACTIVE
    assert ran == ["run"]


@pytest.mark.upstream("fiber.spec.ts::Fiber::restart wrapped fiber")
def test_restart_reverts_the_fiber_and_applies_it_again(root: Context) -> None:
    callback = Recorder()
    fiber = root.use(callback)

    fiber.restart().result()

    assert len(callback.calls) == 2
    assert fiber.state == FiberState.ACTIVE


@pytest.mark.upstream("fiber.spec.ts::Fiber: config validation::fail on first load")
def test_an_invalid_config_fails_the_fiber_before_apply_runs(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    apply = Recorder()

    def config(value: dict[str, Any]) -> dict[str, Any]:
        if not value["ok"]:
            raise ValueError("not ok")
        return {**value, "resolved": True}

    component = type("Component", (), {"apply": staticmethod(apply), "Config": config})

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = root.use(component, {"ok": False})

    assert len(apply.calls) == 0
    assert fiber.state == FiberState.FAILED
    assert isinstance(fiber.error, ValidationError)


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber: config validation::keep the issues and their paths"
)
def test_a_validation_error_keeps_its_issues_and_lists_their_paths() -> None:
    issues = [Issue("not a number", ("items", 0)), Issue("required", ())]

    error = ValidationError(issues)

    assert error.issues == tuple(issues)
    assert str(error) == "invalid config:\n  - not a number (at items.0)\n  - required"


def config_component(apply: Callable[..., Any]) -> Any:
    """A component whose `Config` validates `ok` and adds `resolved`."""

    def config(value: dict[str, Any]) -> dict[str, Any]:
        if not value["ok"]:
            raise ValueError("not ok")
        return {**value, "resolved": True}

    return SimpleNamespace(apply=apply, Config=config)


@pytest.mark.upstream("fiber.spec.ts::Fiber::update recovers a failed fiber")
def test_update_loads_a_failed_fiber_again(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    fixed = [False]

    def apply(ctx: Context) -> None:
        if not fixed[0]:
            raise RuntimeError("boom")

    root.provide("foo", 1)
    calls = Recorder(apply)
    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = root.inject(["foo"], calls)
    assert fiber.state == FiberState.FAILED

    fixed[0] = True
    fiber.update(None).result()

    assert len(calls.calls) == 2
    assert fiber.state == FiberState.ACTIVE


@pytest.mark.upstream("fiber.spec.ts::Fiber::update waits for asynchronous recovery")
def test_update_resolves_when_an_asynchronous_recovery_ends(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    gate = Deferred[None]()

    async def apply(ctx: Context, config: dict[str, bool]) -> None:
        if not config["fixed"]:
            raise RuntimeError("boom")
        await gate

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = root.use(apply, {"fixed": False})
    assert fiber.state == FiberState.FAILED

    updating = fiber.update({"fixed": True})
    assert not updating.done()
    gate.resolve(None)

    assert updating.done()
    assert fiber.state == FiberState.ACTIVE


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::update surfaces a failed recovery to its caller"
)
def test_update_rejects_when_the_recovery_fails(
    root: Context, caplog: pytest.LogCaptureFixture
) -> None:
    def apply(ctx: Context, config: dict[str, str]) -> None:
        raise RuntimeError(config["message"])

    with caplog.at_level(logging.ERROR, logger="pycordis"):
        fiber = root.use(apply, {"message": "initial failure"})
        updating = fiber.update({"message": "retry failure"})

    with pytest.raises(RuntimeError, match="retry failure"):
        updating.result()
    assert fiber.state == FiberState.FAILED


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::update surfaces a failed reload to its caller"
)
@pytest.mark.upstream("fiber.spec.ts::Fiber::update does not leak a dropped failure")
@pytest.mark.parametrize("keep_result", [True, False], ids=["awaited", "dropped"])
def test_update_reports_a_failed_reload_through_the_fiber_and_its_result(
    root: Context, caplog: pytest.LogCaptureFixture, keep_result: bool
) -> None:
    fail = [False]

    def apply(ctx: Context, config: object) -> None:
        if fail[0]:
            raise RuntimeError("boom")

    fiber = root.use(apply)
    fail[0] = True
    with caplog.at_level(logging.ERROR, logger="pycordis"):
        updating = fiber.update({})

    assert fiber.state == FiberState.FAILED
    assert len(errors(caplog)) == 1
    if keep_result:
        with pytest.raises(RuntimeError, match="boom"):
            updating.result()


@pytest.mark.upstream("fiber.spec.ts::Fiber::update config on wrapped fiber")
def test_update_runs_the_component_with_each_new_config(root: Context) -> None:
    callback = Recorder()
    fiber = root.use(callback, {"msg": "hello"})
    assert [call[1] for call in callback.calls] == [{"msg": "hello"}]

    fiber.update({"msg": "world"})
    fiber.update({"msg": "!!!"})

    assert [call[1] for call in callback.calls] == [
        {"msg": "hello"},
        {"msg": "world"},
        {"msg": "!!!"},
    ]


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber::update config while injected service reloads"
)
def test_a_consumer_updated_while_its_provider_reloads_loads_once(
    root: Context, run: Callable[[Coroutine[Any, Any, Any]], Deferred[Any]]
) -> None:
    applied: list[tuple[int, str]] = []

    class Provider(Service[Any]):
        def __init__(self, ctx: Context, config: dict[str, int]) -> None:
            super().__init__(ctx, "provider")
            self.value = config["value"]

    def consume(ctx: Context, config: dict[str, str]) -> None:
        applied.append((ctx["provider"].value, config["mode"]))

    provider = root.use(Provider, {"value": 1})
    consumer = root.use(
        SimpleNamespace(inject=["provider"], apply=consume), {"mode": "old"}
    )

    async def update_both() -> None:
        # both calls run before the scheduler takes another step
        updates = [provider.update({"value": 2}), consumer.update({"mode": "new"})]
        for update in updates:
            await update

    run(update_both()).result()

    assert applied == [(1, "old"), (2, "new")]
    assert consumer.config == {"mode": "new"}
    assert consumer.state == FiberState.ACTIVE


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber: config validation::keep a running component on update"
)
def test_an_invalid_config_on_update_keeps_the_running_component(root: Context) -> None:
    apply = Recorder()
    fiber = root.use(config_component(apply), {"ok": True})

    with pytest.raises(ValidationError, match="invalid config"):
        fiber.update({"ok": False})

    assert len(apply.calls) == 1
    assert fiber.state == FiberState.ACTIVE
    assert fiber.config == {"ok": True}


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber: config validation::pass the resolved config to listeners"
)
def test_update_listeners_receive_the_resolved_config(root: Context) -> None:
    received: list[Any] = []
    applied: list[Any] = []

    def apply(ctx: Context, config: Any) -> None:
        applied.append(config)

        def listen(fiber: Fiber, config: Any, next_: Callable[[], Any]) -> Any:
            received.append(config)
            return next_()

        ctx.on("internal/update", listen)

    fiber = root.use(config_component(apply), {"ok": True})
    assert applied == [{"ok": True, "resolved": True}]

    fiber.update({"ok": True, "extra": 1}).result()

    assert received == [{"ok": True, "extra": 1, "resolved": True}]
    assert fiber.config == {"ok": True, "extra": 1}


@pytest.mark.upstream(
    "fiber.spec.ts::Fiber: config validation::keep the source config when a listener "
    "handles the update"
)
@pytest.mark.divergence("update-result")
def test_a_listener_that_handles_an_update_keeps_the_source_config(
    root: Context,
) -> None:
    received: list[Any] = []
    applied: list[Any] = []

    def apply(ctx: Context, config: Any) -> None:
        applied.append(config)
        ctx.on("internal/update", lambda fiber, config, next_: received.append(config))

    fiber = root.use(config_component(apply), {"ok": True})
    source = {"ok": True, "extra": 1}

    updating = fiber.update(source)

    assert updating.done()
    updating.result()
    assert received == [{"ok": True, "extra": 1, "resolved": True}]
    assert len(applied) == 1
    assert fiber.config is source

    fiber.restart().result()
    assert applied == [
        {"ok": True, "resolved": True},
        {"ok": True, "extra": 1, "resolved": True},
    ]


@pytest.mark.divergence("host-introspection")
def test_a_host_reads_the_fiber_tree_the_failure_and_the_effect_labels(
    root: Context,
) -> None:
    def parent(ctx: Context, config: object) -> None:
        ctx.on("custom", lambda: None)
        ctx.provide("service", 1)
        ctx.use(child)

    def child(ctx: Context, config: dict[str, bool]) -> None:
        if config["fail"]:
            raise ValueError("child failed")

    outer = root.use(parent)
    first = outer.ctx.use(child, {"fail": False})
    failing = outer.ctx.use(child, {"fail": True})

    assert [fiber.parent.fiber for fiber in outer.children] == [outer] * 3
    assert outer.children[1:] == (first, failing)
    assert root.fiber.children == (outer,)
    assert [meta.label for meta in outer.get_effects()][:2] == [
        'ctx.on("custom")',
        'ctx.provide("service")',
    ]
    assert failing.state == FiberState.FAILED
    assert isinstance(failing.error, ValueError)
    assert first.error is None

    failing.update({"fail": False})

    assert failing.state == FiberState.ACTIVE
    assert failing.error is None

    first.dispose()

    assert first not in outer.children
    assert len(outer.children) == 2


type Labels = tuple[tuple[str, "Labels"], ...]


def effect_labels(fiber: Fiber) -> Labels:
    """Copy the labels of the effects of `fiber`, with their children, as tuples."""

    def of(metas: list[Any]) -> Labels:
        return tuple((meta.label, of(meta.children)) for meta in metas)

    return of(fiber.get_effects())


def watch_effects(root: Context) -> list[tuple[Fiber, Labels]]:
    """Return a list that gets the fiber and the effects that each event reads.

    The list is empty when this function returns: the listener hears the event of its
    own registration.
    """
    reads: list[tuple[Fiber, Labels]] = []
    root.on(
        "internal/effect", lambda fiber: reads.append((fiber, effect_labels(fiber)))
    )
    reads.clear()
    return reads


type EffectCase = Callable[[Context, list[tuple[Fiber, Labels]]], Fiber]


def case_late_effect_by_event(root: Context, reads: Any) -> Fiber:
    def component(ctx: Context, config: object) -> None:
        ctx.on("open", lambda: ctx.effect(lambda: None, "late"))

    fiber = root.use(component)
    reads.clear()
    root.emit("open")
    return fiber


def case_early_call_of_a_handle(root: Context, reads: Any) -> Fiber:
    handles: list[Any] = []

    def component(ctx: Context, config: object) -> None:
        handles.append(ctx.effect(lambda: None, "first"))
        handles.append(ctx.effect(lambda: None, "second"))

    fiber = root.use(component)
    reads.clear()
    handles[0]()
    handles[0]()
    return fiber


def case_nested_sync_effect(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    reads.clear()

    def outer() -> Any:
        return fiber.ctx.effect(lambda: None, "inner")

    fiber.ctx.effect(outer, "outer")
    return fiber


def case_setup_that_raises_with_no_effect(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    reads.clear()

    def setup() -> None:
        raise ValueError("setup")

    with pytest.raises(ValueError, match="setup"):
        fiber.ctx.effect(setup, "raises")
    return fiber


def case_setup_that_raises_after_an_effect(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    reads.clear()

    def setup() -> None:
        fiber.ctx.effect(lambda: None, "left behind")
        raise ValueError("setup")

    with pytest.raises(ValueError, match="setup"):
        fiber.ctx.effect(setup, "raises")
    return fiber


def case_async_setup_that_collects_a_child(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    gate = Deferred[None]()
    reads.clear()

    async def setup() -> Any:
        child = fiber.ctx.effect(lambda: None, "child")
        await gate
        return child

    fiber.ctx.effect(setup, "outer")
    gate.resolve(None)
    return fiber


def case_handle_called_while_the_setup_runs(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    gate = Deferred[None]()

    async def setup() -> None:
        await gate

    handle = fiber.ctx.effect(setup, "slow")
    reads.clear()
    handle()
    assert reads == []  # the entry stays until the setup ends
    gate.resolve(None)
    return fiber


def case_unload(root: Context, reads: Any) -> Fiber:
    provide = root.provide("svc", 1)

    def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        ctx.on("b", lambda: None)

    component.inject = ["svc"]  # type: ignore[attr-defined]
    fiber = root.use(component)
    reads.clear()
    provide()
    return fiber


def case_restart(root: Context, reads: Any) -> Fiber:
    def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        ctx.on("b", lambda: None)

    fiber = root.use(component)
    reads.clear()
    fiber.restart()
    return fiber


def case_dispose(root: Context, reads: Any) -> Fiber:
    def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        ctx.on("b", lambda: None)

    fiber = root.use(component)
    reads.clear()
    fiber.dispose()
    return fiber


def case_use_and_dispose_on_the_parent(root: Context, reads: Any) -> Fiber:
    reads.clear()
    root.use(lambda ctx, config: None).dispose()
    return root.fiber


def case_component_that_registers_several_effects(root: Context, reads: Any) -> Fiber:
    def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        ctx.on("b", lambda: None)
        ctx.on("c", lambda: None)

    reads.clear()
    return root.use(component)


def case_async_component_that_returns_a_handle(root: Context, reads: Any) -> Fiber:
    gate = Deferred[None]()

    async def component(ctx: Context, config: object) -> Any:
        handle = ctx.effect(lambda: None, "x")
        await gate
        return handle

    reads.clear()
    fiber = root.use(component)
    gate.resolve(None)
    return fiber


def case_async_component_that_registers_effects_after_an_await(
    root: Context, reads: Any
) -> Fiber:
    gate = Deferred[None]()

    async def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        await gate
        ctx.on("b", lambda: None)
        ctx.on("c", lambda: None)

    reads.clear()
    fiber = root.use(component)
    gate.resolve(None)
    return fiber


def case_component_that_returns_a_plain_disposer(root: Context, reads: Any) -> Fiber:
    reads.clear()
    fiber = root.use(lambda ctx, config: lambda: None)
    fiber.dispose()
    return fiber


def case_component_that_fails_after_an_effect(root: Context, reads: Any) -> Fiber:
    def component(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        raise ValueError("component")

    reads.clear()
    fiber = root.use(component)
    assert fiber.state == FiberState.FAILED
    return fiber


def case_change_made_by_a_listener(root: Context, reads: Any) -> Fiber:
    fiber = root.use(lambda ctx, config: None)
    heard: list[Fiber] = []

    def raises() -> None:
        raise ValueError("setup")

    def listener(source: Fiber) -> None:
        # the effect gives a nested event, so the guard is set before the effect
        if source is fiber and not heard:
            heard.append(source)
            # a batch of the listener that changes nothing gives no event
            with pytest.raises(ValueError, match="setup"):
                fiber.ctx.effect(raises, "raises")
            fiber.ctx.effect(lambda: None, "from listener")

    root.on("internal/effect", listener)
    reads.clear()
    fiber.ctx.effect(lambda: None, "first")
    return fiber


ON_A_B: Labels = (('ctx.on("a")', ()), ('ctx.on("b")', ()))
LISTENER: tuple[str, Labels] = ('ctx.on("internal/effect")', ())

EFFECT_CASES: list[tuple[EffectCase, list[Labels]]] = [
    (case_late_effect_by_event, [(('ctx.on("open")', ()), ("late", ()))]),
    (case_early_call_of_a_handle, [(("second", ()),)]),
    (case_nested_sync_effect, [(("outer", (("inner", ()),)),)]),
    (case_setup_that_raises_with_no_effect, []),
    (case_setup_that_raises_after_an_effect, [(("left behind", ()),)]),
    (
        case_async_setup_that_collects_a_child,
        [
            (("outer", ()),),
            (("outer", ()), ("child", ())),
            (("outer", (("child", ()),)),),
        ],
    ),
    (case_handle_called_while_the_setup_runs, [()]),
    (case_unload, [()]),
    (case_restart, [(), ON_A_B]),
    (case_dispose, [()]),
    (
        case_use_and_dispose_on_the_parent,
        [(LISTENER, ("ctx.use()", ())), (LISTENER,)],
    ),
    (
        case_component_that_registers_several_effects,
        [(('ctx.on("a")', ()), ('ctx.on("b")', ()), ('ctx.on("c")', ()))],
    ),
    (
        case_async_component_that_returns_a_handle,
        [(("x", ()),), (("x", ()), ("x", ()))],
    ),
    (
        case_async_component_that_registers_effects_after_an_await,
        [(('ctx.on("a")', ()),), ON_A_B, (*ON_A_B, ('ctx.on("c")', ()))],
    ),
    (case_component_that_returns_a_plain_disposer, []),
    (case_component_that_fails_after_an_effect, [(('ctx.on("a")', ()),), ()]),
    (
        case_change_made_by_a_listener,
        [(("first", ()),), (("first", ()), ("from listener", ()))],
    ),
]


@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize(
    ("case", "expected"),
    EFFECT_CASES,
    ids=[case.__name__.removeprefix("case_") for case, _ in EFFECT_CASES],
)
def test_every_change_of_the_effects_of_a_fiber_is_followed_by_one_event_that_reads_it(
    root: Context, case: EffectCase, expected: list[Labels]
) -> None:
    reads = watch_effects(root)

    fiber = case(root, reads)

    heard = [labels for source, labels in reads if source is fiber]
    assert heard == expected
    if heard:
        assert heard[-1] == effect_labels(fiber)


@pytest.mark.divergence("host-introspection")
def test_a_listener_hears_the_event_of_its_own_registration(root: Context) -> None:
    reads: list[Labels] = []

    root.on("internal/effect", lambda fiber: reads.append(effect_labels(fiber)))

    assert reads == [(('ctx.on("internal/effect")', ()),)]


@pytest.mark.divergence("host-introspection")
def test_a_change_inside_a_handle_of_another_fiber_is_reported_on_its_maker(
    root: Context,
) -> None:
    gate = Deferred[None]()
    fiber = root.use(lambda ctx, config: None)
    reads = watch_effects(root)

    async def collect_child() -> Any:
        await gate
        yield root.effect(lambda: None, "child")

    foreign = root.effect(collect_child, "foreign")
    reads.clear()
    fiber.ctx.effect(lambda: foreign, "holder")

    assert [(source, labels) for source, labels in reads if source is fiber] == [
        (fiber, (("holder", (("foreign", ()),)),))
    ]
    reads.clear()

    gate.resolve(None)

    assert {source for source, _ in reads} == {root.fiber}
    assert effect_labels(fiber) == (("holder", (("foreign", (("child", ()),)),)),)


type Unresolved = tuple[str, ...]


def waiting(*names: str) -> SimpleNamespace:
    """A component that injects `names`."""
    return SimpleNamespace(
        name="waiting", inject=list(names), apply=lambda ctx, cfg: None
    )


def watch_unresolved(
    root: Context, target: list[Fiber]
) -> list[tuple[str, Unresolved]]:
    """Return a list that gets what each introspection event reads for `target[0]`.

    `target` is empty until the case has the fiber. An event before that reads the
    fiber from its argument, when it has one.
    """
    reads: list[tuple[str, Unresolved]] = []

    def on_fiber(name: str) -> Callable[[Fiber], None]:
        def listener(fiber: Fiber) -> None:
            if not target or fiber is target[0]:
                reads.append((name, fiber.unresolved))

        return listener

    def on_service(name: str, value: object) -> None:
        if target:
            reads.append(("service", target[0].unresolved))

    root.on("internal/plugin", on_fiber("plugin"))
    root.on("internal/replace", on_fiber("replace"))
    root.on("internal/service", on_service, EventOptions(is_global=True))
    return reads


type UnresolvedCase = Callable[[Context, list[Fiber]], Fiber]


class Checked(Service[Any]):
    accepts = False

    def __init__(self, ctx: Context, config: object = None) -> None:
        super().__init__(ctx, "foo")

    def cordis_check(self) -> bool:
        return self.accepts


def case_created_with_one_missing_service(root: Context, target: list[Fiber]) -> Fiber:
    root.provide("a", 1)
    fiber = root.use(waiting("a", "b"))
    target.append(fiber)
    return fiber


def case_provider_that_check_rejects(root: Context, target: list[Fiber]) -> Fiber:
    root.use(Checked)
    fiber = root.use(waiting("foo"))
    target.append(fiber)
    return fiber


def case_provider_appears(root: Context, target: list[Fiber]) -> Fiber:
    fiber = root.use(waiting("foo"))
    target.append(fiber)
    root.provide("foo", 1)
    return fiber


def case_provider_goes(root: Context, target: list[Fiber]) -> Fiber:
    remove = root.provide("foo", 1)
    fiber = root.use(waiting("foo"))
    target.append(fiber)
    remove()
    return fiber


def case_provider_leaves_active(root: Context, target: list[Fiber]) -> Fiber:
    provider = root.use(waiting("gate"))
    provider.ctx.provide("foo", 1)
    gate = root.provide("gate", 1)
    fiber = root.use(waiting("foo"))
    target.append(fiber)
    gate()
    return fiber


def case_replace_to_a_new_inject(root: Context, target: list[Fiber]) -> Fiber:
    old, new = waiting("a"), waiting("a", "b")
    fiber = root.use(old)
    target.append(fiber)
    root.registry.replace(old, new)
    return fiber


def case_replace_to_a_provided_inject(root: Context, target: list[Fiber]) -> Fiber:
    root.provide("b", 1)
    old, new = waiting("a"), waiting("b")
    fiber = root.use(old)
    target.append(fiber)
    root.registry.replace(old, new)
    return fiber


def case_disposed_fiber(root: Context, target: list[Fiber]) -> Fiber:
    fiber = root.use(waiting("a"))
    target.append(fiber)
    fiber.dispose()
    return fiber


UNRESOLVED_CASES: list[tuple[UnresolvedCase, list[tuple[str, Unresolved]]]] = [
    (case_created_with_one_missing_service, [("plugin", ("b",))]),
    (case_provider_that_check_rejects, [("plugin", ("foo",))]),
    (case_provider_appears, [("service", ())]),
    (case_provider_goes, [("service", ("foo",))]),
    (case_provider_leaves_active, [("service", ("foo",))]),
    (case_replace_to_a_new_inject, [("replace", ("a", "b"))]),
    (case_replace_to_a_provided_inject, [("replace", ())]),
    (case_disposed_fiber, [("plugin", ())]),
]


@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize(
    ("case", "expected"),
    UNRESOLVED_CASES,
    ids=[case.__name__.removeprefix("case_") for case, _ in UNRESOLVED_CASES],
)
def test_every_change_of_the_unresolved_services_is_followed_by_an_event_that_reads_it(
    root: Context, case: UnresolvedCase, expected: list[tuple[str, Unresolved]]
) -> None:
    target: list[Fiber] = []
    reads = watch_unresolved(root, target)

    fiber = case(root, target)

    assert reads[-len(expected) :] == expected
    assert reads[-1][1] == fiber.unresolved


@pytest.mark.divergence("host-introspection")
def test_unresolved_is_empty_for_the_root_an_active_fiber_and_a_disposed_fiber(
    root: Context,
) -> None:
    root.provide("foo", 1)
    component = waiting("foo")
    fiber = root.use(component)

    assert fiber.state == FiberState.ACTIVE
    assert (root.fiber.unresolved, fiber.unresolved) == ((), ())

    root.registry.replace(component, waiting("foo", "bar"))
    assert fiber.unresolved == ("bar",)

    fiber.dispose()

    assert fiber.state == FiberState.DISPOSED
    assert fiber.unresolved == ()


@pytest.mark.divergence("host-introspection")
def test_a_global_listener_hears_a_provider_of_an_isolated_realm(root: Context) -> None:
    isolated = root.isolate("foo")
    fiber = isolated.use(waiting("foo"))
    local: list[Unresolved] = []
    everywhere: list[Unresolved] = []
    root.on("internal/service", lambda name, value: local.append(fiber.unresolved))
    root.on(
        "internal/service",
        lambda name, value: everywhere.append(fiber.unresolved),
        EventOptions(is_global=True),
    )

    isolated.provide("foo", 1)

    assert fiber.unresolved == ()
    assert (local, everywhere) == ([], [()])


@pytest.mark.divergence("host-introspection")
def test_each_use_effect_names_its_child_fiber_and_every_other_effect_names_none(
    root: Context,
) -> None:
    def child(ctx: Context, config: object) -> None:
        return None

    def parent(ctx: Context, config: object) -> None:
        ctx.on("a", lambda: None)
        # the label alone does not make a child link
        ctx.effect(lambda: None, "ctx.use()")
        ctx.use(child)

    outer = root.use(parent)
    second = outer.ctx.use(child)

    metas = outer.get_effects()
    assert [meta.label for meta in metas] == [
        'ctx.on("a")',
        "ctx.use()",
        "ctx.use()",
        "ctx.use()",
    ]
    assert [meta.fiber for meta in metas] == [None, None, outer.children[0], second]
    assert [meta.fiber for meta in root.fiber.get_effects()] == [outer]


@pytest.mark.divergence("host-introspection")
def test_the_child_link_does_not_change_the_equality_the_repr_or_the_constructor(
    root: Context,
) -> None:
    linked = EffectMeta("x", [EffectMeta("y")], fiber=root.fiber)

    assert linked == EffectMeta("x", [EffectMeta("y")])
    assert linked != EffectMeta("x", [])
    assert "fiber" not in repr(linked)
    assert EffectMeta("x", []).fiber is None
    with pytest.raises(TypeError):
        EffectMeta("x", [], root.fiber)  # type: ignore[misc]


@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize(
    "duplicate",
    [
        copy.copy,
        copy.deepcopy,
        lambda fiber: dataclasses.asdict(EffectMeta("x", fiber=fiber))["fiber"],
    ],
    ids=["copy", "deepcopy", "asdict"],
)
def test_a_copy_of_a_fiber_is_the_same_fiber(
    root: Context, duplicate: Callable[[Fiber], Fiber]
) -> None:
    fiber = root.use(lambda ctx, config: None)

    assert duplicate(fiber) is fiber


@pytest.mark.divergence("host-introspection")
@pytest.mark.parametrize(
    ("duplicate", "keeps_fiber", "deep"),
    [
        (copy.copy, True, False),
        (copy.deepcopy, True, True),
        (lambda meta: pickle.loads(pickle.dumps(meta)), False, True),
    ],
    ids=["copy", "deepcopy", "pickle"],
)
def test_a_copied_record_names_the_same_fiber_and_a_pickled_record_names_none(
    root: Context,
    duplicate: Callable[[EffectMeta], EffectMeta],
    keeps_fiber: bool,
    deep: bool,
) -> None:
    def parent(ctx: Context, config: object) -> None:
        ctx.effect(lambda: ctx.effect(lambda: None, "inner"), "outer")
        ctx.use(lambda ctx, config: None)

    effects = root.use(parent).get_effects()

    copies = [duplicate(meta) for meta in effects]

    assert copies == effects
    assert [meta.fiber for meta in copies] == [
        meta.fiber if keeps_fiber else None for meta in effects
    ]
    assert effects[-1].fiber is not None
    assert (copies[0].children is not effects[0].children) == deep
