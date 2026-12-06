"""File watches on the local file system through the `watchdog` package.

Import this module to get `WatchdogProvider`, the provider that serves a mount
from the change notifications of the operating system. It needs the extra:

```sh
pip install 'pycordis2[watchdog]'
```

Only this module imports `watchdog`. Neither `pycordis` nor `pycordis.fs`
imports it, so a program that uses another provider runs without the package.
Without the extra, the import of this module still succeeds, so a documentation
build or a type check can read it: `HAS_WATCHDOG` tells whether the package is
present, and the `WatchdogProvider` constructor raises `ImportError` that names
the extra.

The provider starts no thread and reads no directory at import or at load. It
does all watching work on its own worker thread, so a watch never delays the
work of the owner thread and never reorders it.
"""

import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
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

    FileSystemEvent = object  # type: ignore[assignment,misc]
    BaseObserver = ObservedWatch = object  # type: ignore[assignment,misc]

    Observer = None  # type: ignore[assignment,misc]
    """Placeholder for the observer class."""


logger = logging.getLogger(__name__)

WORKER_NAME = "pycordis-fs-watchdog"
"""The name of the thread that schedules and releases the watches."""

_COALESCE_SECONDS = 0.05
"""The time an event counts as the same change as an earlier event of its path.

An observer reports one change of a file as several events, within a few
milliseconds: a write can give a modification and a close, and a rename that
replaces a file gives one event for each side. The worker reports the change of
one path once, so a later event of that path inside this window adds nothing.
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

_DIRECTORY_CHANGES = frozenset({"created", "deleted", "moved"})
"""The events of a directory that change what a watch covers.

An observer reports a new directory with a `created` event or with the
destination of a `moved` event, and a directory that is gone with a `deleted`
event or the source of a `moved` event, on the schedule held by the directory
that contains it. A directory that arrives brings files and directories that the
observer names with no event, and a directory that is gone takes its schedules
with it.
"""

_DIRECTORY_DEPARTURES = frozenset({"deleted", "moved"})
"""The events of a directory whose source path is a directory that left the watch.

A directory that is deleted, or that moves, is gone from its path. Its files are
gone with it when the observer reports the event, so the report names the
directory.
"""

_FILE_CHANGES = frozenset({"created", "modified", "deleted"})
"""The events of a file that report the path of the file as a change.

A file that appears, is written, or goes away is a change of the path. A `moved`
event is a change of two paths and has its own rule. An event that only opens,
closes, or changes the attributes of a file is not in the set.
"""

_ADDED = "added"
"""A directory stands at the path an observer reported."""

_REMOVED = "removed"
"""A directory has left the path an observer reported."""

_CONNECT = "connect"
"""The request that puts one connection on the observer."""

_CHANGED = "changed"
"""The request that holds one report of a change for its window."""

_RELEASE = "release"
"""The request that takes one connection off the observer."""

_DIRECTORY = "directory"
"""The request that follows one change of a directory."""

type _Keep = Callable[[str, bool], bool]
"""The filter of a watch: it takes a path below the watched directory with the
separator a filter pattern uses, and whether the path is a directory, and tells
whether the watch keeps the path."""

type _Notifier = Callable[["_Connection", str, str], None]
"""Hands one request of a handler to the worker of the provider: the connection
that reported it, `_CHANGED` for a change of a file or `_ADDED` or `_REMOVED` for
a change of a directory, and the path: the path to report for `_CHANGED`, the
directory for the others."""

type _Wait = Callable[[Queue["_Command"], float | None], "_Command"]
"""Takes the next request off the queue of the worker, and raises `Empty` when
no request arrives within the given seconds. `None` waits without a limit."""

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


def _join(entry: str, name: str) -> str:
    """Return the entry of `name` inside the directory with the entry `entry`."""
    return f"{entry}/{name}" if entry else name


def _keeps(keep: _Keep | None, entry: str, directory: bool = True) -> bool:
    """Tell whether the filter of a watch keeps a path below the watched directory.

    Args:
        keep: The filter of the watch, or `None` when the watch has no filter
            and keeps every path below the watched directory.
        entry: The path below the watched directory, as the watch reports it,
            with the separators a filter pattern uses.
        directory: Whether the path is a directory.

    Returns:
        Whether the filter keeps the path.
    """
    return keep is None or keep(entry, directory)


def _watched_tree(
    root: str,
    keep: _Keep | None,
    inside: str | None = None,
    entry: str = "",
    files: bool = False,
    links: bool = True,
) -> Iterator[tuple[str, str, bool]]:
    """Give the kept part of one tree: its directories, and on request its files.

    The pass starts at `inside`, or at `root` when the caller names no `inside`,
    and gives that directory first. The filter has no rule for the directory a
    watch starts on, so the pass gives it without a test: the caller decides
    whether the watch has a use for it. Every directory after it is one below it
    that the filter keeps, tested by the same rule that keeps an event, because
    `keep` is the filter of the watch of `root`. Every file is one that the
    filter keeps.

    The pass goes through the kept part of the tree once, and gives no directory
    twice, whatever symbolic links reach it. With `links`, it follows a symbolic
    link to a directory, which is what a recursive schedule does; without it, it
    gives no directory that a link names and nothing below one. It gives each
    directory in its resolved form, which is the path the operating system
    names. The pass visits the names of a directory in sorted order, so the path
    through which a directory is reached first, and the entry that goes with it,
    is the same on every run. A link that dangles, and a directory the pass
    cannot read, give no schedule.

    The pass gives a directory before it reads the entries of that directory,
    and the caller works on each item as the pass gives it. A caller that
    schedules each directory as the pass gives it has the directory on the
    observer before the pass lists its files, so a file that is written while the
    pass runs has an event, or is in the pass, or both.

    Args:
        root: The resolved directory the watch holds, which the filter is
            relative to.
        keep: The filter of the watch, or `None` when it has no filter.
        inside: A resolved directory below `root` whose kept part the pass
            starts from, when the directories above it are scheduled already.
        entry: The path of `inside` below the watched directory, as the watch
            reports it. The caller gives it when it gives `inside`.
        files: Whether the pass gives the kept files below the directories, as
            well as the directories.
        links: Whether the pass follows a symbolic link to a directory.

    Yields:
        One triple for each kept directory, and for each kept file when `files`
        is true: the path in its resolved form for a directory, or through the
        directory that holds it for a file; its entry, which is the path below
        the watched directory through which the pass reached it, in the form of
        a filter pattern; and whether it is a directory. `inside` or `root`
        comes first.
    """
    start = root if inside is None else inside
    yield start, entry, True
    visited = {start}
    for directory, names, filenames in os.walk(start, followlinks=links):
        names.sort()
        above = _as_entry(os.path.relpath(directory, start))
        above = entry if above == "." else _join(entry, above)
        kept: list[str] = []
        for name in names:
            path = os.path.join(directory, name)
            if not links and os.path.islink(path):
                continue
            target = os.path.realpath(path)
            below = _join(above, name)
            if target in visited or not _keeps(keep, below):
                continue
            visited.add(target)
            # Pruning the names of this directory is what keeps the pass off an
            # excluded subtree.
            kept.append(name)
            yield target, below, True
        names[:] = kept
        if files:
            for name in sorted(filenames):
                below = _join(above, name)
                if _keeps(keep, below, directory=False):
                    yield os.path.join(directory, name), below, False


# A strategy decides how the provider puts a watch on one kind of observer. The two
# kinds differ in what one schedule costs the operating system, so the provider asks
# the strategy of its observer and holds no flag about the observer.
class _Strategy(ABC):
    """How the provider schedules the directories of one kind of observer.

    A strategy has three operations: `plan` gives the schedules a connection
    needs, `follows` tells whether a change of a directory is work for the
    connection, and `follow` serves one such change on the worker. A directory
    that arrives is work on every observer, because the files that it brings
    are reported by the same walk of the tree; the strategy decides only
    whether each directory of the walk goes on the observer. A directory that
    leaves is work only for an observer that holds a schedule for each
    directory. A strategy holds no state, so the provider and every runner share
    one instance.

    Attributes:
        recursive: Whether one schedule of a watched directory covers the whole
            tree below it.
        follow_symlink: The `follow_symlink` option of a schedule. It is true
            when the observer, not the provider, walks a symbolic link.
    """

    recursive: ClassVar[bool]
    follow_symlink: ClassVar[bool]

    def plan(self, connection: "_Connection") -> list[tuple[str, str, bool]]:
        """Give the directories one connection has to schedule, and how.

        A directory on the list is scheduled on its own, and no directory the
        list leaves out is watched at all.

        Args:
            connection: The connection to make the plan for.

        Returns:
            One triple for each directory to schedule: the directory in its
            resolved form, its entry below the watched directory (empty for the
            watched directory), and whether the schedule covers the whole tree
            below it. A directory the filter does not keep is not on the list.
        """
        if connection.file_path is not None or connection.silent:
            # The directory of a watched file is watched as it is: the watch has to
            # see a rename that replaces the file, whatever the filter says about
            # the entries around it. A watch whose filter has no rule reports
            # nothing, so reading its tree to find what to watch would buy nothing.
            return [(connection.root, "", False)]
        return self._plan_tree(connection)

    @abstractmethod
    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, str, bool]]:
        """Give the schedules of a watch of a directory that reports."""

    def follows(self, connection: "_Connection", change: str) -> bool:
        """Tell whether a change of a directory is work for the connection.

        Args:
            connection: The connection that the change is reported for.
            change: `_ADDED` when a directory stands at a path, or `_REMOVED`
                when a directory has left it.
        """
        # A watch of a file is served by the schedule of the directory that holds
        # the file, and a watch that reports nothing has no report to lose, so a
        # change of a directory is no work for either. A directory that left has
        # its own report from the handler, and its schedules come off an observer
        # that holds one for each directory; the one schedule of a tree observer
        # ends by itself.
        if connection.file_path is not None or connection.silent:
            return False
        return change == _ADDED or not self.recursive

    def follow(
        self, runner: "_Runner", observer: BaseObserver, command: "_Command"
    ) -> None:
        """Follow one change of a directory on the worker thread.

        The caller gives only a change that `follows` accepts. A directory that
        has gone out of the watch comes off the observer, with the directories
        below it. A directory that stands in the watch is walked: each file
        below it that the filter keeps is reported, and on an observer that
        schedules each directory, each directory below it that the filter keeps
        goes on the observer, before the walk lists the files of that directory.
        The walk follows a symbolic link to a directory only where the provider,
        not the observer, walks links, so it reports no file that the observer
        does not watch. The observer dispatches the events it queued before the
        end of a connection. A connection that has ended holds no schedule, so
        the entry of a directory below it is `None` and its files have no
        report.

        Args:
            runner: The runner that serves the request.
            observer: The observer of the runner.
            command: The request, with the connection and the directory.
        """
        connection = command.connection
        directory = command.path
        if command.change == _REMOVED:
            runner.stop_subtree(observer, directory)
            return
        if not os.path.isdir(directory):
            # The directory is gone again, so there is nothing to walk. The
            # event of its deletion came before this one or follows it, and that
            # event has nothing to take off the observer or takes it off.
            return
        entry = connection.entry_of(directory)
        if entry is None:
            # The directory is outside the watch: no schedule of the connection
            # stands at it or above it.
            return
        if directory != connection.root and _keeps(connection.keep, entry):
            # The directory came to stand where it does as a whole, with the
            # entries it holds, and the observer names no event for them.
            arrived: list[str] = []
            for path, below, is_directory in _watched_tree(
                connection.root,
                connection.keep,
                inside=directory,
                entry=entry,
                files=True,
                links=not self.follow_symlink,
            ):
                if not is_directory:
                    arrived.append(below)
                elif not self.recursive:
                    runner.watch(observer, connection, path, below, self.recursive)
            runner.report(connection, arrived)


class _TreeStrategy(_Strategy):
    """The strategy of an observer that watches a whole tree with one schedule.

    The schedule of the watched directory covers the tree, so the filter stays a
    rule over the events: the observer gives the provider no directory that it
    can leave out. A new directory is covered already, and the stream of events
    of a directory that is gone ends by itself, so the provider schedules no
    directory and takes none off.
    """

    recursive = True
    follow_symlink = True

    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, str, bool]]:
        return [(connection.root, "", True)]


class _DirectoryStrategy(_Strategy):
    """The strategy of an observer that needs one operating-system watch for each
    watched directory.

    The provider has no reason to watch a directory that the filter does not
    keep, so it reads the tree once, schedules the kept directories one by one,
    and follows the events of directories to keep the schedules to the filter.
    """

    recursive = False
    follow_symlink = False

    def _plan_tree(self, connection: "_Connection") -> list[tuple[str, str, bool]]:
        return [
            (directory, entry, self.recursive)
            for directory, entry, _is_directory in _watched_tree(
                connection.root, connection.keep
            )
        ]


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


def _wait_for_command(commands: Queue["_Command"], timeout: float | None) -> "_Command":
    """Wait for the next request of the worker, for at most `timeout` seconds."""
    return commands.get(timeout=timeout)


class _ReportWindow:
    """The rule that gives one report for the events of one path in a window.

    The first event of a path on a connection opens a window of
    `_COALESCE_SECONDS`, and the report is due when the window ends. An event of
    the same path inside the window adds nothing: a listener reads the current
    content, so it loses nothing, and the provider promises at least one report
    of a change, not one report for each event. An event after the window opens
    the next one. The window of one path never holds back another path, and a
    connection never holds back another connection. The worker thread is the
    only caller, so the window holds no lock. The caller gives the time, so the
    rule holds no clock.
    """

    __slots__ = ("_due", "_seconds")

    def __init__(self, seconds: float) -> None:
        """Create a window rule with no report pending.

        Args:
            seconds: The length of one window.
        """
        self._seconds = seconds
        self._due: dict[tuple[_Connection, str], float] = {}

    def request(self, connection: "_Connection", path: str, at: float) -> None:
        """Count an event of `path` at `at`, and open its window if none is open."""
        self._due.setdefault((connection, path), at + self._seconds)

    def release(self, connection: "_Connection") -> None:
        """Drop the pending reports of a connection that has ended."""
        for key in [key for key in self._due if key[0] is connection]:
            del self._due[key]

    def take_due(self, now: float) -> list[tuple["_Connection", str]]:
        """Remove and return the reports whose window has ended by `now`.

        Returns:
            One pair of a connection and a path for each report that is due.
        """
        due = [key for key, at in self._due.items() if at <= now]
        for key in due:
            del self._due[key]
        return due

    def wait_for(self, now: float) -> float | None:
        """Give the seconds until the next report is due, or `None` if none waits."""
        if not self._due:
            return None
        return max(0.0, min(self._due.values()) - now)


class _Dispatch(FileSystemEventHandler):
    """The handler that turns the events of one connection into changes.

    `watchdog` calls this handler on the dispatch thread of the observer, once
    for each directory the connection has scheduled. The handler tells which
    events are changes of a file that the watch holds, and hands each such
    change, and each change of a directory, to the worker of the provider. The
    handler runs no listener, reads no directory, moves no schedule, and holds
    no report: a listener runs only on the owner thread of the context, and the
    worker is the one thread that reads directories, moves schedules, and times
    reports. A directory that arrives has files that the observer names with no
    event, so the worker walks it and reports each file that the filter keeps.

    Every report names the changed file, in the form of the watch path: a watch
    of a directory reports the watch path with the path of the file below it,
    and a watch of a file reports the watch path. A directory that leaves the
    watch is the one change of a directory that reports: its report names the
    directory, because its files are gone when the observer reports the event,
    and a listener reads it as a change of each path at or below the directory.
    No other event of a directory reports a change of its own. The filter
    decides which events reach the watch: a change of a path the filter does not
    keep, or of a path below a directory the filter does not keep, adds nothing,
    because `compile_filter` keeps a path only when it keeps each directory
    above it.
    The filter is never applied to the watched path itself, so an empty filter,
    which has rules for no path at all, reports nothing and leaves the
    operating-system watch scheduled: a watch that gets no rule reports no
    change.
    """

    __slots__ = ("_connection", "_notify")

    def __init__(self, connection: "_Connection", notify: _Notifier) -> None:
        """Create the handler of one connection.

        Args:
            connection: The record of the connection: the path the watch holds,
                the resolved directory its schedules run on, the watched file
                when the watch names one, the filter of the watch, and whether
                the watch reports nothing.
            notify: Called with the connection and one request, to hand the
                request to the worker of the provider.
        """
        self._connection = connection
        self._notify = notify

    def dispatch(self, event: FileSystemEvent) -> None:
        """Report the change that one event of the observer stands for, if any.

        The rules, by the kind of event:

        - **A file event.** A modification, a creation, or a deletion of a file
          that the watch holds reports the path of the file. A move reports
          each side that the watch holds: the source for the file that went
          away, and the destination for the file that took its place. A
          creation is a change because a file that appears has content that no
          listener has read, and not every platform labels the first write of
          a new file as a modification. A file that moves in from outside the
          watch is a creation. A file that moves out is a deletion on an
          observer that reports no destination for it.
        - **A directory that leaves.** A deletion of a directory, or the source
          of its move, reports one change that names the directory, when the
          filter keeps the directory. An observer cannot tell a deletion from a
          move out of the tree, so a deleted directory reports its path in
          addition to the files that its deletion removed.
        - **A directory that arrives.** A creation of a directory, or the
          destination of its move, reports no change here. The observer names
          no event for the files of the directory, so the worker walks the
          directory and reports each file that the filter keeps.
        - **Every other event.** An event that only opens, closes, or changes
          the attributes of a file reports no change, and neither does any
          other event of a directory. A synthetic event reports no change:
          `watchdog` makes it from its own read of a directory, not from a
          notification of the operating system, and the walk of an arriving
          directory reports those files.

        An event of a directory that arrives or leaves also changes which
        directories the watch covers, and the worker follows that change.

        Args:
            event: The event that `watchdog` reported.
        """
        connection = self._connection
        if connection.silent or event.is_synthetic:
            return
        kind = event.event_type
        if event.is_directory:
            if kind in _DIRECTORY_DEPARTURES:
                self._report(_as_text(event.src_path), directory=True)
            if kind in _DIRECTORY_CHANGES:
                self._hand_off_directory(kind, event)
            return
        if kind == "moved":
            self._report(_as_text(event.src_path))
            self._report(_as_text(event.dest_path))
        elif kind in _FILE_CHANGES:
            self._report(_as_text(event.src_path))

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
        else:
            if source:
                self._notify(self._connection, _REMOVED, source)
            destination = _as_text(event.dest_path)
            if destination:
                self._notify(self._connection, _ADDED, destination)

    def _report(self, path: str, directory: bool = False) -> None:
        """Hand the report of a change of the file or directory at `path` to the worker.

        Nothing is handed over when the watch does not hold the path: a file of
        another entry of the directory of a watched file, a path outside the
        watch, or a path that the filter does not keep. A watch of a file
        reports no directory.

        Args:
            path: The path the observer named, in its resolved form. An empty
                path is the side of a move that the observer could not name.
            directory: Whether the path is a directory that left the watch. The
                filter keeps a directory by its rule for directories.
        """
        connection = self._connection
        if not path:
            return
        if connection.file_path is not None:
            # A change of the watched file is a change of the watched path, and
            # no filter applies to it. Other events name another entry of the
            # directory that holds the watched file, so they change nothing.
            if not directory and path == connection.file_path:
                self._notify(connection, _CHANGED, connection.watch_path)
            return
        entry = connection.entry_of(path)
        if entry is None or not _keeps(connection.keep, entry, directory):
            return
        self._notify(connection, _CHANGED, connection.report_path(entry))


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
        watch_path: The path the watch holds, in the form the caller gave it,
            which goes through a symbolic link when the caller's path does. A
            report names a file by this path and the entry of the file.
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
            in their resolved form, each with its entry: the path below the
            watched directory through which the watch reached it, in the form of
            a filter pattern. The worker writes a directory here before it goes
            on the observer, and the handler reads it on the dispatch thread to
            name the files below the directory.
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
    schedules: dict[str, str] = field(default_factory=dict)
    abandoned: bool = False

    def entry_of(self, path: str) -> str | None:
        """Give the entry of the file or directory at `path`, or `None` when the
        watch has no schedule above it.

        The entry is the path below the watched directory, in the form of a
        filter pattern, through the path by which the watch reached the
        directory that holds `path`. A directory that a symbolic link leads to
        has the entry of the link, so a file inside its target has an entry
        below the link.

        Args:
            path: The path of a file or directory, in the resolved form an
                observer names.
        """
        names = [os.path.basename(path)]
        directory = os.path.dirname(path)
        while True:
            above = self.schedules.get(directory)
            if above is not None:
                return _join(above, "/".join(reversed(names)))
            parent = os.path.dirname(directory)
            if parent == directory:
                return None
            names.append(os.path.basename(directory))
            directory = parent

    def report_path(self, entry: str) -> str:
        """Give the path that a report names for the file with the entry `entry`."""
        return os.path.join(self.watch_path, *entry.split("/"))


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
        kind: What the worker is asked to do: `_CONNECT`, `_RELEASE`,
            `_DIRECTORY`, or `_CHANGED`.
        path: For a change of a file, the path that the report names. For a
            change of a directory, the directory the observer reported, in its
            resolved form. The empty string otherwise.
        change: For a change of a directory, `_ADDED` when a directory stands at
            that path and `_REMOVED` when a directory has left it.
        at: For a change of a file, the time of the event on the clock of the
            provider.
    """

    connection: _Connection
    done: Deferred[None] | None = None
    kind: str = _CONNECT
    path: str = ""
    change: str = _ADDED
    at: float = 0.0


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
    worker schedules and releases the watches, and it reports `ready` when the
    schedule of a watch returns, so starting or ending a watch never waits for
    the file system on the owner thread. The worker also holds each report for a
    short window, so several events of one change give one `change`. When the
    last watch ends, the worker stops the observer and ends, so a provider with
    no watch holds no thread. The provider starts no other thread of its own.

    The observer adds emitter threads: an observer that needs one watch for each
    directory (`inotify`, `kqueue`, polling) runs one emitter thread for each
    watched directory. A directory that the filter does not keep is not watched
    on such an observer. The provider reads the tree once, shares the watch of a
    directory between the watches that need it, puts a kept directory that is
    made or moved in later on the observer, and takes a directory off when it
    moves out or is removed. On macOS and Windows one recursive watch covers the
    tree, and the filter applies to its events, so a directory that the filter
    does not keep still costs the observer a scan.

    A report names the file that changed. A watch of a directory reports the
    path of the changed file below it, written with the watch path as its
    prefix, and a watch of a file reports its own path. A file that appears is
    a change of it, whether it is made at the path or moved there from outside
    the watch, and so is a modification of a file. A change of only the
    attributes of a file (its mode or its times) is not a change. A rename gives
    one report for each side that the watch holds, so a rename that replaces a
    file reports the path of that file. A deletion of a file is a change of it,
    and so is a move of a file out of the watched tree, which Linux and Windows
    report as a deletion.

    A directory that leaves the watch, by a deletion, a move out of the watched
    tree, or a rename inside it, is one change that names the directory, and a
    listener reads it as a change of each path at or below the directory. The
    files of the directory are gone when the observer reports the event, so the
    provider cannot name them. The provider reports the directory when the
    filter keeps it, so a directory that the filter keeps but that holds no kept
    file also reports its path (the filter `["*.py"]` keeps the directory `sub`,
    because a later pattern can lead below it). The observer cannot tell a
    deletion from a move out of the tree, so a directory that is deleted with
    its files reports its own path in addition to each file. A removed empty
    directory reports its path too. On Windows the event of a removed path has
    no type, so the filter tests the removed directory as a file. A directory
    that only changes, and a watched directory that is itself deleted or moved,
    report nothing.

    A directory that arrives, by a creation, a move in from outside the watch,
    or a rename inside it, reports each file below it that the filter keeps. The
    observer names the directory and not its files, so the provider reads the
    directory and reports the files that it finds, on every observer. It reads
    only the kept part of the tree. A new directory with no kept file reports
    nothing. On an observer that needs one watch for each directory, the same
    read puts each kept directory on the observer before it lists the files of
    that directory, so a file that is written in a new directory before its
    watch stands is reported too. A tree that arrives directory by directory, as
    an archive is extracted, starts one read for each directory that the
    observer names, so the provider can read a subtree more than once and report
    a file more than once. A report of a file that the read names, and a report
    of an event of that file in the same short window, are one report.

    A watch path that goes through a symbolic link reports paths through the
    same link. On an observer that needs one watch for each directory, a
    symbolic link to a directory is followed, and a change of a file inside its
    target reports the path through the link. The provider reads the names of a
    directory in sorted order, so a directory that two paths reach reports
    through the path that comes first. A watched file that a symbolic link to a
    directory replaces reports its removal, and such an observer then reports
    no change inside that directory. An observer that watches a whole tree
    reports what the operating system reports for that tree, and the provider
    follows no link for it: a directory that arrives reports no file below a
    symbolic link that it holds, and a change inside a link target outside the
    tree reports nothing.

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
    """

    # The clock times the events, and the wait blocks the worker until the next
    # request or the next due report. A subclass replaces them to control time.
    _clock: ClassVar[Callable[[], float]] = staticmethod(time.monotonic)
    _wait: ClassVar[_Wait] = staticmethod(_wait_for_command)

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
        mount = None if config is None else config.mount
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
        connection.handler = _Dispatch(connection, self._notify)
        with self._lock:
            self._submit(_Command(connection))

        def dispose() -> Deferred[None]:
            done: Deferred[None] = Deferred()
            with self._lock:
                connection.abandoned = True
                runner = self._runner
                if runner is None:
                    # The connection ended before a worker served it, or the
                    # worker that served it has ended, so no schedule is left
                    # to release.
                    done.resolve(None)
                else:
                    runner.submit(_Command(connection, done, kind=_RELEASE))
            return done

        return dispose

    def _notify(self, connection: _Connection, kind: str, path: str) -> None:
        """Hand one request of a handler to the worker.

        The handler of a connection calls this on the dispatch thread of the
        observer. Queuing the request is all the handler does, so the dispatch
        thread never reads a directory, never moves a schedule it dispatches
        for, and never holds a report. The worker serves the request on its own
        thread.

        Args:
            connection: The connection the request belongs to.
            kind: `_CHANGED` for a change of a file, `_ADDED` when a directory
                stands at `path`, or `_REMOVED` when a directory has left
                `path`.
            path: The path to report for `_CHANGED`; the directory the observer
                reported for the others.
        """
        if kind == _CHANGED:
            command = _Command(connection, kind=_CHANGED, path=path, at=self._clock())
        elif self._strategy.follows(connection, kind):
            command = _Command(
                connection,
                kind=_DIRECTORY,
                path=os.path.realpath(path),
                change=kind,
            )
        else:
            return
        with self._lock:
            runner = self._runner
            if runner is None:
                # No worker serves a watch, so no live connection has a request:
                # the schedules and the reports of a connection end with its
                # release, and a request of this kind is no reason to start a
                # worker.
                return
            self._submit(command)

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

    def _detach(self) -> None:
        """Forget the runner, which has ended. The caller holds the lock.

        A runner decides to end and calls this in one locked step, and `_submit`
        starts a runner only when none is current, so the runner that ends is the
        current one, and the current runner is always live.
        """
        self._runner = None

    def _submit(self, command: _Command) -> None:
        """Queue one request, starting a worker when none serves one.

        The provider lock makes the check of the current runner and the write
        to its queue one step with the worker's decision to end, so a request
        the current runner will not read starts a new runner.
        """
        runner = self._runner
        if runner is None:
            runner = self._runner = _Runner(
                self._lock, self._detach, self._strategy, self._clock, self._wait
            )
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
        "_clock",
        "_commands",
        "_connections",
        "_detach",
        "_lock",
        "_scheduled",
        "_strategy",
        "_wait",
        "_window",
        "thread",
    )

    def __init__(
        self,
        lock: threading.Lock,
        detach: Callable[[], None],
        strategy: _Strategy,
        clock: Callable[[], float],
        wait: _Wait,
    ) -> None:
        """Create the thread and the queue; start nothing.

        Args:
            lock: The provider lock, which makes a decision to end one step
                with the queueing of a request.
            detach: Called with the lock held when the runner ends, so the
                provider starts a new runner for a later request.
            strategy: The strategy of the observer this runner starts.
            clock: Gives the time that the report windows count in.
            wait: Takes the next request off the queue, within a time limit.
        """
        self._lock = lock
        self._detach = detach
        self._strategy = strategy
        self._clock = clock
        self._wait = wait
        self._window = _ReportWindow(_COALESCE_SECONDS)
        self._commands: Queue[_Command] = Queue()
        # The connections the runner has put on its observer, and therefore the
        # reason it is still alive, and the directories the generation watches,
        # by their resolved path.
        self._connections: set[_Connection] = set()
        self._scheduled: dict[str, _Scheduled] = {}
        self.thread = threading.Thread(target=self._work, name=WORKER_NAME, daemon=True)

    def submit(self, command: _Command) -> None:
        """Queue one request. The provider holds its lock."""
        self._commands.put(command)

    def _work(self) -> None:
        """Serve the requests and the due reports until no connection is live."""
        try:
            observer: BaseObserver = Observer()
            observer.start()
        except Exception as error:  # noqa: BLE001 - every queued watch reports it
            self._fail(error)
            return
        while True:
            self._serve_until_idle(observer)
            with self._lock:
                if self._connections or not self._commands.empty():
                    continue
                # Detach inside the same step that finds the queue empty, so a
                # later request starts a new runner instead of joining one that
                # has ended, and no request is left in a queue nobody reads.
                self._detach()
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
            self._detach()
        while not self._commands.empty():
            command = self._commands.get_nowait()
            if command.done is not None:
                command.done.resolve(None)
            elif not command.connection.abandoned:
                command.connection.sink.error(error)

    def _serve_until_idle(self, observer: BaseObserver) -> None:
        """Serve requests and due reports until nothing is queued, pending, or live.

        While a connection is live the worker waits for its next request, and
        while a report is pending it waits no longer than the report is due, so
        the worker ends only when it has nothing left to report.
        """
        while True:
            # The clock is read before the queue is, so a request that was queued
            # before this time is in the queue when it is checked.
            now = self._clock()
            if self._commands.empty():
                self._fire(now)
                timeout = self._window.wait_for(now)
                if timeout is None and not self._connections and self._commands.empty():
                    return
            else:
                # A queued request comes before the time: an event inside an open
                # window has to find the window, also when the worker is late.
                timeout = 0.0
            try:
                command = self._wait(self._commands, timeout)
            except Empty:
                continue
            self._serve(observer, command)

    def _serve(self, observer: BaseObserver, command: _Command) -> None:
        """Serve one request."""
        if command.kind == _CHANGED:
            # The reports due before this event are sent first, so an event after
            # the window of an earlier one opens a window of its own.
            self._fire(command.at)
            # The observer can dispatch a change of a connection after the
            # release of that connection has been served.
            if self.serves(command.connection):
                self._window.request(command.connection, command.path, command.at)
        elif command.kind == _RELEASE:
            self._release(observer, command)
        elif command.kind == _DIRECTORY:
            self._strategy.follow(self, observer, command)
        else:
            self._connect(observer, command.connection)

    def report(self, connection: _Connection, entries: list[str]) -> None:
        """Hold one report for each file that a walk found, as for an event.

        The walk names a file that an event can name too, so the report goes
        through the same window and gives one report for both.

        Args:
            connection: The connection that holds the files.
            entries: The entry of each file, below the watched directory.
        """
        if not entries:
            return
        now = self._clock()
        # The reports due before the walk are sent first, so a file that the walk
        # names after the window of an earlier event opens a window of its own.
        self._fire(now)
        for entry in entries:
            self._window.request(connection, connection.report_path(entry), now)

    def _fire(self, now: float) -> None:
        """Carry each report that is due at `now` to the owner thread."""
        for connection, path in self._window.take_due(now):
            try:
                connection.sink.change(path)
            except Exception:  # noqa: BLE001 - one failed report ends no other watch
                logger.error("failed to report a change of %s", path, exc_info=True)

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
            for directory, entry, recursive in plan:
                self.watch(observer, connection, directory, entry, recursive)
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
        self._end(observer, connection)
        done = command.done
        assert done is not None  # noqa: S101 - a release request carries one
        done.resolve(None)

    def _end(self, observer: BaseObserver, connection: _Connection) -> None:
        """Take one connection off every directory the provider watches.

        A directory no other connection needs comes off the observer, and the
        directories inside it come off with it. Each other connection keeps its
        watch of a directory they share, so the end of one connection never
        takes the events of another one away. A report of the connection that
        is still pending is dropped.
        """
        self._connections.discard(connection)
        self._window.release(connection)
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
        entry: str,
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
            entry: The path of `directory` below the watched directory, through
                which the watch reached it. The first entry that a connection
                records for a directory stays, so one directory has one path.
            recursive: Whether the schedule covers the whole tree below
                `directory`, which is what an observer that watches a tree with
                one schedule is given.
        """
        # The entry stands before the directory goes on the observer, so the
        # handler can name the files of the first event that the observer sends.
        connection.schedules.setdefault(directory, entry)
        scheduled = self._scheduled.get(directory)
        if scheduled is None:
            scheduled = _Scheduled(
                schedule=observer.schedule(
                    connection.handler,  # type: ignore[arg-type]
                    directory,
                    recursive=recursive,
                    follow_symlink=self._strategy.follow_symlink,
                )
            )
            self._scheduled[directory] = scheduled
        else:
            # Another connection already has the directory on the observer, and
            # one emitter serves the directory for all of them, so this
            # connection's handler joins the schedule that stands.
            observer.add_handler_for_watch(
                connection.handler,
                scheduled.schedule,  # type: ignore[arg-type]
            )
        scheduled.served.add(connection)

    def _unschedule(
        self, observer: BaseObserver, directory: str, connection: _Connection
    ) -> None:
        """Take one connection off one directory.

        The directory comes off the observer when no other connection needs it.
        The directories inside it stay: each one holds its own watch and its own
        set of connections, and the connection that ends is taken off each of
        them by its own call.
        """
        connection.schedules.pop(directory, None)
        scheduled = self._scheduled.get(directory)
        if scheduled is None:
            return
        scheduled.served.discard(connection)
        if scheduled.served:
            # The directory stays on the observer for the other connections, so
            # only this connection's handler comes off it.
            observer.remove_handler_for_watch(
                connection.handler,
                scheduled.schedule,  # type: ignore[arg-type]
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
            for path in stopped:
                connection.schedules.pop(path, None)

    def _drop(self, observer: BaseObserver, directory: str) -> None:
        """Take one directory off the observer and forget its record."""
        scheduled = self._scheduled.pop(directory)
        # A schedule that will not come off stands until the observer stops,
        # which the end of the provider's last watch does. A watch that has
        # ended is not held up by that failure, and one directory that will
        # not come off is no reason to stop the serving of the others.
        try:
            observer.unschedule(scheduled.schedule)
        except Exception:  # noqa: BLE001 - the observer stops it in the end
            logger.error("failed to release the watch of %s", directory, exc_info=True)
