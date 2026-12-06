"""Tests for `WatchdogProvider`: the worker it owns, and what a watch reports.

Every delivery test runs a real watch: the provider schedules a path on the
operating system's observer, the test changes the file system, and the test
waits for the report. The observer needs time to report, so the whole file is
marked `slow`.

The delivery tests check the path a watch reports, which is the path of the changed
file in the form of the watch path, and `filter`, which decides which events reach
the watch.
"""

import contextlib
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from pycordis import Context, CordisError, Deferred, ImmediateScheduler
from pycordis.fs import FsService, Watcher
from pycordis.fs import watchdog as watchdog_module
from pycordis.fs.watchdog import (
    HAS_WATCHDOG,
    WORKER_NAME,
    WatchdogConfig,
    WatchdogProvider,
)

pytestmark = [
    pytest.mark.skipif(
        not HAS_WATCHDOG, reason="needs the watchdog extra of pycordis2"
    ),
    pytest.mark.slow,
]

_POLL_INTERVAL = 0.05
"""The interval of the polling observer that stands in for `inotify`, in seconds.

The interval is short, so the whole pass over the watched directories of a tree
takes far less time than the wait of a test.
"""

_POLL_WARMUP = 0.4
"""The time a test waits after a watch of that observer starts, in seconds.

The observer compares the entries of a directory with what it saw on the pass
before, so it can report a change only after it has looked at the directory
once. The wait covers the first pass over the directories of the watch.
"""

WAIT_SECONDS = 8.0
"""The time a test waits for the first report of a change.

The observer of macOS reports a change about one second after it happens, and
the first report of a fresh watch waits for the whole schedule to finish.
"""

RETOUCH_SECONDS = 2.0
"""The time a test waits for a report before it changes the file again.

The observer of Windows can miss a change that lands before it starts to read
the directory, and a second change after that is seen. The wait is longer than
the delay of the observer of macOS, so a slow report does not give a second one.
"""

SETTLE_SECONDS = 0.3
"""The time a test waits before it states that a change reported nothing."""

SCHEDULE_SECONDS = 1.5
"""The time a test waits for the reports of the changes made before a schedule.

The observer reports a change it finds when it starts to schedule a path, and
the first stream of the observer of macOS arrives about one second later.
"""


def _worker_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == WORKER_NAME]


class _Harness:
    """One provider, one service, and the watches a test starts on them."""

    def __init__(
        self,
        tmp_path: Path,
        provider_class: type[WatchdogProvider],
        watch_dir: Path | None = None,
        warmup: float = 0.0,
    ) -> None:
        self.dir = watch_dir if watch_dir is not None else tmp_path / "watch"
        self.dir.mkdir(parents=True)
        self.root_dir = tmp_path
        self.scheduler = ImmediateScheduler()
        self.warmup = warmup
        self.root = Context(self.scheduler)
        self.root.use(FsService)
        # The provider mounts itself at its configured mount point when its fiber loads.
        self.root.use(provider_class, WatchdogConfig(mount=str(tmp_path)))
        service = self.root["fs"]
        assert isinstance(service, FsService)
        self.fs = service
        self.watches: list[Watcher] = []
        self.reported: dict[Watcher, list[str]] = {}
        # The file that the next wait for a report changes again when no report
        # arrives, as a real change of a watched file would repeat.
        self._retouch: str | None = None

    def watch(
        self,
        path: Path | str,
        *,
        filter: Sequence[str] | Callable[[str, bool], bool] | None = None,
        wait_ready: bool = True,
    ) -> tuple[Watcher, list[str]]:
        """Start one watch and collect the paths it reports.

        The call returns when the provider reports `ready`: the operating
        system watch covers the path from then on, and a change that a test
        makes after the call is a change that the observer can see. A test of a
        provider failure passes `wait_ready=False`, because the failure is what
        it waits for.
        """
        watcher = self.fs.watch(os.fspath(path), filter=filter)
        changes: list[str] = []
        watcher.on("change", changes.append)
        self.watches.append(watcher)
        self.reported[watcher] = changes
        if wait_ready:
            ready: list[bool] = []
            watcher.on("ready", lambda: ready.append(True))
            self.wait_for(lambda: bool(ready))
        if self.warmup > 0:
            # An observer that watches the entries of a directory gives the
            # directory its first look when the watch starts, and reports what
            # differs from that look afterwards. A change made before the first
            # look is therefore no event, so a test that changes a file right
            # after it asked for a watch gives the first look its time first.
            self.settle(self.warmup)
        return watcher, changes

    def poll(self, condition: Callable[[], bool], timeout: float) -> bool:
        """Run the scheduler until `condition` holds or `timeout` passes."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.scheduler.serve(condition, timeout=0.05)
            except TimeoutError:
                pass
            if condition():
                return True
            if time.monotonic() >= deadline:
                return False

    def wait_for(
        self, condition: Callable[[], bool], timeout: float = WAIT_SECONDS
    ) -> None:
        """Run the scheduler until `condition` holds, or fail the test."""
        if not self.poll(condition, timeout):
            pytest.fail(f"condition was not met within {timeout} seconds")

    def wait_for_change(
        self, changes: list[str], timeout: float = WAIT_SECONDS, *, retouch: bool = True
    ) -> str:
        """Wait for one report, and return the path it named.

        While no report arrives, the wait changes the file that the test last
        made or changed once more every `RETOUCH_SECONDS`, with a size that is
        new each time. A test that counts reports passes `retouch=False`.
        """
        deadline = time.monotonic() + timeout
        while not self.poll(lambda: bool(changes), min(RETOUCH_SECONDS, timeout)):
            if time.monotonic() >= deadline:
                pytest.fail(f"condition was not met within {timeout} seconds")
            if retouch and self._retouch and os.path.exists(self._retouch):
                self.touch(self._retouch)
        self._retouch = None
        return changes[0]

    def settle(self, seconds: float = SETTLE_SECONDS) -> None:
        """Give a late report of a change the time to arrive."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                self.scheduler.serve(lambda: False, timeout=0.05)
            except TimeoutError:
                pass

    def drain(self, changes: list[str], seconds: float = SCHEDULE_SECONDS) -> None:
        """Let the report of the schedule arrive, and start from no report.

        The observer reports the changes that happened just before it scheduled
        the path, so a test that states that a change reports nothing first
        lets those reports arrive and clears them.
        """
        self.settle(seconds)
        changes.clear()

    def paths(self, changes: list[str]) -> set[str]:
        """The set of reported paths, because one change can report more than once."""
        return set(changes)

    def end_all(self) -> None:
        """End every watch, and wait for the worker that served them to end."""
        for watcher in list(self.watches):
            self.close(watcher)
        self.watches.clear()
        self.wait_for(lambda: not _worker_threads())

    def close(self, watcher: Watcher) -> None:
        """End one watch, and wait for its end."""
        end = watcher.dispose()
        if isinstance(end, Deferred):
            self.wait_for(lambda end=end: end.done())
        self.watches.remove(watcher)

    def make(self, relative: str, content: str = "a") -> str:
        """Write one file below the watched directory and return its path."""
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._retouch = os.fspath(path)
        return os.fspath(path)

    def touch(self, path: str) -> None:
        """Change the content of one file."""
        self._retouch = path
        Path(path).write_text(
            Path(path).read_text(encoding="utf-8") + "b", encoding="utf-8"
        )

    def make_and_touch(self, relative: str) -> str:
        """Create one file, let the observer look at its directory, change it.

        An observer reports the difference between two looks at a directory. A
        directory the test makes itself has to be looked at once before a change
        of an entry inside it can be seen, so this gives the directory of the new
        file its first look between the making and the change. A test that makes
        a file below a directory it made and then changes the file uses this.
        """
        path = self.make(relative)
        self.settle(self.warmup)
        self.touch(path)
        return path


@pytest.mark.parametrize(
    "ended_first", [False, True], ids=["live", "ended-before-the-failure"]
)
def test_an_observer_that_does_not_start_fails_the_watch_and_ends_the_worker(
    harness: _Harness, ended_first: bool
) -> None:
    """A watch whose observer fails to start gets the error, and can end. A watch
    that ended while the observer started gets no error, and its end completes."""
    from unittest.mock import patch

    from watchdog.observers import Observer

    errors: list[BaseException] = []
    gate = threading.Event()

    def start() -> None:
        assert gate.wait(WAIT_SECONDS)
        raise OSError("no observer")

    with patch.object(Observer, "start", side_effect=start):
        watcher, _ = harness.watch(harness.dir, wait_ready=False)
        watcher.on("error", errors.append)
        if ended_first:
            ended = watcher.dispose()
            gate.set()
        else:
            gate.set()
            harness.wait_for(lambda: bool(errors))
            ended = watcher.dispose()
        assert isinstance(ended, Deferred)
        harness.wait_for(ended.done)

    assert [str(error) for error in errors] == ([] if ended_first else ["no observer"])
    harness.wait_for(lambda: not _worker_threads())


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::reports the changed file of a watched directory"  # noqa: E501
)
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_a_change_of_a_directory_entry_reports_the_changed_file(
    harness: _Harness,
) -> None:
    """A watch of a directory reports the file that changed, not the directory."""
    entry = harness.make("dir/a.txt")
    _, changes = harness.watch(harness.dir)

    harness.touch(entry)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {entry}


@pytest.mark.divergence("fs-watchdog")
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
@pytest.mark.parametrize(
    "arrival", ["written", "moved-in", "directory-moved-in", "written-after-mkdir"]
)
def test_a_file_that_appears_in_a_watched_directory_is_reported(
    harness: _Harness, arrival: str
) -> None:
    """A new file is a change, whether one call writes it at its path, a move brings
    it in from a directory outside the watch, a directory that holds it moves in,
    or it is written in a directory directly after the directory is made. The
    observer names a directory and not the files of the directory, so the report of
    those files comes from the read of the directory. The wait does not write a
    file again, so each report is the report of the appearance."""
    _, changes = harness.watch(harness.dir)
    outside = harness.root_dir / "outside"
    outside.mkdir()

    if arrival == "written":
        expected = {harness.dir / "appeared.txt"}
        (harness.dir / "appeared.txt").write_text("a", encoding="utf-8")
    elif arrival == "moved-in":
        expected = {harness.dir / "appeared.txt"}
        (outside / "appeared.txt").write_text("a", encoding="utf-8")
        os.replace(outside / "appeared.txt", harness.dir / "appeared.txt")
    elif arrival == "directory-moved-in":
        expected = {
            harness.dir / "pkg" / "a.txt",
            harness.dir / "pkg" / "deep" / "b.txt",
        }
        (outside / "pkg" / "deep").mkdir(parents=True)
        (outside / "pkg" / "a.txt").write_text("a", encoding="utf-8")
        (outside / "pkg" / "deep" / "b.txt").write_text("b", encoding="utf-8")
        os.replace(outside / "pkg", harness.dir / "pkg")
    else:
        expected = {harness.dir / "pkg" / "a.txt"}
        (harness.dir / "pkg").mkdir()
        (harness.dir / "pkg" / "a.txt").write_text("a", encoding="utf-8")
    names = {os.fspath(path) for path in expected}
    harness.wait_for(lambda: names <= harness.paths(changes))
    harness.settle()

    assert harness.paths(changes) == names


@pytest.mark.divergence("fs-watchdog")
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
@pytest.mark.parametrize("departure", ["moved-out", "renamed-inside"])
def test_a_directory_that_leaves_a_watched_directory_reports_its_path(
    harness: _Harness, departure: str
) -> None:
    """A directory that moves out of the watch, or is renamed inside it, is a change
    of the path it left. Its files are gone when the observer reports the event, so
    the report names the directory. A directory that is renamed inside the watch
    arrives at its new path, so its files report there. The wait does not write a
    file again."""
    leaving = harness.dir / "pkg"
    harness.make("pkg/a.txt")
    _, changes = harness.watch(harness.dir)
    harness.drain(changes)

    expected = {os.fspath(leaving)}
    if departure == "moved-out":
        outside = harness.root_dir / "outside"
        outside.mkdir()
        os.replace(leaving, outside / "pkg")
    else:
        os.replace(leaving, harness.dir / "renamed")
        expected.add(os.fspath(harness.dir / "renamed" / "a.txt"))
    harness.wait_for(lambda: expected <= harness.paths(changes))
    harness.settle()

    assert expected <= harness.paths(changes)


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::treats a file replaced with a symbolic link to a directory as a directory"  # noqa: E501
)
def test_a_watched_file_replaced_with_a_link_reports_the_new_watch(
    harness: _Harness,
) -> None:
    old = harness.make("link")
    target = harness.make("target/a.txt")

    _, changes = harness.watch(old)
    harness.drain(changes)
    os.remove(old)
    os.symlink(harness.dir / "target", old, target_is_directory=True)
    harness.touch(target)
    harness.wait_for_change(changes)

    # The removal of the file is a change, and the watch holds the name of the
    # entry, so the report keeps that name.
    assert harness.paths(changes) == {old}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::keeps watching a file replaced through renames"  # noqa: E501
)
def test_atomic_replace_leaves_the_watch_in_place(harness: _Harness) -> None:
    """A replacement through a rename keeps the watch on the same path."""
    file_path = harness.make("file.txt")
    other = harness.make("other.txt")

    _, changes = harness.watch(file_path)
    os.replace(other, file_path)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {file_path}

    # The watch still holds the path, so a later change of it still reports.
    harness.touch(file_path)
    harness.wait_for(lambda: len(changes) > 1)

    assert harness.paths(changes) == {file_path}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::passes `filter` the paths relative to the watched directory and their types"  # noqa: E501
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::does not apply `filter` to the watched directory"
)
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_the_filter_gets_the_entry_path_and_its_type(harness: _Harness) -> None:
    """The filter gets a path relative to the watch, with `/` separators."""
    seen: list[tuple[str, bool]] = []

    def keep(path: str, is_dir: bool) -> bool:
        seen.append((path, is_dir))
        return True

    file_path = harness.make("dir/a.txt")
    _, changes = harness.watch(harness.dir, filter=keep)
    harness.touch(file_path)
    harness.wait_for_change(changes)

    assert ("dir/a.txt", False) in seen
    assert all(not path.startswith("/") for path, _ in seen)
    # The watched directory is the root the entries are relative to, so no call
    # names it.
    assert all(path not in ("", ".") for path, _ in seen)


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::selects the files by glob patterns relative to the watched directory"  # noqa: E501
)
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_a_filter_selects_the_watches_below_the_directory(harness: _Harness) -> None:
    """A pattern of a directory selects the paths below it."""
    kept = harness.make("pkg/a.txt")
    _, changes = harness.watch(harness.dir, filter=["pkg/*.txt"])

    harness.touch(kept)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {kept}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::applies `filter` to each watch on its own"  # noqa: E501
)
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_two_connections_of_one_tree_keep_their_own_filter(harness: _Harness) -> None:
    """The filter of one watch never hides an event from another watch."""
    _, first_changes = harness.watch(harness.dir, filter=["first/*.txt"])
    _, second_changes = harness.watch(harness.dir, filter=["second/*.txt"])

    first = harness.make_and_touch("first/a.txt")
    harness.wait_for_change(first_changes)
    harness.settle()
    assert harness.paths(first_changes) == {first}
    assert second_changes == []

    second = harness.make_and_touch("second/b.txt")
    harness.wait_for_change(second_changes)
    assert harness.paths(second_changes) == {second}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::does not apply `filter` to a watched file"
)
def test_a_filter_does_not_hide_a_watched_file(harness: _Harness) -> None:
    """The filter of a watch has rules for entries, never for the watched file."""
    file_path = harness.make("file.txt")

    _, changes = harness.watch(file_path, filter=["only-other-files"])
    harness.touch(file_path)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {file_path}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::runs every callback registered for the same path"  # noqa: E501
)
def test_every_watcher_of_one_path_reports_the_change(harness: _Harness) -> None:
    """Two watches of one path are two connections, and each reports the change."""
    file_path = harness.make("a.txt")
    first, first_changes = harness.watch(file_path)
    second, second_changes = harness.watch(file_path)

    harness.touch(file_path)
    harness.wait_for(lambda: bool(first_changes) and bool(second_changes))

    assert harness.paths(first_changes) == {file_path}
    assert harness.paths(second_changes) == {file_path}
    assert first is not second


@dataclass(slots=True)
class _Schedules:
    """What one test observer was asked to watch, and what came off it."""

    scheduled: list[tuple[str, bool]] = field(default_factory=list)
    """One entry for each directory put on the observer, with the `recursive`
    option it was given."""

    stopped: list[str] = field(default_factory=list)
    """One entry for each watch that was taken off the observer."""


def _polling_observer(
    schedules: _Schedules | None = None, fail_on: str | None = None
) -> type:
    """Give back the polling observer class, ready to replace `Observer`.

    Args:
        schedules: When given, the class writes each watch it is asked for and
            each watch it gives up into this record.
        fail_on: When given, the schedule of a directory whose resolved path
            ends with this name raises `ValueError`, so a test can state what a
            failure of one directory of the plan takes off the observer.

    Returns:
        A subclass of the polling observer of `watchdog` with a short interval
        between its passes, so that a change is noticed soon after it happens.
    """
    from watchdog.events import FileSystemEventHandler  # noqa: PLC0415
    from watchdog.observers.api import ObservedWatch  # noqa: PLC0415
    from watchdog.observers.polling import PollingObserver  # noqa: PLC0415

    class _PollingObserver(PollingObserver):
        """The polling observer with a short interval between its passes."""

        def __init__(self) -> None:
            super().__init__(timeout=_POLL_INTERVAL)

        def schedule(
            self,
            event_handler: FileSystemEventHandler,
            path: str,
            *,
            recursive: bool = False,
            follow_symlink: bool = False,
        ) -> ObservedWatch:
            if (
                fail_on is not None
                and os.path.basename(os.path.realpath(path)) == fail_on
            ):
                raise ValueError("boom")
            watch = super().schedule(
                event_handler,
                os.fspath(path),
                recursive=recursive,
                follow_symlink=follow_symlink,
            )
            if schedules is not None:
                schedules.scheduled.append((os.path.realpath(watch.path), recursive))
            return watch

        def unschedule(self, watch: ObservedWatch) -> None:
            if schedules is not None:
                schedules.stopped.append(os.path.realpath(watch.path))
            super().unschedule(watch)

    return _PollingObserver


@contextlib.contextmanager
def _one_directory_observer(schedules: _Schedules | None = None) -> Iterator[None]:
    """Make the provider run on an observer that watches one directory at a time.

    The polling observer compares the entries of the one directory it was given,
    so a watch of it covers that directory only, as a watch of `inotify` on Linux
    and of `kqueue` on the BSDs does. Running the delivery tests on it checks the
    watches the provider builds directory by directory, on every platform, and
    not only on a platform whose own observer works that way.
    """
    original = watchdog_module.Observer
    watchdog_module.Observer = _polling_observer(schedules)
    try:
        yield
    finally:
        watchdog_module.Observer = original


def _start_harness(tmp_path: Path, warmup: float = 0.0) -> _Harness:
    """Give back a provider on `tmp_path`, started from a clean thread list.

    Args:
        tmp_path: The directory the provider mounts at, and the parent of the
            directory the test watches.
        warmup: The time `watch` waits after a watch starts, for an observer
            that needs a first look at a directory before it can report a
            change in it. Zero for an observer that reports an event as it
            happens.
    """
    runner = _Harness(tmp_path, WatchdogProvider, warmup=warmup)
    # A provider stops its worker when its last watch ends, but the thread ends on
    # its own time. Start each test from a clean thread list, so a thread case never
    # counts a worker that is still retiring from the test before it.
    deadline = time.monotonic() + WAIT_SECONDS
    while _worker_threads() and time.monotonic() < deadline:
        runner.settle(0.05)
    assert not _worker_threads(), "a watchdog worker outlived its test"
    return runner


@contextlib.contextmanager
def _served_harness(runner: _Harness) -> Iterator[_Harness]:
    """End every watch of `runner`, and the worker with them, at the end."""
    try:
        yield runner
    finally:
        runner.end_all()


@pytest.fixture
def harness(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Harness]:
    """A provider on `tmp_path`, ended and drained after the test.

    The test asks for the polling observer with
    `@pytest.mark.parametrize("harness", ["one_directory"], indirect=True)`, which
    makes the provider watch one directory at a time, as `inotify` and `kqueue`
    do. A rule about the watches the provider builds runs on that observer as
    well as on the observer of the machine that runs the test.
    """
    if getattr(request, "param", "native") == "native":
        with _served_harness(_start_harness(tmp_path)) as runner:
            yield runner
    else:
        with _one_directory_observer():
            with _served_harness(_start_harness(tmp_path, _POLL_WARMUP)) as runner:
                yield runner


@pytest.fixture
def watched_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_Harness, _Schedules]]:
    """A provider on an observer of one directory per watch, and its record.

    The record holds the watches the provider asked for, so a test states which
    directories went on the operating-system watch, and which came off it.
    """
    schedules = _Schedules()
    monkeypatch.setattr(watchdog_module, "Observer", _polling_observer(schedules))
    harness = _start_harness(tmp_path, _POLL_WARMUP)
    with _served_harness(harness) as runner:
        yield runner, schedules


def _watched(schedules: _Schedules) -> set[str]:
    """The directories one observer was asked to watch, without repeats."""
    return {path for path, _recursive in schedules.scheduled}


_PLAN_FILTER = ["pkg/**", "!pkg/skip/**"]
"""The filter of the per-directory tests: one kept subtree, and one directory of
it kept out. The watched directory is never named by a filter."""


def test_a_deleted_directory_comes_off_the_observer(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory deleted from the tree takes its watches off the observer too.

    A deletion is a change of the directories its path stands under, so the
    provider follows it the same way it follows a move: the directory and the
    directories below it come off the observer. A directory that is removed
    reports its own path, and so does a file that the deletion removed.
    """
    harness, schedules = watched_harness
    removed = harness.make("pkg/deep/deeper/a.md")
    _, changes = harness.watch(harness.dir, filter=_PLAN_FILTER)
    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))
    deep = harness.dir / "pkg" / "deep"
    deeper = harness.dir / "pkg" / "deep" / "deeper"
    deep_dir = os.path.realpath(os.fspath(deep))
    deeper_dir = os.path.realpath(os.fspath(deeper))
    harness.wait_for(lambda: deeper_dir in _watched(schedules))
    harness.drain(changes)

    shutil.rmtree(os.fspath(deep))
    # A directory below the deleted one comes off with it.
    harness.wait_for(lambda: {deep_dir, deeper_dir} <= set(schedules.stopped))
    harness.settle()
    # The deleted directory reports its path, which covers the paths below it. A
    # file or a directory below it can report too, if the observer names it
    # before its schedule comes off.
    reported = harness.paths(changes)
    assert os.fspath(deep) in reported
    assert reported <= {removed, os.fspath(deep), os.fspath(deeper)}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::treats a symbolic link to a directory as a directory"  # noqa: E501
)
def test_a_symlink_inside_the_tree_schedules_its_target_once(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A symbolic link into the tree reaches its target, and never a loop.

    The pass over the tree follows a symbolic link to a directory, which is
    what the recursive schedule does. A link to a directory the pass has already
    found, and a link that points at a directory above it or at its own
    directory, are pruned, which is what keeps the pass finite. A link to a
    directory outside the watched directory has no other path, so a change of a
    file inside its target reports the path through the link.
    """
    harness, schedules = watched_harness
    harness.make("pkg/a.md")
    harness.make("pkg/deep/a.md")
    outside = harness.root_dir / "far"
    outside.mkdir()
    (outside / "a.md").write_text("a", encoding="utf-8")
    os.symlink(
        "deep", os.fspath(harness.dir / "pkg" / "link"), target_is_directory=True
    )
    os.symlink(
        outside, os.fspath(harness.dir / "pkg" / "far"), target_is_directory=True
    )
    os.symlink(
        ".", os.fspath(harness.dir / "pkg" / "deep" / "loop"), target_is_directory=True
    )
    _, changes = harness.watch(harness.dir, filter=_PLAN_FILTER)

    root = os.path.realpath(os.fspath(harness.dir))
    expected = {
        root,
        os.path.realpath(os.fspath(harness.dir / "pkg")),
        os.path.realpath(os.fspath(harness.dir / "pkg" / "deep")),
        os.path.realpath(outside),
    }
    harness.wait_for(lambda: set(_watched(schedules)) == expected)
    scheduled = [path for path, _recursive in schedules.scheduled]
    assert len(scheduled) == len(set(scheduled)), "no directory is watched twice"

    harness.settle(_POLL_WARMUP)
    harness.touch(os.fspath(outside / "a.md"))
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir / "pkg" / "far" / "a.md")}


def test_a_failure_of_one_directory_of_the_plan_takes_the_kept_ones_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schedule that fails takes back the directories scheduled before it.

    The plan of a filtered watch has one directory per kept directory, so a
    failure of one directory can stand below a directory already put on the
    observer. Such a connection reports the failure to its error listeners, and
    the directories it had scheduled stand off the observer: the connection is
    not live, and it has nothing to serve them for.
    """
    schedules = _Schedules()
    monkeypatch.setattr(
        watchdog_module,
        "Observer",
        _polling_observer(schedules, fail_on="deeper"),
    )
    # The failure arrives before the first pass of the observer, so the harness
    # waits no time for a first look: the listener must be attached before the
    # error can be delivered.
    harness = _start_harness(tmp_path)
    try:
        harness.make("pkg/deeper/a.md")
        errors: list[BaseException] = []
        watcher, _ = harness.watch(harness.dir, filter=_PLAN_FILTER, wait_ready=False)
        watcher.on("error", errors.append)

        harness.wait_for(lambda: bool(errors))
        assert any("boom" in str(error) for error in errors)
        root = os.path.realpath(os.fspath(harness.dir))
        pkg = os.path.realpath(os.fspath(harness.dir / "pkg"))
        # The directories scheduled before the failure come off the observer.
        harness.wait_for(lambda: {root, pkg} <= set(schedules.stopped))
    finally:
        harness.end_all()


@pytest.mark.parametrize(
    "config", [None, WatchdogConfig()], ids=["no-config", "no-mount-point"]
)
def test_a_provider_without_a_mount_point_mounts_at_the_root(
    config: WatchdogConfig | None,
) -> None:
    """A provider with no mount point serves the root of the working directory's
    drive. The test reads the mount, and starts no watch."""
    root = Context(ImmediateScheduler())
    root.use(FsService)
    root.use(WatchdogProvider, config)
    with pytest.raises(CordisError, match="a provider is already mounted at"):
        root["fs"].mount(os.path.abspath(os.sep), object())
    root.fiber.dispose()


def test_an_observer_whose_watch_shape_pycordis_does_not_know_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider that cannot tell the watch shape of its observer declines to load.

    The provider builds the operating-system watches from the watch shape of the
    observer it runs, so an observer it does not know would be given the watches
    of another shape: a whole tree on an observer that watches one directory at a
    time, or one directory on an observer that could have watched the tree. The
    provider raises when the class is set, before it starts a worker, and names the
    observer classes it does know.
    """
    from watchdog.observers.api import BaseObserver

    class UnknownObserver(BaseObserver):
        """An observer of no watchdog module pycordis knows."""

    monkeypatch.setattr(watchdog_module, "Observer", UnknownObserver)
    root = Context(ImmediateScheduler())
    root.use(FsService)
    with pytest.raises(CordisError, match="unknown watchdog observer"):
        WatchdogProvider(root, WatchdogConfig(mount=str(tmp_path)))
