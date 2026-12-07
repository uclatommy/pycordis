"""`restrict`: which inject, read, and provide keys a derived context admits."""

import copy
import inspect
import pickle
import weakref
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import NamedTuple

import pytest
from loader_fakes import RecordingLoader

from pycordis.context import Context, ContextView, real_context, restrict
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import EffectMeta, Fiber, FiberState, FiberView
from pycordis.hmr import Hmr, HmrConfig, ReloadResult
from pycordis.loader import Loader
from pycordis.reflect import Impl
from pycordis.registry import inject as inject_method
from pycordis.scheduler import ImmediateScheduler, start
from pycordis.service import Service
from pycordis.traceable import (
    Exposure,
    Hidden,
    RealmView,
    Tracker,
    expose,
    get_traceable,
    realm_filter,
    receive,
)

# the components that a rejected fiber must never run record their calls here
ran: list[str] = []
# the effect of a component that a rejected replacement removes records its revert here
reverted: list[str] = []


def _no_deps(ctx: Context, config: object) -> None:
    return None


def _needs_db(ctx: Context, config: object) -> None:
    ran.append("component")


_needs_db.inject = ["db"]


class TestArguments:
    """`restrict`'s validation of its own arguments."""

    def test_every_dimension_none_raises_value_error(self, root: Context) -> None:
        with pytest.raises(ValueError, match="at least one of"):
            restrict(root)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"inject": "db"},
            {"inject_prefixes": "plugin."},
            {"provide": "db"},
            {"provide_prefixes": "plugin."},
        ],
        ids=["inject", "inject_prefixes", "provide", "provide_prefixes"],
    )
    def test_a_bare_str_in_place_of_an_iterable_raises_type_error(
        self, root: Context, kwargs: dict[str, object]
    ) -> None:
        with pytest.raises(TypeError, match="not a bare str"):
            restrict(root, **kwargs)


def _via_component(root: Context, ctx: Context) -> Fiber:
    return ctx.use(_needs_db)


def _via_inject_method(root: Context, ctx: Context) -> Fiber:
    class Owner:
        def __init__(self, ctx: Context, config: object) -> None:
            pass

        @inject_method("db")
        def warm(self) -> None:
            ran.append("inject method")

    owner = ctx.use(Owner)
    return owner.children[0]


def _via_ctx_inject(root: Context, ctx: Context) -> Fiber:
    return ctx.inject(["db"], lambda inner: ran.append("callback"))


def _with_effect(ctx: Context, config: object) -> None:
    ctx.effect(lambda: lambda: reverted.append("effect"), "old")


def _via_replace(root: Context, ctx: Context) -> Fiber:
    fiber = ctx.use(_with_effect)
    root.registry.replace(_with_effect, _needs_db)
    return fiber


def _no_act(root: Context, create: Callable[[], Fiber]) -> Fiber:
    return create()


def _update_after(root: Context, create: Callable[[], Fiber]) -> Fiber:
    fiber = create()
    with pytest.raises(CordisError, match='cannot inject "db"'):
        fiber.update(None).result()
    return fiber


def _restart_after(root: Context, create: Callable[[], Fiber]) -> Fiber:
    fiber = create()
    with pytest.raises(CordisError, match='cannot inject "db"'):
        fiber.restart().result()
    return fiber


def _update_from_status(root: Context, create: Callable[[], Fiber]) -> Fiber:
    def listen(fiber: Fiber, old: FiberState) -> None:
        if fiber.state == FiberState.FAILED:
            fiber.update(None)

    root.on("internal/status", listen)
    return create()


def _restart_from_plugin(root: Context, create: Callable[[], Fiber]) -> Fiber:
    def listen(fiber: Fiber) -> None:
        if fiber.uid is not None and fiber.state == FiberState.PENDING:
            fiber.restart()

    root.on("internal/plugin", listen)
    return create()


@pytest.mark.parametrize(
    "act",
    [
        _no_act,
        _update_after,
        _restart_after,
        _update_from_status,
        _restart_from_plugin,
    ],
    ids=[
        "no call",
        "update after the rejection",
        "restart after the rejection",
        "update from a status listener",
        "restart from a plugin listener",
    ],
)
@pytest.mark.parametrize(
    "via",
    [_via_component, _via_inject_method, _via_ctx_inject, _via_replace],
    ids=[
        "component inject",
        "an @inject method",
        "ctx.inject(deps, callback)",
        "a replacement",
    ],
)
def test_inject_outside_the_rule_fails_the_fiber(
    root: Context,
    via: Callable[[Context, Context], Fiber],
    act: Callable[[Context, Callable[[], Fiber]], Fiber],
) -> None:
    ran.clear()
    reverted.clear()
    root.provide("db", 1)
    restricted = restrict(root, inject=["other"])
    sibling = restricted.use(lambda ctx, config: None)

    fiber = act(root, lambda: via(root, restricted))

    assert fiber.state == FiberState.FAILED
    message = str(fiber.error)
    assert '"db"' in message
    assert "other" in message
    assert ran == []
    assert fiber.get_effects() == []
    assert reverted == (["effect"] if via is _via_replace else [])
    assert sibling.state == FiberState.ACTIVE
    assert root.fiber.state == FiberState.ACTIVE


def test_a_rejected_replacement_during_a_load_reverts_the_load_when_it_ends(
    root: Context,
) -> None:
    reverted.clear()
    ran.clear()
    root.provide("db", 1)
    gate = Deferred[None]()

    async def slow(ctx: Context, config: object) -> None:
        await gate
        ctx.effect(lambda: lambda: reverted.append("effect"), "slow")

    fiber = restrict(root, inject=["other"]).use(slow)
    assert fiber.state == FiberState.LOADING

    root.registry.replace(slow, _needs_db)

    assert fiber.state == FiberState.LOADING
    gate.resolve(None)
    assert fiber.state == FiberState.FAILED
    assert fiber.get_effects() == []
    assert reverted == ["effect"]
    assert ran == []


class TestReads:
    """A read, a write, or an accessor outside the rule raises `CordisError`."""

    @pytest.mark.parametrize(
        "access", [lambda ctx: ctx["db"], lambda ctx: ctx.get("db")], ids=["[]", "get"]
    )
    def test_a_read_outside_the_rule_raises(
        self, root: Context, access: Callable[[Context], object]
    ) -> None:
        root.provide("db", 1)
        restricted = restrict(root, inject=["other"])

        with pytest.raises(CordisError, match='"db"') as excinfo:
            access(restricted)
        assert "other" in str(excinfo.value)

    @pytest.mark.parametrize(
        "declare, key, checked_name",
        [
            (
                lambda root: root.accessor(
                    "gauge", lambda ctx, r: 1, lambda ctx, v, r: None
                ),
                "gauge",
                "gauge",
            ),
            (
                lambda root: (
                    root.provide("timer", object()),
                    root.mixin("timer", ["sleep"]),
                ),
                "sleep",
                "timer",
            ),
        ],
        ids=["plain accessor", "mixin accessor"],
    )
    def test_an_accessor_outside_the_rule_raises_by_the_checked_name(
        self,
        root: Context,
        declare: Callable[[Context], object],
        key: str,
        checked_name: str,
    ) -> None:
        declare(root)
        restricted = restrict(root, inject=["other"])

        for access in (
            lambda: restricted[key],
            lambda: restricted.__setitem__(key, 2),
        ):
            with pytest.raises(CordisError, match=f'"{checked_name}"') as excinfo:
                access()
            if checked_name != key:
                assert key not in str(excinfo.value)


@pytest.mark.parametrize(
    "register",
    [
        lambda ctx: ctx.provide("blocked", 1),
        lambda ctx: ctx.accessor("blocked", lambda ctx, receiver: 1),
        lambda ctx: ctx.mixin("db", ["blocked"]),
    ],
    ids=["provide", "accessor", "mixin"],
)
def test_provide_accessor_or_mixin_outside_the_rule_fails_the_fiber(
    root: Context, register: Callable[[Context], object]
) -> None:
    restricted = restrict(root, provide=["allowed"])

    fiber = restricted.use(lambda ctx, config: register(ctx))

    assert fiber.state == FiberState.FAILED
    assert '"blocked"' in str(fiber.error)
    assert "allowed" in str(fiber.error)
    assert fiber.get_effects() == []


@pytest.mark.parametrize(
    "read",
    [
        lambda ctx: ctx.root,
        lambda ctx: ctx.reflect,
        lambda ctx: ctx.registry,
        lambda ctx: ctx.events,
    ],
    ids=["root", "reflect", "registry", "events"],
)
@pytest.mark.divergence("context-restriction")
def test_a_restricted_context_gives_the_host_the_real_services_of_the_application(
    root: Context, read: Callable[[Context], object]
) -> None:
    restricted = restrict(root, inject=["other"])

    assert read(restricted) is read(root)


@pytest.mark.divergence("context-restriction")
def test_a_restricted_fiber_is_a_view_that_gives_only_the_allow_list(
    root: Context,
) -> None:
    """The view has no `ctx` or `parent`, so `fiber.parent.fiber` and the host's
    unrestricted contexts are out of reach."""
    restricted = restrict(root, inject=["other"])
    host = root.use(_no_deps)
    view = ContextView(restricted).fiber

    assert isinstance(view, FiberView) and not isinstance(view, Fiber)
    assert (view.name, view.uid, view.state) == ("root", 0, FiberState.ACTIVE)
    assert view.error is None
    assert all(isinstance(child, FiberView) for child in view.children)
    assert host.uid in [child.uid for child in view.children]
    assert view.get_effects() == root.fiber.get_effects()
    waiter = root.use(
        SimpleNamespace(name="waiter", inject=["missing"], apply=_no_deps)
    )
    assert view.unresolved == ()
    assert [child.unresolved for child in view.children if child.uid == waiter.uid] == [
        ("missing",)
    ]
    for name in ("ctx", "parent", "committed", "runtime", "logger"):
        with pytest.raises(CordisError, match=f'"{name}"'):
            getattr(view, name)
    # a protocol probe is a missing attribute, not a rule violation
    assert not hasattr(view, "__fspath__")
    assert copy.copy(view) is view and copy.deepcopy(view) is view
    for name in ("_owned", "_target", "name"):
        with pytest.raises(CordisError, match=f'cannot set "{name}"'):
            setattr(view, name, True)
        with pytest.raises(CordisError, match=f'cannot delete "{name}"'):
            delattr(view, name)


@pytest.mark.parametrize("fails", [False, True], ids=["resolves", "rejects"])
def test_wait_and_await_on_a_view_settle_with_the_view(
    root: Context, fails: bool
) -> None:
    view = ContextView(restrict(root, inject=["other"])).use(
        _needs_db if fails else _no_deps
    )

    async def awaited() -> object:
        return await view

    for run in (
        lambda: view.wait().result(),
        lambda: start(root.scheduler, awaited()).result(),
    ):
        if fails:
            with pytest.raises(CordisError) as excinfo:
                run()
            assert excinfo.value is view.error
        else:
            assert run() == view


@pytest.mark.parametrize(
    "act",
    [
        lambda view: view.dispose(),
        lambda view: view.restart(),
        lambda view: view.update(None),
    ],
    ids=["dispose", "restart", "update"],
)
def test_a_view_acts_only_on_a_fiber_that_the_component_owns(
    root: Context, act: Callable[[FiberView], object]
) -> None:
    restricted = restrict(root, inject=["other"])
    sibling = restricted.use(_no_deps)
    host = root.use(_no_deps)
    seen: dict[str, FiberView] = {}

    def plugin(ctx: ContextView, config: object) -> None:
        seen["own"] = ctx.use(_no_deps)
        seen["grandchild"] = restrict(ctx, inject=["other"]).use(_no_deps)
        # views of fibers outside the subtree, for the scope of this plugin
        scope = real_context(ctx)
        seen["sibling"] = expose(scope, sibling)
        seen["host"] = expose(scope, host)
        seen["root"] = expose(scope, root.fiber)

    assert restricted.use(plugin).state == FiberState.ACTIVE

    for name in ("own", "grandchild"):
        act(seen[name])
    for name in ("sibling", "host", "root"):
        with pytest.raises(CordisError, match="does not own"):
            act(seen[name])


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "read",
    [
        lambda ctx: ctx.use(_no_deps),
        lambda ctx: ctx.inject([], lambda inner: None),
        lambda ctx: ctx.fiber,
        lambda ctx: ctx["svc"],
        lambda ctx: ctx.get("svc"),
        lambda ctx: ctx.bail("probe"),
    ],
    ids=["use", "inject", "fiber", "item", "get", "bail"],
)
def test_a_restricted_context_gives_the_host_real_objects_and_a_view_gives_views(
    root: Context, read: Callable[[Context | ContextView], object]
) -> None:
    host_fiber = root.use(_no_deps)
    root.provide("svc", host_fiber)
    root.on("probe", lambda: host_fiber)
    restricted = restrict(root, inject=["svc"])

    assert isinstance(read(restricted), Fiber)
    assert type(read(ContextView(restricted))) is FiberView


@pytest.mark.divergence("context-restriction")
def test_a_restricted_plugin_reading_loader_ctx_gets_the_use_site(
    root: Context,
) -> None:
    """Closes the `Loader` escape: `ctx['loader'].ctx` gives the use site, not the
    loader's own unrestricted context."""
    root.use(Loader)
    restricted = restrict(root, inject=["loader"])
    captured: dict[str, ContextView] = {}

    def component(ctx: ContextView, config: object) -> None:
        captured["own"] = ctx
        captured["loader_ctx"] = ctx["loader"].ctx

    component.inject = ["loader"]
    fiber = restricted.use(component)

    assert fiber.state == FiberState.ACTIVE
    assert captured["loader_ctx"] == captured["own"]


def _calls_of(calls: list[tuple[object, ...]]) -> list[object]:
    return [call[0] for call in calls]


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    ("event", "trigger", "pick", "kind"),
    [
        ("internal/plugin", lambda root: root.use(_no_deps), _calls_of, FiberView),
        ("internal/status", lambda root: root.use(_no_deps), _calls_of, FiberView),
        ("internal/effect", lambda root: root.use(_no_deps), _calls_of, FiberView),
        ("internal/config", lambda root: root.use(_no_deps), _calls_of, FiberView),
        (
            "internal/commit",
            lambda root: root.use(_no_deps).update({"a": 1}),
            _calls_of,
            FiberView,
        ),
        (
            "internal/listener",
            lambda root: root.on("greet", lambda: None),
            _calls_of,
            Hidden,
        ),
        (
            "internal/dispatch",
            lambda root: root.emit("greet", root.fiber, (root.fiber,)),
            lambda calls: [
                element
                for call in calls
                if call[1] == "greet"
                for element in (call[2][0], call[2][1][0])
            ],
            FiberView,
        ),
    ],
    ids=["plugin", "status", "effect", "config", "commit", "listener", "dispatch"],
)
def test_a_restricted_listener_gets_views_and_placeholders_in_place_of_host_objects(
    root: Context,
    event: str,
    trigger: Callable[[Context], object],
    pick: Callable[[list[tuple[object, ...]]], list[object]],
    kind: type,
) -> None:
    calls: list[tuple[object, ...]] = []
    ContextView(restrict(root, inject=["other"])).on(
        event, lambda *args: calls.append(args), True
    )

    trigger(root)

    objects = pick(calls)
    assert objects and all(type(obj) is kind for obj in objects)
    for obj in objects:
        with pytest.raises(CordisError):
            _ = obj.ctx  # a view and a placeholder both refuse
    host_views = [obj for obj in objects if isinstance(obj, FiberView)]
    for view in host_views:
        with pytest.raises(CordisError, match="does not own"):
            view.dispose()
    # no host fiber went down through the listener
    assert root.fiber.state == FiberState.ACTIVE
    assert all(child.state == FiberState.ACTIVE for child in root.fiber.children)


def _metas_from_effect_event(root: Context, listener: ContextView) -> list[object]:
    metas: list[object] = []
    listener.on(
        "internal/effect", lambda fiber: metas.extend(fiber.get_effects()), True
    )
    root.use(_no_deps)
    return metas


def _metas_from_user_event(root: Context, listener: ContextView) -> list[object]:
    metas: list[object] = []
    listener.on("x", lambda value: metas.extend(value), True)
    root.use(_no_deps)
    root.emit("x", root.fiber.get_effects())
    return metas


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "collect",
    [_metas_from_effect_event, _metas_from_user_event],
    ids=["view get_effects", "user event"],
)
def test_a_restricted_reader_of_effects_gets_a_view_in_place_of_the_child_fiber(
    root: Context, collect: Callable[[Context, ContextView], list[object]]
) -> None:
    listener = ContextView(restrict(root, inject=["other"]))

    metas = collect(root, listener)

    # a read gives a view or `None`, never a real fiber
    assert all(
        meta.fiber is None or type(meta.fiber) is FiberView  # type: ignore[attr-defined]
        for meta in metas
    )
    links = [meta for meta in metas if meta.label == "ctx.use()"]  # type: ignore[attr-defined]
    assert links
    assert any(meta.fiber is None for meta in metas if meta not in links)  # type: ignore[attr-defined]
    for meta in links:
        assert type(meta.fiber) is FiberView  # type: ignore[attr-defined]
        with pytest.raises(CordisError, match="does not own"):
            meta.fiber.dispose()  # type: ignore[attr-defined]
    assert all(child.state == FiberState.ACTIVE for child in root.fiber.children)


@pytest.mark.divergence("context-restriction")
def test_an_exposed_effect_meta_is_a_copy_with_views_at_every_depth(
    root: Context,
) -> None:
    host = root.use(_no_deps)
    meta = EffectMeta(
        "outer", [EffectMeta("ctx.use()", fiber=host), EffectMeta("plain")], fiber=host
    )
    restricted = restrict(root, inject=["other"])
    other = restrict(root, inject=["another"])

    exposed = expose(restricted, meta)
    again = expose(other, exposed)

    assert exposed is not meta and exposed == meta
    assert meta.fiber is host and meta.children[0].fiber is host
    assert type(exposed.fiber) is FiberView
    assert type(exposed.children[0].fiber) is FiberView
    assert type(again.children[0].fiber) is FiberView
    assert exposed.children[1].fiber is None  # no child fiber stays none
    assert again.children[0].fiber != exposed.children[0].fiber
    assert receive(restricted, exposed) is exposed  # it holds views, not fibers
    assert expose(root, meta) is meta


def _leaves(value: object) -> list[object]:
    """Return the non-container elements, including dict keys, of a nested value."""
    if isinstance(value, (dict, MappingProxyType)):
        return [leaf for item in (*value, *value.values()) for leaf in _leaves(item)]
    if isinstance(value, (tuple, list, set, frozenset)):
        return [leaf for item in value for leaf in _leaves(item)]
    return [value]


def test_expose_gives_a_placeholder_for_a_provider_and_a_method_of_a_fiber(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])
    impl = Impl(uid=1, name="svc", ctx=root, value=None, isolate=object())

    hidden_impl = expose(restricted, impl)
    hidden_method = expose(restricted, root.fiber.dispose)

    assert type(hidden_impl) is Hidden and type(hidden_method) is Hidden
    assert expose(root, impl) is impl
    with pytest.raises(CordisError, match="hidden Impl"):
        _ = hidden_impl.value
    with pytest.raises(CordisError, match="hidden method of Fiber"):
        hidden_method()
    with pytest.raises(CordisError, match="hidden Impl"):
        iter(hidden_impl)
    with pytest.raises(CordisError, match="hidden Impl"):
        hidden_impl.value = 1
    assert repr(hidden_impl) == "Hidden <Impl>"
    # protocol names work, so a listener can copy or record its arguments
    assert isinstance(hidden_impl, Hidden)
    assert not hasattr(hidden_impl, "__fspath__")


def test_expose_hides_the_method_of_every_context(root: Context) -> None:
    exposed: dict[str, object] = {}

    def plugin(ctx: Context, config: object) -> None:
        exposed["own"] = expose(ctx, ctx.provide)
        exposed["host"] = expose(ctx, root.provide)

    restrict(root, inject=["other"]).use(plugin)

    for hidden in exposed.values():
        assert type(hidden) is Hidden
        with pytest.raises(CordisError, match="hidden method of Context"):
            hidden()  # type: ignore[operator]


def _host_function() -> None:
    return None


@pytest.mark.parametrize(
    "build",
    [
        lambda root: root.fiber,
        lambda root: root,
        lambda root: Impl(uid=1, name="svc", ctx=root, value=None, isolate=object()),
        lambda root: root.provide,
        lambda root: _host_function,
    ],
    ids=["fiber", "foreign context", "provider record", "method", "function"],
)
def test_receive_gives_back_the_real_object_that_expose_hid_or_wrapped(
    root: Context, build: Callable[[Context], object]
) -> None:
    restricted = restrict(root, inject=["other"])
    value = build(root)

    exposed = expose(restricted, value)

    assert exposed is not value
    assert receive(restricted, exposed) is value
    assert receive(root, exposed) is exposed  # an unrestricted scope changes nothing


def test_receive_gives_back_each_element_of_a_container_and_a_service_view(
    root: Context,
) -> None:
    class Holder:
        cordis_tracker = Tracker(property="ctx")

        def __init__(self, ctx: Context) -> None:
            self.ctx = ctx

    restricted = restrict(root, inject=["other"])
    holder = Holder(root)
    view = expose(restricted, get_traceable(root, holder))

    assert view is not holder and isinstance(view, Holder)
    assert receive(restricted, view) is holder
    for build in (
        lambda: {root.fiber: [root.fiber, root]},
        lambda: MappingProxyType({root.fiber: [root.fiber, root]}),
    ):
        exposed = expose(restricted, build())
        received = receive(restricted, exposed)
        assert type(received) is type(exposed) and received == build()
        assert received is not exposed


def test_a_function_that_crosses_equals_its_function_and_has_no_weak_reference(
    root: Context,
) -> None:
    async def host_async() -> None:
        return None

    restricted = restrict(root, inject=["other"])
    wrapped = expose(restricted, _host_function)
    wrapped_async = expose(restricted, host_async)
    to_host = receive(restricted, _host_function)

    for crossing in (wrapped, to_host):
        assert crossing is not _host_function and crossing == _host_function
        assert hash(crossing) == hash(_host_function)
        assert {_host_function: 1}[crossing] == 1
        with pytest.raises(TypeError):
            weakref.ref(crossing)
    assert not inspect.iscoroutinefunction(wrapped)
    assert inspect.iscoroutinefunction(wrapped_async)
    # a function crosses back as itself in either direction
    assert expose(restricted, to_host) is _host_function
    assert expose(restricted, wrapped) is wrapped


def test_receive_of_a_deferred_settles_with_the_received_value_or_the_same_error(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])
    view = expose(restricted, root.fiber)
    resolved, rejected = Deferred[object](), Deferred[object]()
    error = CordisError("failed")

    received = [receive(restricted, source) for source in (resolved, rejected)]
    resolved.resolve(view)
    rejected.reject(error)

    assert received[0].result() is root.fiber
    with pytest.raises(CordisError) as excinfo:
        received[1].result()
    assert excinfo.value is error


def test_a_hidden_copy_is_the_same_placeholder_and_a_pickled_one_cannot_be_received(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])
    impl = Impl(uid=1, name="svc", ctx=root, value=None, isolate=object())
    hidden = expose(restricted, impl)

    assert copy.copy(hidden) is hidden and copy.deepcopy(hidden) is hidden
    unpickled = pickle.loads(pickle.dumps(hidden))
    assert type(unpickled) is Hidden and repr(unpickled) == "Hidden <Impl>"
    with pytest.raises(CordisError, match="lost its object"):
        receive(restricted, unpickled)


def _item_pair(
    direction: str, root: Context, restricted: Context
) -> tuple[Callable[..., object], object, object, type, type]:
    """Return the crossing, the source item, the item to send, and their two types.

    A source of the `expose` direction yields host objects and takes a view back. A
    source of the `receive` direction yields views and takes a host object back.
    """
    view = expose(restricted, root.fiber)
    if direction == "expose":
        return expose, root.fiber, view, FiberView, Fiber
    return receive, view, root.fiber, Fiber, FiberView


def _generator_source(
    item: object, log: list[object]
) -> Generator[object, object, str]:
    try:
        log.append((yield item))
        log.append((yield item))
    except CordisError as error:
        log.append(f"thrown {error}")
        raise
    finally:
        log.append("closed")
    return "done"


async def _async_generator_source(
    item: object, log: list[object]
) -> AsyncGenerator[object, object]:
    try:
        log.append((yield item))
        log.append((yield item))
    except CordisError as error:
        log.append(f"thrown {error}")
        raise
    finally:
        log.append("closed")


async def _coroutine_source(item: object, fails: bool) -> object:
    if fails:
        raise CordisError("failed")
    return item


@pytest.mark.parametrize("direction", ["expose", "receive"])
@pytest.mark.parametrize("fails", [False, True], ids=["result", "error"])
def test_a_coroutine_gives_a_crossed_result_or_the_same_error(
    root: Context, direction: str, fails: bool
) -> None:
    restricted = restrict(root, inject=["other"])
    cross, item, _, crossed_type, _ = _item_pair(direction, root, restricted)

    task = start(root.scheduler, cross(restricted, _coroutine_source(item, fails)))

    if fails:
        with pytest.raises(CordisError, match="failed"):
            task.result()
    else:
        assert type(task.result()) is crossed_type


@pytest.mark.parametrize("direction", ["expose", "receive"])
def test_a_generator_crosses_items_sent_values_and_the_return_value(
    root: Context, direction: str
) -> None:
    restricted = restrict(root, inject=["other"])
    cross, item, back, crossed_type, source_type = _item_pair(
        direction, root, restricted
    )
    log: list[object] = []
    wrapper = cross(restricted, _generator_source(item, log))

    first = next(wrapper)
    second = wrapper.send(back)
    with pytest.raises(StopIteration) as stop:
        wrapper.send(back)

    assert type(first) is crossed_type and type(second) is crossed_type
    assert [type(sent) for sent in log[:2]] == [source_type, source_type]
    assert stop.value.value == "done" and log[2] == "closed"


@pytest.mark.parametrize("operation", ["throw", "close"])
def test_a_generator_forwards_throw_and_close_to_its_source(
    root: Context, operation: str
) -> None:
    restricted = restrict(root, inject=["other"])
    log: list[object] = []
    wrapper = expose(restricted, _generator_source(root.fiber, log))
    next(wrapper)

    if operation == "throw":
        with pytest.raises(CordisError, match="stop"):
            wrapper.throw(CordisError("stop"))
        assert log == ["thrown stop", "closed"]
    else:
        wrapper.close()
        assert log == ["closed"]


@pytest.mark.parametrize("direction", ["expose", "receive"])
def test_an_async_generator_crosses_items_and_sent_values(
    root: Context, direction: str
) -> None:
    restricted = restrict(root, inject=["other"])
    cross, item, back, crossed_type, source_type = _item_pair(
        direction, root, restricted
    )
    log: list[object] = []

    async def consume() -> list[object]:
        wrapper = cross(restricted, _async_generator_source(item, log))
        items = [await wrapper.asend(None), await wrapper.asend(back)]
        with pytest.raises(StopAsyncIteration):
            await wrapper.asend(back)
        return items

    items = start(root.scheduler, consume()).result()

    assert [type(crossed) for crossed in items] == [crossed_type, crossed_type]
    assert [type(sent) for sent in log[:2]] == [source_type, source_type]
    assert log[2] == "closed"


@pytest.mark.parametrize("operation", ["athrow", "aclose"])
def test_an_async_generator_forwards_athrow_and_aclose_to_its_source(
    root: Context, operation: str
) -> None:
    restricted = restrict(root, inject=["other"])
    log: list[object] = []

    async def consume() -> None:
        wrapper = expose(restricted, _async_generator_source(root.fiber, log))
        await wrapper.asend(None)
        if operation == "athrow":
            with pytest.raises(CordisError, match="stop"):
                await wrapper.athrow(CordisError("stop"))
        else:
            await wrapper.aclose()

    start(root.scheduler, consume()).result()

    assert log == (["thrown stop", "closed"] if operation == "athrow" else ["closed"])


def test_an_exposed_view_forwards_the_protocol_operations_and_filters_them(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])
    foreign = Context(ImmediateScheduler())
    target = _Sequence([root.fiber, 3, foreign])
    view = expose(restricted, target)

    assert len(view) == 3 and bool(view) and not expose(restricted, _Sequence([]))
    assert type(view[0]) is FiberView and view[1] == 3
    assert expose(restricted, root.fiber) in view and 4 not in view
    assert view == expose(restricted, target) and view != 3
    assert hash(view) == hash(expose(restricted, target))
    assert [type(item) for item in expose(restricted, _Sequence([root.fiber]))] == [
        FiberView
    ]
    with pytest.raises(CordisError, match="hidden Context"):
        _ = view[2]
    with pytest.raises(CordisError, match="hidden Context"):
        list(view)


class _Sequence:
    """A marked object with the protocol operations."""

    cordis_expose = Exposure()

    def __init__(self, items: list[object]) -> None:
        self.items = items

    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self) -> Iterator[object]:
        return iter(self.items)

    def __getitem__(self, index: int) -> object:
        return self.items[index]

    def __contains__(self, item: object) -> bool:
        return item in self.items


class _Probe(Service):
    """A service that hands out host objects through every read path."""

    cordis_expose = Exposure(hidden=frozenset({"secret"}), safe=frozenset({"raw"}))

    def __init__(self, ctx: Context, host: Fiber) -> None:
        super().__init__(ctx, "probe")
        self.host = host
        self.plain = host
        self.raw = host
        self.secret = 1
        self.stored = lambda: host
        self.host_ctx = ctx

    @property
    def prop(self) -> Fiber:
        return self.host

    def method(self) -> list[Fiber]:
        return [self.host]

    def hidden_result(self) -> Context:
        return self.host_ctx

    def own_fibers(self) -> list[Fiber]:
        """Read the fibers of the service itself, through `self`."""
        return [self.host, *self.method(), self.prop, self.plain]

    def same_host(self) -> bool:
        return self.method()[0] is self.host

    def cordis_invoke(self) -> Fiber:
        return self.host


class _PlainProbe(Service):
    """A service whose methods run with the view as `self` (`no_shadow`)."""

    def __init__(self, ctx: Context, host: Fiber) -> None:
        super().__init__(ctx, "plain_probe")
        self.cordis_tracker = Tracker(property="ctx", no_shadow=True)
        self.host = host
        self.host_ctx = ctx

    def method(self) -> list[Fiber]:
        return [self.host]

    def own_fibers(self) -> list[Fiber]:
        """Read the fibers of the service itself, through `self`."""
        return [self.host, *self.method()]

    def same_host(self) -> bool:
        return self.method()[0] is self.host

    def cordis_invoke(self) -> Context:
        return self.host_ctx


@pytest.fixture
def probe_scope(root: Context) -> tuple[Context, Context, Fiber]:
    host = root.fiber
    root.use(_Probe, host)
    root.use(_PlainProbe, host)
    root.accessor("probe.assoc", lambda ctx, receiver: host)
    restricted = restrict(root, inject=["probe", "probe.assoc", "plain_probe"])
    return root, restricted, host


def _is_view(value: object) -> bool:
    return type(value) is FiberView or (
        isinstance(value, list) and all(type(item) is FiberView for item in value)
    )


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "read",
    [
        lambda probe, plain: probe.prop,
        lambda probe, plain: probe.plain,
        lambda probe, plain: probe.stored(),
        lambda probe, plain: probe.assoc,
        lambda probe, plain: probe.method(),
        lambda probe, plain: probe(),
        lambda probe, plain: plain.method(),
    ],
    ids=[
        "property",
        "attribute",
        "stored callable",
        "associated",
        "method",
        "call",
        "no_shadow method",
    ],
)
def test_a_service_view_filters_each_read_path_for_a_restricted_caller(
    probe_scope: tuple[Context, Context, Fiber],
    read: Callable[[object, object], object],
) -> None:
    root, restricted, host = probe_scope

    assert _is_view(read(restricted["probe"], restricted["plain_probe"]))
    # an unrestricted caller gets the real objects
    result = read(root["probe"], root["plain_probe"])
    assert result is host or result == [host]


@pytest.mark.divergence("context-restriction")
def test_a_service_view_hides_a_context_and_honors_hidden_and_safe_names(
    probe_scope: tuple[Context, Context, Fiber],
) -> None:
    root, restricted, host = probe_scope
    view = restricted["probe"]

    with pytest.raises(CordisError, match="hidden Context"):
        view.hidden_result()
    with pytest.raises(CordisError, match="hidden Context"):
        restricted["plain_probe"]()
    with pytest.raises(CordisError, match='cannot read "secret"'):
        _ = view.secret
    assert view.raw is host
    assert root["probe"].secret == 1
    # the service object itself reaches the scope as a filtered view
    traced = expose(restricted, root["probe"].cordis_original)
    with pytest.raises(CordisError, match='cannot read "secret"'):
        _ = traced.secret


_DIRECT = ["host_fiber", "host_list", "host_getter", "host_ctx"]


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "read",
    [
        lambda ctx: ctx["host_fiber"],
        lambda ctx: ctx.get("host_fiber"),
        lambda ctx: ctx["host_list"],
        lambda ctx: ctx.get("host_list"),
        lambda ctx: ctx["host_getter"](),
        lambda ctx: ctx["host_acc"],
    ],
    ids=["item", "get", "list item", "list get", "provided callable", "accessor"],
)
def test_a_direct_read_filters_a_value_that_has_no_service_view(
    root: Context, read: Callable[[Context], object]
) -> None:
    host = root.use(_no_deps)
    root.provide("host_fiber", host)
    root.provide("host_list", [host])
    root.provide("host_getter", lambda: host)
    root.accessor("host_acc", lambda ctx, receiver: host)
    seen: list[object] = []

    def plugin(ctx: Context, config: object) -> None:
        seen.append(read(ctx))

    plugin.inject = _DIRECT[:3]
    fiber = restrict(root, inject=[*_DIRECT, "host_acc"]).use(plugin)

    assert fiber.state == FiberState.ACTIVE
    assert _is_view(seen[0])
    # an unrestricted caller gets the real objects
    result = read(root)
    assert result is host or result == [host]


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    ("read", "name"),
    [
        (lambda ctx: ctx["host_ctx"], "host_ctx"),
        (lambda ctx: ctx.get("host_ctx"), "get"),
    ],
    ids=["item", "get"],
)
def test_a_direct_read_of_a_host_context_fails_and_leaves_no_provider(
    root: Context, read: Callable[[Context], Context], name: str
) -> None:
    root.provide("host_ctx", root)

    def plugin(ctx: Context, config: object) -> None:
        read(ctx).provide("leak", 1)

    plugin.inject = ["host_ctx"]
    view = restrict(root, inject=["host_ctx"]).use(plugin)

    assert view.state == FiberState.FAILED
    assert f'"{name}" gives a hidden Context' in str(view.error)
    view.dispose()
    assert root.get("leak") is None
    assert read(root) is root


class _Marked:
    """A plain object with an `Exposure` and no `Tracker`."""

    cordis_expose = Exposure(hidden=frozenset({"token"}))

    def __init__(self, fiber: Fiber) -> None:
        self.fiber = fiber
        self.token = "t"
        self.name = "marked"

    def fibers(self) -> list[Fiber]:
        return [self.fiber]

    def combined(self) -> list[Fiber]:
        return [*self.fibers(), self.fiber]


def test_a_marked_object_reaches_a_restricted_scope_as_a_read_only_view(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])
    marked = _Marked(root.fiber)

    view = expose(restricted, marked)

    assert view is not marked and isinstance(view, _Marked)
    assert view.cordis_original is marked
    assert view.name == "marked"
    assert type(view.fiber) is FiberView
    # a method runs on the object itself, and its result is filtered
    assert _is_view(view.fibers()) and len(view.combined()) == 2
    with pytest.raises(CordisError, match='cannot read "token"'):
        _ = view.token
    with pytest.raises(CordisError, match="cannot set"):
        view.name = "other"
    with pytest.raises(CordisError, match="cannot delete"):
        del view.name
    assert expose(root, marked) is marked
    assert expose(restricted, [marked])[0].cordis_original is marked


class _MarkedCallable:
    """A callable object with an `Exposure`, which records what it receives."""

    cordis_expose = Exposure()

    def __init__(self, fiber: Fiber) -> None:
        self.fiber = fiber
        self.received: list[object] = []

    def __call__(self, argument: object = None) -> Fiber:
        self.received.append(argument)
        return self.fiber


class _HiddenCall(_MarkedCallable):
    cordis_expose = Exposure(hidden=frozenset({"__call__"}))


class _SafeCall(_MarkedCallable):
    cordis_expose = Exposure(safe=frozenset({"__call__"}))


class _MarkedValue:
    """An object with an `Exposure` that is not callable."""

    cordis_expose = Exposure()


class _Point(NamedTuple):
    fiber: Fiber
    label: str


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize("style", ["positional", "keyword"])
def test_a_callable_view_receives_its_arguments_and_exposes_its_result(
    root: Context, style: str
) -> None:
    restricted = restrict(root, inject=["other"])
    target = _MarkedCallable(root.fiber)
    view = expose(restricted, target)
    argument = expose(restricted, root.fiber)

    result = view(argument) if style == "positional" else view(argument=argument)

    assert callable(view) and type(result) is FiberView
    assert target.received == [root.fiber]
    assert target.received[0] is root.fiber


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize("spelling", ["call", "dunder"])
@pytest.mark.parametrize(
    ("cls", "outcome"),
    [(_HiddenCall, "raises"), (_SafeCall, "unchanged")],
    ids=["hidden", "safe"],
)
def test_call_in_hidden_or_safe_names_applies_to_the_call_of_a_view(
    root: Context, cls: type[_MarkedCallable], outcome: str, spelling: str
) -> None:
    restricted = restrict(root, inject=["other"])
    target = cls(root.fiber)
    view = expose(restricted, target)
    argument = expose(restricted, root.fiber)

    def call() -> object:
        return view(argument) if spelling == "call" else view.__call__(argument)

    if outcome == "raises":
        with pytest.raises(CordisError, match='cannot read "__call__"'):
            call()
        assert target.received == []
    else:
        assert call() is root.fiber
        assert target.received == [argument]
        assert type(target.received[0]) is FiberView


@pytest.mark.divergence("context-restriction")
def test_views_of_one_object_are_equal_only_for_the_same_scope(root: Context) -> None:
    restricted = restrict(root, inject=["other"])
    target = _MarkedCallable(root.fiber)
    view = expose(restricted, target)

    assert view == expose(restricted, target)
    assert hash(view) == hash(expose(restricted, target))
    assert view != expose(restrict(root, inject=["another"]), target)
    assert view != expose(restricted, _MarkedCallable(root.fiber))


@pytest.mark.divergence("context-restriction")
def test_an_exposure_on_a_class_that_is_not_callable_gives_a_view_that_is_not(
    root: Context,
) -> None:
    restricted = restrict(root, inject=["other"])

    assert not callable(expose(restricted, _MarkedValue()))
    assert callable(expose(restricted, _MarkedCallable(root.fiber)))


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize("by", ["attribute", "index"])
def test_an_exposure_on_a_container_subclass_filters_its_items(
    root: Context, by: str
) -> None:
    class Marked(_Point):
        cordis_expose = Exposure()

    restricted = restrict(root, inject=["other"])
    view = expose(restricted, Marked(root.fiber, "x"))

    item = view.fiber if by == "attribute" else view[0]
    assert type(item) is FiberView
    assert view.label == "x"


@pytest.fixture
def loader_scope(
    root: Context, loader: RecordingLoader
) -> tuple[Context, RecordingLoader]:
    """A loader with an entry `a` that has an outer fiber, and a restricted scope."""
    root.provide("dep", {})
    loader.mock("a", inject=None)
    loader.read([{"id": "a", "name": "a", "inject": ["dep"]}]).result()
    return restrict(root, inject=["loader"]), loader


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "read",
    [
        lambda entry: entry.live_fiber(),
        lambda entry: entry.inner_fiber,
        lambda entry: entry.outer_fiber,
    ],
    ids=["live_fiber", "inner_fiber", "outer_fiber"],
)
def test_a_loader_entry_gives_a_restricted_caller_fiber_views(
    loader_scope: tuple[Context, RecordingLoader],
    read: Callable[[object], object],
) -> None:
    restricted, loader = loader_scope
    entry = restricted["loader"].resolve("a")

    assert type(read(entry)) is FiberView
    assert type(read(loader.resolve("a"))) is Fiber


def _provider_of(loader: RecordingLoader, name: str) -> object:
    return loader.ctx.get(name, strict=False)


@pytest.mark.divergence("context-restriction")
@pytest.mark.parametrize(
    "escape",
    [
        lambda entry: entry.live_fiber().ctx,
        lambda entry: entry.outer_fiber.ctx,
        lambda entry: entry.parent.ctx,
        lambda entry: entry.parent.tree.ctx.provide("x", 1),
    ],
    ids=["live_fiber.ctx", "outer_fiber.ctx", "group.ctx", "tree.ctx.provide"],
)
def test_a_loader_entry_gives_a_restricted_caller_no_host_context(
    loader_scope: tuple[Context, RecordingLoader],
    escape: Callable[[object], object],
) -> None:
    restricted, loader = loader_scope
    entry = restricted["loader"].resolve("a")

    with pytest.raises(CordisError):
        escape(entry)
    assert _provider_of(loader, "x") is None


@pytest.mark.divergence("context-restriction")
def test_a_restricted_caller_still_reads_entry_ids_names_and_states(
    loader_scope: tuple[Context, RecordingLoader],
) -> None:
    restricted, _ = loader_scope
    entry = restricted["loader"].resolve("a")

    assert entry.id == "a" and entry.options["name"] == "a"
    assert entry.live_fiber().state == FiberState.ACTIVE
    assert [item.id for item in restricted["loader"].entries()] == ["a"]


@pytest.mark.divergence("context-restriction")
def test_a_reload_result_gives_a_restricted_caller_fiber_views(
    root: Context, tmp_path: Path
) -> None:
    service = root.use(Hmr, HmrConfig(scope=(str(tmp_path),)))
    restricted = restrict(root, inject=["hmr"])
    fiber = root.fiber

    try:
        result = restricted["hmr"].reconcile(lambda: []).result()
        exposed = expose(restricted, ReloadResult(settled=[fiber]))
    finally:
        service.dispose()  # only one `Hmr` can be active in a process

    assert isinstance(result, ReloadResult) and result.settled == []
    assert isinstance(exposed, ReloadResult)
    assert [type(item) for item in exposed.settled] == [FiberView]
    assert receive(restricted, exposed.settled[0]) is fiber


class TestContextView:
    """`ContextView`: the member table and the crossing of each kind."""

    @staticmethod
    def _view(root: Context) -> tuple[ContextView, Context]:
        """A view of the context of a restricted component, and that context."""
        held: list[Context] = []
        restrict(root, inject=["other", "mine"]).use(
            lambda ctx, config: held.append(real_context(ctx))
        )
        return ContextView(held[0]), held[0]

    def test_a_write_or_delete_of_an_attribute_raises(self, root: Context) -> None:
        view, _ = self._view(root)

        with pytest.raises(CordisError, match='cannot set "meta"'):
            view.meta = {}  # type: ignore[misc]
        with pytest.raises(CordisError, match='cannot delete "meta"'):
            del view.meta  # type: ignore[misc]

    @pytest.mark.parametrize(
        "member", ["emit", "bail", "serial", "parallel", "waterfall"]
    )
    @pytest.mark.parametrize("how", ["positional", "keyword"])
    def test_a_dispatch_of_an_internal_event_raises(
        self, root: Context, member: str, how: str
    ) -> None:
        view, _ = self._view(root)
        call = getattr(view, member)

        with pytest.raises(CordisError, match='cannot dispatch "internal/plugin"'):
            if how == "positional":
                call("internal/plugin")
            else:
                call(name="internal/plugin")

    def test_item_access_crosses_in_both_directions(self, root: Context) -> None:
        view, ctx = self._view(root)
        ctx.provide("mine", {"fiber": ctx.fiber})

        assert type(view["mine"]["fiber"]) is FiberView
        view["mine"] = view.fiber  # a FiberView crosses as the real fiber
        assert root["mine"] is receive(ctx, ctx.fiber)

    def test_views_equal_by_context_and_receive_gives_the_context(
        self, root: Context
    ) -> None:
        view, ctx = self._view(root)

        assert view == ContextView(ctx) and hash(view) == hash(ContextView(ctx))
        assert view != ContextView(root)
        assert not isinstance(view, Context)
        assert receive(ctx, view) is ctx
        assert real_context(ctx) is ctx and real_context(view) is ctx
        assert copy.deepcopy(view) is view


def _all_fibers(fiber: Fiber) -> Iterator[Fiber]:
    for child in fiber.children:
        yield child
        yield from _all_fibers(child)


class _Vault(Service):
    """A service that a restricted plugin provides."""

    provide = "vault"

    def __init__(self, ctx: object, config: object = None) -> None:
        super().__init__(ctx, "vault")  # type: ignore[arg-type]
        self.seen: list[object] = []
        self.callbacks: list[Callable[..., object]] = []

    def register(self, item: object) -> object:
        self.seen.append(item)
        return item

    def context_type(self) -> type:
        return type(self.ctx)

    def subscribe(self, callback: Callable[..., object]) -> None:
        self.callbacks.append(callback)

    def unsubscribe(self, callback: Callable[..., object]) -> None:
        self.callbacks.remove(callback)

    def fire(self, item: object) -> None:
        for callback in self.callbacks:
            callback(item)

    def cordis_invoke(self, *items: object, **named: object) -> type:
        self.seen.extend([*items, *named.values()])
        return type(self.ctx)


class _PlainVault(_Vault):
    """A restricted service whose methods run with the view as `self`."""

    def __init__(self, ctx: object, config: object = None) -> None:
        super().__init__(ctx, config)
        self.cordis_tracker = Tracker(property="ctx", no_shadow=True)


class _HostEcho(Service):
    """A callable host service that returns its arguments."""

    provide = "echo"

    def __init__(self, ctx: Context, config: object = None) -> None:
        super().__init__(ctx, "echo")
        self.received: list[object] = []

    def cordis_invoke(self, *items: object, **named: object) -> list[object]:
        self.received.extend([*items, *named.values()])
        return [*items, *named.values()]


class _HostBus(Service):
    """A host service that stores the callbacks that it gets."""

    provide = "bus"

    def __init__(self, ctx: Context, config: object = None) -> None:
        super().__init__(ctx, "bus")
        self.callbacks: list[Callable[..., object]] = []

    def subscribe(self, callback: Callable[..., object]) -> None:
        self.callbacks.append(callback)

    def unsubscribe(self, callback: Callable[..., object]) -> None:
        self.callbacks.remove(callback)

    def fire(self, *args: object, **kwargs: object) -> list[object]:
        return [callback(*args, **kwargs) for callback in self.callbacks]


class TestServiceDirections:
    """A service view crosses in the direction that its restricted side decides."""

    @pytest.mark.divergence("context-restriction")
    @pytest.mark.parametrize(
        "read",
        [
            lambda vault: vault.context_type(),
            lambda vault: vault(),
        ],
        ids=["method", "cordis_invoke"],
    )
    @pytest.mark.parametrize("service", [_Vault, _PlainVault])
    def test_a_method_of_a_restricted_service_gets_a_context_view(
        self,
        root: Context,
        service: type[_Vault],
        read: Callable[[_Vault], type],
    ) -> None:
        restrict(root, provide=["vault"]).use(service)

        assert read(root["vault"]) is ContextView

    @pytest.mark.divergence("context-restriction")
    def test_a_host_reader_exposes_its_arguments_and_receives_the_results(
        self, root: Context
    ) -> None:
        restrict(root, provide=["vault"]).use(_Vault)
        vault = root["vault"]

        result = vault.register(root.fiber)

        assert result is root.fiber
        (seen,) = vault.cordis_original.seen
        assert type(seen) is FiberView

    @pytest.mark.divergence("context-restriction")
    def test_a_restricted_reader_of_a_host_service_gives_callbacks_both_ways(
        self, root: Context
    ) -> None:
        root.use(_HostBus)
        received: list[object] = []

        def callback(item: object) -> None:
            received.append(item)

        def component(ctx: ContextView, config: object) -> None:
            bus = ctx["bus"]
            bus.subscribe(callback)
            bus.fire(ctx.fiber)  # the callback is called with a view
            bus.unsubscribe(callback)  # a wrapper equals its function
            bus.fire(item=ctx.fiber)

        component.inject = ["bus"]  # type: ignore[attr-defined]
        restrict(root, inject=["bus"]).use(component)

        assert [type(item) for item in received] == [FiberView]
        assert root["bus"].callbacks == []

    @pytest.mark.divergence("context-restriction")
    def test_a_restricted_reader_gets_its_own_context_as_the_caller(
        self, root: Context
    ) -> None:
        root.use(_HostBus)
        held: dict[str, object] = {}

        def component(ctx: ContextView, config: object) -> None:
            held["own"] = ctx
            held["caller"] = ctx["bus"].cordis_caller
            try:
                _ = ctx["bus"].cordis_caller.root
            except CordisError as error:
                held["error"] = error

        component.inject = ["bus"]  # type: ignore[attr-defined]
        restrict(root, inject=["bus"]).use(component)

        assert held["caller"] == held["own"]
        assert 'cannot read "root"' in str(held["error"])

    @pytest.mark.contract("EFF-ISOLATE")
    @pytest.mark.divergence("context-restriction")
    def test_a_restricted_service_as_this_reaches_only_the_listeners_of_its_realm(
        self, root: Context
    ) -> None:
        restrict(root, provide=["vault"]).use(_Vault)
        calls: list[str] = []
        root.on("ping", lambda: calls.append("root"))
        root.isolate("vault").on("ping", lambda: calls.append("isolated"))

        root.emit("ping", this=root["vault"])

        assert calls == ["root"]

    @pytest.mark.divergence("context-restriction")
    def test_a_restricted_filter_gets_realm_views(self, root: Context) -> None:
        seen: list[object] = []
        errors: list[CordisError] = []

        class Filter:
            def cordis_filter(self, ctx: object) -> bool:
                seen.append(ctx.isolates)  # type: ignore[attr-defined]
                try:
                    _ = ctx.provide  # type: ignore[attr-defined]
                except CordisError as error:
                    errors.append(error)
                return True

        def component(ctx: ContextView, config: object) -> None:
            ctx.emit("ping", this=Filter())

        root.on("ping", lambda: None)
        restrict(root, inject=["x"]).use(component)

        assert seen == [root.isolates]
        assert 'cannot read "provide" of a realm view' in str(errors[0])
        assert type(realm_filter(root, Filter())) is Filter  # unrestricted: unchanged

    @pytest.mark.divergence("context-restriction")
    def test_two_restricted_scopes_compose(self, root: Context) -> None:
        restrict(root, provide=["vault"]).use(_Vault)
        held: dict[str, object] = {}

        def component(ctx: ContextView, config: object) -> None:
            own = ctx.fiber
            held["own"] = own
            held["result"] = ctx["vault"].register(own)

        component.inject = ["vault"]  # type: ignore[attr-defined]
        restrict(root, inject=["vault"]).use(component)

        (seen,) = root["vault"].cordis_original.seen
        assert type(seen) is FiberView and seen != held["own"]  # one view per scope
        assert held["result"] == held["own"]

    @pytest.mark.divergence("context-restriction")
    def test_a_call_of_a_restricted_service_exposes_positional_and_keyword_arguments(
        self, root: Context
    ) -> None:
        restrict(root, provide=["vault"]).use(_Vault)
        vault = root["vault"]

        vault(root.fiber, item=root.fiber)

        assert [type(item) for item in vault.cordis_original.seen] == [FiberView] * 2

    @pytest.mark.divergence("context-restriction")
    def test_a_call_of_a_host_service_receives_arguments_and_exposes_results(
        self, root: Context
    ) -> None:
        root.use(_HostEcho)
        held: list[object] = []

        def component(ctx: ContextView, config: object) -> None:
            held.extend(ctx["echo"](ctx.fiber, item=ctx.fiber))

        component.inject = ["echo"]  # type: ignore[attr-defined]
        fiber = restrict(root, inject=["echo"]).use(component)

        assert [type(item) for item in root["echo"].received] == [Fiber] * 2
        assert [type(item) for item in held] == [FiberView] * 2
        assert held[0].name == fiber.name  # type: ignore[attr-defined]

    @pytest.mark.divergence("context-restriction")
    @pytest.mark.parametrize(
        "action",
        [
            lambda view: setattr(view, "isolates", {}),
            lambda view: delattr(view, "isolates"),
            lambda view: view.provide,
            lambda view: view.fiber,
        ],
        ids=["set", "delete", "provide", "fiber"],
    )
    def test_a_realm_view_gives_isolates_and_refuses_everything_else(
        self, root: Context, action: Callable[[RealmView], object]
    ) -> None:
        view = RealmView(root)

        assert view.isolates == root.isolates
        with pytest.raises(CordisError, match="realm view"):
            action(view)

    def test_realm_filter_keeps_a_this_without_a_filter(self, root: Context) -> None:
        scope = restrict(root, inject=["x"])
        this = object()

        assert realm_filter(scope, this) is this
