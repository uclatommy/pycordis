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
    FileClosedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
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


@pytest.mark.parametrize(
    ("moments", "reports"),
    [
        ([0.0, WINDOW * 0.2, WINDOW * 0.8], 1),
        ([0.0, WINDOW], 2),
        ([0.0, WINDOW * 0.5, WINDOW, WINDOW * 1.5], 2),
    ],
    ids=["inside-one-window", "at-the-end-of-the-window", "two-windows"],
)
def test_events_inside_one_window_give_one_report_and_the_next_event_opens_a_window(
    rig: _Rig, moments: list[float], reports: int
) -> None:
    sink, handler, _ = rig.watch(rig.dir)

    for moment in moments:
        rig.time.now = moment
        handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 10)

    assert len(sink.changes) == reports


def test_no_report_is_due_before_its_window_ends(rig: _Rig) -> None:
    sink, handler, _ = rig.watch(rig.dir)

    handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 0.9)
    assert sink.changes == []

    rig.advance(WINDOW)
    assert len(sink.changes) == 1


def test_the_window_of_one_connection_does_not_hold_back_another(rig: _Rig) -> None:
    first, first_handler, _ = rig.watch(rig.dir)
    second, second_handler, _ = rig.watch(rig.dir)

    first_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.time.now = WINDOW * 0.5
    second_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW)
    assert (len(first.changes), len(second.changes)) == (1, 0)

    rig.advance(WINDOW * 1.5)
    assert (len(first.changes), len(second.changes)) == (1, 1)


def test_the_window_of_one_path_does_not_hold_back_another_path(rig: _Rig) -> None:
    sink, handler, _ = rig.watch(rig.dir)

    handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.time.now = WINDOW * 0.5
    handler.dispatch(FileModifiedEvent(rig.path("b.txt")))
    handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW)
    assert sink.changes == [rig.path("a.txt")]

    rig.advance(WINDOW * 1.5)
    assert sink.changes == [rig.path("a.txt"), rig.path("b.txt")]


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


def test_an_event_after_the_last_watch_ended_starts_no_worker(rig: _Rig) -> None:
    _, handler, end = rig.watch(rig.dir)
    rig.finish(end)
    for thread in threading.enumerate():
        if thread.name == WORKER_NAME:
            thread.join(JOIN_TIMEOUT_S)

    handler.dispatch(FileModifiedEvent(rig.path("a.txt")))

    assert WORKER_NAME not in {thread.name for thread in threading.enumerate()}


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


def test_a_burst_of_reports_starts_no_thread_but_the_worker(rig: _Rig) -> None:
    before = set(threading.enumerate())
    watches = [rig.watch(rig.dir) for _ in range(8)]

    for _sink, handler, _end in watches:
        handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 0.5)
    started = {thread.name for thread in set(threading.enumerate()) - before}

    assert started == {WORKER_NAME}
    rig.advance(WINDOW * 2)
    assert [len(sink.changes) for sink, _handler, _end in watches] == [1] * 8


_EVENTS: list[tuple[WatchFilter | None, type[FileSystemEvent], str, bool]] = [
    (None, FileModifiedEvent, "a.txt", True),
    (None, FileCreatedEvent, "a.txt", False),
    (None, FileClosedEvent, "a.txt", False),
    (None, FileDeletedEvent, "a.txt", True),
    (["*.txt"], FileDeletedEvent, "a.md", False),
    (["*.txt"], FileDeletedEvent, "b.txt", True),
    (["*.txt", "!.dbg"], FileModifiedEvent, ".dbg/a.txt", False),
    (["**/*.txt", "!build"], FileModifiedEvent, "build/a.txt", False),
    (["**/*.txt", "!build"], FileModifiedEvent, "b.txt", True),
    (
        lambda path, is_dir: path != "build" if is_dir else True,
        FileModifiedEvent,
        "build/a.txt",
        False,
    ),
    (["pkg/*.txt"], FileModifiedEvent, "pkg/a.txt", True),
    (["pkg/*.txt"], FileModifiedEvent, "pkg/deeper/b.txt", False),
    (["pkg/*.txt"], FileModifiedEvent, "skip/c.txt", False),
    (None, FileModifiedEvent, "../sibling.txt", False),
    (None, DirModifiedEvent, "pkg", False),
    (None, DirCreatedEvent, "pkg", False),
    (None, DirDeletedEvent, "pkg", False),
    (["**/*.py"], FileModifiedEvent, "pkg/a.pyc", False),
    (["**/*.py"], FileDeletedEvent, "pkg/a.py", True),
    (
        [".", "!**/.*", "!**/__pycache__"],
        FileModifiedEvent,
        "pkg/__pycache__/a.cpython-312.pyc",
        False,
    ),
    ([".", "!**/.*", "!**/__pycache__"], FileModifiedEvent, "pkg/a.py", True),
]
_EVENT_IDS = [
    "modified",
    "created",
    "closed",
    "deleted",
    "deleted-not-kept",
    "deleted-kept",
    "dotted-directory-blocked",
    "trailing-negation-blocked",
    "trailing-negation-kept",
    "callable-blocked",
    "pattern-kept",
    "pattern-too-deep",
    "pattern-other-directory",
    "outside-the-watch",
    "directory-modified",
    "directory-created",
    "directory-deleted",
    "bytecode-not-kept",
    "deleted-python-file",
    "pycache-write-not-kept",
    "python-file-below-a-package",
]


@pytest.mark.parametrize(
    ("filter", "event_class", "relative", "reported"), _EVENTS, ids=_EVENT_IDS
)
def test_an_event_reports_when_its_kind_and_the_filter_keep_it(
    rig: _Rig,
    filter: WatchFilter | None,
    event_class: type[FileSystemEvent],
    relative: str,
    reported: bool,
) -> None:
    sink, handler, _ = rig.watch(rig.dir, filter=filter)

    handler.dispatch(event_class(rig.path(relative)))
    rig.advance(WINDOW * 10)

    assert sink.changes == ([rig.path(relative)] if reported else [])


def test_a_synthetic_event_reports_no_change(rig: _Rig) -> None:
    sink, handler, _ = rig.watch(rig.dir)

    handler.dispatch(FileModifiedEvent(rig.path("a.txt"), is_synthetic=True))
    rig.advance(WINDOW * 10)

    assert sink.changes == []


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::keeps no entry with an empty `filter`"
)
def test_an_empty_filter_reports_no_change(rig: _Rig) -> None:
    """An empty filter has no rule, so no change of the watch reports."""
    directory, directory_handler, _ = rig.watch(rig.dir, filter=[])
    file, file_handler, _ = rig.watch(rig.path("a.txt"), filter=[])

    directory_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    file_handler.dispatch(FileModifiedEvent(rig.path("a.txt")))
    rig.advance(WINDOW * 10)

    assert directory.changes == []
    assert file.changes == []


@pytest.mark.parametrize(
    ("filter", "source", "destination", "reported"),
    [
        (None, "a.txt", "b.txt", ["a.txt", "b.txt"]),
        (None, "a.txt", "../outside.txt", ["a.txt"]),
        (None, "../outside.txt", "b.txt", ["b.txt"]),
        (["*.txt"], "a.tmp", "a.txt", ["a.txt"]),
        (["*.txt"], "a.txt", "a.tmp", ["a.txt"]),
        (["*.txt"], "a.tmp", "b.tmp", []),
    ],
    ids=[
        "both-sides-kept",
        "destination-outside",
        "source-outside",
        "atomic-save-through-a-temporary-file",
        "move-to-a-temporary-name",
        "neither-side-kept",
    ],
)
def test_each_side_of_a_move_that_the_watch_holds_reports(
    rig: _Rig,
    filter: WatchFilter | None,
    source: str,
    destination: str,
    reported: list[str],
) -> None:
    sink, handler, _ = rig.watch(rig.dir, filter=filter)

    handler.dispatch(FileMovedEvent(rig.path(source), rig.path(destination)))
    rig.advance(WINDOW * 10)

    assert sink.changes == [rig.path(name) for name in reported]


def test_a_move_of_a_directory_reports_no_change(rig: _Rig) -> None:
    sink, handler, _ = rig.watch(rig.dir)

    handler.dispatch(DirMovedEvent(rig.path("old"), rig.path("new")))
    rig.advance(WINDOW * 10)

    assert sink.changes == []


def test_a_watched_file_reports_its_own_path_for_each_side_of_a_move(
    rig: _Rig,
) -> None:
    sink, handler, _ = rig.watch(rig.path("a.txt"))

    handler.dispatch(FileModifiedEvent(rig.path("b.txt")))
    handler.dispatch(FileMovedEvent(rig.path("a.tmp"), rig.path("a.txt")))
    rig.advance(WINDOW * 10)

    assert sink.changes == [rig.path("a.txt")]


@pytest.mark.skipif(os.name == "nt", reason="a link to a directory needs a privilege")
@pytest.mark.parametrize("target", ["outside", "inside"])
def test_a_file_below_the_target_of_a_link_reports_through_the_first_path_of_the_pass(
    rig: _Rig, target: str
) -> None:
    """A directory that the pass reaches through a link reports the path of the link.

    A target outside the watched directory has no other path. A target inside it
    is reached once, through the first name in sorted order, so one directory has
    one path.
    """
    watched = Path(rig.path("watched"))
    deep = (
        watched / "pkg" / "deep" if target == "inside" else Path(rig.path("far/deep"))
    )
    deep.mkdir(parents=True)
    link = watched / "pkg" / "link"
    link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(deep, link, target_is_directory=True)
    sink, handler, _ = rig.watch(os.fspath(watched))

    handler.dispatch(FileModifiedEvent(os.path.join(os.path.realpath(deep), "a.txt")))
    rig.advance(WINDOW * 10)

    # `deep` sorts before `link`, so a target inside the tree is reached as itself.
    expected = "pkg/deep/a.txt" if target == "inside" else "pkg/link/a.txt"
    assert sink.changes == [os.path.join(watched, *expected.split("/"))]


@pytest.mark.parametrize(
    ("directory", "reported"),
    [("pkg/new", True), ("other", False)],
    ids=["kept", "kept-out"],
)
def test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it(
    rig: _Rig, directory: str, reported: bool
) -> None:
    """A new directory reports nothing; a kept file in it reports."""
    sink, handler, _ = rig.watch(rig.dir, filter=["pkg/**"])
    Path(rig.path(directory)).mkdir(parents=True)

    handler.dispatch(DirCreatedEvent(rig.path(directory)))
    rig.advance(WINDOW * 10)
    assert sink.changes == []

    handler.dispatch(FileModifiedEvent(rig.path(f"{directory}/a.txt")))
    rig.advance(WINDOW * 20)
    assert sink.changes == ([rig.path(f"{directory}/a.txt")] if reported else [])
