"""Tests for `WatchdogProvider`: the worker it owns, and what a watch reports.

Every delivery test runs a real watch: the provider schedules a path on the
operating system's observer, the test changes the file system, and the test
waits for the report. The observer needs time to report, so the whole file is
marked `slow`.

The delivery tests check the path a watch reports, which is the path the watch
holds, and `filter`, which decides which events reach the watch.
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
from pycordis.fs import FsService, Watcher, WatchFilter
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


def test_the_provider_starts_one_worker_thread_for_its_watches(
    harness: _Harness,
) -> None:
    assert _worker_threads() == []

    _, changes = harness.watch(harness.dir)
    harness.make("a.txt")
    harness.wait_for_change(changes)

    assert len(_worker_threads()) == 1, "one provider owns one worker thread"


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


def test_a_provider_that_loads_after_a_watch_serves_it_complete(
    harness: _Harness,
) -> None:
    """The mount moves a live watch to a provider only after its constructor has run."""
    target = harness.make("a.txt")
    watcher, changes = harness.watch(target)
    errors: list[BaseException] = []
    watcher.on("error", errors.append)

    harness.root.use(WatchdogProvider, WatchdogConfig(mount=str(harness.dir)))
    harness.touch(target)
    harness.wait_for_change(changes)

    assert errors == []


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
    watcher, _ = harness.watch(harness.dir, wait_ready=False)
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
        watcher, _ = harness.watch(harness.dir, wait_ready=False)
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
        watcher, _ = harness.watch(harness.dir, wait_ready=False)
        watcher.on("error", errors.append)
        harness.wait_for(lambda: bool(errors))
        ended = watcher.dispose()
        assert isinstance(ended, Deferred)
        harness.wait_for(ended.done)

    assert [str(error) for error in errors] == ["no observer"]
    harness.wait_for(lambda: not _worker_threads())


def test_several_reports_of_one_file_cause_one_change(
    harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events for one path inside one coalescing window give one report of it."""
    # The two writes have to fall inside one window. A loaded machine can delay
    # the second write for longer than the real window, so the test widens the
    # window to a time that no such delay reaches, and waits for it to end.
    window = 1.0
    monkeypatch.setattr(watchdog_module, "_COALESCE_SECONDS", window)
    file_path = harness.make("file.txt")
    _, changes = harness.watch(file_path)
    harness.drain(changes)

    harness.touch(file_path)
    harness.touch(file_path)
    harness.wait_for_change(changes, retouch=False)
    harness.settle(window)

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


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::reports the changed file of a watched directory"  # noqa: E501
)
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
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
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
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

    # The removal of the file is a change, and the watch holds the name of the
    # entry, so the report keeps that name.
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
    harness.drain(changes)  # the removal is a change of its own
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


@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
@pytest.mark.parametrize("watched", ["file", "directory"])
def test_a_deleted_file_reports_the_watch(harness: _Harness, watched: str) -> None:
    """A deletion is a change: the watch of the file, or of its directory, reports."""
    file_path = harness.make("file.txt")
    target = file_path if watched == "file" else os.fspath(harness.dir)

    _, changes = harness.watch(target)
    harness.drain(changes)
    os.remove(file_path)
    harness.wait_for_change(changes)

    assert harness.paths(changes) == {target}


@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_a_deleted_file_follows_the_filter_of_the_watch(harness: _Harness) -> None:
    """The filter decides about a deleted file as it does about a modified one."""
    blocked = harness.make("a.md")
    kept = harness.make("b.txt")
    _, changes = harness.watch(harness.dir, filter=["*.txt"])
    harness.drain(changes)

    os.remove(blocked)
    harness.settle()
    harness.settle()
    assert changes == []

    os.remove(kept)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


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
@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
def test_two_connections_of_one_tree_keep_their_own_filter(harness: _Harness) -> None:
    """The filter of one watch never hides an event from another watch."""
    _, first_changes = harness.watch(harness.dir, filter=["first/*.txt"])
    _, second_changes = harness.watch(harness.dir, filter=["second/*.txt"])

    harness.make_and_touch("first/a.txt")
    harness.wait_for_change(first_changes)
    harness.settle()
    assert harness.paths(first_changes) == {os.fspath(harness.dir)}
    assert second_changes == []

    harness.make_and_touch("second/b.txt")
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


@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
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


@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
@pytest.mark.parametrize(
    ("directory", "filter"),
    [
        (".dbg", ["*.txt", "!.dbg"]),
        ("build", ["**/*.txt", "!build"]),
        ("build", lambda path, is_dir: path != "build" if is_dir else True),
    ],
    ids=["dotted-pattern", "trailing-negation", "callable"],
)
def test_a_directory_of_the_filter_blocks_the_events_below_it(
    harness: _Harness, directory: str, filter: WatchFilter
) -> None:
    """A directory the filter blocks keeps its whole subtree out of the watch."""
    blocked = harness.make(f"{directory}/a.txt")
    kept = harness.make("b.txt")
    _, changes = harness.watch(harness.dir, filter=filter)
    harness.drain(changes)

    harness.touch(blocked)
    harness.settle()
    harness.settle()
    assert changes == []

    harness.touch(kept)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


@pytest.mark.parametrize("harness", ["native", "one_directory"], indirect=True)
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


def test_only_the_directories_the_filter_keeps_go_on_the_observer(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """An observer of one directory per watch is given the kept directories.

    The pass over the tree of a filtered watch is the only thing that can keep a
    directory off the operating-system watch, so this test states the watches
    the provider asked for: the watched directory, and each directory below it
    the filter keeps. A directory the filter keeps out is asked for no more than
    a directory inside it is.
    """
    harness, schedules = watched_harness
    harness.make("pkg/a.md")
    harness.make("pkg/deep/a.md")
    harness.make("pkg/skip/a.md")
    harness.make("pkg/skip/deep/a.md")
    harness.make("other/a.md")
    harness.watch(harness.dir, filter=_PLAN_FILTER)

    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))
    assert _watched(schedules) == {
        root,
        os.path.realpath(os.fspath(harness.dir / "pkg")),
        os.path.realpath(os.fspath(harness.dir / "pkg" / "deep")),
    }
    assert not any(recursive for _path, recursive in schedules.scheduled), (
        "a directory of a per-directory plan is scheduled as itself, never as a tree"  # noqa: E501
    )


def test_a_directory_made_after_the_schedule_joins_the_watch_when_the_filter_keeps_it(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A new kept directory goes on the observer, and a new kept-out one does not.

    The observer reports the birth of a directory of a watched path, so the
    provider reads that part of the tree again and puts the kept directories it
    finds on the observer. A change of a file inside one of them reports a change
    of the watch, and a change inside a directory the filter keeps out reports
    nothing, because no watch of the operating system covers it.
    """
    harness, schedules = watched_harness
    harness.make("pkg/a.md")
    _, changes = harness.watch(harness.dir, filter=_PLAN_FILTER)
    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))

    kept = harness.make("pkg/deep/a.md")
    blocked = harness.make("other/a.md")
    kept_dir = os.path.realpath(os.fspath(harness.dir / "pkg" / "deep"))
    harness.wait_for(lambda: kept_dir in _watched(schedules))
    assert os.path.realpath(os.fspath(harness.dir / "other")) not in _watched(schedules)
    # The new kept directory is a change of the kept directory it stands in, so
    # the watch reports it before the rule below is checked.
    harness.wait_for_change(changes)
    harness.drain(changes)

    harness.touch(blocked)
    harness.settle()
    assert changes == [], "a directory the filter keeps out holds no watch"

    harness.touch(kept)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


def test_a_directory_moved_into_the_tree_of_a_filter_joins_the_watch(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory that comes into the tree brings its kept part with it.

    The move is a change of the directory the new directory stands in, which is
    watched, so the provider sees the directory that arrived and watches the kept
    directories inside it. A change of a file inside them then reports a change
    of the watch.
    """
    harness, schedules = watched_harness
    outside = harness.root_dir / "outside" / "deep"
    kept = outside / "kept"
    blocked = outside / "blocked"
    kept.mkdir(parents=True)
    blocked.mkdir()
    (kept / "a.md").write_text("a", encoding="utf-8")
    (blocked / "b.md").write_text("b", encoding="utf-8")
    harness.make("pkg/a.md")
    _, changes = harness.watch(harness.dir, filter=["pkg/**", "!pkg/deep/blocked/**"])
    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))
    harness.drain(changes)

    arrived = harness.dir / "pkg" / "deep"
    os.rename(os.fspath(outside), os.fspath(arrived))
    arrived_dir = os.path.realpath(os.fspath(arrived))
    kept_dir = os.path.realpath(os.fspath(arrived / "kept"))
    harness.wait_for(lambda: arrived_dir in _watched(schedules))
    harness.wait_for(lambda: kept_dir in _watched(schedules))
    blocked_dir = os.path.realpath(os.fspath(arrived / "blocked"))
    harness.settle()
    assert blocked_dir not in _watched(schedules)

    entry = arrived / "kept" / "a.md"
    harness.settle()
    harness.touch(os.fspath(entry))
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


def test_a_directory_moved_out_of_the_kept_part_of_the_tree_comes_off_the_observer(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory that leaves the kept part of the tree takes its watches off.

    The watch of a directory ends when the directory leaves the part of the tree
    the filter keeps, and the directories inside it end with it. The directories
    that left hold paths the filter keeps, so the end of their watch, and not the
    filter, is what stops the reports.
    """
    harness, schedules = watched_harness
    entry = harness.make("pkg/deep/a.md")
    harness.make("pkg/deep/deeper/a.md")
    harness.make("pkg/skip/keep.md")
    _, changes = harness.watch(harness.dir, filter=_PLAN_FILTER)
    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))
    deep = harness.dir / "pkg" / "deep"
    deep_dir = os.path.realpath(os.fspath(deep))
    deeper_dir = os.path.realpath(os.fspath(deep / "deeper"))
    harness.wait_for(lambda: deeper_dir in _watched(schedules))
    harness.drain(changes)

    harness.touch(entry)
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}
    changes.clear()

    # `skip` is the directory of the filter that keeps its subtree out, so the
    # moved directory holds paths the filter keeps while standing outside the
    # part of the tree the filter keeps.
    os.rename(os.fspath(deep), os.fspath(harness.dir / "pkg" / "skip" / "deep"))
    # A directory inside a directory that left comes off with it.
    harness.wait_for(lambda: {deep_dir, deeper_dir} <= set(schedules.stopped))
    # A directory that leaves the tree is a change of the kept directory it left,
    # so the watch reports the move. The rule below is about what follows it.
    harness.drain(changes)

    harness.touch(os.fspath(harness.dir / "pkg" / "skip" / "deep" / "a.md"))
    harness.settle()
    harness.settle()
    assert changes == []


def test_a_deleted_directory_comes_off_the_observer(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory deleted from the tree takes its watches off the observer too.

    A deletion is a change of the directories its path stands under, so the
    provider follows it the same way it follows a move: the directory and the
    directories below it come off the observer, and the watch reports the change
    of the kept directory the deleted directory stood in.
    """
    harness, schedules = watched_harness
    harness.make("pkg/deep/deeper/a.md")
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
    harness.wait_for_change(changes)
    assert harness.paths(changes) == {os.fspath(harness.dir)}


def test_a_symlink_inside_the_tree_schedules_its_target_once(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A symbolic link into the tree reaches its target, and never a loop.

    The pass over the tree follows a symbolic link to a directory, which is
    what the recursive schedule does. A link to a directory the pass has already
    found, and a link that points at a directory above it or at its own
    directory, are pruned, which is what keeps the pass finite.
    """
    harness, schedules = watched_harness
    harness.make("pkg/a.md")
    harness.make("pkg/deep/a.md")
    os.symlink(
        "deep", os.fspath(harness.dir / "pkg" / "link"), target_is_directory=True
    )
    os.symlink(
        ".", os.fspath(harness.dir / "pkg" / "deep" / "loop"), target_is_directory=True
    )
    harness.watch(harness.dir, filter=_PLAN_FILTER)

    root = os.path.realpath(os.fspath(harness.dir))
    expected = {
        root,
        os.path.realpath(os.fspath(harness.dir / "pkg")),
        os.path.realpath(os.fspath(harness.dir / "pkg" / "deep")),
    }
    harness.wait_for(lambda: set(_watched(schedules)) == expected)
    scheduled = [path for path, _recursive in schedules.scheduled]
    assert len(scheduled) == len(set(scheduled)), "no directory is watched twice"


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


def test_two_connections_share_one_watch_of_a_directory(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory two connections need goes on the observer once.

    The end of one connection takes its own handler off the shared watch and
    leaves the watch standing for the other, because a watch taken off the
    observer ends the events of every connection that shares it. The last
    connection off a directory is the one that ends its watch.
    """
    harness, schedules = watched_harness
    entry = harness.make("pkg/deep/a.md")

    first, first_changes = harness.watch(harness.dir, filter=_PLAN_FILTER)
    root = os.path.realpath(os.fspath(harness.dir))
    harness.wait_for(lambda: root in _watched(schedules))
    deep_dir = os.path.realpath(os.fspath(harness.dir / "pkg" / "deep"))
    harness.wait_for(lambda: deep_dir in _watched(schedules))
    harness.drain(first_changes)

    second, second_changes = harness.watch(harness.dir, filter=_PLAN_FILTER)
    harness.settle()
    assert [path for path, _recursive in schedules.scheduled].count(deep_dir) == 1, (
        "the second connection joins the watch that stands, instead of making one"
    )

    harness.close(first)
    harness.settle()
    assert deep_dir not in schedules.stopped, (
        "a watch another connection needs stays on the observer"
    )

    harness.touch(os.fspath(entry))
    harness.wait_for_change(second_changes)
    assert harness.paths(second_changes) == {os.fspath(harness.dir)}
    assert first_changes == []

    harness.close(second)
    harness.wait_for(lambda: deep_dir in schedules.stopped)


def test_the_end_of_a_connection_leaves_the_directories_inside_it_to_another_connection(
    watched_harness: tuple[_Harness, _Schedules],
) -> None:
    """A directory stays on the observer while any live connection needs it.

    The watch of the outer directory has no more connection that needs it, and
    the directory inside it is still the whole watch of the inner connection.
    """
    harness, schedules = watched_harness
    entry = harness.make("pkg/deep/a.md")
    deep = harness.dir / "pkg" / "deep"
    deep_dir = os.path.realpath(os.fspath(deep))

    outer, outer_changes = harness.watch(harness.dir)
    harness.wait_for(lambda: deep_dir in _watched(schedules))
    harness.drain(outer_changes)
    inner, inner_changes = harness.watch(deep)
    harness.settle()

    harness.close(outer)
    harness.settle()
    assert deep_dir not in schedules.stopped, (
        "the directory of the inner connection stays on the observer"
    )

    harness.touch(os.fspath(entry))
    harness.wait_for_change(inner_changes)
    assert harness.paths(inner_changes) == {os.fspath(deep)}

    harness.close(inner)
    harness.wait_for(lambda: deep_dir in schedules.stopped)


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
