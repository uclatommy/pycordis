"""Tests of the reports of `WatchdogProvider` that need no operating system.

The tests give the provider an observer that watches nothing, send it synthetic
`watchdog` events through the handler of a watch, and drive the worker thread
with a clock that the test sets. A test states which events report and when the
report is due, so no test waits for an operating system or sleeps, and a test can
prove that no report follows.
"""

import os
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from queue import Empty, Queue
from typing import cast

import pytest

pytest.importorskip("watchdog")

from watchdog.events import (  # noqa: E402
    DirCreatedEvent,
    DirDeletedEvent,
    DirModifiedEvent,
    DirMovedEvent,
    FileAttribEvent,
    FileClosedEvent,
    FileClosedNoWriteEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
    FileOpenedEvent,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers.api import ObservedWatch  # noqa: E402
from watchdog.observers.polling import PollingObserver  # noqa: E402

from pycordis import Context, Deferred, ImmediateScheduler  # noqa: E402
from pycordis.fs import WatchFilter, WatchOptions, WatchSink  # noqa: E402
from pycordis.fs import watchdog as watchdog_module  # noqa: E402
from pycordis.fs.watchdog import (  # noqa: E402
    WORKER_NAME,
    WatchdogConfig,
    WatchdogProvider,
)

JOIN_TIMEOUT_S = 5
"""The most that a test waits for the worker thread."""

WINDOW = watchdog_module._COALESCE_SECONDS  # noqa: SLF001 - the rule under test
"""The length of one coalescing window, in seconds."""

_POLL_S = 0.005
"""How long the clock-driven wait blocks on the queue before it looks at the clock."""


class _ManualTime:
    """The clock and the wait of the worker thread, under the control of a test.

    The test sets `now`. The wait gives the worker the next request, and sends
    the worker round its loop again when `now` moved, so the worker reads the new
    time and sends the reports that are due. `settle` returns when the worker has
    read the current `now`, has sent what is due, and waits with an empty queue.
    """

    def __init__(self) -> None:
        self.now = 0.0
        self._read = 0.0
        self._parked: float | None = None
        self._commands: Queue[object] | None = None
        self._changed = threading.Condition()
        self._tick = threading.Event()  # never set: a timed wait between looks

    def clock(self) -> float:
        """Give the time; the worker thread notes the time that it read."""
        if threading.current_thread().name == WORKER_NAME:
            self._read = self.now
            return self._read
        return self.now

    def wait(self, commands: Queue, timeout: float | None) -> object:
        """Give the worker the next request, or raise `Empty` when time moved."""
        self._commands = commands
        while True:
            # The queue is read and `_parked` is set in one step, so a request that
            # is taken off the queue is never seen as served while it runs.
            with self._changed:
                try:
                    command = commands.get_nowait()
                    self._parked = None
                    return command
                except Empty:
                    self._parked = self._read
                    self._changed.notify_all()
            if self._read != self.now:
                raise Empty
            self._tick.wait(_POLL_S)

    def settle(self) -> None:
        """Wait until the worker has served every request at the current time."""
        with self._changed:
            served = self._changed.wait_for(
                lambda: (
                    self._commands is not None
                    and self._parked == self.now
                    and self._commands.empty()
                ),
                JOIN_TIMEOUT_S,
            )
        assert served, "the worker did not serve the requests"


class _Sink:
    """A sink that records what the provider reports to it."""

    def __init__(self) -> None:
        self.changes: list[str] = []
        self.errors: list[BaseException] = []
        self.ready_event = threading.Event()

    def change(self, path: str) -> None:
        self.changes.append(path)

    def ready(self) -> None:
        self.ready_event.set()

    def error(self, exc: BaseException) -> None:
        self.errors.append(exc)


def _inert_observer(handlers: list[FileSystemEventHandler]) -> type:
    """Give an observer class that watches nothing and keeps the handlers it gets."""

    class _Inert(PollingObserver):
        def __init__(self) -> None:
            """Start no thread: the tests send the events themselves."""

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def join(self, timeout: float | None = None) -> None:
            pass

        def schedule(
            self,
            event_handler: FileSystemEventHandler,
            path: str,
            *,
            recursive: bool = False,
            follow_symlink: bool = False,
        ) -> ObservedWatch:
            handlers.append(event_handler)
            return ObservedWatch(
                path, recursive=recursive, follow_symlink=follow_symlink
            )

        def unschedule(self, watch: ObservedWatch) -> None:
            pass

        def add_handler_for_watch(
            self, event_handler: FileSystemEventHandler, watch: ObservedWatch
        ) -> None:
            handlers.append(event_handler)

        def remove_handler_for_watch(
            self, event_handler: FileSystemEventHandler, watch: ObservedWatch
        ) -> None:
            pass

    return _Inert


class _Rig:
    """One provider on an inert observer, and the clock that drives its worker."""

    def __init__(self, directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = os.path.realpath(directory)
        self.time = _ManualTime()
        self._handlers: list[FileSystemEventHandler] = []
        self._ends: list[Callable[[], Deferred[None] | None]] = []
        monkeypatch.setattr(
            watchdog_module, "Observer", _inert_observer(self._handlers)
        )
        manual = self.time

        class _Provider(WatchdogProvider):
            _clock = staticmethod(manual.clock)
            _wait = staticmethod(manual.wait)

        self.provider = _Provider(
            Context(ImmediateScheduler()), WatchdogConfig(mount=self.dir)
        )

    def watch(
        self, path: str, filter: WatchFilter | None = None
    ) -> tuple[_Sink, FileSystemEventHandler, Callable[[], Deferred[None] | None]]:
        """Start one watch, and give its sink, its handler, and its end."""
        sink = _Sink()
        end = self.provider.watch(
            cast(WatchSink, sink), path, WatchOptions(filter=filter)
        )
        assert sink.ready_event.wait(JOIN_TIMEOUT_S)
        self._ends.append(end)
        return sink, self._handlers[-1], end

    def path(self, relative: str) -> str:
        """Give the absolute path of an entry below the watched directory."""
        return os.path.normpath(os.path.join(self.dir, relative))

    def advance(self, now: float) -> None:
        """Set the time, and wait until the worker has served it."""
        self.time.now = now
        self.time.settle()

    def finish(self, end: Callable[[], Deferred[None] | None]) -> None:
        """End one watch, and wait until the worker has released it."""
        released = threading.Event()
        done = end()
        assert isinstance(done, Deferred)
        done.add_done_callback(lambda _: released.set())
        assert released.wait(JOIN_TIMEOUT_S)

    def close(self) -> None:
        """End every watch and the worker thread."""
        for end in self._ends:
            self.finish(end)
        for thread in threading.enumerate():
            if thread.name == WORKER_NAME:
                thread.join(JOIN_TIMEOUT_S)
                assert not thread.is_alive()


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rig]:
    rig = _Rig(tmp_path, monkeypatch)
    yield rig
    rig.close()


def test_the_end_of_a_watch_removes_its_pending_report(rig: _Rig) -> None:
    ended, ended_handler, end = rig.watch(rig.dir)
    kept, _, _ = rig.watch(rig.dir)  # keeps the worker alive

    ended_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    ended_handler.dispatch(FileModifiedEvent(rig.path("b.txt")))
    rig.advance(WINDOW * 0.5)
    rig.finish(end)
    rig.advance(WINDOW * 10)
    # An event that the observer still dispatches after the end opens no window.
    ended_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 20)

    assert ended.changes == []
    assert kept.changes == []


def test_a_failed_report_is_logged_and_does_not_stop_the_other_reports(
    rig: _Rig, caplog: pytest.LogCaptureFixture
) -> None:
    failing, failing_handler, _ = rig.watch(rig.dir)
    working, working_handler, _ = rig.watch(rig.dir)

    def refuse(path: str) -> None:
        raise RuntimeError("scheduler closed")

    failing.change = refuse  # type: ignore[method-assign]
    failing_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    working_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    with caplog.at_level("ERROR", logger=watchdog_module.__name__):
        rig.advance(WINDOW * 10)

    assert len(working.changes) == 1
    assert "failed to report a change" in caplog.text


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::keeps no entry with an empty `filter`"
)
def test_an_empty_filter_reports_no_change(rig: _Rig) -> None:
    """An empty filter has no rule, so no change of the watch reports."""
    directory, directory_handler, _ = rig.watch(rig.dir, filter=[])
    file, file_handler, _ = rig.watch(rig.path("a.txt"), filter=[])

    directory_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    directory_handler.dispatch(DirDeletedEvent(rig.path("pkg")))
    file_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 10)

    assert directory.changes == []
    assert file.changes == []


@pytest.mark.parametrize(
    "event",
    [
        lambda rig: FileModifiedEvent(os.fsencode(rig.path("a.txt"))),
        lambda rig: FileMovedEvent("", rig.path("a.txt")),
        lambda rig: FileMovedEvent(rig.path("a.txt"), ""),
    ],
    ids=["bytes-path", "unnamed-source", "unnamed-destination"],
)
def test_an_event_reports_the_paths_it_names(
    rig: _Rig, event: Callable[[_Rig], FileSystemEvent]
) -> None:
    """An observer can name a path as bytes. It names the side of a move that it
    could not pair with an empty path, which reports nothing."""
    sink, handler, _ = rig.watch(rig.dir)

    handler.dispatch(event(rig))
    rig.advance(WINDOW * 10)

    assert sink.changes == [rig.path("a.txt")]


def test_a_schedule_that_does_not_come_off_is_logged(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory whose schedule the observer refuses to remove is logged, and the
    watch ends all the same."""
    for name in ("ended", "kept"):
        Path(rig.path(name)).mkdir()
    _, _, end = rig.watch(rig.path("ended"))
    rig.watch(rig.path("kept"))  # keeps the observer running

    def refuse(self: object, watch: ObservedWatch) -> None:
        raise RuntimeError("busy")

    monkeypatch.setattr(watchdog_module.Observer, "unschedule", refuse)
    with caplog.at_level("ERROR", logger=watchdog_module.__name__):
        rig.finish(end)

    assert f"failed to release the watch of {rig.path('ended')}" in caplog.text


@pytest.mark.divergence("fs-watchdog")
@pytest.mark.parametrize(
    ("event", "watched", "filter", "leaves"),
    [
        (lambda rig: DirDeletedEvent(rig.path("pkg")), "dir", None, True),
        (lambda rig: DirMovedEvent(rig.path("pkg"), ""), "dir", None, True),
        (
            lambda rig: DirMovedEvent(rig.path("pkg"), rig.path("renamed")),
            "dir",
            None,
            True,
        ),
        (lambda rig: DirDeletedEvent(rig.path("pkg")), "dir", ["*.py"], True),
        (lambda rig: DirDeletedEvent(rig.path("pkg")), "dir", ["other/**"], False),
        (lambda rig: DirDeletedEvent(rig.path("pkg")), "file", None, False),
    ],
    ids=[
        "deleted",
        "moved-to-an-unnamed-destination",
        "moved-inside-the-watch",
        "kept-with-no-kept-file",
        "kept-out",
        "watch-of-a-file",
    ],
)
def test_a_directory_that_leaves_the_tree_is_one_change_and_comes_off_the_observer(
    rig: _Rig,
    monkeypatch: pytest.MonkeyPatch,
    event: Callable[[_Rig], FileSystemEvent],
    watched: str,
    filter: WatchFilter | None,
    leaves: bool,
) -> None:
    """A directory that leaves reports its own path once, when the filter keeps it
    as a directory, and its schedules come off the observer. The files of the
    directory are gone when the event arrives, so the report names the directory.
    A directory that the filter does not keep, and any directory of the watch of
    a file, report nothing and take nothing off."""
    Path(rig.path("pkg")).mkdir()
    sink, handler, _ = rig.watch(
        rig.dir if watched == "dir" else rig.path("a.txt"), filter=filter
    )
    released: list[str] = []

    def record(self: object, watch: ObservedWatch) -> None:
        released.append(watch.path)

    monkeypatch.setattr(watchdog_module.Observer, "unschedule", record)
    handler.dispatch(event(rig))
    rig.advance(WINDOW * 10)

    assert sink.changes == ([rig.path("pkg")] if leaves else [])
    assert released == ([rig.path("pkg")] if leaves else [])


@pytest.mark.divergence("fs-watchdog")
@pytest.mark.parametrize(
    ("events", "relative", "filter"),
    [
        ([FileCreatedEvent], "a.txt", None),
        ([FileCreatedEvent, FileModifiedEvent], "a.txt", None),
        ([FileCreatedEvent, FileAttribEvent], "a.txt", None),
        ([FileCreatedEvent, FileDeletedEvent], "a.txt", None),
        ([FileCreatedEvent], "pkg/a.txt", ["pkg/**"]),
    ],
    ids=[
        "created",
        "created-modified",
        "created-attrib",
        "created-deleted",
        "created-and-kept",
    ],
)
def test_the_events_of_a_new_file_in_one_window_report_one_change(
    rig: _Rig,
    events: list[Callable[[str], FileSystemEvent]],
    relative: str,
    filter: WatchFilter | None,
) -> None:
    """A file that appears is a change of its path, whatever label the platform gives
    to its first write, and the events of one window give one report. The filter
    keeps a created file as it keeps any other file."""
    sink, handler, _ = rig.watch(rig.dir, filter=filter)

    for event in events:
        handler.dispatch(event(rig.path(relative)))
    rig.advance(WINDOW * 10)

    assert sink.changes == [rig.path(relative)]


@pytest.mark.parametrize(
    ("event", "filter"),
    [
        (lambda rig: FileAttribEvent(rig.path("a.txt")), None),
        (lambda rig: FileOpenedEvent(rig.path("a.txt")), None),
        (lambda rig: FileClosedEvent(rig.path("a.txt")), None),
        (lambda rig: FileClosedNoWriteEvent(rig.path("a.txt")), None),
        (lambda rig: FileCreatedEvent(rig.path("a.txt"), is_synthetic=True), None),
        (lambda rig: FileCreatedEvent(rig.path("other/a.txt")), ["pkg/**"]),
        (lambda rig: DirModifiedEvent(rig.path("pkg")), None),
        (lambda rig: DirDeletedEvent(rig.dir), None),
    ],
    ids=[
        "attrib",
        "opened",
        "closed",
        "closed-no-write",
        "synthetic-created",
        "created-and-kept-out",
        "directory-modified",
        "watched-directory-deleted",
    ],
)
def test_an_event_that_is_not_a_change_reports_nothing(
    rig: _Rig,
    event: Callable[[_Rig], FileSystemEvent],
    filter: WatchFilter | None,
) -> None:
    sink, handler, _ = rig.watch(rig.dir, filter=filter)

    handler.dispatch(event(rig))
    rig.advance(WINDOW * 10)

    assert sink.changes == []


@pytest.mark.parametrize(
    "arrival",
    [
        lambda rig: FileMovedEvent(rig.path("a.tmp"), rig.path("a.txt")),
        lambda rig: FileCreatedEvent(rig.path("a.txt")),
    ],
    ids=["moved-onto-it", "created"],
)
def test_a_watched_file_reports_its_own_path_and_no_other_entry_of_its_directory(
    rig: _Rig, arrival: Callable[[_Rig], FileSystemEvent]
) -> None:
    """A watch of a file reports the file when it is moved onto its path, or
    created there, and reports nothing for another entry of the directory."""
    sink, handler, _ = rig.watch(rig.path("a.txt"))

    handler.dispatch(FileModifiedEvent(rig.path("b.txt")))
    handler.dispatch(FileCreatedEvent(rig.path("b.txt")))
    rig.advance(WINDOW * 10)
    assert sink.changes == []

    handler.dispatch(arrival(rig))
    rig.advance(WINDOW * 20)
    assert sink.changes == [rig.path("a.txt")]


@pytest.mark.parametrize(
    "event",
    [DirCreatedEvent, lambda path: DirMovedEvent("", path)],
    ids=["created", "moved-in-from-an-unnamed-source"],
)
@pytest.mark.parametrize(
    ("directory", "reported"),
    [("pkg/new", True), ("other", False)],
    ids=["kept", "kept-out"],
)
def test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it(
    rig: _Rig,
    directory: str,
    reported: bool,
    event: Callable[[str], FileSystemEvent],
) -> None:
    """A new directory reports nothing; a kept file in it reports."""
    sink, handler, _ = rig.watch(rig.dir, filter=["pkg/**"])
    Path(rig.path(directory)).mkdir(parents=True)

    handler.dispatch(event(rig.path(directory)))
    rig.advance(WINDOW * 10)
    assert sink.changes == []

    handler.dispatch(FileModifiedEvent(rig.path(f"{directory}/a.txt")))
    rig.advance(WINDOW * 20)
    assert sink.changes == ([rig.path(f"{directory}/a.txt")] if reported else [])
