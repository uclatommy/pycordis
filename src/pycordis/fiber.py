"""Fibers and effects: how pycordis undoes everything that a plugin did.

A plugin that unloads must leave nothing behind: no listener that still fires, no
timer that still runs, no service that other plugins still see. pycordis does not ask
the plugin to clean up. It records each change that the plugin makes, together with
the way to undo it, and undoes the changes itself when the plugin leaves.

An *effect* is one such change: a setup function that makes the change and returns
its inverse, the function that undoes it. A *fiber* is the record of one running
component. It holds the effects that the component registers, and reverts them,
newest first, when the component unloads or is disposed. Because pycordis can undo a
component at any time, it can also stop and restart a component when a service that
the component depends on changes: the fiber loads when every service that the
component injects has a provider, and unloads and loads again when a provider
changes.

Fibers form a tree: a fiber that a component starts with `use` is a child of the
component's fiber, and ends before its parent. Start with `Fiber.effect` (through
`Context.effect`), `EffectHandle`, and `FiberState`.
"""

import copy
import inspect
import logging
from collections.abc import (
    AsyncIterator,
    Callable,
    Coroutine,
    Generator,
    Iterator,
)
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, Any, Self

from pycordis.deferred import Deferred
from pycordis.disposables import DisposableList
from pycordis.errors import CallSite, CordisError, Issue, ValidationError
from pycordis.scheduler import Scheduler, owner_thread, spawn, start
from pycordis.traceable import expose, get_traceable

if TYPE_CHECKING:
    from pycordis.context import Context, Restriction
    from pycordis.logger import Logger
    from pycordis.reflect import Impl
    from pycordis.registry import Runtime

type Disposer = Callable[[], Deferred[None] | None]
"""A function that reverts one change. It returns a `Deferred` if it ends later."""

type EffectForm = (
    Disposer
    | Iterator[Disposer | None]
    | AsyncIterator[Disposer | None]
    | Coroutine[Any, Any, Disposer | None]
    | None
)
"""What the setup function of an effect returns.

`None` registers no inverse. A disposer is the inverse. An iterator or an async
iterator yields one inverse at a time. A coroutine returns one inverse when it ends.
"""

INACTIVE = "__INACTIVE__"
"""The epoch of a fiber that cannot run."""


class FiberState(IntEnum):
    """The lifecycle state of a fiber.

    A fiber does not run its component at once: it waits for the services that the
    component needs, and it can stop and start again when they change. The state says
    where the fiber is in that cycle. A host reads it with `Fiber.state`, for example
    to show which plugins run and which ones wait or failed.

    Attributes:
        PENDING: The fiber waits, because a service that it injects has no provider,
            or it has unloaded and has not loaded again yet.
        LOADING: The component runs its setup.
        ACTIVE: The setup is complete, and the effects of the component are in place.
        FAILED: The setup raised. The fiber holds no effects, and `Fiber.error` gives
            the error. The fiber does not load again until `Fiber.update` gives it a
            new config.
        DISPOSED: The fiber is disposed and never runs again. The state applies at
            once; the `Deferred` that `Fiber.dispose` returns resolves when the
            effects are reverted. A `dispose` during the creation of the fiber takes
            effect when the creation ends, before `Context.use` returns.
        UNLOADING: The fiber reverts its effects, because a service that it injects
            changed or went away, or because its setup failed. Next it goes to
            `LOADING` when every service has a provider again, else to `PENDING` or
            `FAILED`.
    """

    PENDING = 0
    LOADING = 1
    ACTIVE = 2
    FAILED = 3
    DISPOSED = 4
    UNLOADING = 5


@dataclass(slots=True)
class EffectMeta:
    """The label of an effect and the effects that it collected.

    A host or a test that wants to know what a plugin has set up reads this record.
    `Fiber.get_effects` gives one `EffectMeta` for each effect of the fiber, and the
    label, such as `ctx.on(ready)` or `ctx.timeout()`, tells what kind of change it is.
    Use it to show a plugin's effects, or to check that a plugin leaves none behind.

    Two records are equal when they have the same label and the same children; `fiber`
    does not take part in the comparison.

    A record keeps its `fiber` alive, so a host that keeps an old record also keeps the
    disposed fiber that it names.

    A copy of a record, from `copy.copy` or `copy.deepcopy`, names the same `fiber`.
    Use `copy.deepcopy(fiber.get_effects())` to keep a snapshot that later changes of
    `children` do not reach. A pickled record keeps `label` and `children`, and its
    `fiber` is `None`, because a fiber exists only in the process that runs it. The
    unpickled record is equal to the original.

    A restricted component (see `restrict`) never reads a real `Fiber` from a record:
    a record that crosses the boundary to it, and a record from
    `FiberView.get_effects`, is a copy whose `fiber` is a `FiberView`, at every depth of
    `children`.

    Attributes:
        label: The name that the effect was created with.
        children: The metadata of the effect handles that the setup returned or
            yielded, in order.
        fiber: The child fiber that the effect loads, for the `ctx.use()` effect of a
            fiber; `None` for every other effect.
    """

    label: str
    children: list["EffectMeta"] = field(default_factory=list)
    fiber: "Fiber | FiberView | None" = field(
        default=None, kw_only=True, compare=False, repr=False
    )

    # `copy` reads `__reduce__` too, so the copy hooks keep `fiber` that pickling drops.
    def __copy__(self) -> "EffectMeta":
        return EffectMeta(self.label, self.children, fiber=self.fiber)

    def __deepcopy__(self, memo: dict[int, Any]) -> "EffectMeta":
        result = EffectMeta(self.label, fiber=self.fiber)
        memo[id(self)] = result
        result.children = copy.deepcopy(self.children, memo)
        return result

    def __reduce__(self) -> tuple[type["EffectMeta"], tuple[str, list["EffectMeta"]]]:
        return EffectMeta, (self.label, self.children)

    def cordis_expose(self, receiver: "Context") -> "EffectMeta":
        """Return the copy of this record for the component of `receiver`.

        `expose` calls this hook when the def site of `receiver` is restricted.
        """
        site = receiver._def_site
        return self._viewed(site._fiber, site._restrictions)

    def _viewed(self, scope: "Fiber", chain: tuple["Restriction", ...]) -> "EffectMeta":
        """Return a copy whose `fiber` is a `FiberView` for `scope` and `chain`."""
        target = self.fiber._target if isinstance(self.fiber, FiberView) else self.fiber
        return EffectMeta(
            self.label,
            [child._viewed(scope, chain) for child in self.children],
            fiber=None if target is None else FiberView(target, scope, chain),
        )


@dataclass(slots=True)
class _Runner:
    """What `Fiber._execute` needs to run one setup and to collect its inverses."""

    execute: Callable[[], EffectForm]
    epoch: object
    collect: Callable[[Disposer], object]
    call_site: CallSite
    label: str | None = None


def _issues(error: Exception) -> list[Issue]:
    """Read the issues of a validator error from its `errors()` method, if any."""
    errors = getattr(error, "errors", None)
    if not callable(errors):
        return [Issue(str(error))]
    return [Issue(str(item["msg"]), tuple(item.get("loc", ()))) for item in errors()]


def resolve_config(schema: object | None, config: object) -> object:
    """Validate `config` with the `Config` of a component, and return the result.

    Args:
        schema: An object with a `model_validate` method, a function that takes the raw
            config and returns the validated one, or `None` for no validation.
        config: The raw config.

    Returns:
        The config that the validator returns, or `config` when `schema` is `None`.

    Raises:
        ValidationError: If the validator raises. When the error has an `errors()`
            method, each entry gives one issue with its `msg` and `loc`.
        TypeError: If `schema` is neither an object with `model_validate` nor a
            function, or if the validator returns an awaitable.
    """
    if schema is None:
        return config
    validate = getattr(schema, "model_validate", schema)
    if not callable(validate):
        raise TypeError("Config must have a model_validate method or be callable")
    try:
        result = validate(config)
    except ValidationError:
        raise
    except Exception as error:
        raise ValidationError(_issues(error)) from error
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("Async config validation is not supported")
    return result


def _hop() -> Deferred[None]:
    """Return a `Deferred` that gives one scheduler step when awaited."""
    return Deferred.resolved(None)


async def _then(task: Deferred[None], fn: Callable[[], Deferred[None] | None]) -> None:
    """Wait for `task`, then run `fn` and wait for its result."""
    await task
    result = fn()
    if result is not None:
        await result


async def _noted(site: CallSite, body: Coroutine[Any, Any, None]) -> None:
    """Run `body`, and add `site` to the error that it raises."""
    try:
        await body
    except Exception as error:
        site.annotate(error, "Effect created at")
        raise


def _collect(runner: _Runner, value: object) -> None:
    if callable(value):
        runner.collect(value)
    elif value is not None:
        raise TypeError("Invalid effect")


def _run_iterator(runner: _Runner, iterator: Iterator[Any]) -> None:
    try:
        while True:
            try:
                value = next(iterator)
            except StopIteration as stop:
                _collect(runner, stop.value)
                return
            _collect(runner, value)
    except BaseException:
        # run the `finally` blocks of an iterator that the loop abandons
        close = getattr(iterator, "close", None)
        if close is not None:
            close()
        raise


async def _run_coroutine(runner: _Runner, coroutine: Coroutine[Any, Any, Any]) -> None:
    _collect(runner, await coroutine)


async def _run_async_iterator(
    runner: _Runner, iterator: AsyncIterator[Any], epoch: object
) -> None:
    exhausted = False
    try:
        while runner.epoch == epoch:
            try:
                value = await anext(iterator)
            except StopAsyncIteration:
                exhausted = True
                return
            _collect(runner, value)
    finally:
        # run the `finally` blocks of an iterator that the loop abandons
        close = getattr(iterator, "aclose", None)
        if not exhausted and close is not None:
            await close()


class EffectHandle:
    """The handle of one effect. Call it to revert the effect.

    Most effects last as long as their plugin, and the fiber reverts them at the end.
    Some must end sooner: a listener that is needed only until one event, or a
    service that the plugin stops providing while it keeps running. The handle lets
    the plugin revert one effect early, and leaves the others in place.
    `Context.effect`, `Context.provide`, and the other registering methods return it.

    Calling the handle runs the inverses that the effect collected, newest first, and
    waits for each inverse that returns a `Deferred` before it runs the next. A second
    call does nothing. The call returns a `Deferred` when an inverse finishes later,
    or when the setup is still running: the inverses then run when the setup ends.

    The fiber that created the effect owns it. The fiber reverts the effect when it
    unloads, whether or not the program keeps the handle.

    A task can `await` the handle. The `await` waits until the setup has finished, and
    gives a disposer that reverts the effect at once. It raises the error of a failed
    setup.

    Examples:
        ```python
        >>> handle = ctx.effect(lambda: lambda: print("reverted"), "demo")
        >>> handle()
        reverted
        ```

    Attributes:
        meta: The label of the effect and the metadata of its child effects.
    """

    def __init__(
        self,
        scheduler: Scheduler,
        meta: EffectMeta,
        runner: _Runner,
        dispose: Disposer,
        task: Deferred[None] | None,
        fiber: "Fiber",
    ) -> None:
        self.meta = meta
        self._fiber = fiber
        self._scheduler = scheduler
        self._runner = runner
        self._dispose = dispose
        self._task = task

    def __call__(self) -> Deferred[None] | None:
        if not self._runner.epoch:
            return None
        self._runner.epoch = False
        with self._scheduler.call():
            if self._task is None:
                return self._dispose()
            return spawn(
                self._scheduler,
                _then(self._task, self._dispose),
                fiber=self._fiber,
                label=self.meta.label,
            )

    def __await__(self) -> Generator[Deferred[None], None, Disposer]:
        yield from (self._task or _hop()).__await__()
        return self._revert

    def _revert(self) -> Deferred[None] | None:
        if not self._runner.epoch:
            return None
        self._runner.epoch = False
        with self._scheduler.call():
            return self._dispose()


class _EffectList:
    """The top-level effect list of one fiber, and the owner of its change signal.

    Every write to the list and every collect into the `children` of an effect goes
    through this object, so no change of `Fiber.get_effects` happens without a report.
    A report is one call of `report`, which emits `internal/effect` for the fiber.
    Inside a batch (`with` the list) a change only marks the list, and the outermost
    batch reports once when it closes, also when it closes through an exception. The
    mark is cleared before the report, so a change that a listener makes gives its own
    report. A change counts when it writes an `EffectHandle`: a plain disposer is not
    in `Fiber.get_effects`.
    """

    def __init__(self, report: Callable[[], None]) -> None:
        self._items = DisposableList[Disposer]()
        self._report = report
        self._depth = 0
        self._dirty = False

    def __iter__(self) -> Iterator[Disposer]:
        return iter(self._items)

    def __enter__(self) -> Self:
        self._depth += 1
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._depth -= 1
        if self._depth == 0 and self._dirty:
            self._dirty = False
            self._report()

    def push(self, value: Disposer) -> Callable[[], None]:
        """Add `value` after the other entries.

        Returns:
            A function that removes the entry. It reports a change only when it
            removes an `EffectHandle`, so a call after `clear` reports nothing.
        """
        remove = self._items.push(value)
        counted = isinstance(value, EffectHandle)
        self._changed(counted)

        def revert() -> None:
            before = len(self._items)
            remove()
            self._changed(counted and len(self._items) < before)

        return revert

    def collect(self, meta: EffectMeta, inverse: Disposer) -> None:
        """Move `inverse` from this list into the `children` of `meta`.

        An inverse that is not an `EffectHandle` only leaves the list.
        """
        self._items.delete(inverse)
        if isinstance(inverse, EffectHandle):
            meta.children.append(inverse.meta)
            self._changed(True)

    def clear(self) -> list[Disposer]:
        """Remove every entry, and return them in iteration order."""
        values = self._items.clear()
        self._changed(any(isinstance(value, EffectHandle) for value in values))
        return values

    def _changed(self, counted: bool) -> None:
        if not counted:
            return
        if self._depth:
            self._dirty = True
        else:
            self._report()


class Fiber:
    """A unit of work that owns effects and reverts them when it ends.

    Each running component has a fiber. The fiber is what lets pycordis remove,
    restart, or move a component while the program runs, with nothing left behind:
    it waits until the services that the component needs exist, runs the component,
    records every effect that the component registers, and reverts them all when the
    component must stop. A host keeps the fiber that `Context.use` returns to watch
    the component (`state`, `error`, `get_effects`) and to control it (`update`,
    `restart`, `dispose`).

    A fiber has a lifecycle state (`FiberState`). Register effects on it through
    `Context.effect`. `Context.use` runs a component in a new fiber: the fiber loads
    when every service in `inject` has a provider that is `ACTIVE`, reverts its
    effects when one of them changes, and loads again against the new provider.

    The root fiber is always `ACTIVE`, and `dispose` on it reverts every effect of the
    root and leaves the root in use.

    A fiber is an identity, not a value: `copy.copy` and `copy.deepcopy` of a fiber
    give the same fiber. A deep copy of a structure that holds fibers, such as the
    result of `get_effects`, names the same fibers.

    Call fiber methods on the owner thread of the root context. A call from another
    thread raises `CordisError("WRONG_THREAD")`.

    Attributes:
        parent: The context that created the fiber.
        ctx: The context that the fiber's effects belong to.
        config: The config that the component receives.
        inject: The services that the fiber requires, by name. The value is the
            intercept configuration, or `None`.
        runtime: The record of the fiber's component, or `None` for the root fiber.
        committed: The providers that the running load resolved, by name, or `None`
            while the fiber is not loaded.
        provisions: The services that the fiber provides.
        update_hooks: The `internal/update` listeners that the fiber registered.
    """

    def __init__(
        self,
        parent: "Context",
        config: object = None,
        inject: dict[str, object] | None = None,
        runtime: "Runtime | None" = None,
        call_site: CallSite | None = None,
    ) -> None:
        self.parent = parent
        self.config = config
        self.inject: dict[str, object] = {} if inject is None else inject
        self.runtime = runtime
        self.committed: dict[str, Impl] | None = None
        self.provisions: set[Impl] = set()
        self._scheduler = parent.scheduler
        self._error: BaseException | None = None
        self._revision = 0
        self._inertia: Deferred[None] | None = None
        self._reverting = False
        self._effects = _EffectList(self._report_effects)
        self.update_hooks = DisposableList[Callable[..., Any]]()
        self._store: dict[str, Impl] = {}
        self._children: dict[Fiber, None] = {}
        self._handle: EffectHandle | None = None
        self._dispose_request: Deferred[None] | None = None
        self._release: Callable[[], None] | None = None
        if runtime is None:
            self._uid: int | None = 0
            self._state = FiberState.ACTIVE
            self.ctx = parent
            self.committed = {}
            self._runner = _Runner(
                execute=lambda: None,
                epoch="0",
                collect=self._effects.push,
                call_site=CallSite(()),
            )
            return
        self._uid = parent._registry.next_uid()
        self._state = FiberState.PENDING
        self._error = self._rejection()
        self.ctx = parent.bind_fiber(self)
        self._runner = _Runner(
            execute=self._apply,
            epoch=INACTIVE,
            collect=self._effects.push,
            call_site=call_site if call_site is not None else CallSite(()),
        )
        # the providers are resolved before the first event, so a listener reads the
        # `unresolved` names of the new fiber
        for name in self.inject:
            self._check_impl(name)
        self.ctx.emit("internal/plugin", self)
        try:
            self._handle = parent._fiber._effect(
                self._attach,
                EffectMeta("ctx.use()", fiber=self),
                call_site if call_site is not None else CallSite.capture(),
            )
        except BaseException as error:
            if self._dispose_request is not None:
                self._dispose_request.reject(error)
            raise
        if self._dispose_request is not None:
            self._forward(self._handle(), self._dispose_request)

    @property
    def uid(self) -> int | None:
        """The number of the fiber: `0` for the root, `None` once disposed."""
        return self._uid

    @property
    def state(self) -> FiberState:
        """The lifecycle state of the fiber."""
        return self._state

    def cordis_expose(self, receiver: "Context") -> "FiberView":
        """Return the `FiberView` of this fiber for the component of `receiver`.

        `expose` calls this hook when the def site of `receiver` is restricted.
        """
        site = receiver._def_site
        return FiberView(self, site._fiber, site._restrictions)

    @property
    def children(self) -> tuple["Fiber", ...]:
        """The live fibers that this fiber's context created, in creation order.

        A child leaves the tuple when it is disposed. A child that reloads or moves to
        a replacement component keeps its place. The tuple is a snapshot.
        """
        return tuple(self._children)

    @property
    def error(self) -> BaseException | None:
        """The error that failed the fiber, or `None`."""
        return self._error

    @property
    def unresolved(self) -> tuple[str, ...]:
        """The services that the fiber waits for, in the order of `inject`.

        A name is in the tuple when the fiber has no accepted provider for it: no
        provider is `ACTIVE` in the realm of the name, or the `check` of the provider
        rejects the fiber. The tuple is empty for the root fiber, for a disposed fiber,
        and for an `ACTIVE` fiber, because a fiber is `ACTIVE` only when every name has
        a provider. A `PENDING`, `LOADING`, `UNLOADING`, or `FAILED` fiber can have
        names in it. The tuple is a snapshot.

        An `internal/plugin` event reports a new fiber and a disposed fiber, an
        `internal/replace` event reports a new component, and an `internal/service`
        event reports a provider that appears, goes, or changes state. A listener of
        one of these events reads the new tuple. `internal/service` reaches only a
        listener whose context uses the realm of the name, so a host that watches every
        realm registers with `EventOptions(is_global=True)`.

        Examples:
            ```python
            >>> fiber = root.use(SimpleNamespace(name="app", inject=["db"], apply=run))
            >>> fiber.unresolved
            ('db',)
            ```
        """
        if self._uid is None:
            return ()
        return tuple(name for name in self.inject if name not in self._store)

    @property
    def name(self) -> str:
        """The name of the fiber.

        It is the name of the fiber's component. A fiber whose component has no name
        takes the name of the nearest ancestor that has one, or `"root"`.
        """
        fiber = self
        while True:
            if fiber.runtime is not None and fiber.runtime.name:
                return fiber.runtime.name
            parent = fiber.parent._fiber
            if parent is fiber:
                return "root"
            fiber = parent

    @property
    def logger(self) -> "Logger":
        """The logger of the fiber. It reports errors of the fiber's work."""
        from pycordis.logger import Logger  # logger.py imports the service layer

        return Logger(logging.getLogger(f"pycordis.{self.name}"), self)

    def assert_active(self) -> None:
        """Raise `CordisError` when the fiber is disposed."""
        if self._uid is None:
            raise CordisError("cannot create effect on inactive context")

    @owner_thread("_scheduler")
    def get_effects(self) -> list[EffectMeta]:
        """Return the metadata of the effects of this fiber, in registration order.

        An effect that another effect collected is a child of that effect, not an
        entry of this list. The `internal/effect` event reports each change of the
        result, and a listener reads the new result from this method.
        """
        return [d.meta for d in self._effects if isinstance(d, EffectHandle)]

    def _report_effects(self) -> None:
        self.ctx.emit("internal/effect", self)

    @owner_thread("_scheduler")
    def effect(
        self,
        execute: Callable[[], EffectForm],
        label: str = "anonymous",
        *,
        call_site: CallSite | None = None,
    ) -> EffectHandle:
        """Run `execute` and keep the inverses that it returns.

        The setup function returns `None`, a disposer, a sync iterator of disposers,
        an async iterator of disposers, or a coroutine that returns a disposer. Any
        other value raises `TypeError("Invalid effect")`. A task runs an async iterator
        or a coroutine, so it can await a `Deferred`. The async iterator stops at its
        next step after the effect is reverted, and its `aclose()` runs.

        When the setup raises, the inverses that it collected run, and the error
        goes to the caller with the call site as a note. An async setup reports its
        error through `await handle`.

        Args:
            execute: The setup function.
            label: The name that `get_effects` reports.
            call_site: Where the effect was created. The default is the caller.

        Returns:
            The handle of the effect.

        Raises:
            CordisError: If the fiber is disposed.
            TypeError: If `execute` returns an invalid effect.
        """
        site = call_site if call_site is not None else CallSite.capture(skip=1)
        return self._effect(execute, EffectMeta(label), site)

    def _effect(
        self,
        execute: Callable[[], EffectForm],
        meta: EffectMeta,
        call_site: CallSite,
    ) -> EffectHandle:
        """Run `execute` as the effect that `meta` describes.

        The record is complete before the effect enters the list, so a listener of
        `internal/effect` reads every field of it.
        """
        self.assert_active()
        scheduler = self._scheduler
        label = meta.label
        inverses: list[Disposer] = []

        def collect(inverse: Disposer) -> None:
            inverses.append(inverse)
            self._effects.collect(meta, inverse)

        def dispose() -> Deferred[None] | None:
            pending: Deferred[None] | None = None
            while inverses:
                inverse = inverses.pop()
                if pending is not None:
                    pending = spawn(
                        scheduler, _then(pending, inverse), fiber=self, label=label
                    )
                    continue
                result = inverse()
                if result is not None:
                    pending = result
            return pending

        runner = _Runner(execute, True, collect, call_site, label)
        with scheduler.call(), self._effects:
            try:
                task = self._execute(runner)
            except BaseException:
                self._log_failure(dispose(), label)
                raise
            if task is not None:
                self._revert_on_failure(task, dispose, label)
            handle = EffectHandle(scheduler, meta, runner, dispose, task, self)
            inverses.append(self._effects.push(handle))
        if self._reverting and self._uid == 0:
            # EFF-REVERT, root-late-effect: this effect outlives the disposal that is
            # running.
            self.logger.debug(
                "effect %r registered during root disposal is not reverted", label
            )
        return handle

    @owner_thread("_scheduler")
    def wait(self) -> Deferred[Self]:
        """Wait until no load or unload is in progress.

        Returns:
            A `Deferred` that resolves with the fiber, or rejects with the error that
            failed it.
        """
        with self._scheduler.call():
            return start(self._scheduler, self._settle(), fiber=self)

    def __await__(self) -> Generator[Deferred[Self], None, Self]:
        return self.wait().__await__()

    def __copy__(self) -> Self:
        return self  # a fiber is an identity, not a value

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    @owner_thread("_scheduler")
    def restart(self) -> Deferred[None]:
        """Revert the effects of the fiber and run it again.

        Returns:
            A `Deferred` that resolves when the fiber is idle again, or rejects with
            the error that failed it.
        """
        with self._scheduler.call():
            self.assert_active()
            self._revision += 1
            self._refresh()
            return start(self._scheduler, self._restarted(), fiber=self)

    @owner_thread("_scheduler")
    def update(self, config: object, no_save: bool = False) -> Deferred[None]:
        """Give the fiber a new config, and run the component again with it.

        A loaded fiber first validates `config` with the component's `Config`, and an
        invalid config raises before anything changes. The fiber then stores `config`,
        clears the error of a failed fiber, and calls the `internal/update` listeners
        with `(fiber, resolved_config, next)`. Calling `next()` goes on to the next
        listener, and the last `next()` restarts the fiber. A listener that does not
        call `next()` takes the update itself: the fiber keeps running with its old
        effects, and the new config applies at the next restart.

        A fiber that is not loaded (it waits for a service, or it failed) skips the
        listeners and restarts at once. A failed fiber loads again with the new config.
        A fiber that a restriction rejects (see `restrict`) stays `FAILED` with the
        rejection as its error, and its component never runs.

        Several updates while a load or unload runs end in one load with the latest
        config, and each returned `Deferred` resolves when that load ends.

        Args:
            config: The raw config.
            no_save: Do not emit `internal/commit`. A host that stores the configs
                of its components listens to that event to save them.

        Returns:
            A `Deferred` that resolves when the fiber is idle again, or rejects with
            the error that failed the fiber. It is already resolved when a listener
            takes the update. The fiber logs the failure itself, so a caller can
            drop the `Deferred`.

        Raises:
            ValidationError: If the fiber is loaded and `config` is not valid.
            CordisError: If the fiber is disposed.

        Examples:
            ```python
            >>> fiber = ctx.use(lambda ctx, config: print("config", config), 1)
            config 1
            >>> _ = fiber.update(2)
            config 2
            ```
        """
        with self._scheduler.call():
            self.assert_active()
            loaded = self._runner.epoch != INACTIVE
            resolved = self._resolve(config) if loaded else None
            if not no_save:
                self.ctx.emit("internal/commit", self, config)
            self.config = config
            self._error = self._rejection()
            if not loaded:
                return self.restart()
            result = self.ctx.waterfall("internal/update", self, resolved, self.restart)
            if isinstance(result, Deferred):
                return result
            if inspect.iscoroutine(result):
                return start(self._scheduler, result, fiber=self)
            return Deferred.resolved(None)

    @owner_thread("_scheduler")
    def dispose(self) -> Deferred[None]:
        """End the fiber: unload it, revert its effects, and remove it.

        The fiber goes to `DISPOSED`, and its child fibers end with it. A second call
        does nothing. On the root fiber, `dispose` is `restart`: the root stays in use.

        A call while `Context.use` is still creating the fiber (from an
        `internal/plugin` or `internal/status` listener, or from an `internal/effect`
        listener of the parent) takes effect when the creation ends, before `use`
        returns. A second call in that window returns the same `Deferred`.

        Returns:
            A `Deferred` that resolves when the unload has finished.
        """
        if self.runtime is None:
            return self.restart()
        if self._handle is None:
            if self._dispose_request is None:
                self._dispose_request = Deferred[None]()
            return self._dispose_request
        result = self._handle()
        return Deferred.resolved(None) if result is None else result

    @staticmethod
    def _forward(result: Deferred[None] | None, target: Deferred[None]) -> None:
        """Complete `target` with `result`, or with `None` when there is no result."""
        if result is None:
            target.resolve(None)
            return

        def complete(source: Deferred[None]) -> None:
            try:
                source.result()
            except BaseException as error:
                target.reject(error)
            else:
                target.resolve(None)

        result.add_done_callback(complete)

    async def _restarted(self) -> None:
        await self._settle()

    async def _settle(self) -> Self:
        while self._inertia is not None:
            await self._inertia
        if self._error is not None:
            raise self._error
        return self

    def _execute(self, runner: _Runner) -> Deferred[None] | None:
        epoch = runner.epoch
        scheduler = self._scheduler
        # one report for all the effects that this setup registers
        with self._effects:
            try:
                effect = runner.execute()
                if effect is None:
                    return None
                if callable(effect):
                    runner.collect(effect)
                elif inspect.iscoroutine(effect):
                    return spawn(
                        scheduler,
                        _noted(runner.call_site, _run_coroutine(runner, effect)),
                        fiber=self,
                        label=runner.label,
                    )
                elif isinstance(effect, Iterator):
                    _run_iterator(runner, effect)
                elif isinstance(effect, AsyncIterator):
                    return spawn(
                        scheduler,
                        _noted(
                            runner.call_site, _run_async_iterator(runner, effect, epoch)
                        ),
                        fiber=self,
                        label=runner.label,
                    )
                else:
                    raise TypeError("Invalid effect")
            except Exception as error:
                runner.call_site.annotate(error, "Effect created at")
                raise
            return None

    def _revert_on_failure(
        self,
        task: Deferred[None],
        dispose: Callable[[], Deferred[None] | None],
        label: str,
    ) -> None:
        """Revert what a failed setup collected. The error stays in `task`."""

        async def revert() -> None:
            try:
                await task
            except Exception:
                try:
                    result = dispose()
                    if result is not None:
                        await result
                except Exception as error:
                    self._log_error(label, error)

        spawn(self._scheduler, revert(), fiber=self, label=label)

    def _log_failure(self, pending: Deferred[None] | None, label: str) -> None:
        if pending is not None:
            spawn(
                self._scheduler, self._logged(pending, label), fiber=self, label=label
            )

    def _log_error(self, label: str, error: BaseException) -> None:
        self.logger.error("error while reverting effect %r", label, exc_info=error)

    async def _logged(self, pending: Deferred[None], label: str) -> None:
        """Wait for `pending`, and log its error instead of raising it."""
        try:
            await pending
        except Exception as error:
            self._log_error(label, error)

    def _apply(self) -> EffectForm:
        """Run the component of the fiber with its resolved config."""
        assert self.runtime is not None
        callback = self.runtime.callback
        config = self._resolve(self.config)
        # A restricted component holds a view of its context; an unrestricted one
        # holds the context itself.
        ctx = expose(self.ctx, self.ctx)
        if not inspect.isclass(callback):
            return callback(ctx, config)
        instance = callback(ctx, config)
        self.ctx._registry.run_inject_methods(self.ctx, instance)
        init = getattr(instance, "cordis_init", None)
        return None if init is None else init()

    def _resolve(self, config: object) -> Any:
        return self.ctx.waterfall("internal/config", self, lambda: config)

    def _attach(self) -> Disposer:
        """Register the fiber with its runtime and start its load.

        The effect of the parent fiber that runs this method owns the fiber: the
        returned disposer ends it.
        """
        assert self.runtime is not None
        self.runtime.fibers.push(self)
        self.parent._fiber._children[self] = None
        error = self._error
        try:
            if error is None:
                self._refresh()
        except Exception as failure:
            error = failure
        if error is not None:
            self._fail(error)
        return self._leave

    def _rejection(self) -> CordisError | None:
        """Return the error for a restriction on `self.parent` that rejects `inject`.

        `self.parent` is the context that created the fiber, which is the use site
        for inject (see `restrict`). This method owns the rule. Every place that
        changes `inject` or clears the error stores its result in `_error` before
        any listener or load can run, so `_set_epoch` never loads a rejected fiber.
        """
        for name in self.inject:
            rule = self.parent._rejecting(name)
            if rule is not None:
                return CordisError(f'cannot inject "{name}": {rule}')
        return None

    def _fail(self, error: BaseException) -> None:
        """Record `error` as the reason the fiber cannot run, and report `FAILED`.

        A fiber that holds a load unloads it first, so a `FAILED` fiber holds no
        effects: the state is `UNLOADING` until the unload ends.
        """
        self.logger.error("error while loading", exc_info=error)
        self._error = error
        self._update_state(self._abandon)

    def _abandon(self) -> FiberState | None:
        """Target no load, and unload the effects that a load holds.

        `_set_epoch` leaves a fiber that has an error alone, so this method starts the
        unload that `_set_epoch` starts for a fiber without one. A running load or
        unload ends in the unload, and the state stays what it is until then.
        """
        if self._runner.epoch == INACTIVE:
            return None
        self._runner.epoch = INACTIVE
        if self._inertia is not None:
            return self._state
        self._inertia = start(self._scheduler, self._unload(), fiber=self)
        return FiberState.UNLOADING

    def _leave(self) -> Deferred[None]:
        with self._scheduler.call():
            return start(self._scheduler, self._left(), fiber=self)

    async def _left(self) -> None:
        assert self.runtime is not None
        self._uid = None
        self.ctx.emit("internal/plugin", self)
        runtime = self.runtime
        del self.parent._fiber._children[self]
        runtime.fibers.delete(self)
        if not len(runtime.fibers):
            self.ctx._registry.unregister(runtime)
        self._set_epoch(INACTIVE)
        # `_reload` and `_unload` log their own errors, and `emit` contains the errors
        # of notification listeners, so `_inertia` never rejects
        while self._inertia is not None:
            await self._inertia
        # `_set_epoch` returns early for a fiber that was not ACTIVE, so the state is
        # derived again now that the uid is gone
        self._update_state(lambda: None)

    # The lifecycle below keeps the structure of the fiber state machine: the epoch
    # decides every transition (LIFE-ORDER, LIFE-COHERENT).

    def _get_state(self) -> FiberState:
        if self._uid is None:
            return FiberState.DISPOSED
        if self._error is not None:
            return FiberState.FAILED
        if self._runner.epoch != INACTIVE:
            return FiberState.ACTIVE
        return FiberState.PENDING

    def _update_state(self, callback: Callable[[], FiberState | None]) -> None:
        old_state = self._state
        state = callback()
        self._state = state if state is not None else self._get_state()
        if old_state == self._state:
            return
        self.ctx.emit("internal/status", self, old_state)
        # only a change between ACTIVE and a state that is not ACTIVE is a change of
        # the providers
        if old_state != FiberState.ACTIVE and self._state != FiberState.ACTIVE:
            return
        self.ctx._reflect.announce(self)

    def _check_impl(self, name: str) -> None:
        impl = self.ctx._reflect.find(self.ctx, name, True)
        if impl is not None and impl.check is not None:
            try:
                accepted = impl.check(get_traceable(self.ctx, impl.value))
            except Exception as error:
                impl.ctx._fiber.logger.error(
                    "error while checking service %r", name, exc_info=error
                )
                accepted = False
            if not accepted:
                impl = None
        if impl is None:
            self._store.pop(name, None)
        else:
            self._store[name] = impl

    def _replace(self, runtime: "Runtime", inject: dict[str, object]) -> None:
        """Move the fiber to `runtime` and `inject`, and run it again.

        The registry calls it for each live fiber of a replaced component. The fiber
        keeps its identity. A failed fiber recovers, as it does through `update`.
        """
        if runtime is not self.runtime:
            assert self.runtime is not None
            self.runtime.fibers.delete(self)
            runtime.fibers.push(self)
            self.runtime = runtime
        self.inject = inject
        self._error = self._rejection()
        self._store = {}
        for name in self.inject:
            self._check_impl(name)
        self.ctx.emit("internal/replace", self)
        if self._error is not None:
            self._fail(self._error)
            return
        self._revision += 1
        self._refresh()

    def _refresh(self) -> None:
        if self._uid is None:
            return
        epoch = f"{self._revision}"
        for name in self.inject:
            impl = self._store.get(name)
            if impl is None:
                epoch = INACTIVE
                break
            epoch += f":{impl.uid}"
        self._set_epoch(epoch)

    def _set_epoch(self, epoch: str) -> None:
        old_epoch = self._runner.epoch
        if epoch == old_epoch:
            return
        # a failed fiber only recovers through update(), which clears the error
        if self._error is not None:
            return
        self._runner.epoch = epoch
        if self._inertia is not None:
            return

        def transition() -> FiberState:
            if epoch != INACTIVE and old_epoch == INACTIVE:
                self._inertia = start(self._scheduler, self._reload(), fiber=self)
                return FiberState.LOADING
            self._inertia = start(self._scheduler, self._unload(), fiber=self)
            return FiberState.UNLOADING

        self._update_state(transition)

    async def _reload(self) -> None:
        self.committed = dict(self._store)
        for impl in self.committed.values():
            if impl.ctx._fiber is self:
                continue
            impl.dependents.add(self)
        old_epoch = self._runner.epoch
        try:
            await _hop()
            if self._runner.epoch == old_epoch:
                task = self._execute(self._runner)
                if task is not None:
                    await task
        except Exception as reason:
            self.logger.error("error while loading", exc_info=reason)
            # a superseded load still needs cleanup, but cannot fail the new target
            if self._runner.epoch == old_epoch:
                self._error = reason
                self._runner.epoch = INACTIVE

        def transition() -> FiberState | None:
            if self._runner.epoch == old_epoch:
                self._inertia = None
                return None
            self._inertia = start(self._scheduler, self._unload(), fiber=self)
            return FiberState.UNLOADING

        self._update_state(transition)

    async def _unload(self) -> None:
        # LIFE-ORDER: dependents leave when this fiber leaves ACTIVE, but they can
        # still read its services during their own teardown, so the effects of this
        # fiber are reverted only after every dependent has unloaded.
        while any(impl.dependents for impl in list(self.provisions)):
            await self._released()
        self._release = None
        # Every unload awaits at least once, so the caller stores the task before it
        # ends. Disposers start in reverse registration order. A disposer that
        # returns a `Deferred` finishes concurrently with the others, and an error
        # does not stop the others.
        disposers = self._effects.clear()
        disposers.reverse()
        self._reverting = True
        await _hop()
        pending: list[Deferred[None]] = []
        for dispose in disposers:
            label = (
                dispose.meta.label if isinstance(dispose, EffectHandle) else "anonymous"
            )
            try:
                result = dispose()
            except Exception as error:
                self._log_error(label, error)
                continue
            if result is not None:
                pending.append(
                    spawn(
                        self._scheduler,
                        self._logged(result, label),
                        fiber=self,
                        label=label,
                    )
                )
        for watcher in pending:
            await watcher
        self._reverting = False
        # release the providers that wait for this fiber to unload
        for impl in (self.committed or {}).values():
            if self not in impl.dependents:
                continue
            impl.dependents.discard(self)
            if impl.dependents:
                continue
            if impl.release is not None:
                impl.release()
            release = impl.ctx._fiber._release
            if release is not None:
                release()
        self.committed = None

        def transition() -> FiberState | None:
            if self._runner.epoch == INACTIVE:
                self._inertia = None
                return None
            self._inertia = start(self._scheduler, self._reload(), fiber=self)
            return FiberState.LOADING

        self._update_state(transition)

    def _released(self) -> Deferred[None]:
        """Return a `Deferred` that the next release of a dependent resolves."""
        gate = Deferred[None]()

        def release() -> None:
            if not gate.done():
                gate.resolve(None)

        self._release = release
        return gate


def extends(held: tuple["Restriction", ...], chain: tuple["Restriction", ...]) -> bool:
    """Return whether `held` starts with `chain`, compared by identity.

    Two `Restriction` objects that are equal are not the same restriction.
    """
    return len(held) >= len(chain) and all(
        a is b for a, b in zip(held, chain, strict=False)
    )


def owns(scope: Fiber, chain: tuple["Restriction", ...], target: Fiber) -> bool:
    """Return whether a component with this `scope` and `chain` owns `target`.

    A component owns a fiber when the fiber is `scope` or one of its descendants, and
    the context of the fiber carries `chain` as the start of its restriction chain.
    The chain is compared element by element by identity: two `Restriction` objects
    that are equal are not the same restriction, so sibling components that share one
    chain through a `restrict` result do not own each other's fibers.

    Both facts are fixed when `target` is created.

    Args:
        scope: The fiber that the component runs in.
        chain: The restriction chain of the component.
        target: The fiber to test.
    """
    if not extends(target.ctx._restrictions, chain):
        return False
    fiber = target
    while fiber is not scope:
        parent = fiber.parent._fiber
        if parent is fiber:
            return False
        fiber = parent
    return True


class FiberView:
    """A restricted component's read-only view of a fiber.

    A `Fiber` gives its context, its parent, and the providers that it resolved, so
    it would let a restricted component reach past its limits. A restricted component
    gets this view in its place: it can watch any fiber that it sees, and control only
    the fibers that it started.

    `Context.use`, `inject`, and `fiber` give a view in place of a `Fiber` in a
    restricted context. The view gives only `name`, `uid`, `state`, `error`,
    `unresolved`, `children`, and `get_effects()`; every other public name raises
    `CordisError`, so a public attribute that `Fiber` gains later stays hidden. The view
    gives no `ctx`, `parent`, `committed`, or `runtime`. A write or delete of any
    attribute raises `CordisError`.

    `dispose`, `restart`, and `update` work only on a fiber that the component owns:
    a fiber that the component created, or a descendant of one (see `owns`). On any
    other fiber they raise `CordisError`.

    A view is not a `Fiber`: `isinstance(view, Fiber)` is `False`. Two views are equal
    when they have the same fiber, the same scope, and the same restriction chain, so
    use `==`, not `is`, to compare them. A view is never equal to its `Fiber`.
    `copy.copy` and `copy.deepcopy` of a view give the same view.

    Examples:
        ```python
        >>> view = ContextView(restrict(root, inject=["db"])).use(plugin)
        >>> view.name, view.state
        ('plugin', <FiberState.ACTIVE: 2>)
        >>> view.dispose()
        ```
    """

    __slots__ = ("_target", "_scope", "_chain", "_owned")

    # `receive` reads the real fiber from this slot (see `pycordis.traceable.receive`)
    cordis_view = "_target"

    def __init__(
        self, target: Fiber, scope: Fiber, chain: tuple["Restriction", ...]
    ) -> None:
        """Create the view of `target` for the component of `scope` and `chain`."""
        init = object.__setattr__
        init(self, "_target", target)
        init(self, "_scope", scope)
        init(self, "_chain", chain)
        init(self, "_owned", owns(scope, chain, target))

    def __getattr__(self, name: str) -> Any:
        # Only a name that is missing from the class reaches this method.
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)  # a protocol probe, such as `copy`
        raise CordisError(f'cannot read "{name}" of a fiber view')

    def __setattr__(self, name: str, value: Any) -> None:
        raise CordisError(f'cannot set "{name}" of a fiber view')

    def __delattr__(self, name: str) -> None:
        raise CordisError(f'cannot delete "{name}" of a fiber view')

    def __copy__(self) -> Self:
        return self  # a read-only view is its own copy

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        return self

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, FiberView)
            and self._target is other._target
            and self._scope is other._scope
            and self._chain is other._chain
        )

    def __hash__(self) -> int:
        return hash((self._target, self._scope, id(self._chain)))

    def __repr__(self) -> str:
        return f"FiberView <{self._target.name}>"

    @property
    def uid(self) -> int | None:
        """The number of the fiber: `0` for the root, `None` once disposed."""
        return self._target.uid

    @property
    def state(self) -> FiberState:
        """The lifecycle state of the fiber."""
        return self._target.state

    @property
    def error(self) -> BaseException | None:
        """The error that failed the fiber, or `None`."""
        return self._target.error

    @property
    def unresolved(self) -> tuple[str, ...]:
        """The services that the fiber waits for, as `Fiber.unresolved` gives them."""
        return self._target.unresolved

    @property
    def name(self) -> str:
        """The name of the fiber."""
        return self._target.name

    @property
    def children(self) -> tuple["FiberView", ...]:
        """Views, for the same component, of the live child fibers."""
        return tuple(
            FiberView(child, self._scope, self._chain)
            for child in self._target.children
        )

    def get_effects(self) -> list[EffectMeta]:
        """Return the metadata of the effects of the fiber, in registration order.

        Each record is a copy whose `fiber` is a `FiberView` for the same component.
        """
        return [
            meta._viewed(self._scope, self._chain)
            for meta in self._target.get_effects()
        ]

    def wait(self) -> Deferred["FiberView"]:
        """Wait until no load or unload of the fiber is in progress.

        Returns:
            A `Deferred` that resolves with this view, or rejects with the error that
            failed the fiber.
        """
        settled = Deferred["FiberView"]()

        def complete(source: Deferred[Fiber]) -> None:
            try:
                source.result()
            except BaseException as error:
                settled.reject(error)
            else:
                settled.resolve(self)

        self._target.wait().add_done_callback(complete)
        return settled

    def __await__(self) -> Generator[Deferred["FiberView"], None, "FiberView"]:
        return self.wait().__await__()

    def dispose(self) -> Deferred[None]:
        """End the fiber, as `Fiber.dispose` does.

        Raises:
            CordisError: If the component does not own the fiber.
        """
        self._require_owned("dispose")
        return self._target.dispose()

    def restart(self) -> Deferred[None]:
        """Revert the effects of the fiber and run it again, as `Fiber.restart` does.

        Raises:
            CordisError: If the component does not own the fiber.
        """
        self._require_owned("restart")
        return self._target.restart()

    def update(self, config: object, no_save: bool = False) -> Deferred[None]:
        """Give the fiber a new config, as `Fiber.update` does.

        Raises:
            CordisError: If the component does not own the fiber.
        """
        self._require_owned("update")
        return self._target.update(config, no_save)

    def _require_owned(self, operation: str) -> None:
        if not self._owned:
            raise CordisError(
                f"cannot {operation} a fiber that this component does not own"
            )
