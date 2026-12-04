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

import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue
from threading import Timer
from typing import TYPE_CHECKING, ClassVar

from pycordis.deferred import Deferred
from pycordis.errors import CordisError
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


logger = logging.getLogger(__name__)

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

_TREE_OBSERVER_MODULES = frozenset(
    {
        "watchdog.observers.fsevents",
        "watchdog.observers.fsevents2",
        "watchdog.observers.read_directory_changes",
    }
)
"""The modules of the `watchdog` observers that watch a whole tree with one
operating-system watch."""

_PER_DIRECTORY_OBSERVER_MODULES = frozenset(
    {
        "watchdog.observers.inotify",
        "watchdog.observers.kqueue",
        "watchdog.observers.polling",
    }
)
"""The modules of the `watchdog` observers that need one operating-system watch
for each watched directory."""

_DIRECTORY_CHANGES = frozenset({"created", "deleted", "moved", "renamed"})
"""The events of a directory that change the set of directories a watch covers.

An observer reports a new directory with a `created` event or with the
destination of a `moved` event, and a directory that is gone with a `deleted`
event or the source of a `moved` event, on the schedule held by the directory
that contains it.
"""

_ADDED = "added"
"""A directory stands at the path an observer reported."""

_REMOVED = "removed"
"""A directory has left the path an observer reported."""

_CONNECT = "connect"
"""The request that puts one connection on the observer."""

_RELEASE = "release"
"""The request that takes one connection off the observer."""

_DIRECTORY = "directory"
"""The request that follows one change of a directory."""

type _Keep = Callable[[str, bool], bool]
"""The filter of a watch: it takes a path below the watched directory with the
separator a filter pattern uses, and whether the path is a directory, and tells
whether the watch keeps the path."""

type _Notifier = Callable[["_Connection", str, str], None]
"""Hands one change of a directory to the worker of the provider: the
connection that reported the change, `_ADDED` or `_REMOVED`, and the directory."""

_MISSING_PACKAGE = (
    "pycordis.fs.watchdog needs the watchdog package; install the extra with "
    "pip install 'pycordis2[watchdog]'"
)


def _as_text(path: str | bytes | Path) -> str:
    """Return `path` as text: an emitter reports a path as bytes or as text."""
    if isinstance(path, bytes):
        return os.fsdecode(path)
    return str(path)


def _as_entry(path: str) -> str:
    """Return the path with the separators a filter pattern uses."""
    return path.replace(os.sep, "/")


def _relative(path: str, root: str) -> str | None:
    """Return `path` as a path inside `root`, with the separators of a filter.

    Args:
        path: A path an observer reported, or a directory below the watched
            directory.
        root: The resolved directory the watch holds.

    Returns:
        The path of `path` within `root`, or `None` when `path` stands above
        `root` or beside it, where no rule of the filter reaches.
    """
    if path == root:
        return ""
    if not path.startswith(root + os.sep):
        return None
    return _as_entry(os.path.relpath(path, root))


def _keeps(keep: _Keep | None, path: str, root: str) -> bool:
    """Tell whether the filter of a watch keeps a directory below the watched one.

    Args:
        keep: The filter of the watch, or `None` when the watch has no filter
            and keeps every path below the watched directory.
        path: The resolved directory, in its form below the watched directory or
            reached through a symbolic link the watch follows.
        root: The resolved directory the watch holds.

    Returns:
        Whether the filter keeps `path`. The filter has no rule that names a
        directory standing outside the watched directory, which is where a
        symbolic link leads, so the watch keeps such a directory.
    """
    if keep is None:
        return True
    entry = _relative(path, root)
    if entry is None:
        return True
    return keep(entry, True)


def _watched_directories(
    root: str, keep: _Keep | None, inside: str | None = None
) -> Iterator[str]:
    """Give the directories one watch of `root` has to schedule.

    The pass starts at `inside`, or at `root` when the caller names no `inside`,
    and gives that directory first. The filter has no rule for the directory a
    watch starts on, so the pass gives it without a test: the caller decides
    whether the watch has a use for it. Every directory after it is one below it
    that the filter keeps, tested by the same rule that keeps an event, because
    `keep` is the filter of the watch of `root`.

    The pass goes through the kept part of the tree once, and gives no directory
    twice, whatever symbolic links reach it. It follows a symbolic link to a
    directory, which is what a recursive schedule does, and gives each directory
    in its resolved form, which is the path the operating system names. A link
    that dangles, and a directory the pass cannot read, give no schedule.

    Args:
        root: The resolved directory the watch holds, which the filter is
            relative to.
        keep: The filter of the watch, or `None` when it has no filter.
        inside: A resolved directory below `root` whose kept part the pass
            starts from, when the directories above it are scheduled already.

    Yields:
        Each directory to schedule, in its resolved form, `inside` or `root`
        first.
    """
    start = root if inside is None else inside
    yield start
    visited = {start}
    for directory, names, _entries in os.walk(start, followlinks=True):
        kept: list[str] = []
        for name in names:
            target = os.path.realpath(os.path.join(directory, name))
            if target in visited or not _keeps(keep, target, root):
                continue
            visited.add(target)
            # Pruning the names of this directory is what keeps the pass off an
            # excluded subtree.
            kept.append(name)
            yield target
        names[:] = kept


# A strategy decides how the provider puts a watch on one kind of observer. The two
# kinds differ in what one schedule costs the operating system, so the provider asks
# the strategy of its observer and holds no flag about the observer.
class _Strategy:
    """How the provider schedules the directories of one kind of observer.

    A strategy has three operations: `plan` gives the schedules a connection
    needs, `follows` tells whether the connection needs its directory events
    followed, and `follow` serves one such event on the worker. It holds no
    state, so the provider and every runner share one instance.

    Attributes:
        recursive: Whether one schedule of a watched directory covers the whole
            tree below it.
        follow_symlink: The `follow_symlink` option of a schedule. It is true
            when the observer, not the provider, walks a symbolic link.
    """

    recursive: ClassVar[bool]
    follow_symlink: ClassVar[bool]

    def plan(self, connection: "_Connection") -> list[tuple[str, bool]]:
        """Give the directories one connection has to schedule, and how.

        A directory on the list is scheduled on its own, and no directory the
        list leaves out is watched at all.

        Args:
            connection: The connection to make the plan for.

        Returns:
            One pair for each directory to schedule, in its resolved form, with
            whether the schedule covers the whole tree below it. A directory the
            filter does not keep is not on the list.
        """
        if connection.file_path is not None or connection.silent:
            # The directory of a watched file is watched as it is: the watch has to
            # see a rename that replaces the file, whatever the filter says about
            # the entries around it. A watch whose filter has no rule reports
            # nothing, so reading its tree to find what to watch would buy nothing.
            return [(connection.root, False)]
        return self._plan_tree(connection)

    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, bool]]:
        """Give the schedules of a watch of a directory that reports."""
        raise NotImplementedError

    def follows(self, connection: "_Connection") -> bool:
        """Tell whether a change of a directory is work for the connection."""
        raise NotImplementedError

    def follow(
        self, runner: "_Runner", observer: BaseObserver, command: "_Command"
    ) -> None:
        """Follow one change of a directory on the worker thread.

        Args:
            runner: The runner that serves the request.
            observer: The observer of the runner.
            command: The request, with the connection and the directory.
        """
        raise NotImplementedError


class _TreeStrategy(_Strategy):
    """The strategy of an observer that watches a whole tree with one schedule.

    The schedule of the watched directory covers the tree, so the filter stays a
    rule over the events: the observer gives the provider no directory that it
    can leave out. A new directory is covered already, and the stream of events
    of a directory that is gone ends by itself, so nothing is followed.
    """

    recursive = True
    follow_symlink = True

    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, bool]]:
        return [(connection.root, True)]

    def follows(self, connection: "_Connection") -> bool:
        return False

    def follow(
        self, runner: "_Runner", observer: BaseObserver, command: "_Command"
    ) -> None:
        """Do nothing: the schedule of the watched directory covers the tree."""


class _DirectoryStrategy(_Strategy):
    """The strategy of an observer that needs one operating-system watch for each
    watched directory.

    The provider has no reason to watch a directory that the filter does not
    keep, so it reads the tree once, schedules the kept directories one by one,
    and follows the events of directories to keep the schedules to the filter.
    """

    recursive = False
    follow_symlink = False

    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, bool]]:
        return [
            (directory, self.recursive)
            for directory in _watched_directories(connection.root, connection.keep)
        ]

    def follows(self, connection: "_Connection") -> bool:
        # A watch of a file is served by the schedule of the directory that holds
        # the file, and the schedule of a watch that reports nothing has no report
        # to lose, so a change of a directory is no work for either.
        return connection.file_path is None and not connection.silent

    def follow(
        self, runner: "_Runner", observer: BaseObserver, command: "_Command"
    ) -> None:
        """Follow one change of a directory, and keep the schedules to the plan.

        A directory the watch has to cover goes on the observer, and a directory
        that has gone out of the watch comes off it. The runner is asked whether
        the connection is live first, so the change of a connection that has
        ended is no work: the observer dispatches the events it queued before the
        end, and a directory of a connection that is gone has no reason to move
        onto or off the observer.
        """
        connection = command.connection
        if not self.follows(connection) or not runner.serves(connection):
            return
        if command.change == _REMOVED:
            runner.stop_subtree(observer, command.directory)
            return
        directory = command.directory
        if not os.path.isdir(directory):
            # The directory is gone again, so there is nothing to schedule. The
            # event of its deletion came before this one or follows it, and that
            # event has nothing to take off the observer or takes it off.
            return
        if directory != connection.root and _keeps(
            connection.keep, directory, connection.root
        ):
            # The directory came to stand where it does as a whole, with the
            # entries it holds, so the kept directories inside it go on the
            # observer and no report of a change of a file inside them follows:
            # a report says that the content of a path changed, and the report
            # of the change that moved the directory in already covered them.
            for below in _watched_directories(
                connection.root, connection.keep, inside=directory
            ):
                runner.watch(observer, connection, below, self.recursive)


def _select_strategy(observer: type) -> _Strategy:
    """Select the strategy for an observer class.

    A class counts as its nearest known base class, so a subclass of a known
    observer needs no entry in the tables this function reads. The function
    reads the class, so it needs no running observer.

    Args:
        observer: The observer class the provider runs.

    Returns:
        The strategy that schedules the watches of that observer.

    Raises:
        CordisError: If no base of `observer` is a `watchdog` observer this
            module knows, because the provider cannot tell how many
            operating-system watches one schedule of it costs.
    """
    for base in observer.__mro__:
        module = base.__module__
        if module in _TREE_OBSERVER_MODULES:
            return _TreeStrategy()
        if module in _PER_DIRECTORY_OBSERVER_MODULES:
            return _DirectoryStrategy()
    known = ", ".join(sorted(_TREE_OBSERVER_MODULES | _PER_DIRECTORY_OBSERVER_MODULES))
    raise CordisError(
        f"unknown watchdog observer {observer.__module__}.{observer.__qualname__}: "
        f"pycordis knows the watch shape of observers from these watchdog modules: "
        f"{known}"
    )


class _Dispatch(FileSystemEventHandler):
    """The handler that turns the events of one connection into changes.

    `watchdog` calls this handler on the dispatch thread of the observer, once
    for each directory the connection has scheduled. The handler tells which
    events change the path of the connection, hands the watched path to the
    sink, which carries it to the owner thread, and hands a change of a
    directory to the worker of the provider. The handler runs no listener,
    reads no directory, and moves no schedule: a listener runs only on the
    owner thread of the context, and the worker is the one thread that reads
    directories and moves schedules.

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

    __slots__ = ("_connection", "_notify", "_report_due", "_report_timer")

    def __init__(self, connection: "_Connection", notify: _Notifier) -> None:
        """Create the handler of one connection.

        Args:
            connection: The record of the connection: the path the watch holds,
                the resolved directory its schedules run on, the watched file
                when the watch names one, the filter of the watch, and whether
                the watch reports nothing.
            notify: Called with the connection and one change of a directory, to
                hand that change to the worker of the provider.
        """
        self._connection = connection
        self._notify = notify
        self._report_timer: Timer | None = None
        self._report_due = 0.0

    def dispatch(self, event: FileSystemEvent) -> None:
        """Report a change to the watched path, if the event is one.

        Args:
            event: The event `watchdog` reported. A modification of a kept
                path reports a change, and so does a deletion of a kept file,
                and a move that takes a kept path away or brings one in: an
                observer names the moved path as the source of the event, and
                names the path that replaced it as the destination. A file
                that moves out of the watched tree is a deletion on an
                observer that reports no destination for it. A created or
                closed event reports no change, because a file that is only
                added or opened does not change the watched path, and a write
                reports its own modification. A synthetic event reports no
                change either, because it is the handler's guess about a
                rename it could not pair, not a notification. An event of a
                directory carries, in addition, the change of which directories
                the watch covers, which the worker follows.
        """
        connection = self._connection
        if connection.silent or event.is_synthetic:
            return
        kind = event.event_type
        path = _as_text(event.src_path)
        if event.is_directory and kind in _DIRECTORY_CHANGES:
            self._hand_off_directory(kind, event)
        if kind == "moved" or kind == "renamed":
            self._moved(event, path)  # type: ignore[arg-type]
        elif kind == "modified":
            self._changed(path, event.is_directory)
        elif kind == "deleted" and not event.is_directory:
            self._changed(path, False)

    def stop(self) -> None:
        """Cancel the pending report and stop reporting."""
        self._cancel_report()

    def _hand_off_directory(self, kind: str, event: FileSystemEvent) -> None:
        """Hand one change of a directory to the worker that follows directories.

        A rename is two changes of a path: the directory has left the path it
        was at, and it stands at the path it moved to. An observer that reports
        a rename it could not pair names one side with an empty path, and an
        empty path is the change of no directory.

        Args:
            kind: The kind of event the observer reported.
            event: The event of a directory the observer reported.
        """
        source = _as_text(event.src_path)
        if kind == "created":
            self._notify(self._connection, _ADDED, source)
        elif kind == "deleted":
            self._notify(self._connection, _REMOVED, source)
        elif isinstance(event, FileSystemMovedEvent):
            if source:
                self._notify(self._connection, _REMOVED, source)
            destination = _as_text(event.dest_path)
            if destination:
                self._notify(self._connection, _ADDED, destination)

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
        connection = self._connection
        if connection.file_path is not None:
            # A change of the watched file is a change of the watched path, and
            # no filter applies to it. Other events name another entry of the
            # directory that holds the watched file, so they change nothing.
            return path == connection.file_path
        if connection.keep is None:
            # A watch with no filter covers its whole directory, so a change of
            # any path inside it, its own path included, is a change of it.
            return path == connection.root or self._inside(path)
        if path == connection.root:
            # The event names the watched directory, not one of its entries, so
            # the filter has no rule for it, and no filtered watch is reported.
            return False
        return self._inside(path) and self._kept(path, is_dir)

    def _inside(self, path: str) -> bool:
        """Tell whether `path` is the root of the watch or below it."""
        root = self._connection.root
        return path == root or path.startswith(root + os.sep)

    def _kept(self, path: str, is_dir: bool) -> bool:
        """Tell whether the filter of the watch keeps a path below it.

        The filter applies to a path relative to the watched directory.
        `compile_filter` gives false for a path that it does not keep, and for
        a path below a directory it does not keep.
        """
        keep = self._connection.keep
        entry = _relative(path, self._connection.root)
        assert keep is not None  # noqa: S101 - _reached checks it
        assert entry is not None  # noqa: S101 - _reached checks it
        return keep(entry, is_dir)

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
        connection = self._connection
        connection.sink.change(connection.watch_path)


@dataclass(slots=True, eq=False)
class _Connection:
    """One served connection of the provider.

    The record holds what the handler of the connection and its schedules read.
    Two connections of one path are two records, and this class keeps the
    identity of a record, because a directory of a provider is shared between
    the connections that need it: the sharing is by record, never by the path a
    record watches.

    Attributes:
        sink: The entry point that carries the events to the owner thread.
        watch_path: The path the watch holds, the subject of every report.
        root: The directory the schedules of the connection run on: the
            watched directory, or the directory of a watched file, in its
            resolved form.
        file_path: The watched file when the watch names one, or `None`.
        keep: The filter applied to a path below the watched directory, or
            `None` when the watch has no filter and keeps every path below it.
        silent: Whether the watch reports nothing, because its filter has no
            rule. The schedule of the watched directory stays, because a watch
            with an empty filter still watches its directory, and no other
            directory is watched for a watch that reports nothing.
        handler: The handler given to the observer.
        schedules: The directories of the connection that stand on the observer,
            in their resolved form.
        abandoned: Whether the connection ended before the worker served it,
            so the worker skips it.
    """

    sink: WatchSink
    watch_path: str
    root: str = ""
    file_path: str | None = None
    keep: _Keep | None = None
    silent: bool = False
    handler: _Dispatch | None = None
    schedules: set[str] = field(default_factory=set)
    abandoned: bool = False


@dataclass(slots=True)
class _Scheduled:
    """One directory a provider has put on its observer, and who needs it.

    Attributes:
        schedule: The schedule the observer returned. The provider keeps it,
            because the observer gives back the schedule of a directory it
            already watches with those options, so two connections of one
            directory run on one emitter, and a schedule the observer cannot
            match would end the watch of the other connection.
        served: The connections the directory is watched for. The directory
            stays on the observer while this set is not empty.
    """

    schedule: ObservedWatch
    served: set[_Connection] = field(default_factory=set)


@dataclass(slots=True)
class _Command:
    """One request for the provider worker.

    Attributes:
        connection: The connection the request is about.
        done: For a release request, the `Deferred` the worker resolves once
            the connection is released.
        kind: What the worker is asked to do: `_CONNECT`, `_RELEASE`, or
            `_DIRECTORY`.
        directory: For a change of a directory, the directory the observer
            reported, in its resolved form; the empty string otherwise.
        change: For a change of a directory, `_ADDED` when a directory stands at
            that path and `_REMOVED` when a directory has left it.
    """

    connection: _Connection
    done: Deferred[None] | None = None
    kind: str = _CONNECT
    directory: str = ""
    change: str = _ADDED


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

    Each schedule of a directory makes `watchdog` run one emitter thread, so an
    observer that needs one schedule per directory runs one emitter thread for
    each watched directory. An observer for inotify serves every schedule of a
    provider from one shared descriptor, so those schedules cost one descriptor
    and one watch each. A provider that watches a large kept tree on such an
    observer therefore runs one emitter thread per watched directory, and its
    whole watch costs the process one file descriptor.

    The provider schedules by the observer it runs. An observer that needs one
    operating-system watch for each watched directory gets one schedule for the
    watched directory and one for each directory below it that the filter keeps,
    which the worker reads once when the watch starts, so a directory the filter
    does not keep is never watched; that observer reports a new directory by
    itself, so the worker then reads the new directory and schedules the kept
    directories inside it, and takes the schedules of a directory that moves
    away or is deleted off the observer again. An observer that watches a whole
    tree with one schedule gets the watched directory and its whole tree in one
    schedule, and keeps the filter as a rule over the events, because that
    observer gives the provider no directory it can leave out. A watch of a
    file, and a watch whose filter has no rule, are served by the schedule of
    one directory on either observer.

    A report names the path the watch holds, and no other path. A change of a
    file below a watched directory is a change of that directory, so the report
    names the directory. A watch of a file reports its own path, and a rename
    that replaces the file gives one report of that path. A deletion of a file
    is a change of it, and so is a move of a file out of the watched tree, which
    Linux and Windows report as a deletion. The provider follows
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
        """Create the provider; it mounts at `config.mount` when its fiber loads.

        Args:
            ctx: The context of the provider's fiber, given by the loader.
            config: The mount point, or `None` for the root of the working
                directory's drive.

        Raises:
            CordisError: If the observer this module runs is not a `watchdog`
                observer pycordis knows the watch shape of.
        """
        if not HAS_WATCHDOG:  # pragma: no cover - depends on the install
            raise ImportError(_MISSING_PACKAGE) from _IMPORT_ERROR
        mount = os.path.abspath(os.sep) if config is None else config.mount
        if mount is None:
            mount = os.path.abspath(os.sep)
        super().__init__(ctx, ProviderConfig(mount=mount))
        # The observer decides how the provider schedules a directory, so the
        # choice is made once here, before the mount sends the first watch.
        self._strategy = _select_strategy(Observer)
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
            keep,
            silent,
        )
        connection.handler = _Dispatch(connection, self._report_directory)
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
                    runner.submit(_Command(connection, done, kind=_RELEASE))
            return done

        return dispose

    def _report_directory(
        self, connection: _Connection, change: str, path: str
    ) -> None:
        """Hand one change of a directory of one connection to the worker.

        The handler of a connection calls this on the dispatch thread of the
        observer. Queuing the request is all the handler does, so the dispatch
        thread never reads a directory and never moves a schedule it dispatches
        for. The worker follows the change on its own thread.

        Args:
            connection: The connection the directory belongs to.
            change: `_ADDED` when a directory stands at `path`, `_REMOVED` when
                a directory has left `path`.
            path: The directory the observer reported.
        """
        if not self._strategy.follows(connection):
            return
        directory = os.path.realpath(path)
        with self._lock:
            runner = self._runner
            if runner is None or runner.dead:
                # No worker serves a watch, so no live connection has a directory
                # to follow: the schedules of a connection end with its release,
                # and a request of this kind is no reason to start a worker.
                return
            self._submit(
                _Command(
                    connection, kind=_DIRECTORY, directory=directory, change=change
                )
            )

    @staticmethod
    def _compile(options: WatchOptions) -> tuple[_Keep | None, bool]:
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
            runner = self._runner = _Runner(self._lock, self._detach, self._strategy)
            runner.thread.start()
        runner.submit(command)


class _Runner:
    """The worker thread and the `watchdog` observer of one provider.

    A runner serves the requests of one generation of watches. It ends once it
    has served every request and no connection is live, so a provider that
    serves no watch holds no thread and no observer. A request is served in the
    order it was queued, so the schedule of a connection always runs before the
    release of that connection.

    The runner owns the schedules of its generation, because two connections of
    one provider watch the same directories: a directory goes on the observer
    once and comes off it when the last connection that needs it has ended. A
    release that ended a schedule a live connection still needs would take that
    connection's events away without a word.
    """

    __slots__ = (
        "_commands",
        "_connections",
        "_detach",
        "_lock",
        "_scheduled",
        "_strategy",
        "dead",
        "thread",
    )

    def __init__(
        self,
        lock: threading.Lock,
        detach: Callable[["_Runner"], None],
        strategy: _Strategy,
    ) -> None:
        """Create the thread and the queue; start nothing.

        Args:
            lock: The provider lock, which makes a decision to end one step
                with the queueing of a request.
            detach: Called with the lock held when the runner ends, so the
                provider starts a new runner for a later request.
            strategy: The strategy of the observer this runner starts.
        """
        self._lock = lock
        self._detach = detach
        self._strategy = strategy
        self._commands: Queue[_Command] = Queue()
        # The connections the runner has put on its observer, and therefore the
        # reason it is still alive, and the directories the generation watches,
        # by their resolved path.
        self._connections: set[_Connection] = set()
        self._scheduled: dict[str, _Scheduled] = {}
        self.dead = False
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
        while True:
            self._drain(observer)
            with self._lock:
                if self._connections or not self._commands.empty():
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

    def _drain(self, observer: BaseObserver) -> None:
        """Serve every request queued at this moment."""
        while True:
            command = self._commands.get()
            if command.kind == _RELEASE:
                self._release(observer, command)
            elif command.kind == _DIRECTORY:
                self._strategy.follow(self, observer, command)
            else:
                self._connect(observer, command.connection)
            if self._commands.empty():
                return

    def _connect(self, observer: BaseObserver, connection: _Connection) -> None:
        """Put one connection on the observer, and report it ready.

        A watch of a file and a watch whose filter has no rule are served by one
        schedule of one directory. A watch of a file has to see a rename that
        replaces the file, whatever the filter says about the entries around it.
        A watch that reports nothing has no use for the watch of a directory it
        would have to read to find out what to report, so only the directory it
        was given stands on the observer, which is what a later watch of that
        directory with a rule of its own finds already there.

        Args:
            observer: The observer of this runner.
            connection: The connection to put on the observer.
        """
        if connection.abandoned:
            return
        plan = self._strategy.plan(connection)
        try:
            for directory, recursive in plan:
                self.watch(observer, connection, directory, recursive)
        except Exception as error:  # noqa: BLE001 - the watch reports the failure
            # The directories of the plan that ran stand on the observer, and a
            # connection that reports a failure is not live, so they come back
            # off.
            self._end(observer, connection)
            connection.sink.error(error)
            return
        self._connections.add(connection)
        connection.sink.ready()

    def _release(self, observer: BaseObserver, command: _Command) -> None:
        """End the schedules of one connection and finish its completion."""
        connection = command.connection
        connection.abandoned = True
        if connection.handler is not None:
            connection.handler.stop()
        self._end(observer, connection)
        done = command.done
        assert done is not None  # noqa: S101 - a release request carries one
        done.resolve(None)

    def _end(self, observer: BaseObserver, connection: _Connection) -> None:
        """Take one connection off every directory the provider watches.

        A directory no other connection needs comes off the observer, and the
        directories inside it come off with it. Each other connection keeps its
        watch of a directory they share, so the end of one connection never
        takes the events of another one away.
        """
        self._connections.discard(connection)
        for directory in list(connection.schedules):
            self._unschedule(observer, directory, connection)
        connection.schedules.clear()

    def serves(self, connection: _Connection) -> bool:
        """Tell whether the connection is on the observer of this runner."""
        return connection in self._connections

    def watch(
        self,
        observer: BaseObserver,
        connection: _Connection,
        directory: str,
        recursive: bool,
    ) -> None:
        """Put one directory on the observer for one connection.

        The observer gives back the schedule of a directory it already watches
        with the options it was given, which is how a directory two connections
        need keeps one emitter. The schedule the observer returned is the one
        this runner keeps, because the observer finds the emitter of a schedule
        by its path and its options: a schedule made from the path alone is not
        one the observer can match, and handing it over ends the watch of every
        connection that shares the directory.

        Args:
            observer: The observer of this runner.
            connection: The connection to watch the directory for.
            directory: The directory to watch, in its resolved form.
            recursive: Whether the schedule covers the whole tree below
                `directory`, which is what an observer that watches a tree with
                one schedule is given.
        """
        entry = self._scheduled.get(directory)
        if entry is None:
            entry = _Scheduled(
                schedule=observer.schedule(
                    connection.handler,  # type: ignore[arg-type]
                    directory,
                    recursive=recursive,
                    follow_symlink=self._strategy.follow_symlink,
                )
            )
            self._scheduled[directory] = entry
        else:
            # Another connection already has the directory on the observer, and
            # one emitter serves the directory for all of them, so this
            # connection's handler joins the schedule that stands.
            observer.add_handler_for_watch(
                connection.handler,
                entry.schedule,  # type: ignore[arg-type]
            )
        entry.served.add(connection)
        connection.schedules.add(directory)

    def _unschedule(
        self, observer: BaseObserver, directory: str, connection: _Connection
    ) -> None:
        """Take one connection off one directory.

        The directory comes off the observer when no other connection needs it.
        The directories inside it stay: each one holds its own watch and its own
        set of connections, and the connection that ends is taken off each of
        them by its own call.
        """
        connection.schedules.discard(directory)
        entry = self._scheduled.get(directory)
        if entry is None:
            return
        entry.served.discard(connection)
        if entry.served:
            # The directory stays on the observer for the other connections, so
            # only this connection's handler comes off it.
            observer.remove_handler_for_watch(
                connection.handler,
                entry.schedule,  # type: ignore[arg-type]
            )
            return
        self._drop(observer, directory)

    def stop_subtree(self, observer: BaseObserver, directory: str) -> None:
        """Take a directory that left its path off the observer, with its subtree.

        A directory that is deleted, or that moves out of the kept part of the
        tree, takes its whole subtree out of the watch with it: the operating
        system no longer names the paths below it inside the watch. This holds
        for every connection that watched it, so the directories come off
        whoever still serves them. A schedule the pass took through a symbolic
        link can stand under a different path than the one its watch came
        through, so the event of each of those directories prunes it in turn.
        """
        prefix = directory + os.sep
        stopped = [
            path
            for path in self._scheduled
            if path == directory or path.startswith(prefix)
        ]
        for path in stopped:
            self._drop(observer, path)
        for connection in self._connections:
            connection.schedules.difference_update(stopped)

    def _drop(self, observer: BaseObserver, directory: str) -> None:
        """Take one directory off the observer and forget its record."""
        entry = self._scheduled.pop(directory)
        # A schedule that will not come off stands until the observer stops,
        # which the end of the provider's last watch does. A watch that has
        # ended is not held up by that failure, and one directory that will
        # not come off is no reason to stop the serving of the others.
        try:
            observer.unschedule(entry.schedule)
        except Exception:  # noqa: BLE001 - the observer stops it in the end
            logger.error("failed to release the watch of %s", directory, exc_info=True)
