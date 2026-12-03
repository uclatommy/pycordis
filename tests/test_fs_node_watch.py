"""Tests for `WatchdogProvider`: the worker it owns, and what a watch reports.

Every delivery test runs a real watch: the provider schedules a path on the
operating system's observer, the test changes the file system, and the test
waits for the report. The observer needs time to report, so the whole file is
marked `slow`.

The delivery tests check the path a watch reports, which is the path the watch
holds, and `filter`, which decides which events reach the watch.
"""

import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest

from pycordis import Context, Deferred, ImmediateScheduler
from pycordis.fs import FsService, Watcher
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

WAIT_SECONDS = 8.0
"""The time a test waits for the first report of a change.

The observer of macOS reports a change about one second after it happens, and
the first report of a fresh watch waits for the whole schedule to finish.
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
    ) -> None:
        self.dir = watch_dir if watch_dir is not None else tmp_path / "watch"
        self.dir.mkdir(parents=True)
        self.root_dir = tmp_path
        self.scheduler = ImmediateScheduler()
        self.root = Context(self.scheduler)
        self.root.use(FsService)
        # The provider mounts itself at its configured mount point.
        self.provider = provider_class(self.root, WatchdogConfig(mount=str(tmp_path)))
        service = self.root["fs"]
        assert isinstance(service, FsService)
        self.fs = service
        self.watches: list[Watcher] = []
        self.reported: dict[Watcher, list[str]] = {}

    def watch(
        self,
        path: Path | str,
        *,
        filter: Sequence[str] | Callable[[str, bool], bool] | None = None,
    ) -> tuple[Watcher, list[str]]:
        """Start one watch and collect the paths it reports."""
        watcher = self.fs.watch(os.fspath(path), filter=filter)
        changes: list[str] = []
        watcher.on("change", changes.append)
        self.watches.append(watcher)
        self.reported[watcher] = changes
        return watcher, changes

    def wait_for(
        self, condition: Callable[[], bool], timeout: float = WAIT_SECONDS
    ) -> None:
        """Run the scheduler until `condition` holds, or fail the test."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.scheduler.serve(condition, timeout=0.05)
            except TimeoutError:
                pass
            if condition():
                return
            if time.monotonic() >= deadline:
                pytest.fail(f"condition was not met within {timeout} seconds")

    def wait_for_change(self, changes: list[str], timeout: float = WAIT_SECONDS) -> str:
        """Wait for one report, and return the path it named."""
        self.wait_for(lambda: bool(changes), timeout)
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
        for watcher in self.watches:
            end = watcher.dispose()
            if isinstance(end, Deferred):
                self.wait_for(lambda end=end: end.done())
        self.watches.clear()
        self.wait_for(lambda: not _worker_threads())

    def make(self, relative: str, content: str = "a") -> str:
        """Write one file below the watched directory and return its path."""
        path = self.dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return os.fspath(path)

    def touch(self, path: str) -> None:
        """Change the content of one file."""
        Path(path).write_text(
            Path(path).read_text(encoding="utf-8") + "b", encoding="utf-8"
        )


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[_Harness]:
    """A provider on `tmp_path`, ended and drained after the test."""
    runner = _Harness(tmp_path, WatchdogProvider)
    # A provider stops its worker when its last watch ends, but the thread ends on
    # its own time. Start each test from a clean thread list, so a thread case never
    # counts a worker that is still retiring from the test before it.
    deadline = time.monotonic() + WAIT_SECONDS
    while _worker_threads() and time.monotonic() < deadline:
        runner.settle(0.05)
    assert not _worker_threads(), "a watchdog worker outlived its test"
    try:
        yield runner
    finally:
        runner.end_all()


def test_the_provider_starts_one_worker_thread_for_its_watches(
    harness: _Harness,
) -> None:
    assert _worker_threads() == []

    _, changes = harness.watch(harness.dir)
    harness.make("a.txt")
    harness.wait_for_change(changes)

    assert len(_worker_threads()) == 1, "one provider owns one worker thread"


def test_an_idle_provider_holds_no_worker_thread(harness: _Harness) -> None:
    harness.settle()

    assert _worker_threads() == []


@pytest.mark.parametrize("other", ["file", "directory"])
def test_two_connections_share_the_worker_thread_of_their_provider(
    harness: _Harness, other: str
) -> None:
    """Two connections of one provider share the one worker that serves them."""
    harness.make("dir/a.txt")
    if other == "file":
        other_path = harness.make("file.txt")
        other_touch = other_path
    else:
        harness.make("b/b.txt")
        other_path = harness.dir / "b"
        other_touch = os.fspath(harness.dir / "b/b.txt")

    _, first = harness.watch(harness.dir / "dir")
    _, second = harness.watch(other_path)
    harness.touch(os.fspath(harness.dir / "dir/a.txt"))
    harness.wait_for_change(first)
    harness.touch(other_touch)
    harness.wait_for_change(second)

    assert len(_worker_threads()) == 1


def test_the_provider_starts_a_new_worker_for_a_later_generation_of_watches(
    harness: _Harness,
) -> None:
    _, first = harness.watch(harness.dir)
    harness.make("a.txt")
    harness.wait_for_change(first)
    (first_worker,) = _worker_threads()

    harness.end_all()
    assert _worker_threads() == []

    _, second = harness.watch(harness.dir)
    harness.make("b.txt")
    harness.wait_for_change(second)

    (second_worker,) = _worker_threads()
    assert second_worker is not first_worker
    assert not first_worker.is_alive()


def test_a_ended_watch_reports_no_change(harness: _Harness) -> None:
    """The provider stops serving a watch, so a later change reports nothing to it."""
    _, changes = harness.watch(harness.dir)
    harness.make("a.txt")
    harness.wait_for_change(changes)

    end = harness.watches[0].dispose()
    assert isinstance(end, Deferred)
    assert not end.done(), (
        "the end of a watch waits for the observer to release the path"
    )
    harness.wait_for(lambda: end.done())

    before = list(changes)
    harness.touch(os.fspath(harness.dir / "a.txt"))
    harness.settle()

    assert changes == before


def test_a_watch_of_a_file_that_does_not_exist_yet_reports_when_it_appears(
    harness: _Harness,
) -> None:
    """A path that does not exist yet is served through its directory."""
    victim = harness.dir / "later.txt"
    _, changes = harness.watch(victim)
    harness.drain(changes)

    victim.write_text("a file now", encoding="utf-8")
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {os.fspath(victim)}


def test_the_provider_reports_ready_once(harness: _Harness) -> None:
    """The platform watch covers the path, so the watch reports ready once."""
    watcher, _ = harness.watch(harness.dir)
    ready: list[bool] = []
    watcher.on("ready", lambda: ready.append(True))

    harness.wait_for(lambda: bool(ready))
    harness.settle()
    assert ready == [True]


def test_a_schedule_failure_reaches_the_error_listeners(harness: _Harness) -> None:
    """A failure of the platform schedule reaches the error listeners."""
    from unittest.mock import patch

    from watchdog.observers import Observer

    errors: list[BaseException] = []

    # The schedule runs on the worker thread after the watch is queued, so the
    # patch covers the worker's schedule step.
    with patch.object(Observer, "schedule", side_effect=ValueError("boom")):
        watcher, _ = harness.watch(harness.dir)
        watcher.on("error", errors.append)
        harness.wait_for(lambda: bool(errors))

    assert [str(error) for error in errors] == ["boom"]


def test_an_observer_that_does_not_start_fails_the_watch_and_ends_the_worker(
    harness: _Harness,
) -> None:
    """A watch whose observer fails to start gets the error, and can end."""
    from unittest.mock import patch

    from watchdog.observers import Observer

    errors: list[BaseException] = []

    with patch.object(Observer, "start", side_effect=OSError("no observer")):
        watcher, _ = harness.watch(harness.dir)
        watcher.on("error", errors.append)
        harness.wait_for(lambda: bool(errors))
        ended = watcher.dispose()
        assert isinstance(ended, Deferred)
        harness.wait_for(ended.done)

    assert [str(error) for error in errors] == ["no observer"]
    harness.wait_for(lambda: not _worker_threads())


def test_several_reports_of_one_file_cause_one_change(harness: _Harness) -> None:
    """A burst of events for one path gives the watch one report of it."""
    file_path = harness.make("file.txt")
    _, changes = harness.watch(file_path)
    harness.drain(changes)

    harness.touch(file_path)
    harness.touch(file_path)
    harness.settle()

    assert len(changes) == 1
    assert harness.paths(changes) == {file_path}


def test_the_provider_holds_no_thread_after_its_last_watch_ends(
    harness: _Harness,
) -> None:
    before = {thread.ident for thread in threading.enumerate()}
    _, changes = harness.watch(harness.dir)
    harness.make("a.txt")
    harness.wait_for_change(changes)
    assert len(threading.enumerate()) > len(before)

    assert isinstance(harness.watches[0].dispose(), Deferred)
    harness.wait_for(lambda: not _worker_threads())
    harness.settle()

    assert {thread.ident for thread in threading.enumerate()} == before, (
        "the worker thread and the threads of the observer ended"
    )


def test_a_watched_directory_reports_its_own_path(harness: _Harness) -> None:
    """A change of an entry is a change of the watched directory.

    The report names the path the watch holds: the directory, never an entry
    below it and never the directory it sits in.
    """
    parent = os.fspath(harness.dir.parent)
    _, changes = harness.watch(harness.dir)

    harness.make("a.txt")
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {os.fspath(harness.dir)}
    assert parent not in harness.paths(changes)


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::reports the changed file of a watched directory"  # noqa: E501
)
def test_a_change_of_a_directory_entry_reports_the_directory(harness: _Harness) -> None:
    """A watch of a directory has its own path as its subject, not the entry."""
    watched = harness.dir
    entry = harness.make("dir/a.txt")
    _, changes = harness.watch(watched)

    harness.touch(entry)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {os.fspath(watched)}


def test_a_watched_file_reports_its_own_path(harness: _Harness) -> None:
    file_path = harness.make("a.txt")
    _, changes = harness.watch(file_path)

    harness.touch(file_path)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {file_path}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::treats a symbolic link to a directory as a directory"  # noqa: E501
)
def test_a_change_through_a_link_to_a_directory_reports_the_watch(
    harness: _Harness,
) -> None:
    watched = harness.dir
    target = harness.make("target/a.txt")
    os.symlink(harness.dir / "target", harness.dir / "link", target_is_directory=True)

    _, changes = harness.watch(watched)
    harness.touch(target)
    harness.wait_for_change(changes)

    # The operating system names the target of the link, and the report names
    # the watched directory, so the link and its target give one report.
    assert harness.paths(changes) == {os.fspath(watched)}


def test_a_watch_of_a_path_through_a_linked_directory_reports(
    tmp_path: Path,
) -> None:
    """A watch whose own path goes through a symbolic link still reports.

    The operating system names a change by its resolved path. A provider that
    compared the events with the linked path of the watch would find no event
    inside the watch, and the watch would report nothing. The report names the
    path the watch holds: the linked path, not the resolved one.
    """
    if os.name == "nt":
        pytest.skip("a symbolic link to a directory needs extra privilege")
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    os.symlink(os.fspath(real), os.fspath(linked), target_is_directory=True)

    runner = _Harness(tmp_path, WatchdogProvider, watch_dir=linked / "watch")
    try:
        _, changes = runner.watch(runner.dir)
        runner.drain(changes)
        runner.make("a.md")
        runner.wait_for_change(changes)
        assert runner.paths(changes) == {os.fspath(runner.dir)}
    finally:
        runner.end_all()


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

    # The watch holds the name of the entry, so the report keeps that name, and
    # the new entry is watched as the directory it points to.
    assert harness.paths(changes) == {old}


def test_a_watched_link_to_a_directory_replaced_with_a_file_reports_the_watch(
    harness: _Harness,
) -> None:
    """A connection watches the directory that the link points to.

    After the link is replaced with a file, a change of the directory the link
    pointed to still reports the path the watch holds.
    """
    old = harness.dir / "link"
    os.symlink(harness.dir / "target", old, target_is_directory=True)
    target = harness.make("target/a.txt")

    _, changes = harness.watch(old)
    harness.drain(changes)

    os.remove(old)
    old.write_text("a file now", encoding="utf-8")
    harness.touch(target)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {os.fspath(old)}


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


def test_moving_a_watched_file_away_reports_the_watch(harness: _Harness) -> None:
    file_path = harness.make("file.txt")

    _, changes = harness.watch(file_path)
    os.rename(file_path, os.fspath(harness.root_dir / "gone.txt"))
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {file_path}


def test_a_change_outside_the_watched_directory_reports_nothing_to_the_watch(
    harness: _Harness,
) -> None:
    """A path outside a watch, above it or beside it, never reports to the watch."""
    entry = harness.make("watched/a.txt")
    outside = harness.make("sibling.txt")
    _, below = harness.watch(harness.dir / "watched")
    _, beside = harness.watch(harness.dir / "beside")
    harness.drain(below)
    harness.drain(beside)

    harness.touch(entry)
    harness.wait_for(lambda: bool(below))
    harness.settle()

    assert harness.paths(below) == {os.fspath(harness.dir / "watched")}
    assert beside == []
    assert os.fspath(outside) not in "".join(below)


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::passes `filter` the paths relative to the watched directory and their types"  # noqa: E501
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::does not apply `filter` to the watched directory"
)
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
def test_a_filter_selects_the_watches_below_the_directory(harness: _Harness) -> None:
    """A pattern of a directory selects the paths below it, and blocks the rest."""
    kept = harness.make("pkg/a.txt")
    blocked = harness.make("pkg/deeper/b.txt")
    blocked_dir = harness.make("skip/c.txt")
    _, changes = harness.watch(harness.dir, filter=["pkg/*.txt"])

    harness.touch(kept)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}

    for path in (blocked, blocked_dir):
        harness.touch(path)
    harness.settle()
    assert harness.paths(changes) == {os.fspath(harness.dir)}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::applies `filter` to each watch on its own"  # noqa: E501
)
def test_two_connections_of_one_tree_keep_their_own_filter(harness: _Harness) -> None:
    """The filter of one watch never hides an event from another watch."""
    _, first_changes = harness.watch(harness.dir, filter=["first/*.txt"])
    _, second_changes = harness.watch(harness.dir, filter=["second/*.txt"])

    harness.touch(harness.make("first/a.txt"))
    harness.wait_for_change(first_changes)
    harness.settle()
    assert harness.paths(first_changes) == {os.fspath(harness.dir)}
    assert second_changes == []

    harness.touch(harness.make("second/b.txt"))
    harness.wait_for_change(second_changes)
    assert harness.paths(second_changes) == {os.fspath(harness.dir)}


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::keeps no entry with an empty `filter`"
)
def test_an_empty_filter_reports_no_change(harness: _Harness) -> None:
    """An empty filter has no rule, so a change of the watch reports nothing."""
    file_path = harness.make("a.txt")
    _, changes = harness.watch(harness.dir, filter=[])
    _, file_changes = harness.watch(file_path, filter=[])

    harness.touch(file_path)
    harness.settle()
    harness.settle()

    assert changes == []
    assert file_changes == []


def test_an_empty_filter_keeps_the_operating_system_watch(harness: _Harness) -> None:
    """The schedule of a filtered directory stays while the watch reports nothing.

    The test states the rule at the operating-system level: the directory of an
    empty filter is still scheduled, because a later watch of the same
    directory with a rule reports a change of it.
    """
    watched = harness.dir
    file_path = harness.make("a.txt")
    _, blocked_changes = harness.watch(watched, filter=[])
    harness.settle()
    assert blocked_changes == []

    _, served_changes = harness.watch(watched, filter=["*.txt"])
    harness.touch(file_path)
    harness.wait_for_change(served_changes)
    assert harness.paths(served_changes) == {os.fspath(watched)}


def test_a_directory_of_the_filter_blocks_the_events_below_it(
    harness: _Harness,
) -> None:
    """A directory the filter blocks keeps its whole subtree out of the watch."""
    blocked = harness.make(".dbg/a.txt")
    kept = harness.make("b.txt")
    _, changes = harness.watch(harness.dir, filter=["*.txt", "!.dbg"])
    harness.drain(changes)

    harness.touch(blocked)
    harness.settle()
    harness.settle()
    assert changes == []

    harness.touch(kept)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


def test_a_directory_named_by_the_filter_lets_the_paths_below_it_through(
    harness: _Harness,
) -> None:
    """A pattern that names a directory lets the paths below it through."""
    entry = harness.make("sub/a.txt")
    _, changes = harness.watch(harness.dir, filter=["sub", "sub/a.txt"])

    harness.touch(entry)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {os.fspath(harness.dir)}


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
