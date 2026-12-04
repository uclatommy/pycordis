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
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from fs_fakes import FakeFs
from hmr_fixtures import PluginDir, hmr_class
from test_fs_node_watch import WAIT_SECONDS

from pycordis import Context, Fiber, ImmediateScheduler
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fs import FsService
from pycordis.fs.watchdog import WatchdogConfig, WatchdogProvider
from pycordis.hmr import Hmr, HmrConfig, ImportRunner, ReloadResult, WatchConfig
from pycordis.timer import CLOCK, ManualClock, TimerService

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
    run_imports: ImportRunner | None = None,
) -> Watched:
    """Return a new root context that runs `Hmr` with the watch on unless `enabled`.

    The context reads a `FakeFs` service and a `ManualClock`, so a test reports a
    change with `fs.change` and ends one debounce window with `clock.advance`. Each
    `reconcile` call that the watch makes records its paths in `batches` and then runs
    as usual. `timer` leaves out the `timer` service. `fs` gives the class that provides
    the `fs` service, and `None` leaves the service out for a test that gives it with
    `prepare`, which finishes the context before `Hmr` loads. `run_imports` gives
    `Hmr` its import runner. The caller ends the context with `root.fiber.dispose()`.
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
    fiber = root.use(hmr_class(run_imports), config)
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


@pytest.mark.upstream("hmr/watch.spec.ts::Hmr with fs::watches `files` in `base`")
@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::base::defaults to the working directory "
    "without a context directory"
)
@pytest.mark.upstream(
    "hmr/watch.spec.ts::Hmr with fs::does not watch with empty `files`"
)
@pytest.mark.parametrize(
    ("options", "expected", "warns"),
    [
        pytest.param(
            lambda where: {"scope": (where, UNMOUNTED), "files": FILTER},
            lambda where: [(where, FILTER), (UNMOUNTED, FILTER)],
            False,
            id="one-watch-per-scope-directory-with-the-configured-filter",
        ),
        pytest.param(
            lambda where: {"scope": ()},
            lambda where: [(os.getcwd(), WatchConfig().files)],
            False,
            # The default scope makes the module graph read the working directory, so
            # the call takes longer as the process loads more modules.
            marks=pytest.mark.slow,
            id="the-working-directory-without-a-scope",
        ),
        pytest.param(
            lambda where: {"files": ()}, lambda where: [], True, id="empty-files"
        ),
        pytest.param(
            lambda where: {"enabled": False}, lambda where: [], False, id="not-enabled"
        ),
    ],
)
def test_the_watch_covers_the_scope_directories_with_the_configured_filter(
    plugins: PluginDir,
    caplog: pytest.LogCaptureFixture,
    options: Callable[[str], dict[str, Any]],
    expected: Callable[[str], list[tuple[str, tuple[str, ...]]]],
    warns: bool,
) -> None:
    """The watch asks the `fs` service for one watch per scope directory, with the
    `files` of the config as the filter. Without a scope it covers the working
    directory, the directory that the default module graph uses, and with the watch
    off or with empty `files` it asks for nothing. An enabled watch with empty `files`
    logs a warning, because the host asked for a watch that does not start."""
    where = str(plugins.path)
    with caplog.at_level(logging.WARNING, logger="pycordis.hmr"):
        watched = start_watch(plugins, **options(where))
    assert watch_paths(watched) == expected(where)
    assert ("the watch is enabled with empty files" in caplog.text) == warns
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


@pytest.mark.parametrize("service", [TimerService, FakeFs], ids=["timer", "fs"])
def test_the_batch_outlives_a_change_of_the_fs_or_timer_provider(
    plugins: PluginDir, service: type
) -> None:
    """A new provider of `fs` or `timer` restarts the watch, and the watch keeps the
    paths it held: the change of a window that the old provider left open reloads, and
    the paths of an aborted unit come back with it."""
    dep = plugins.write("outlive_dep.py", dep_source("v1"))
    module = plugins.write(
        "outlive_mod.py", dependent_source().replace("retry_dep", "outlive_dep")
    )
    fibers: list[Fiber] = []
    watched = start_watch(
        plugins,
        timer=service is not TimerService,
        fs=None if service is FakeFs else FakeFs,
        prepare=lambda context: fibers.append(context.use(service)),
    )
    root = watched.root
    root.use(importlib.import_module("outlive_mod").apply)
    first = sorted([str(dep), str(module)])

    # The unit aborts, so the watch keeps both of its paths.
    plugins.write("outlive_dep.py", dep_source("v2"))
    plugins.write("outlive_mod.py", broken_source().replace("retry_dep", "outlive_dep"))
    for path in first:
        root["fs"].change(path)
    watched.clock.advance(DEBOUNCE)
    assert root.bail("hmr-watch/retry") == "v1"

    # The repair of the component arrives, and the provider changes inside its window.
    plugins.write(
        "outlive_mod.py", dependent_source().replace("retry_dep", "outlive_dep")
    )
    root["fs"].change(module)
    watched.clock.advance(DEBOUNCE / 2)
    fibers[0].dispose()
    root.use(service)
    watched.clock.advance(DEBOUNCE)

    assert watched.batches == [first, first]
    assert root.bail("hmr-watch/retry") == "v2"
    root.fiber.dispose()


def test_windows_that_end_during_a_transaction_reload_together_after_it(
    plugins: PluginDir,
) -> None:
    """Each flush waits for the flush before it. Two windows that end while a
    transaction runs leave their changes to the first flush after it, and the flush
    of the second window finds no change of its own and starts no transaction."""
    held: list[tuple[Callable[[], None], Deferred[None]]] = []

    def hold(job: Callable[[], None]) -> Deferred[None]:
        done = Deferred[None]()
        held.append((job, done))
        return done

    files = [
        plugins.write(f"held_{key}.py", component_source("v1", key=f"held-{key}"))
        for key in "abc"
    ]
    watched = start_watch(plugins, run_imports=hold)
    root = watched.root
    for key in "abc":
        root.use(importlib.import_module(f"held_{key}").apply)
    assert watched.fs is not None
    for file in files:
        watched.fs.change(file)
        watched.clock.advance(DEBOUNCE)
    assert watched.batches == [[str(files[0])]]

    while held:
        job, done = held.pop()
        job()
        done.resolve(None)

    assert watched.batches == [[str(files[0])], sorted(str(f) for f in files[1:])]
    root.fiber.dispose()


def test_a_module_that_leaves_sys_modules_before_the_retry_is_not_retried(
    plugins: PluginDir,
) -> None:
    """A path stays for a later batch only while a module of the aborted unit that
    has the path is loaded. A module that another party removes from `sys.modules`
    when the transaction ends takes its path out of the retry."""
    dep = plugins.write("leave_dep.py", dep_source("v1"))
    module = plugins.write(
        "leave_mod.py", dependent_source().replace("retry_dep", "leave_dep")
    )
    other = plugins.write("leave_other.py", dep_source("v1"))
    watched = start_watch(plugins)
    root = watched.root
    root.use(importlib.import_module("leave_mod").apply)
    record = watched.hmr.reconcile

    def drop_after(changes: Callable[[], Iterable[str]]) -> Deferred[ReloadResult]:
        done = record(changes)
        done.add_done_callback(lambda _: sys.modules.pop("leave_dep", None))
        return done

    watched.hmr.reconcile = drop_after  # type: ignore[method-assign]
    plugins.write("leave_dep.py", dep_source("v2"))
    plugins.write("leave_mod.py", broken_source().replace("retry_dep", "leave_dep"))
    assert watched.fs is not None
    for path in (dep, module):
        watched.fs.change(path)
    watched.clock.advance(DEBOUNCE)
    watched.fs.change(other)
    watched.clock.advance(DEBOUNCE)

    assert watched.batches[1] == sorted([str(module), str(other)])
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
