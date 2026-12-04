"""Services, accessors, and realms of the root context."""

import random
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import Recorder

from pycordis.context import Context
from pycordis.errors import CordisError
from pycordis.fiber import FiberState
from pycordis.scheduler import ImmediateScheduler


@pytest.mark.upstream("reflect.spec.ts::Reflect::Context.is()")
def test_a_subclass_instance_is_a_context(scheduler: ImmediateScheduler) -> None:
    class SubContext(Context):
        pass

    assert isinstance(SubContext(scheduler), Context)


@pytest.mark.parametrize("read", ["item", "get"])
@pytest.mark.parametrize("reader", ["root", "component"])
def test_a_key_must_be_a_str_or_a_key(root: Context, read: str, reader: str) -> None:
    ctx = root if reader == "root" else root.use(lambda ctx, config: None).ctx

    with pytest.raises(TypeError):
        ctx[1] if read == "item" else ctx.get(1)  # type: ignore[index, arg-type]


def test_set_without_a_provider_is_an_error(root: Context) -> None:
    with pytest.raises(CordisError, match='cannot set property "foo" without provide'):
        root.set("foo", 0)
    with pytest.raises(CordisError, match='cannot set property "foo" without provide'):
        root["foo"] = 0


@pytest.mark.parametrize(
    ("first", "second", "message"),
    [
        ("accessor", "provide", 'property "foo" is already declared as accessor'),
        ("provide", "accessor", 'property "foo" is already declared as service'),
        ("accessor", "accessor", 'property "foo" is already declared as accessor'),
    ],
)
def test_a_property_name_has_one_kind(
    root: Context, first: str, second: str, message: str
) -> None:
    def declare(kind: str) -> None:
        if kind == "provide":
            root.provide("foo")
        else:
            root.accessor("foo", lambda ctx, receiver: 1)

    declare(first)
    with pytest.raises(CordisError, match=message):
        declare(second)


def test_an_accessor_without_a_setter_is_read_only(root: Context) -> None:
    root.accessor("answer", lambda ctx, receiver: 42)

    with pytest.raises(CordisError, match='property "answer" is read-only'):
        root["answer"] = 0


def test_a_mixin_gives_none_while_the_service_is_absent(root: Context) -> None:
    root.mixin("foo", ["bar"])

    assert root["bar"] is None


@pytest.mark.contract("EFF-REVERT")
@pytest.mark.parametrize("seed", range(20))
def test_reverting_every_provision_restores_the_provider_tables(
    root: Context, seed: int
) -> None:
    rng = random.Random(seed)
    names = ["a", "b", "c"]
    handles: dict[str, Any] = {}
    for _ in range(30):
        name = rng.choice(names)
        if name in handles and rng.random() < 0.5:
            handles.pop(name)()
        elif name not in handles:
            handles[name] = root.provide(name, rng.random())
    root.mixin("a", ["x"])

    root.fiber.dispose()

    assert [root.get(name, strict=False) for name in names] == [None] * 3, seed
    assert not root.fiber.provisions, seed
    assert root.fiber.get_effects() == [], seed
    for name in names:
        root.provide(name)


def message(call: Callable[[], object]) -> str | None:
    """Return the message of the `CordisError` that `call` raises, or `None`."""
    try:
        call()
    except CordisError as error:
        return str(error)
    return None


@pytest.mark.upstream("reflect.spec.ts::Reflect::access check")
def test_a_component_context_reads_and_sets_only_declared_services(
    root: Context,
) -> None:
    results: list[object] = []

    def first(ctx: Context, config: object) -> None:
        results.append(message(lambda: ctx["bar"]))
        results.append(message(lambda: ctx.__setitem__("bar", 0)))

    def second(ctx: Context, config: object) -> None:
        results.append(message(lambda: ctx.__setitem__("foo", 0)))
        results.append(message(lambda: ctx.provide("foo")))
        results.append(message(lambda: ctx.provide("foo")))
        results.append(message(lambda: ctx.__setitem__("foo", 0)))

    root.use(first)
    root.use(second)

    assert results == [
        'cannot get property "bar" without inject',
        'cannot set property "bar" without provide',
        'cannot set property "foo" without provide',
        None,
        'service "foo" has been registered at <second>',
        None,
    ]


@pytest.mark.upstream("reflect.spec.ts::Reflect::service injection")
def test_a_derived_context_of_an_injecting_component_reads_its_meta(
    root: Context,
) -> None:
    seen: list[object] = []
    root.mixin("foo", ["bar"])
    root.provide("foo")
    root.set("foo", SimpleNamespace(bar=1))

    def child(ctx: Context, config: object) -> None:
        seen.append(ctx.meta["baz"])

    root.inject(["foo"], lambda ctx: ctx.extend(baz=2).use(child))

    assert root.get("foo") is not None
    assert root.get("bar") is None
    assert seen == [2]


@pytest.mark.upstream("reflect.spec.ts::Reflect::access error")
def test_an_access_error_names_the_rule_that_the_access_breaks(
    root: Context,
) -> None:
    root.provide("foo")
    root.set("foo", SimpleNamespace(bar=1))
    results: list[object] = []

    def inside(ctx: Context) -> None:
        results.append(message(lambda: ctx["bar"]))
        results.append(message(lambda: ctx.__setitem__("bar", 0)))

    fiber = root.inject(["foo"], inside)
    fiber.dispose()

    assert results == [
        'cannot get property "bar" without inject',
        'cannot set property "bar" without provide',
    ]
    assert message(lambda: fiber.ctx["foo"]) == (
        'cannot get required service "foo" in inactive context'
    )


@pytest.mark.upstream("reflect.spec.ts::Reflect::service inject leak")
def test_a_disposed_fiber_cannot_read_its_service(root: Context) -> None:
    root.provide("foo")
    root.set("foo", SimpleNamespace(bar=1))
    fiber = root.inject(["foo"], lambda ctx: None)

    assert fiber.ctx["foo"] is not None
    fiber.dispose()

    assert message(lambda: fiber.ctx["foo"]) == (
        'cannot get required service "foo" in inactive context'
    )


@pytest.mark.upstream(
    "reflect.spec.ts::Reflect::does not load a fiber disposed during service "
    "notification"
)
def test_a_fiber_disposed_during_notification_does_not_load(root: Context) -> None:
    apply = Recorder()
    component = SimpleNamespace(inject=["foo"], apply=apply)
    fiber1 = root.use(component, {"id": 1})
    fiber2 = root.use(component, {"id": 2})
    root.on(
        "internal/status",
        lambda fiber, old: (
            fiber2.dispose()
            if fiber is fiber1 and fiber.state == FiberState.LOADING
            else None
        ),
    )

    root.provide("foo", {})

    assert [call[1]["id"] for call in apply.calls] == [1]
    assert fiber2.state == FiberState.DISPOSED
    root.fiber.dispose()


HINT = (
    'declare "metrics" in inject, or use ctx.inject(["metrics"], callback) for an '
    "optional service"
)
READS: dict[str, Callable[[Context], object]] = {
    "item": lambda ctx: ctx["metrics"],
    "get": lambda ctx: ctx.get("metrics"),
}


@pytest.mark.parametrize(
    ("read", "declared", "notes"),
    [
        ("item", False, [HINT]),
        pytest.param(
            "get",
            False,
            [HINT],
            marks=[
                pytest.mark.divergence("checked-get"),
                pytest.mark.contract("LIFE-ORDER"),
            ],
        ),
        ("item", True, []),
    ],
)
def test_only_an_undeclared_access_names_both_declarations(
    root: Context, read: str, declared: bool, notes: list[str]
) -> None:
    # a sibling provides the service, so that no ancestor of the reader admits it
    root.use(lambda ctx, config: ctx.provide("metrics", 1))
    if declared:
        fiber = root.inject(["metrics"], lambda ctx: None)
        fiber.dispose()
        reader = fiber.ctx
    else:
        reader = root.use(lambda ctx, config: None).ctx

    with pytest.raises(CordisError) as caught:
        READS[read](reader)

    assert getattr(caught.value, "__notes__", []) == notes


def outcome(call: Callable[[], object]) -> object:
    """Return what `call` returns, or the message of the `CordisError` it raises."""
    try:
        return call()
    except CordisError as error:
        return str(error)


def reads(ctx: Context) -> tuple[object, ...]:
    """Read `foo` from `ctx` four ways.

    The ways are `ctx[key]`, `ctx.get(key)`, `ctx.get(key, strict=False)`, and the
    unchecked host lookup `ctx.reflect.get(ctx, key)`.
    """
    return (
        outcome(lambda: ctx["foo"]),
        outcome(lambda: ctx.get("foo")),
        outcome(lambda: ctx.get("foo", strict=False)),
        ctx.reflect.get(ctx, "foo"),
    )


def read_undeclared(root: Context) -> tuple[object, ...]:
    # a sibling provides `foo`: a provision of the root would admit the read
    root.use(lambda ctx, config: ctx.provide("foo", 1))
    return reads(root.use(lambda ctx, config: None).ctx)


def read_loaded(root: Context) -> tuple[object, ...]:
    root.provide("foo", 1)
    return reads(root.inject(["foo"], lambda ctx: None).ctx)


def read_provided(root: Context) -> tuple[object, ...]:
    seen: list[tuple[object, ...]] = []

    def provider(ctx: Context, config: object) -> None:
        ctx.provide("foo", 1)
        # the fiber is still loading, so `strict` hides its own provision
        seen.append(reads(ctx))

    root.use(provider)
    return seen[0]


def read_unloaded(root: Context) -> tuple[object, ...]:
    root.provide("foo", 1)
    fiber = root.inject(["foo"], lambda ctx: None)
    fiber.dispose()
    return reads(fiber.ctx)


def read_hidden(root: Context) -> tuple[object, ...]:
    seen: list[tuple[object, ...]] = []
    provider = root.use(lambda ctx, config: ctx.provide("foo", 1))
    # the dependent unloads first, and reads while the provider's fiber disposes
    root.inject(
        ["foo"], lambda ctx: ctx.effect(lambda: lambda: seen.append(reads(ctx)))
    )
    provider.dispose()
    return seen[0]


def read_changed(root: Context) -> tuple[object, ...]:
    remove = root.provide("foo", 1)
    fiber = root.inject(["foo"], lambda ctx: None)
    with root.scheduler.call():
        remove()
        root.provide("foo", 2)
        # the fiber has not reloaded yet: it still resolves `foo` to the first provider
        return reads(fiber.ctx)


def read_across_an_isolate(root: Context) -> tuple[object, ...]:
    root.provide("foo", 1)
    return reads(root.inject(["foo"], lambda ctx: None).ctx.isolate("foo"))


def read_root(root: Context) -> tuple[object, ...]:
    root.provide("foo", 1)
    return reads(root)


def read_isolated_root(root: Context) -> tuple[object, ...]:
    root.provide("foo", 1)
    return reads(root.isolate("foo"))


NO_INJECT = 'cannot get property "foo" without inject'
INACTIVE = 'cannot get required service "foo" in inactive context'


@pytest.mark.divergence("checked-get")
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        (read_undeclared, (NO_INJECT, NO_INJECT, NO_INJECT, 1)),
        (read_loaded, (1, 1, 1, 1)),
        (read_provided, (1, None, 1, None)),
        (read_unloaded, (INACTIVE, None, None, 1)),
        (read_hidden, (1, None, 1, None)),
        pytest.param(
            read_changed, (1, 1, 1, 2), marks=pytest.mark.contract("LIFE-COHERENT")
        ),
        (read_across_an_isolate, (NO_INJECT, NO_INJECT, NO_INJECT, None)),
        (read_root, (1, 1, 1, 1)),
        (read_isolated_root, (None, None, None, None)),
    ],
    ids=lambda value: value.__name__.removeprefix("read_") if callable(value) else None,
)
def test_get_admits_a_read_as_an_item_access_does_and_returns_none_where_it_raises(
    root: Context,
    scenario: Callable[[Context], tuple[object, ...]],
    expected: tuple[object, ...],
) -> None:
    assert scenario(root) == expected


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        ("root", None),
        ("isolated root", None),
        ("component", "component"),
        ("shadowed root", "component"),
    ],
)
def test_the_def_site_decides_which_reads_are_checked(
    root: Context, reader: str, expected: str | None
) -> None:
    component = root.inject(["foo"], lambda ctx: None).ctx
    readers = {
        "root": root,
        "isolated root": root.isolate("foo"),
        "component": component,
        "shadowed root": root.with_shadow(component),
    }

    site = root.reflect.def_site(readers[reader])

    assert site is (None if expected is None else readers[expected])


def test_a_fiber_cannot_set_a_service_of_another_fiber(root: Context) -> None:
    root.provide("foo", 0)
    results: list[object] = []

    root.inject(["foo"], lambda ctx: results.append(message(lambda: ctx.set("foo", 1))))

    assert results == ['cannot set property "foo" in multiple fibers']
    assert root.get("foo") == 0
