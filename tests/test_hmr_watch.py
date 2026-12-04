"""The file watch that `Hmr` starts for the directories of its scope.

A test writes module files under `tmp_path`, starts `Hmr` with its watch, reports the
changes of one debounce window, and reads the batches that the flushes queued. The
tests use a `FakeFs` service for the `fs` service and a `ManualClock` for the
debounce, so no test waits for a real file-system event, except the last two, which
use the `watchdog` provider and are marked `slow`. Every test ends its own root
context, because one process holds one active `Hmr` instance.
"""

import contextlib
import importlib
import logging
import os
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from fs_fakes import FakeFs
from hmr_fixtures import STATS, PluginDir
from test_fs_node_watch import SCHEDULE_SECONDS, WAIT_SECONDS

from pycordis import Context, Fiber, ImmediateScheduler
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fs import FsService
from pycordis.fs.watchdog import WatchdogConfig, WatchdogProvider
from pycordis.hmr import Hmr, HmrConfig, ReloadResult, WatchConfig
from pycordis.timer import CLOCK, ManualClock, ThreadingClock, TimerService

DEBOUNCE = 0.05
"""The debounce time of the watch under test, in seconds.

The time is above zero: `ManualClock` holds a call that is due at the current time as
due now, so a debounce of zero would make every change its own window.
"""

# The time the disk test waits after its watch starts, in seconds. An observer that
# looks at the entries of a directory reports what differs from the look before, so a
# change made before the first look gives no event.
POLL_WARMUP = 0.5

# A second scope directory for the test of a rejected transaction. The watch asks for
# it, and no provider mounts it.
UNMOUNTED = os.path.abspath("/pycordis-hmr-watch-test-unmounted")

# A filter that differs from the default, so a watch that ignores the config shows.
FILTER = ("src/**", "!**/.*")


def dep_source(marker: str) -> str:
    """Return the source of a module that exports one value."""
    return f"MARK = {marker!r}\n"


def dependent_source() -> str:
    """Return the source of a component that reports the value of `retry_dep`.

    The component reads the value when the module is evaluated, so the new code of the
    dependency reaches the component only when the dependency is read again.
    """
    return (
        "from retry_dep import MARK\n\n"
        "def apply(ctx, config=None):\n"
        '    ctx.on("hmr-watch/retry", lambda: MARK)\n'
    )


def broken_source() -> str:
    """Return the source of a module that has no component and cannot reload.

    The module keeps its import, so the dependency belongs to the unit. The name
    `apply` holds a string, which gives no component, so the transaction aborts the
    unit and both modules come back.
    """
    return "from retry_dep import MARK\napply = 'not a component'\n"


def component_source(marker: str, key: str = "value") -> str:
    """Return the source of a component that reports `marker` on the event `key`."""
    return (
        f"MARK = {marker!r}\n\n"
        "def apply(ctx, config=None):\n"
        f'    ctx.on("hmr-watch/{key}", lambda: MARK)\n'
    )


def counted_source(marker: str, name: str) -> str:
    """Return the source of a component that records each start in `STATS`.

    The component reports `marker` on the event `name`, and appends `name` to the
    list `STATS["starts"]` each time its function runs, so a test can tell which
    components a transaction restarted.
    """
    return (
        "from hmr_fixtures import STATS\n\n"
        f"MARK = {marker!r}\n\n"
        "def apply(ctx, config=None):\n"
        f'    STATS.setdefault("starts", []).append({name!r})\n'
        f'    ctx.on("hmr-watch/{name}", lambda: MARK)\n'
    )


def gated_source(marker: str, key: str) -> str:
    """Return the source of a component whose unload a test can hold.

    The component reports the value of `gate_dep` with its own `marker`, so one read
    tells whether the new code of both modules is in place. The unload hook returns
    `gate.HOLD`, so a transaction that moves this component waits while the test holds
    that `Deferred`, and stays in flight.
    """
    return (
        "import gate\n"
        "from gate_dep import MARK\n\n"
        f"MARK = MARK + '-{marker}'\n\n"
        "def apply(ctx, config=None):\n"
        f'    ctx.on("hmr-watch/{key}", lambda: MARK)\n'
        "    return lambda: gate.HOLD\n"
    )


END_SECONDS = 5.0
"""The time the fixture that ends the roots waits for the `Hmr` slot, in seconds."""

_roots: list[Context] = []
"""The root contexts that the tests of this file started."""

CHECK_SCOPE = os.path.abspath("/pycordis-hmr-watch-check")
"""A path that exists nowhere, for the root context that checks the `Hmr` slot."""


def no_hmr_is_taken() -> bool:
    """Return whether a new `Hmr` can start in this process.

    One `Hmr` runs in one process, and the service for `hmr` reports another instance
    as an error. A disposal that waits for another thread ends when the scheduler
    serves the rest of it, so a test that uses a real provider serves its scheduler
    before it ends. The check starts the service in a root context of its own, with the
    watch off, and ends it again.
    """
    check = Context(ImmediateScheduler())
    fiber = check.use(
        Hmr, HmrConfig(scope=(CHECK_SCOPE,), watch=WatchConfig(enabled=False))
    )
    # A taken `Hmr` does not raise: its fiber fails and records the error.
    taken = fiber.error is not None
    check.fiber.dispose()
    return not taken


@pytest.fixture(autouse=True)
def leave_no_hmr() -> Iterator[None]:
    """End every root context that a test started and did not end.

    A test that fails before its last line leaves the one active `Hmr` of the process
    taken, so every later test of the file fails for that reason. This fixture ends the
    contexts that the tests left, after each test. The end of a context that has a real
    provider finishes when its scheduler serves the work of the provider thread, so the
    fixture serves each scheduler until the slot is free, or fails after `END_SECONDS`.
    """
    yield
    left = list(_roots)
    _roots.clear()
    for context in left:
        context.fiber.dispose()
    deadline = time.monotonic() + END_SECONDS
    while not no_hmr_is_taken():
        assert time.monotonic() < deadline, (
            "a test of this file left this process with a taken HMR"
        )
        for context in left:
            with contextlib.suppress(TimeoutError):
                context.scheduler.serve(lambda: False, timeout=0.05)


@dataclass
class Watched:
    """One rooted `Hmr` whose watch runs, and the parts a test reaches.

    Attributes:
        root: The root context. The test ends it with `root.fiber.dispose()`.
        hmr: The `Hmr` service.
        fiber: The fiber of `Hmr`, which ends the watch with it.
        fs: The `fs` service that the watch reads, which reports the changes the test
            asks for. `None` when the test provides its own `fs` service.
        clock: The clock that the debounce timer reads.
        plugins: The directory that the scope covers and that the test writes.
        batches: The paths of each `reconcile` call of the watch, one sorted list per
            call.
        errors: The errors that the next `reconcile` calls raise, in order. A test adds
            one to stand for a transaction that rejects.
    """

    root: Context
    hmr: Hmr
    fiber: Fiber
    clock: ManualClock
    plugins: PluginDir
    fs: FakeFs | None = None
    batches: list[list[str]] = field(default_factory=list)
    errors: list[BaseException] = field(default_factory=list)


def start_watch(
    plugins: PluginDir,
    *,
    scope: tuple[str, ...] | None = None,
    files: tuple[str, ...] | None = None,
    debounce: float = DEBOUNCE,
    enabled: bool = True,
    host_modules: frozenset[str] = frozenset(),
    timer: bool = True,
    fs: type | None = FakeFs,
    prepare: Callable[[Context], None] | None = None,
) -> Watched:
    """Return a new root context that runs `Hmr` with the watch on unless `enabled`.

    The context reads a `FakeFs` service and a `ManualClock`, so a test reports a
    change with `fs.change` and ends one debounce window with `clock.advance`. Each
    `reconcile` call that the watch makes records its paths in `batches` and then runs
    as usual. `timer` leaves out the `timer` service. `fs` gives the class that provides
    the `fs` service, and `None` leaves the service out for a test that gives it with
    `prepare`, which finishes the context before `Hmr` loads. The caller ends the
    context with `root.fiber.dispose()`.
    """
    clock = ManualClock()
    root = Context(ImmediateScheduler())
    _roots.append(root)
    root.provide(CLOCK, clock)
    if timer:
        root.use(TimerService)
    if fs is not None:
        root.use(fs)
    if prepare is not None:
        prepare(root)
    config = HmrConfig(
        scope=(str(plugins.path),) if scope is None else scope,
        host_modules=host_modules,
        watch=WatchConfig(
            enabled=enabled,
            files=WatchConfig().files if files is None else files,
            debounce=debounce,
        ),
    )
    fiber = root.use(Hmr, config)
    hmr = root["hmr"]
    watched = Watched(
        root=root,
        hmr=hmr,
        fiber=fiber,
        clock=clock,
        plugins=plugins,
        fs=None if fs is None else root["fs"],
    )
    reconcile = hmr.reconcile

    def record(
        changes: Callable[[], Iterable[str | os.PathLike[str]]],
    ) -> Deferred[ReloadResult]:
        watched.batches.append(sorted(str(path) for path in changes()))
        if watched.errors:
            raise watched.errors.pop(0)
        return reconcile(changes)

    hmr.reconcile = record
    _roots.append(root)
    return watched


def watch_paths(watched: Watched) -> list[tuple[str, tuple[str, ...]]]:
    """Return the path and the filter of each watch that the service asked for."""
    assert watched.fs is not None
    return [(watch.path, watch.options.filter or ()) for watch in watched.fs.watches]


def serve(
    root: Context, seconds: float, until: Callable[[], bool] | None = None
) -> None:
    """Serve the scheduler of `root` for `seconds`, or until `until` holds.

    A provider that stops a worker thread gives up its work to that thread, and the end
    of a root context finishes when the scheduler serves what the thread submits. This
    helper serves that work for as long as `seconds` passes, or until `until` holds.
    """
    stop = until or (lambda: False)
    deadline = time.monotonic() + seconds
    while not stop() and time.monotonic() < deadline:
        with contextlib.suppress(TimeoutError):
            root.scheduler.serve(lambda: False, timeout=0.05)


def pump(watched: Watched, until: Callable[[], bool], seconds: float) -> None:
    """Run the scheduler and the clock of `watched` until `until` holds.

    A report of a file-system event comes from the worker thread of the provider and
    reaches the context through the scheduler, while the debounce of the watch waits on
    the clock. The test runs both, and fails if `seconds` pass with no report.
    """
    scheduler = watched.root.scheduler
    deadline = time.monotonic() + seconds
    while not until():
        with contextlib.suppress(TimeoutError):
            scheduler.serve(lambda: False, timeout=0.05)
        watched.clock.advance(DEBOUNCE)
        if time.monotonic() >= deadline:
            pytest.fail(f"the watch gave no report within {seconds} seconds")


def run_window(watched: Watched, seconds: float) -> None:
    """Serve the scheduler and advance the debounce clock of `watched` for `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        serve(watched.root, 0.05)
        watched.clock.advance(DEBOUNCE)


@pytest.mark.upstream("hmr/watch.spec.ts::Hmr with fs::watches `files` in `base`")
@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::base::defaults to the working directory "
    "without a context directory"
)
@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::does not watch with empty `files`"
)
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param(
            lambda where: {"scope": (where, UNMOUNTED), "files": FILTER},
            lambda where: [(where, FILTER), (UNMOUNTED, FILTER)],
            id="one-watch-per-scope-directory-with-the-configured-filter",
        ),
        pytest.param(
            lambda where: {"scope": ()},
            lambda where: [(os.getcwd(), WatchConfig().files)],
            # The default scope makes the module graph read the working directory, so
            # the call takes longer as the process loads more modules.
            marks=pytest.mark.slow,
            id="the-working-directory-without-a-scope",
        ),
        pytest.param(lambda where: {"files": ()}, lambda where: [], id="empty-files"),
        pytest.param(
            lambda where: {"enabled": False}, lambda where: [], id="not-enabled"
        ),
    ],
)
def test_the_watch_covers_the_scope_directories_with_the_configured_filter(
    plugins: PluginDir,
    options: Callable[[str], dict[str, Any]],
    expected: Callable[[str], list[tuple[str, tuple[str, ...]]]],
) -> None:
    """The watch asks the `fs` service for one watch per scope directory, with the
    `files` of the config as the filter. Without a scope it covers the working
    directory, the directory that the default module graph uses, and with the watch
    off or with empty `files` it asks for nothing."""
    where = str(plugins.path)
    watched = start_watch(plugins, **options(where))
    assert watch_paths(watched) == expected(where)
    watched.root.fiber.dispose()


@pytest.mark.parametrize(
    "entry", ["plugins", "./plugins", "plugins/../plugins"], ids=str
)
def test_a_relative_scope_entry_is_relative_to_the_working_directory_at_the_start(
    plugins: PluginDir, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A relative scope entry becomes a normalized absolute path at the start of the
    service, so a later change of the working directory does not move the watch."""
    monkeypatch.chdir(plugins.path.parent)
    watched = start_watch(plugins, scope=(entry,))
    monkeypatch.chdir(plugins.path.parent.parent)
    assert watch_paths(watched) == [(str(plugins.path), WatchConfig().files)]
    watched.root.fiber.dispose()


def test_the_watch_loads_when_both_services_exist(plugins: PluginDir) -> None:
    """A service that is missing holds the watch. The watch starts once the `fs`
    service and the `timer` service both have a provider."""
    watched = start_watch(plugins, timer=False)
    assert watched.fs is not None
    assert watched.fs.watches == []

    watched.root.use(TimerService)
    assert watch_paths(watched) == [(str(plugins.path), WatchConfig().files)]
    watched.root.fiber.dispose()


@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::reconciles the changes of one debounce window "
    "as a batch"
)
def test_the_changes_of_one_debounce_window_reload_in_one_transaction(
    plugins: PluginDir,
) -> None:
    """The changes that the watch holds at the end of one debounce window reload in one
    transaction, and a window with no change starts no transaction."""
    first = plugins.write("batch_first.py", component_source("v1", key="first"))
    second = plugins.write("batch_second.py", component_source("v1", key="second"))
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("batch_first").apply)
    root.use(importlib.import_module("batch_second").apply)
    assert (root.bail("hmr-watch/first"), root.bail("hmr-watch/second")) == ("v1", "v1")

    plugins.write("batch_first.py", component_source("v2", key="first"))
    plugins.write("batch_second.py", component_source("v2", key="second"))
    assert watched.fs is not None
    # Each change restarts the wait, so a change inside the window moves its end.
    watched.fs.change(first)
    watched.clock.advance(DEBOUNCE * 0.6)
    watched.fs.change(second)
    watched.clock.advance(DEBOUNCE * 0.6)
    assert watched.batches == []
    watched.clock.advance(DEBOUNCE * 0.6)

    assert (root.bail("hmr-watch/first"), root.bail("hmr-watch/second")) == ("v2", "v2")
    assert watched.batches == [[str(first), str(second)]]
    watched.clock.advance(DEBOUNCE)
    assert len(watched.batches) == 1
    root.fiber.dispose()


@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::retries the changes of a failed batch with the "
    "next one"
)
def test_a_failed_batch_retries_its_paths_with_the_next_one(
    plugins: PluginDir,
) -> None:
    """The paths that concern a module of an aborted unit go into the next batch,
    because that module keeps the code that the aborted transaction did not apply.

    A path concerns a module when it is the file of the module, so the files of the
    unit come back in the next batch.
    """
    dep = plugins.write("retry_dep.py", dep_source("v1"))
    module = plugins.write("retry_mod.py", dependent_source())
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("retry_mod").apply)
    assert root.bail("hmr-watch/retry") == "v1"
    first = [str(dep), str(module)]

    # One window: the dependency changes, and the component no longer comes from a
    # function, so the unit aborts and its modules come back.
    plugins.write("retry_dep.py", dep_source("v2"))
    plugins.write("retry_mod.py", broken_source())
    assert watched.fs is not None
    for path in first:
        watched.fs.change(path)
    watched.clock.advance(DEBOUNCE)
    assert root.bail("hmr-watch/retry") == "v1"

    # The next window only repairs the component. The path of the dependency comes
    # back with it, because the restored module still holds the old code.
    plugins.write("retry_mod.py", dependent_source())
    watched.fs.change(module)
    watched.clock.advance(DEBOUNCE)

    assert watched.batches == [sorted(first), sorted({*first, str(module)})]
    assert root.bail("hmr-watch/retry") == "v2"
    root.fiber.dispose()


def test_a_deleted_module_file_is_not_retried(plugins: PluginDir) -> None:
    """A unit that aborts because its file is gone keeps nothing for the next batch.

    The file has no new code to read. The component keeps its old code, and a file
    that comes back is reported as a change of its own.
    """
    module = plugins.write("gone_mod.py", component_source("v1", key="gone"))
    other = plugins.write("other_mod.py", component_source("v1", key="other"))
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("gone_mod").apply)
    assert watched.fs is not None

    module.unlink()
    watched.fs.change(module)
    watched.clock.advance(DEBOUNCE)
    watched.fs.change(other)
    watched.clock.advance(DEBOUNCE)

    assert watched.batches == [[str(module)], [str(other)]]
    assert root.bail("hmr-watch/gone") == "v1"
    root.fiber.dispose()


def test_a_transaction_that_rejects_keeps_its_whole_batch(
    plugins: PluginDir,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A transaction that rejects gives one warning, and every path of its batch goes
    into the next window.

    Upstream reports a change that its fake service has no provider for, which makes
    its `reconcile` reject (`hmr/tests/watch.spec.ts`). The `fs` service of pycordis
    rejects such a path when the watch starts, so the test makes the transaction
    reject.
    """
    watched = start_watch(plugins, scope=(str(plugins.path), UNMOUNTED))
    file = plugins.write("reject_mod.py", component_source("v1", key="reject"))
    watched.errors.append(CordisError("test: the transaction rejected"))
    assert watched.fs is not None
    watched.fs.change(file)
    watched.clock.advance(DEBOUNCE)
    assert watched.batches == [[str(file)]]

    # The next window brings the paths of the rejected batch back with its own change.
    second = plugins.write("reject_second.py", component_source("v1", key="second"))
    root = watched.root
    root.use(importlib.import_module("reject_second").apply)
    watched.fs.change(second)
    with caplog.at_level(logging.WARNING, logger="pycordis.hmr"):
        watched.clock.advance(DEBOUNCE)

    assert watched.batches == [[str(file)], [str(file), str(second)]]
    assert root.bail("hmr-watch/second") == "v1"
    assert "test: the transaction rejected" in caplog.text
    root.fiber.dispose()


def test_the_watch_ends_with_the_service(plugins: PluginDir) -> None:
    """When the fiber of `Hmr` ends, the watch stops reporting, and a window that is
    still open does not reload."""
    file = plugins.write("ends_mod.py", component_source("v1", key="ends"))
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("ends_mod").apply)
    assert watched.fs is not None
    plugins.write("ends_mod.py", component_source("v2", key="ends"))
    watched.fs.change(file)

    watched.fiber.dispose()
    watched.fs.change(file)
    watched.clock.advance(DEBOUNCE)

    assert watched.batches == []
    assert root.bail("hmr-watch/ends") == "v1"
    root.fiber.dispose()


@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::only reports a change to a host module"
)
def test_a_change_of_a_host_module_only_reports_the_change(
    plugins: PluginDir,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The service reports a host module as one line of one warning, and the module
    keeps its old code."""
    file = plugins.write("host_mod.py", component_source("v1", key="host"))
    watched = start_watch(plugins, host_modules=frozenset({"host_mod"}))
    root = watched.root
    root.use(importlib.import_module("host_mod").apply)
    assert root.bail("hmr-watch/host") == "v1"

    plugins.write("host_mod.py", component_source("v2", key="host"))
    assert watched.fs is not None
    watched.fs.change(file)
    with caplog.at_level(logging.WARNING, logger="pycordis.hmr"):
        watched.clock.advance(DEBOUNCE)

    assert root.bail("hmr-watch/host") == "v1"
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert len(lines) == 1
    assert lines[0].startswith("skipped changes, which apply after a restart:")
    assert "host_mod (host-module)" in lines[0]
    root.fiber.dispose()


def test_a_window_that_opens_while_a_transaction_runs_waits_for_it(
    plugins: PluginDir,
    request: pytest.FixtureRequest,
) -> None:
    """A flush follows the handling of the flush before it, so a window that opens
    while a transaction runs reloads after that transaction ends.

    The upstream case of the same name keeps its transaction in flight inside a module
    top-level `await` (`hmr/tests/watch.spec.ts`), which module evaluation in Python
    has no form of. The test keeps the transaction in flight in the unload hook of a
    component, so the abort of the upstream case is not part of it; the retry after an
    abort is the subject of `test_a_failed_batch_retries_its_paths_with_the_next_one`.
    """
    dep = plugins.write("gate_dep.py", dep_source("v1"))
    plugins.write("gate.py", "HOLD = None\n")
    module = plugins.write("gate_mod.py", gated_source("v1", "gated"))
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("gate_mod").apply)
    assert root.bail("hmr-watch/gated") == "v1-v1"
    assert watched.fs is not None
    gate = importlib.import_module("gate")
    gate.HOLD = Deferred[None]()
    # The unload waits for this `Deferred`, so the hold is given up before the root
    # context is ended, also when the test fails.
    request.addfinalizer(lambda: setattr(gate, "HOLD", None))

    # The first window changes the dependency. The transaction also moves the component,
    # and the unload of its old fiber waits for the hold.
    plugins.write("gate_dep.py", dep_source("v2"))
    watched.fs.change(dep)
    watched.clock.advance(DEBOUNCE)
    assert watched.batches == [[str(dep)]]

    # The second window opens while that transaction runs, and waits with its flush.
    plugins.write("gate_mod.py", gated_source("v2", "gated"))
    watched.fs.change(module)
    watched.clock.advance(DEBOUNCE)
    assert watched.batches == [[str(dep)]]

    gate.HOLD.resolve(None)
    watched.clock.advance(DEBOUNCE)
    assert watched.batches == [[str(dep)], [str(module)]]
    assert root.bail("hmr-watch/gated") == "v2-v2"
    gate.HOLD = None
    root.fiber.dispose()


@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::reloads a component when its file changes on disk"
)
@pytest.mark.slow
def test_a_file_change_on_disk_reloads_the_component(plugins: PluginDir) -> None:
    """The `watchdog` provider reports the change of the file, and the watch reloads the
    component that the file exports."""

    def provide_fs(context: Context) -> None:
        """Give the context the `fs` service and a provider for its scope directory."""
        context.use(FsService)
        context.use(WatchdogProvider, WatchdogConfig(mount=str(plugins.path)))

    watched = start_watch(plugins, fs=None, prepare=provide_fs)
    root = watched.root
    plugins.write("disk_mod.py", component_source("v1", key="disk"))
    root.use(importlib.import_module("disk_mod").apply)
    assert root.bail("hmr-watch/disk") == "v1"

    pump(watched, lambda: True, POLL_WARMUP)
    plugins.write("disk_mod.py", component_source("v2", key="disk"))
    pump(watched, lambda: root.bail("hmr-watch/disk") == "v2", WAIT_SECONDS)
    root.fiber.dispose()
    # The `fs` provider stops its worker thread on its own thread, so the end of the
    # root context finishes in later steps. Those steps also release the `Hmr` of the
    # process, which every later test of the session needs.
    serve(root, 0.2)


@pytest.mark.slow
def test_a_file_change_on_disk_reloads_only_the_component_of_that_file(
    plugins: PluginDir,
) -> None:
    """The provider reports the changed file, so one edit starts one transaction that
    reloads the component of that file and leaves the other component of the scope
    running.

    A report of the scope directory would select the modules of both components. The
    reload of a module also writes under `__pycache__`, which the default filter keeps
    out, so that write starts no second transaction.
    """

    def provide_fs(context: Context) -> None:
        """Give the context the `fs` service and a provider for its scope directory."""
        context.use(FsService)
        context.use(WatchdogProvider, WatchdogConfig(mount=str(plugins.path)))

    edited = plugins.write("pair_edited.py", counted_source("v1", "pair_edited"))
    plugins.write("pair_other.py", counted_source("v1", "pair_other"))
    watched = start_watch(plugins, fs=None, prepare=provide_fs)
    root = watched.root
    root.use(importlib.import_module("pair_edited").apply)
    root.use(importlib.import_module("pair_other").apply)
    assert STATS["starts"] == ["pair_edited", "pair_other"]

    # The observer can report the writes that came just before its schedule. The
    # test lets those reports and their reloads end, and starts from there.
    run_window(watched, SCHEDULE_SECONDS)
    watched.batches.clear()
    started = len(STATS["starts"])
    plugins.write("pair_edited.py", counted_source("v2", "pair_edited"))
    pump(watched, lambda: root.bail("hmr-watch/pair_edited") == "v2", WAIT_SECONDS)
    # A late second report of the same write would start a second transaction.
    run_window(watched, SCHEDULE_SECONDS)

    assert watched.batches == [[str(edited)]]
    assert STATS["starts"][started:] == ["pair_edited"]
    assert root.bail("hmr-watch/pair_other") == "v1"
    root.fiber.dispose()
    serve(root, 0.2)


@pytest.mark.slow
def test_the_watch_reloads_with_a_real_clock(
    plugins: PluginDir, request: pytest.FixtureRequest
) -> None:
    """The watch loads and reloads with the clock of a thread and a real event source.

    The cases that drive one debounce window advance a `ManualClock`. A host reads the
    clock of the `timer` service instead, so this case covers that shape: the debounce
    timer waits on a thread and ends on its own, and the report of the provider and the
    send of the debounce reach the context when the test serves the scheduler.
    """
    plugins.write("clock_mod.py", component_source("v1", key="clock"))
    root = Context(ImmediateScheduler())
    clock = ThreadingClock(root.scheduler)
    # The code that makes a `ThreadingClock` closes it, after the root context is ended.
    # Its thread lives with the name `pycordis-clock` until then, which the rest of the
    # session of tests can see.
    request.addfinalizer(lambda: clock.close(timeout=5.0))
    root.provide(CLOCK, clock)
    root.use(TimerService)
    root.use(FsService)
    root.use(WatchdogProvider, WatchdogConfig(mount=str(plugins.path)))
    watch = WatchConfig(enabled=True, debounce=0.05)
    root.use(Hmr, HmrConfig(scope=(str(plugins.path),), watch=watch))
    _roots.append(root)
    root.use(importlib.import_module("clock_mod").apply)
    assert root.bail("hmr-watch/clock") == "v1"

    # The watch loads while the first poll of the provider runs, so that poll reports no
    # file the test wrote before the watch started.
    serve(root, POLL_WARMUP)
    plugins.write("clock_mod.py", component_source("v2", key="clock"))
    serve(root, WAIT_SECONDS, until=lambda: root.bail("hmr-watch/clock") == "v2")
    assert root.bail("hmr-watch/clock") == "v2"
    root.fiber.dispose()
    serve(root, 0.2)
    clock.close(timeout=5.0)
