"""Watches, listeners, and the event entry point of a provider."""

import inspect
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal, overload

from pycordis.context import real_context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import EffectHandle, Fiber
from pycordis.logger import Logger
from pycordis.scheduler import Scheduler, owner_thread, spawn

if TYPE_CHECKING:
    from pycordis.context import Context

type WatchFilter = Sequence[str] | Callable[[str, bool], bool]
"""Which entries below a watched directory a provider keeps.

A sequence holds glob patterns; a callable takes the path of an entry and a
flag that tells whether it is a directory, and decides for one entry at a time.
A filter of `None` keeps every entry.

`compile_filter` turns a sequence of patterns into a callable of that shape,
and documents the glob syntax and the keep rules a provider applies.
"""

type _EventName = Literal["change", "ready", "error"]
type _Step = Callable[[], None]
type _Disconnect = Callable[[], Deferred[None] | None]


@dataclass(frozen=True, slots=True)
class WatchOptions:
    """The options of one watch, as the serving provider receives them.

    Attributes:
        filter: Which entries below a watched directory to keep, or `None` to
            keep every entry.
    """

    filter: WatchFilter | None = None


class WatchSink:
    """The object through which a provider reports the events of one connection.

    `FsService` creates one sink for the connection between a `Watcher` and a
    provider, and gives it to the provider's `watch` method instead of the
    `Watcher` itself. A provider calls `change`, `ready`, and `error` from any
    thread: each call submits one step to the scheduler, and the listeners of
    the watch run on the owner thread of the context.

    `FsService` closes a sink before it runs the `watch` disposer of the
    connection, both when a mount moves the watch to another provider and when
    the watch ends. An event that the provider reports after that point, and
    an event that is still in the queue when the sink closes, reach no
    listener.
    """

    __slots__ = ("_closed", "_scheduler", "_watcher")

    def __init__(self, scheduler: Scheduler, watcher: "Watcher") -> None:
        self._scheduler = scheduler
        self._watcher = watcher
        # No lock is needed: `_closed` changes only from False to True. A provider
        # thread that reads the old value still submits its event, and the delivery
        # step reads the flag again before it dispatches.
        self._closed = False

    def change(self, path: str | os.PathLike[str]) -> None:
        """Report a changed file at or below the watched location.

        A change of a file is its modification, its replacement, its deletion,
        or its appearance. A directory that left the watch is also a change, of
        the directory. A move gives one call for each side that the watch holds.

        Args:
            path: The absolute path of the changed file, or of the directory
                that left the watch, with the watched location as its prefix,
                in the form that `Hmr.reconcile` and the other path consumers
                take. A directory path is a change of each path at or below it.
        """
        self._submit(("change", os.fspath(path)))

    def ready(self) -> None:
        """Report that the provider has finished its initial scan.

        The first call of the watch dispatches the event; a call after a move
        to another provider, or a further call, reaches no listener.
        """
        self._submit(("ready", None))

    def error(self, exc: BaseException) -> None:
        """Report a failure of the provider that serves the watch.

        Args:
            exc: The failure. With an `error` listener, the listener receives
                it; without one, pycordis logs it as a warning.
        """
        self._submit(("error", exc))

    def _submit(self, event: tuple[str, object]) -> None:
        if self._closed:
            return
        self._scheduler.submit(partial(self._deliver, event))

    def _deliver(self, event: tuple[str, object]) -> None:
        if self._closed or self._watcher._closed:
            return
        self._watcher._receive(event[0], event[1])

    def _close(self) -> None:
        self._closed = True


class _Hook:
    """One listener, with a mark that says whether it was removed."""

    __slots__ = ("listener", "removed")

    def __init__(self, listener: Callable[..., object]) -> None:
        self.listener = listener
        self.removed = False


class Watcher:
    """A watch on one path, which ends with the fiber that started it.

    This is the object that a plugin holds for one watch: it adds listeners for
    `change`, `ready`, and `error` to it. The watch stays valid when the provider
    behind it changes, so the plugin does not need to watch the mounts itself.

    `FsService.watch` creates the watch and registers it as an effect of the
    calling fiber, so the watch ends, and the provider stops serving it, when
    the fiber unloads or when `dispose` runs. A new provider serves the watch
    when a change of the mounts routes its path to another provider; events
    reach the listeners through the sink of the current connection.

    A listener can return `None`, a coroutine, or a `Deferred`. A coroutine or
    a `Deferred` that fails sends its error to the `error` listeners; without
    an `error` listener, the error goes to the logger of the fiber of the
    watch as a warning. An error of an `error` listener is logged and is not
    dispatched again.

    Examples:
        ```python
        >>> watcher = ctx["fs"].watch("/data/notes.txt")
        >>> stop = watcher.on("change", lambda path: print("changed", path))
        ```

    Attributes:
        path: The watched location: the resolved, absolute path.
        options: The options of the watch, as the serving provider receives
            them.
        dispose: The effect handle of the watch. Call it to end the watch now.
    """

    dispose: EffectHandle

    def __init__(
        self,
        ctx: "Context",
        path: str,
        options: WatchOptions,
        connect: Callable[["Watcher"], _Disconnect],
    ) -> None:
        """Start the watch, and register its end as an effect.

        `FsService.watch` calls the constructor; a program does not create a
        `Watcher` itself.

        Args:
            ctx: The context of the fiber that owns the watch.
            path: The resolved absolute path to watch.
            options: The options to give the serving provider.
            connect: The function that starts serving the watch, and returns a
                function that disposes the current connection.

        Raises:
            FsError: If the provider that serves the path has no `watch`
                method. The error of a provider that rejects the options, such
                as an invalid `filter`, crosses the same call.
            TypeError: If the provider rejects the options.
        """
        real = real_context(ctx)
        self.path = path
        self.options = options
        self._scheduler = real.scheduler
        self._fiber: Fiber = real.fiber
        self._logger: Logger = self._fiber.logger
        self._hooks: dict[str, list[_Hook]] = {
            "change": [],
            "ready": [],
            "error": [],
        }
        self._ready = False
        self._closed = False

        def setup() -> _Disconnect:
            disconnect = connect(self)

            def inverse() -> Deferred[None] | None:
                self._closed = True
                return disconnect()

            return inverse

        self.dispose = ctx.effect(setup, "ctx.fs.watch()")

    @overload
    def on(
        self, name: Literal["change"], listener: Callable[[str], object]
    ) -> Callable[[], None]: ...

    @overload
    def on(
        self, name: Literal["ready"], listener: Callable[[], object]
    ) -> Callable[[], None]: ...

    @overload
    def on(
        self, name: Literal["error"], listener: Callable[[BaseException], object]
    ) -> Callable[[], None]: ...

    @owner_thread("_scheduler")
    def on(
        self, name: _EventName, listener: Callable[..., object]
    ) -> Callable[[], None]:
        """Add a listener, and return a function that removes it.

        The names are `change`, whose listener takes the path of the changed
        file; `ready`, whose listener takes no argument; and `error`, whose
        listener takes the error. A `ready` listener that joins after the
        initial scan runs in a later scheduler step, as one that joined before
        it would.

        Args:
            name: The event to listen to.
            listener: The function to call. It can return `None`, a coroutine,
                or a `Deferred`.

        Returns:
            A function that removes the listener. A dispatch calls the
            listeners present when it starts, and skips a listener that an
            earlier listener removed.

        Raises:
            ValueError: If `name` names no watch event.
            CordisError: If the watch has ended.
        """
        if self._closed:
            raise CordisError("the watch has ended")
        if name not in self._hooks:
            raise ValueError(f"not a watch event: {name!r}")
        hooks = self._hooks[name]
        hook = _Hook(listener)
        hooks.append(hook)
        if name == "ready" and self._ready:
            # a later scheduler step, as for a listener that joined before the scan
            self._later(partial(self._dispatch_one, hook, ()))
        return partial(self._remove, hooks, hook)

    def _remove(self, hooks: list[_Hook], hook: _Hook) -> None:
        hook.removed = True
        if hook in hooks:
            hooks.remove(hook)

    def _dispatch_one(self, hook: _Hook, args: tuple[object, ...]) -> None:
        if not hook.removed:
            self._call(hook.listener, args, self._error)

    def _receive(self, name: str, payload: object) -> None:
        # The sink delivers one event in one scheduler step, on the owner thread.
        if name == "error":
            self._error(payload)
            return
        if name == "ready":
            if self._ready:
                return
            self._ready = True
        args = (payload,) if name == "change" else ()
        for hook in list(self._hooks[name]):
            if not hook.removed:
                self._call(hook.listener, args, self._error)

    def _report(self, error: object) -> None:
        # The safe entry for a failure seen on any thread: dispatch on the
        # owner thread through one submitted step, and drop it once the watch
        # has ended.
        self._later(partial(self._error, error))

    def _later(self, step: _Step) -> None:
        def guarded() -> None:
            if self._closed:
                return
            step()

        self._scheduler.submit(guarded)

    def _error(self, error: object) -> None:
        # Every caller runs on an open watch: a closed sink delivers nothing, and
        # `_later` drops its step once the watch has ended.
        hooks = self._hooks["error"]
        if not hooks:
            self._logger.warning(error)
            return
        for hook in list(hooks):
            if hook.removed:
                continue
            # an error of an error listener is logged, and not dispatched again
            self._call(hook.listener, (error,), self._log)

    def _log(self, error: object) -> None:
        self._logger.warning(error)

    def _call(
        self,
        listener: Callable[..., object],
        args: tuple[object, ...],
        on_error: Callable[[object], None],
    ) -> None:
        try:
            result = listener(*args)
        except Exception as error:  # noqa: BLE001 - the watch reports listener failures
            self._later(partial(on_error, error))
            return
        if isinstance(result, Deferred):
            result.add_done_callback(self._continuation(on_error))
        elif inspect.iscoroutine(result):
            task = spawn(
                self._scheduler, result, fiber=self._fiber, label="ctx.fs.watch()"
            )
            task.add_done_callback(self._continuation(on_error))

    def _continuation(
        self, on_error: Callable[[object], None]
    ) -> Callable[[Deferred[object]], None]:
        def done(result: Deferred[object]) -> None:
            try:
                result.result()
            except Exception as error:
                self._later(partial(on_error, error))

        return done
