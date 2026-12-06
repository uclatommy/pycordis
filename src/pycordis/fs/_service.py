"""The file-system service: mounts, routing, and watch connections."""

import os
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from pycordis.context import real_context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import EffectHandle, Fiber
from pycordis.logger import Logger
from pycordis.scheduler import Scheduler, owner_thread, spawn
from pycordis.service import Service

from ._errors import FsError
from ._watcher import Watcher, WatchFilter, WatchOptions, WatchSink

if TYPE_CHECKING:
    from pycordis.context import Context


class FsProvider(Protocol):
    """A provider of the file-system locations below one mount point.

    The file-system service does not watch files itself. Files can come from the
    local disk, from an archive, from a remote store, or from a fake in a test, and
    each source needs its own way to watch. A provider is that way for one source:
    the host mounts it at a path prefix, and the service sends it every watch below
    that prefix. `WatchdogProvider` is the provider for the local disk.

    A provider implements `watch`, or has no watch at all: when `FsService`
    routes a watch to a provider that has no `watch` method, it raises
    `FsError` with the code `NotSupported` instead of serving the watch.

    The provider reports the events of a watch only through the `WatchSink`
    that the service gives it, from any thread; the listeners run on the
    owner thread.
    """

    def watch(
        self, sink: WatchSink, path: str, options: WatchOptions
    ) -> Callable[[], Deferred[None] | None]:
        """Start serving one watch, and return a function that disposes it.

        The provider reports the first `ready` when the initial scan of the
        location is done, and reports a `change` for every file that is
        modified, replaced, deleted, or made to appear at or below the
        location, whether the file is created there or moved in from outside
        the watch. A `change` names the changed file: the location itself when
        the location is a file, and otherwise the path of the file below the
        location, written with the location as its prefix. The report of a
        file that a move took away and the report of the file that took its
        place are two changes, one for each side that the watch holds. A
        directory that leaves the location, by a deletion or a move, is one
        `change` that names the directory, because its files are gone when the
        provider learns of it. A listener reads the change of a directory as a
        change of each path at or below it, also when the filter keeps no file
        below the directory. A change of only the attributes of a file is not
        a change, and neither is a change of a directory that stays. A file
        that a directory brings into the location, by a move or a rename of
        the directory, or that is written in a directory that has just been
        made, is a file that appears: a `change` names the file. A watch of a
        file reports only its own path. The provider applies the filter of
        `options` to the files and directories below a watched directory, and
        never to the location. It reports nothing after the disposer runs.
        When this method raises, or returns a value that is not callable, the
        service closes the sink of the call and does not connect the provider.

        Args:
            sink: The event entry point of this connection. It is closed
                before the disposer runs, and its later calls do nothing.
            path: The resolved absolute path to watch.
            options: The options of the watch, including the filter.

        Returns:
            A function that stops serving the watch. It is required, also for
            a provider that has nothing to release: that provider returns a
            function that does nothing. The function may return a `Deferred`
            that completes when the provider has finished releasing the watch.
        """
        ...


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """The config of a `BaseProvider`.

    Attributes:
        mount: The path prefix that the provider serves, such as `/data`. A
            relative mount point raises `FsError` with the code `InvalidPath`
            when the provider fiber loads.
    """

    mount: str | os.PathLike[str]


class BaseProvider:
    """A provider component that mounts itself at `config.mount`.

    Subclass it, implement `watch`, and load the class as a component. The
    provider mounts when its fiber has run the constructor, so a subclass
    constructor can set its state after `super().__init__()`, and the
    provider is complete before the service calls `watch`. A subclass that
    defines `cordis_init` calls `super().cordis_init()`, and the mount is the
    last step of its own load. The mount is an effect of the provider's fiber:
    it ends, and the watches on it move to another provider, when the fiber
    unloads.

    Examples:
        ```python
        >>> class Notes(BaseProvider):
        ...     def watch(self, sink, path, options):
        ...         return lambda: None
        >>> fiber = ctx.use(Notes, ProviderConfig(mount="/notes"))
        ```

    Attributes:
        ctx: The context of the provider's fiber.
    """

    inject = ["fs"]

    def __init__(self, ctx: "Context", config: ProviderConfig) -> None:
        """Keep the context and the mount point; the mount follows in `cordis_init`.

        Args:
            ctx: The context of the provider's fiber.
            config: The config that names the mount point.
        """
        self.ctx = ctx
        self._mount_point = config.mount

    def cordis_init(self) -> None:
        """Mount the provider at the mount point of its config.

        The fiber calls this method after the constructor of the whole class
        has returned. It returns `None`: the mount is an effect of the fiber,
        and a returned handle would be a second disposer of the same mount.

        Raises:
            FsError: With the code `InvalidPath` if the mount point is not an
                absolute path.
            CordisError: If a provider is already mounted at the mount point.
        """
        self.ctx["fs"].mount(self._mount_point, self)


@dataclass(slots=True)
class _Mount:
    """One provider mounted at one prefix.

    Attributes:
        prefix: The normalized prefix, in the case the caller gave.
        key: The case-folded form of the prefix that routing compares.
        with_sep: `key` with a trailing separator, so that the key of a path
            below the prefix starts with this string.
        provider: The provider that serves the prefix.
    """

    prefix: str
    key: str
    with_sep: str
    provider: FsProvider


@dataclass(slots=True)
class _Connection:
    """The provider-side serving of one watch.

    Attributes:
        mount: The mount that the connection serves the watch through.
        sink: The event entry point given to the provider, closed before the
            disposer runs.
        disposer: The release function that the provider returned. It is
            always callable: `_connect` records no other result.
    """

    mount: _Mount
    sink: WatchSink
    disposer: Callable[[], Deferred[None] | None]


class FsService(Service):
    """The file-system service: mounts, routing, and watch connections.

    Load it once, usually on the root context. Plugins inject `fs` and call `watch`;
    the host, or a provider component, calls `mount`. Because every watch goes
    through this one service, a plugin never depends on which provider serves its
    path, and a provider can be replaced while the watches keep running.

    Mount a provider at a path prefix with `mount`, and start a watch with
    `watch`. A path goes to the provider of the longest mount prefix that is
    the path or an ancestor of it, by whole path segments. Every watch
    follows the routing: a change of the mounts moves a watch to the provider
    its path goes to, a watch left without a provider waits with its events
    dropped, and a watch is served again on a provider mounted again. The
    first `ready` of a watch is dispatched only once, also after a move.

    Both a mount and a watch are effects of the calling fiber, and end with
    it. A provider reports the events of a watch through a `WatchSink` and
    never calls a listener; see `WatchSink` for the thread rule.

    Examples:
        ```python
        >>> root.use(Notes, ProviderConfig(mount="/notes"))
        >>> fs = root["fs"]
        >>> watcher = fs.watch("/notes/ideas.md")
        >>> stop = watcher.on("change", lambda path: print("changed", path))
        ```

    Attributes:
        provide: The service name `fs`.
    """

    provide = "fs"

    def __init__(self, ctx: "Context", config: object = None) -> None:
        """Create the service and its routing tables.

        Args:
            ctx: The context that the service belongs to.
            config: Unused.
        """
        super().__init__(ctx)
        # The provider mounted at each prefix, by normalized prefix.
        self._mounts: dict[str, _Mount] = {}
        # The connection that serves each live watch, or None while the watch waits
        # for a provider. A key is removed when the watch ends, so a reroute skips
        # an ended watch; the value is None for a watch whose mount is gone.
        self._watchers: dict[Watcher, _Connection | None] = {}

    @property
    def _fiber(self) -> Fiber:
        """The real fiber of the context, also when `ctx` is a `ContextView`."""
        return real_context(self.ctx).fiber

    @property
    def _scheduler(self) -> Scheduler:
        """The scheduler of the context."""
        return real_context(self.ctx).scheduler

    @property
    def _logger(self) -> Logger:
        """The logger of the service."""
        return self.ctx.logger("fs")

    @owner_thread("ctx.scheduler")
    def mount(
        self, prefix: str | os.PathLike[str], provider: FsProvider
    ) -> EffectHandle:
        """Mount a provider at a path prefix.

        The mount is an effect of the calling fiber and ends with it.
        Prefixes are normalized, so `/data` and `/data/` are the same prefix.
        The inverse ends the mount and returns a `Deferred` that waits for the
        disposers of the provider watches that the move starts, so a fiber
        that unmounts does not finish while a provider still serves a moved
        watch through the old mount.

        Args:
            prefix: The path prefix to serve, such as `/data`, or `/` for the
                whole tree.
            provider: The provider of the locations below the prefix.

        Returns:
            The effect handle of the mount.

        Raises:
            FsError: With the code `InvalidPath` if the prefix is not an
                absolute path.
            CordisError: If a provider is already mounted at the prefix.
        """
        resolved = self.resolve(prefix)
        key = os.path.normcase(resolved)

        def setup() -> Callable[[], Deferred[None] | None]:
            if key in self._mounts:
                raise CordisError(f"a provider is already mounted at {resolved}")
            with_sep = key if key.endswith(os.sep) else key + os.sep
            self._mounts[key] = _Mount(resolved, key, with_sep, provider)
            self._reroute()

            def inverse() -> Deferred[None] | None:
                del self._mounts[key]
                return self._reroute()

            return inverse

        return self.ctx.effect(setup, "ctx.fs.mount()")

    @owner_thread("ctx.scheduler")
    def resolve(self, path: str | os.PathLike[str]) -> str:
        """Return the normalized absolute form of a path.

        The result collapses `.` and `..` segments and redundant separators
        and drops a trailing separator. It keeps the case of the input, so a
        path that a program or a module gives reads the same after the call.
        Routing compares paths with their case folded on a file system whose
        paths do not depend on case, so two paths that differ only in case go
        to the same provider. `watch()` resolves its path before it routes,
        and the `change` event gives paths in this form.

        Args:
            path: The path to resolve.

        Returns:
            The absolute, normalized path as `str`.

        Raises:
            FsError: With the code `InvalidPath` if the path is not absolute.
            TypeError: If `path` is neither a string nor a path-like object
                that gives a string, such as `bytes`.
        """
        text = os.fspath(path)
        if not isinstance(text, str):
            raise TypeError(
                f"path must be str or os.PathLike[str], not {type(text).__name__}"
            )
        if not os.path.isabs(text):
            raise FsError(
                "InvalidPath", text, f"cannot resolve the relative path {text!r}"
            )
        return os.path.normpath(text)

    @owner_thread("ctx.scheduler")
    def watch(
        self, path: str | os.PathLike[str], *, filter: WatchFilter | None = None
    ) -> Watcher:
        """Watch one file or directory.

        The path is resolved and routed at the call, and the provider that
        serves it starts now. The watch is an effect of the calling fiber. The
        watch ends, and the provider stops serving it, when the fiber
        unloads, and a call of `Watcher.dispose` ends it at once.

        Args:
            path: The file or directory to watch.
            filter: Which entries below a watched directory to keep: a list of
                glob patterns or a callable. A provider that compiles the
                filter rejects a bad filter, and the error crosses this call.

        Returns:
            The new watch.

        Raises:
            FsError: With the code `NoProvider` if no mount contains the path,
                or `NotSupported` if the provider at the path has no `watch`
                method.
            TypeError: If the provider rejects the filter, or its `watch`
                method returns a value that is not callable. The provider is
                not connected in either case, and none of its events reach a
                listener.
        """
        resolved = self.resolve(path)
        mount = self._route(resolved)
        options = WatchOptions(filter=filter)

        def connect(watcher: Watcher) -> Callable[[], Deferred[None] | None]:
            self._connect(watcher, mount)

            def disconnect() -> Deferred[None] | None:
                connection = self._watchers.pop(watcher, None)
                if connection is None:
                    return None
                return self._disconnect(connection)

            return disconnect

        return Watcher(self.ctx, resolved, options, connect)

    def _match(self, path: str) -> _Mount | None:
        """Return the mount of the longest prefix that contains the path."""
        key = os.path.normcase(path)
        result: _Mount | None = None
        for mount in self._mounts.values():
            if key != mount.key and not key.startswith(mount.with_sep):
                continue
            if result is None or len(mount.key) > len(result.key):
                result = mount
        return result

    def _route(self, path: str) -> _Mount:
        """Return the mount that serves the path, or fail with `NoProvider`."""
        mount = self._match(path)
        if mount is None:
            raise FsError("NoProvider", path, f"no provider is mounted for {path}")
        return mount

    def _connect(self, watcher: Watcher, mount: _Mount) -> None:
        """Start one connection, and record it as the watch's current one.

        A connection is recorded only with a callable disposer. When the
        provider raises or returns another value, the sink is closed, so no
        event of that call reaches a listener, and the error crosses the call.
        """
        provider_watch = getattr(mount.provider, "watch", None)
        if provider_watch is None:
            raise FsError(
                "NotSupported",
                watcher.path,
                f"the provider mounted at {mount.prefix} does not support watch()",
            )
        sink = WatchSink(self._scheduler, watcher)
        try:
            disposer = provider_watch(sink, watcher.path, watcher.options)
            if not callable(disposer):
                raise TypeError(
                    "the provider watch method must return a function that "
                    f"disposes the watch, not {type(disposer).__name__}"
                )
        except BaseException:
            # No connection is recorded, so nothing else can close the sink.
            sink._close()
            raise
        self._watchers[watcher] = _Connection(mount, sink, disposer)

    def _disconnect(self, connection: _Connection) -> Deferred[None] | None:
        """Close one connection, and start releasing the provider side.

        The sink is closed first, so no event reaches a listener after this
        point, and an event that is already in the queue is dropped. A
        disposer that finishes later returns its `Deferred` as the result;
        an error crosses the result to the caller, which chooses who reports
        the failure.
        """
        connection.sink._close()
        result = connection.disposer()
        if result is not None and not isinstance(result, Deferred):
            raise TypeError("the provider disposer must return a Deferred or None")
        return result

    def _reroute(self) -> Deferred[None] | None:
        """Move every watch to the provider that the current mounts give it.

        Each watch keeps its identity through a move: the old connection is
        disposed, the new provider serves the same `Watcher`, and the watch
        does not report `ready` again. A watch with no provider waits, and is
        logged at `DEBUG`. A failure of a disposer or of a new connection goes
        to the `error` listeners of that watch.

        Returns:
            A `Deferred` that completes when the disposers of the connections
            that the move ended have finished, or `None` when none waits.
        """
        stops: list[Deferred[None]] = []
        for watcher, connection in list(self._watchers.items()):
            mount = self._match(watcher.path)
            if connection is not None and connection.mount is mount:
                continue
            if connection is not None:
                self._watchers[watcher] = None
                try:
                    stop = self._disconnect(connection)
                except Exception as error:  # noqa: BLE001 - the watch reports the failure
                    watcher._report(error)
                else:
                    if stop is not None:
                        stop.add_done_callback(_report_rejection(watcher))
                        stops.append(self._spawn(_quiet(stop)))
            if mount is None:
                self._logger.debug(
                    "watch of %s is suspended without a provider", watcher.path
                )
                continue
            try:
                self._connect(watcher, mount)
            except Exception as error:  # noqa: BLE001 - the watch reports the failure
                watcher._report(error)
        if not stops:
            return None
        return self._spawn(_wait_all(stops))

    def _spawn(self, coroutine: Coroutine[Any, Any, None]) -> Deferred[None]:
        """Run a rerouting task on the scheduler, owned by the current fiber."""
        return spawn(
            self._scheduler, coroutine, fiber=self._fiber, label="ctx.fs.mount()"
        )


def _report_rejection(
    watcher: Watcher,
) -> Callable[[Deferred[None]], None]:
    """Return the callback that sends a late disposer failure of one watch to it."""

    def done(stop: Deferred[None]) -> None:
        try:
            stop.result()
        except BaseException as error:  # noqa: BLE001 - the watch reports the failure
            watcher._report(error)

    return done


async def _quiet(stop: Deferred[None]) -> None:
    """Wait for one disposer, and take no error from it: the watch reported it."""
    try:
        await stop
    except BaseException:  # noqa: BLE001 - the watch's error listeners received it
        pass


async def _wait_all(stops: Sequence[Deferred[None]]) -> None:
    """Wait for every disposer that a reroute started, one after another."""
    for stop in stops:
        await stop
