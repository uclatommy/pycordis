"""`Hmr` with an import runner that runs the import job on another thread.

The module code of a test waits on an event while it imports, so the job stays on its
thread until the test sets the event, and the test does what an owner step does in
that time.
"""

import importlib
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import check_well_formed
from hmr_fixtures import (
    JOIN_TIMEOUT,
    STATS,
    PluginDir,
    ThreadRunner,
    hmr_class,
    settle,
)

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import Fiber, FiberState
from pycordis.hmr import Hmr, HmrConfig, ReloadResult
from pycordis.scheduler import FramePumpScheduler

pytestmark = pytest.mark.parametrize("import_runner", ["thread"], indirect=True)

GATE = """
    STATS["started"].set()
    STATS["release"].wait(5)
"""
"""Module code that holds the import job on its thread until the test releases it."""


def source(value: str, before: str = "") -> str:
    """Return a plugin module that answers `answer` with `value` after `before` ran."""
    return (
        "from hmr_fixtures import STATS\n"
        + textwrap.dedent(before)
        + textwrap.dedent(f"""
        def apply(ctx, config=None):
            ctx.on("answer", lambda: "{value}")
        """)
    )


class Host:
    """A root context with `Hmr` over a plugin directory and a thread runner."""

    def __init__(
        self, ctx: Context, plugins: PluginDir, runner: ThreadRunner | None
    ) -> None:
        assert runner is not None
        self.ctx = ctx
        self.plugins = plugins
        self.runner = runner
        self.fiber = ctx.use(hmr_class(runner), HmrConfig(scope=(str(plugins.path),)))
        self.hmr: Hmr = ctx.get("hmr")

    def load(self, name: str) -> Fiber:
        """Write the module `name` with the answer `v1` and run its `apply`."""
        self.plugins.write(f"{name}.py", source("v1"))
        return self.ctx.use(__import__(name).apply)

    def change(self, name: str, value: str, before: str = "") -> Path:
        """Write a new version of the module `name`, and return its file."""
        return self.plugins.write(f"{name}.py", source(value, before))

    def start(self, *paths: Path) -> Deferred[ReloadResult]:
        """Start a transaction whose job waits, and return when the job waits."""
        pending = self.hmr.reconcile(lambda: list(paths))
        assert STATS["started"].wait(JOIN_TIMEOUT)
        return pending

    def finish(self, pending: Deferred[ReloadResult]) -> ReloadResult:
        """Release the job, and run the scheduler until the transaction ends."""
        STATS["release"].set()
        return settle(self.ctx.scheduler, pending)

    def answer(self) -> Any:
        return self.ctx.bail("answer")


@pytest.fixture
def host(
    root: Context, plugins: PluginDir, import_runner: ThreadRunner | None
) -> Iterator[Host]:
    STATS["started"] = threading.Event()
    STATS["release"] = threading.Event()
    host = Host(root, plugins, import_runner)
    yield host
    # a test that fails while the job waits must not leave its thread blocked
    STATS["release"].set()
    host.fiber.dispose()


@pytest.mark.contract("REG-WELLFORMED")
@pytest.mark.divergence("hmr-import-thread")
def test_owner_steps_run_while_the_import_waits_on_another_thread(
    plugins: PluginDir, import_runner: ThreadRunner | None, request: Any
) -> None:
    assert import_runner is not None
    pump = FramePumpScheduler()
    root = Context(pump)
    hmr_fiber = root.use(
        hmr_class(import_runner), HmrConfig(scope=(str(plugins.path),))
    )
    request.addfinalizer(lambda: (hmr_fiber.dispose(), pump.pump(1000)))
    STATS["started"], STATS["release"] = threading.Event(), threading.Event()
    request.addfinalizer(STATS["release"].set)
    plugins.write("frames.py", source("v1"))
    fiber = root.use(__import__("frames").apply)
    pump.pump(1000)
    path = plugins.write("frames.py", source("v2", GATE))

    pending = root.get("hmr").reconcile(lambda: [path])
    assert STATS["started"].wait(JOIN_TIMEOUT)
    frames: list[int] = []
    for frame in range(3):
        pump.submit(lambda frame=frame: frames.append(frame))
        pump.pump(10)
        check_well_formed(root, frame)

    # the frames ran, and the old fiber served until the new code was ready
    assert (frames, pending.done()) == ([0, 1, 2], False)
    assert (fiber.state, root.bail("answer")) == (FiberState.ACTIVE, "v1")
    STATS["release"].set()
    import_runner.join()
    pump.pump(1000)

    assert pending.result().settled == [fiber]
    assert root.bail("answer") == "v2"
    check_well_formed(root, 3)


@pytest.mark.parametrize("looked_up", [False, True], ids=["plain", "lookup-first"])
@pytest.mark.parametrize("end", ["abort", "rollback"])
def test_a_module_that_the_owner_thread_imports_during_the_job_stays_loaded(
    host: Host, plugins: PluginDir, end: str, looked_up: bool
) -> None:
    plugins.write("bystander.py", "value = 1\n")
    plugins.write("fresh.py", "value = 1\n")
    fiber = host.load("entry")
    module = sys.modules["entry"]
    before = dict(sys.modules)
    # an abort ends the unit; a runner that rejects after its job ends the transaction
    tail = "raise RuntimeError('entry failed')" if end == "abort" else "import fresh"
    # the job can look the name up before the owner thread imports it
    lookup = "    import importlib.util\n    importlib.util.find_spec('bystander')\n"
    path = host.change(
        "entry", "v2", f"{lookup if looked_up else ''}{GATE}    {tail}\n"
    )
    host.runner.error = None if end == "abort" else RuntimeError("runner failed")

    pending = host.start(path)
    importlib.import_module("bystander")
    if end == "abort":
        assert [abort.modules for abort in host.finish(pending).aborted] == [["entry"]]
    else:
        with pytest.raises(RuntimeError, match="runner failed"):
            host.finish(pending)

    assert sys.modules == {**before, "bystander": sys.modules["bystander"]}
    assert sys.modules["entry"] is module
    assert (fiber.state, host.answer()) == (FiberState.ACTIVE, "v1")


@pytest.mark.divergence("hmr-import-thread")
def test_a_dispose_of_hmr_during_the_job_rolls_back_and_frees_the_place_after_it(
    host: Host,
) -> None:
    scheduler = host.ctx.scheduler
    config = HmrConfig(scope=(str(host.plugins.path),))
    fiber = host.load("ending")
    module = sys.modules["ending"]
    before = dict(sys.modules)
    path = host.change("ending", "v2", GATE)
    pending = host.start(path)
    queued = host.hmr.reconcile(lambda: [path])

    disposal = host.fiber.dispose()
    kept = host.hmr.reconcile(lambda: [path])
    second = Context(scheduler).use(Hmr, config)

    # the job still imports: the place stays taken, and the kept reference rejects
    assert disposal.done() is False
    assert (second.state, str(second.error)) == (
        FiberState.FAILED,
        "another HMR instance is active in this process",
    )
    with pytest.raises(CordisError, match="Context has been disposed"):
        kept.result()

    STATS["release"].set()
    with pytest.raises(CordisError, match="Context has been disposed"):
        settle(scheduler, pending)
    settle(scheduler, disposal)
    # the dispose waited for the rollback only; the queued transaction starts later
    assert sys.modules == before
    assert sys.modules["ending"] is module
    assert (fiber.state, host.answer()) == (FiberState.ACTIVE, "v1")
    with pytest.raises(CordisError, match="Context has been disposed"):
        settle(scheduler, queued)
    third = Context(scheduler).use(Hmr, config)
    try:
        assert third.state == FiberState.ACTIVE
    finally:
        settle(scheduler, third.dispose())
