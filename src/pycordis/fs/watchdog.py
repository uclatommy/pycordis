"""File watches on the local file system through the `watchdog` package.

Import this module to get `WatchdogProvider`, the provider that serves a mount
from the change notifications of the operating system. It needs the extra:

```sh
pip install 'pycordis2[watchdog]'
```

Only this module imports `watchdog`. Neither `pycordis` nor `pycordis.fs`
imports it, so a program that uses another provider runs without the package.
Without the extra, the import of this module raises `ImportError` that names
the extra.

The provider starts no thread and reads no directory at import or at load. It
does all watching work on its own worker thread, so a watch never delays the
work of the owner thread and never reorders it.
"""

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue
from threading import Timer
from typing import TYPE_CHECKING

from pycordis.deferred import Deferred
from pycordis.fs import BaseProvider, ProviderConfig, WatchOptions, WatchSink
from pycordis.fs._filter import compile_filter

if TYPE_CHECKING:
    from pycordis.context import Context

try:
    from watchdog.events import (
        FileSystemEvent,
        FileSystemEventHandler,
        FileSystemMovedEvent,
    )
    from watchdog.observers import Observer
    from watchdog.observers.api import BaseObserver, ObservedWatch

    HAS_WATCHDOG = True
    """Whether the `watchdog` package is importable."""
except ImportError as error:  # pragma: no cover - exercised only without the extra
    HAS_WATCHDOG = False
    _IMPORT_ERROR: ImportError | None = error

    class FileSystemEventHandler:  # type: ignore[no-redef]
        """Placeholder that keeps this module importable without the package."""

    FileSystemEvent = FileSystemMovedEvent = object  # type: ignore[assignment,misc]
    BaseObserver = ObservedWatch = object  # type: ignore[assignment,misc]

    Observer = None  # type: ignore[assignment,misc]
    """Placeholder for the observer class."""


WORKER_NAME = "pycordis-fs-watchdog"
"""The name of the thread that schedules and releases the watches."""

_COALESCE_SECONDS = 0.05
"""The time an event of a path counts as the same change as an earlier event.

An observer reports one change as several events that name the path and its
directory in any order, within a few milliseconds. A rename gives one event
for the path it moved away and one for the path that replaced it. The handler
reports the change once, so the second event of the pair inside this window
adds nothing.
"""

_MISSING_PACKAGE = (
    "pycordis.fs.watchdog needs the watchdog package; install the extra with "
    "pip install 'pycordis2[watchdog]'"
)


def _as_text(path: str | bytes | Path) -> str:
    """Return `path` as text: an emitter reports a path as bytes or as text."""
    if isinstance(path, bytes):
        return os.fsdecode(path)
    return str(path)


class _Dispatch(FileSystemEventHandler):
    """The handler that turns the events of one connection into changes.

    `watchdog` calls this handler on the emitter thread of a watched
    directory. The handler tells which events change the path of the
    connection, and hands the watched path to the sink, which carries it to
    the owner thread. The handler runs no listener and no task: a listener
    runs only on the owner thread of the context.

    Every report names the watched path, and never a path inside it. For a
    watch of a directory, a change of a kept path below the directory is a
    change of the directory, and the watch reports itself. The filter decides
    which events reach the watch: a change of a path the filter does not keep,
    or of a path below a directory the filter does not keep, adds nothing,
    because `compile_filter` keeps a path only when it keeps each directory
    above it. The filter is never applied to the watched path itself, so an
    empty filter, which has rules for no path at all, reports nothing and
    leaves the operating-system watch scheduled: a watch that gets no rule
    reports no change.
    """

    __slots__ = (
        "_file_path",
        "_keep",
        "_report_due",
        "_report_timer",
        "_root",
        "_sink",
        "_silent",
        "_watch_path",
    )

    def __init__(
        self,
        sink: WatchSink,
        watch_path: str,
        root: str,
        file_path: str | None,
        keep: Callable[[str, bool], bool] | None,
        silent: bool,
    ) -> None:
        """Create the handler of one connection.

        Args:
            sink: The entry point that carries the events to the owner thread.
            watch_path: The path the connection watches. Every report names it.
            root: The directory the schedules of the connection run on: the
                watched directory, or the directory that holds a watched file.
                `root` and `file_path` are resolved through symbolic links,
                because the operating system names a change by its resolved
                path.
            file_path: The watched file, resolved, when the watch names one, or
                `None` for a watch of a directory.
            keep: The filter of the watch applied to a path below the watched
                directory, or `None` when the watch has no filter and keeps
                every path below it.
            silent: Whether the watch reports nothing, because its filter has
                no rules. The schedules stay, because a watch with an empty
                filter still watches its directory.
        """
        self._sink = sink
        self._watch_path = watch_path
        self._root = root
        self._file_path = file_path
        self._keep = keep
        self._silent = silent
        self._report_timer: Timer | None = None
        self._report_due = 0.0

    def dispatch(self, event: FileSystemEvent) -> None:
        """Report a change to the watched path, if the event is one.

        Args:
            event: The event `watchdog` reported. A modification of a kept
                path reports a change, and so does a move that takes a kept
                path away or brings one in: an observer names the moved path
                as the source of the event, and names the path that replaced
                it as the destination. A created, deleted, or closed event
                reports no change, because a file that is added, removed, or
                only opened does not change the watched path, and a write
                reports its own modification. A synthetic event reports no
                change either, because it is the handler's guess about a
                rename it could not pair, not a notification.
        """
        if self._silent or event.is_synthetic:
            return
        kind = event.event_type
        path = _as_text(event.src_path)
        if kind == "moved" or kind == "renamed":
            self._moved(event, path)  # type: ignore[arg-type]
        elif kind == "modified":
            self._changed(path, event.is_directory)

    def stop(self) -> None:
        """Cancel the pending report and stop reporting."""
        self._cancel_report()

    def _moved(self, event: FileSystemMovedEvent, source: str) -> None:
        """Report a rename: the watch changed at the old path or at the new."""
        if self._changed(source, event.is_directory):
            return
        # The old path is outside the watch, or the filter does not keep it, so
        # the rename reached the watch at its destination.
        self._changed(_as_text(event.dest_path), event.is_directory)

    def _changed(self, path: str, is_dir: bool) -> bool:
        """Report the watched path when a change of `path` reaches it."""
        if not self._reached(path, is_dir):
            return False
        self._schedule_report()
        return True

    def _reached(self, path: str, is_dir: bool) -> bool:
        """Tell whether a change of `path` is a change of the watched path."""
        if self._file_path is not None:
            # A change of the watched file is a change of the watched path, and
            # no filter applies to it. Other events name another entry of the
            # directory that holds the watched file, so they change nothing.
            return path == self._file_path
        if self._keep is None:
            # A watch with no filter covers its whole directory, so a change of
            # any path inside it, its own path included, is a change of it.
            return path == self._root or self._inside(path)
        if path == self._root:
            # The event names the watched directory, not one of its entries, so
            # the filter has no rule for it, and no filtered watch is reported.
            return False
        return self._inside(path) and self._kept(path, is_dir)

    def _inside(self, path: str) -> bool:
        """Tell whether `path` is the root of the watch or below it."""
        return path == self._root or path.startswith(self._root + os.sep)

    def _kept(self, path: str, is_dir: bool) -> bool:
        """Tell whether the filter of the watch keeps a path below it.

        The filter applies to a path relative to the watched directory.
        `compile_filter` gives false for a path that it does not keep, and for
        a path below a directory it does not keep.
        """
        keep = self._keep
        assert keep is not None  # noqa: S101 - _reached checks it
        return keep(_as_entry(os.path.relpath(path, self._root)), is_dir)

    def _schedule_report(self) -> None:
        """Report the watched path once, at the end of the current window.

        An observer reports one change as several events, and a rename reports
        the path it moved away and the path that replaced it. They change the
        watched path once, so they give one report of it. A later change
        inside the same window is reported with the change it came with: a
        listener reads the current content, so it loses nothing, and pycordis
        asks for at least one report of a change, not for a report per change.
        """
        now = time.monotonic()
        timer = self._report_timer
        if timer is not None and now < self._report_due:
            return
        if timer is not None:
            timer.cancel()
        self._report_due = now + _COALESCE_SECONDS
        self._report_timer = Timer(_COALESCE_SECONDS, self._fire)
        self._report_timer.start()

    def _cancel_report(self) -> None:
        """Undo a scheduled report of a connection that has ended."""
        timer = self._report_timer
        self._report_timer = None
        if timer is not None:
            timer.cancel()

    def _fire(self) -> None:
        """Carry the one report of the window to the owner thread."""
        self._sink.change(self._watch_path)


def _as_entry(path: str) -> str:
    """Return the path with the separators a filter pattern uses."""
    return path.replace(os.sep, "/")


@dataclass(slots=True)
class _Connection:
    """One served connection of the provider.

    Attributes:
        sink: The entry point that carries the events to the owner thread.
        watch_path: The path the watch holds, the subject of every report.
        root: The directory the schedules of the connection run on: the
            watched directory, or the directory of a watched file, in its
            resolved form.
        file_path: The watched file when the watch names one, or `None`.
        handler: The handler given to the observer.
        schedules: The observer schedules that serve the connection.
        abandoned: Whether the connection ended before the worker served it,
            so the worker skips it.
    """

    sink: WatchSink
    watch_path: str
    root: str = ""
    file_path: str | None = None
    handler: _Dispatch | None = None
    schedules: list[ObservedWatch] = field(default_factory=list)
    abandoned: bool = False


@dataclass(slots=True)
class _Command:
    """One request for the provider worker.

    Attributes:
        connection: The connection the request is about.
        done: For a release request, the `Deferred` the worker resolves once
            the connection is released.
        release: Whether this request releases the connection.
    """

    connection: _Connection
    done: Deferred[None] | None = None
    release: bool = False


@dataclass(frozen=True, slots=True)
class WatchdogConfig:
    """The config of a `WatchdogProvider`.

    Attributes:
        mount: The directory the provider serves, or `None` for the root of
            the working directory's drive. `FsService` rejects a relative
            mount point with the `InvalidPath` error when the provider loads.
    """

    mount: str | os.PathLike[str] | None = None


class WatchdogProvider(BaseProvider):
    """A provider that watches the local file system with `watchdog`.

    Load it on a context with the file system service, and its watches use the
    change notifications of the operating system. The package comes from an
    extra:

    ```sh
    pip install 'pycordis2[watchdog]'
    ```

    The provider runs one `watchdog` observer and one worker thread, named
    `pycordis-fs-watchdog`, and starts both when the first watch arrives. The
    worker schedules a watch and reports `ready` once the schedule of that
    watch returns, so the first watch of a directory reads its entries once, on
    that thread. The owner thread only queues the request, so starting a watch
    and ending one never waits for the worker. When the last watch of the
    provider ends, the worker releases it, stops the observer, and ends, so a
    process keeps no thread of a provider that serves no watch. A later watch
    starts a new worker with a new observer.

    Each schedule of a directory makes `watchdog` run one emitter thread.

    A report names the path the watch holds, and no other path. A change of a
    file below a watched directory is a change of that directory, so the report
    names the directory. A watch of a file reports its own path, and a rename
    that replaces the file gives one report of that path. The provider follows
    symbolic links, which is what the platform watches: it compares an event
    with the resolved form of the watch path, so a watch path that goes through
    a symbolic link still reports, and the report names the linked path the
    watch holds.

    A failure of a schedule reaches the `error` listeners of its watch. An
    emitter failure that `watchdog` does not raise cannot reach them: the
    provider sees only what `watchdog` reports.

    Examples:
        ```python
        >>> import pathlib, tempfile
        >>> from pycordis.fs import FsService
        >>> from pycordis.fs.watchdog import WatchdogConfig, WatchdogProvider
        >>> notes = pathlib.Path(tempfile.mkdtemp())  # the directory to serve
        >>> root.use(FsService)
        >>> root.use(WatchdogProvider, WatchdogConfig(mount=str(notes)))
        >>> watcher = root["fs"].watch(notes / "ideas.md")
        >>> stop = watcher.on("change", (lambda path: print("changed:", path)))
        >>> watcher.dispose()
        ```

    Attributes:
        ctx: The context of the provider's fiber, given by the loader.
        config: The `ProviderConfig` the loader passed, with the mount point.
    """

    def __init__(self, ctx: "Context", config: WatchdogConfig | None = None) -> None:
        """Create the provider and mount it at `config.mount`.

        Args:
            ctx: The context of the provider's fiber, given by the loader.
            config: The mount point, or `None` for the root of the working
                directory's drive.
        """
        if not HAS_WATCHDOG:  # pragma: no cover - depends on the install
            raise ImportError(_MISSING_PACKAGE) from _IMPORT_ERROR
        mount = os.path.abspath(os.sep) if config is None else config.mount
        if mount is None:
            mount = os.path.abspath(os.sep)
        super().__init__(ctx, ProviderConfig(mount=mount))
        self._lock = threading.Lock()
        self._runner: _Runner | None = None

    def watch(
        self, sink: WatchSink, path: str, options: WatchOptions
    ) -> Callable[[], Deferred[None] | None]:
        """Start serving one watch, and return the function that ends it.

        The worker thread does the schedule work, which can read directories,
        so this call only queues the request and returns. A path that is not a
        directory, including one that does not exist, is served through its
        directory, which keeps a replacement through a rename in view.

        Args:
            sink: The event entry point of the watch.
            path: The file or directory to watch.
            options: The options of the watch, with the filter. The filter is
                compiled here, so a filter of a wrong type raises at this call.

        Returns:
            The function that ends the watch. It returns a `Deferred` that
            completes when the observer has released the schedules of the
            connection, on the provider worker thread.
        """
        keep, silent = self._compile(options)
        watch_path = os.path.abspath(os.fspath(path))
        # The operating system names a change by its resolved path, so the
        # scheduled path and the paths the handler compares are the resolved
        # form. A watch path that goes through a symbolic link would else
        # compare a linked path with a resolved one and report nothing. The
        # report still names `watch_path`, the path the watch holds.
        resolved = os.path.realpath(watch_path)
        is_dir = os.path.isdir(resolved)
        file_path = None if is_dir else resolved
        root = resolved if is_dir else os.path.dirname(resolved)
        connection = _Connection(
            sink,
            watch_path,
            root,
            file_path,
            _Dispatch(sink, watch_path, root, file_path, keep, silent),
        )
        with self._lock:
            self._submit(_Command(connection))

        def dispose() -> Deferred[None]:
            done: Deferred[None] = Deferred()
            with self._lock:
                connection.abandoned = True
                runner = self._runner
                if runner is None or runner.dead:
                    # The connection ended before a worker served it, or the
                    # worker that served it has ended, so no schedule is left
                    # to release.
                    done.resolve(None)
                else:
                    runner.submit(_Command(connection, done, release=True))
            return done

        return dispose

    @staticmethod
    def _compile(
        options: WatchOptions,
    ) -> tuple[Callable[[str, bool], bool] | None, bool]:
        """Return the filter of the watch and whether the watch reports nothing.

        A watch with no filter keeps every path below its directory. A filter
        with no rule has nothing to keep: it reports nothing, and the provider
        keeps the operating-system watch of the directory, because the rules
        of a filter describe the entries of that directory, and a directory
        that gains an entry the filter keeps has to be watched for it.

        Args:
            options: The options of the watch.

        Returns:
            The filter applied to a path below the watched directory, or
            `None` when the watch has no filter, and whether the watch
            reports no change at all.
        """
        if options.filter is None:
            return None, False
        if not options.filter:
            return None, True
        return compile_filter(options.filter), False

    def _detach(self, runner: "_Runner") -> None:
        """Forget a runner that has ended. The caller holds the lock."""
        if self._runner is runner:
            self._runner = None

    def _submit(self, command: _Command) -> None:
        """Queue one request, starting a worker when none serves one.

        The provider lock makes the check of the current runner and the write
        to its queue one step with the worker's decision to end, so a request
        the current runner will not read starts a new runner.
        """
        runner = self._runner
        if runner is None or runner.dead:
            runner = self._runner = _Runner(self._lock, self._detach)
            runner.thread.start()
        runner.submit(command)


class _Runner:
    """The worker thread and the `watchdog` observer of one provider.

    A runner serves the requests of one generation of watches. It ends once it
    has served every request and no connection is live, so a provider that
    serves no watch holds no thread and no observer. A request is served in the
    order it was queued, so the schedule of a connection always runs before the
    release of that connection.
    """

    __slots__ = ("_commands", "_detach", "_live", "_lock", "dead", "observer", "thread")

    def __init__(
        self, lock: threading.Lock, detach: Callable[["_Runner"], None]
    ) -> None:
        """Create the thread and the queue; start nothing.

        Args:
            lock: The provider lock, which makes a decision to end one step
                with the queueing of a request.
            detach: Called with the lock held when the runner ends, so the
                provider starts a new runner for a later request.
        """
        self._lock = lock
        self._detach = detach
        self._commands: Queue[_Command] = Queue()
        self._live = 0
        self.dead = False
        self.observer: BaseObserver | None = None
        self.thread = threading.Thread(target=self._work, name=WORKER_NAME, daemon=True)

    def submit(self, command: _Command) -> None:
        """Queue one request. The provider holds its lock."""
        self._commands.put(command)

    def _work(self) -> None:
        """Serve the requests, and end when no connection is live."""
        try:
            observer: BaseObserver = Observer()
            observer.start()
        except Exception as error:  # noqa: BLE001 - every queued watch reports it
            self._fail(error)
            return
        self.observer = observer
        while True:
            self._drain()
            with self._lock:
                if self._live > 0 or not self._commands.empty():
                    continue
                # Detach inside the same step that finds the queue empty, so a
                # later request starts a new runner instead of joining a dead
                # one, and no request is left in a queue nobody reads.
                self.dead = True
                self._detach(self)
                break
        # Stopping the observer ends each emitter thread, and watchdog joins an
        # emitter after its last event. So every event the operating system
        # reported for these watches has reached its sink when this returns.
        observer.stop()
        observer.join()
        self.observer = None

    def _fail(self, error: Exception) -> None:
        """End a runner whose observer did not start.

        Each queued watch gets the error, and each queued release completes,
        so no watch waits for a worker that is gone. A request that arrives
        later starts a new runner.
        """
        with self._lock:
            self.dead = True
            self._detach(self)
        while not self._commands.empty():
            command = self._commands.get_nowait()
            if command.done is not None:
                command.done.resolve(None)
            elif not command.connection.abandoned:
                command.connection.sink.error(error)

    def _drain(self) -> None:
        """Serve every request queued at this moment."""
        while True:
            command = self._commands.get()
            if command.release:
                self._release(command)
            else:
                self._schedule(command.connection)
            if self._commands.empty():
                return

    def _schedule(self, connection: _Connection) -> None:
        """Put one connection on the observer, and report it ready."""
        if connection.abandoned:
            return
        observer = self.observer
        try:
            connection.schedules = [
                observer.schedule(
                    connection.handler,  # type: ignore[arg-type]
                    connection.root,
                    recursive=connection.file_path is None,
                    follow_symlink=True,
                )
            ]
        except Exception as error:  # noqa: BLE001 - the watch reports the failure
            connection.sink.error(error)
            return
        self._live += 1
        connection.sink.ready()

    def _release(self, command: _Command) -> None:
        """End the schedules of one connection and finish its completion."""
        done = command.done
        connection = command.connection
        connection.abandoned = True
        observer = self.observer
        if connection.handler is not None:
            connection.handler.stop()
        if connection.schedules and observer is not None:
            self._live -= 1
            for schedule in connection.schedules:
                try:
                    observer.unschedule(schedule)
                except Exception as error:  # noqa: BLE001 - the watch reports it
                    connection.sink.error(error)
            connection.schedules = []
        assert done is not None  # noqa: S101 - a release request carries one
        done.resolve(None)
