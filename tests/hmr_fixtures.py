"""Plugin packages that a test writes under `tmp_path` and imports from `sys.path`."""

import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.hmr import Hmr, HmrConfig, ImportRunner
from pycordis.scheduler import ImmediateScheduler, Scheduler

JOIN_TIMEOUT = 5.0
"""The longest wait, in seconds, for a thread or a transaction of a test."""

STATS: dict[str, Any] = {}
"""Counters that plugin modules write. They survive a reload of the module."""


class PluginDir:
    """A directory on `sys.path` that holds the modules of one test.

    `write` creates or replaces a module file. `forget` removes the modules of the
    directory from `sys.modules` and the directory from `sys.path`, so that a later test
    does not see them.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, relative: str, source: str = "") -> Path:
        """Write `source` to the file `relative` (such as `pkg/__init__.py`)."""
        file = self.path / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")
        return file

    def forget(self) -> None:
        """Remove the modules below the directory and the directory itself."""
        for name, module in list(sys.modules.items()):
            if not isinstance(module, ModuleType):
                continue  # `sys.modules` can hold any object
            origin = module.__dict__.get("__file__")
            if origin is not None and Path(origin).is_relative_to(self.path):
                del sys.modules[name]
        sys.path.remove(str(self.path))


@pytest.fixture
def plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PluginDir]:
    """An empty `PluginDir` on `sys.path`; the test writes no bytecode."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    directory = PluginDir(tmp_path.resolve() / "plugins")
    directory.path.mkdir()
    sys.path.insert(0, str(directory.path))
    try:
        yield directory
    finally:
        directory.forget()


@pytest.fixture(autouse=True)
def stats() -> Iterator[dict[str, Any]]:
    """The `STATS` of the test, empty at its start and at its end."""
    STATS.clear()
    yield STATS
    STATS.clear()


class ThreadRunner:
    """An `ImportRunner` that runs each job on a new thread.

    The `Deferred` that `__call__` returns completes after the job returned or raised.
    With `error` set, it rejects with that error after the job returned, as a runner
    that fails after its job does. With `start_job` false, it never starts the job and
    rejects with `error` at once, as a runner whose future was cancelled does. `join`
    waits for every thread with a timeout.
    """

    def __init__(self) -> None:
        self.threads: list[threading.Thread] = []
        self.error: BaseException | None = None
        self.start_job = True

    def __call__(self, job: Callable[[], None]) -> Deferred[None]:
        done = Deferred[None]()
        if not self.start_job:
            assert self.error is not None
            done.reject(self.error)
            return done

        def target() -> None:
            try:
                job()
            except BaseException as error:  # noqa: BLE001 - the Deferred carries it
                done.reject(error)
            else:
                if self.error is None:
                    done.resolve(None)
                else:
                    done.reject(self.error)

        thread = threading.Thread(target=target, name="import-job")
        self.threads.append(thread)
        thread.start()
        return done

    def join(self) -> None:
        """Wait for the threads, and assert that each one ended."""
        for thread in self.threads:
            thread.join(timeout=JOIN_TIMEOUT)
        assert not any(thread.is_alive() for thread in self.threads)


def settle[T](scheduler: Scheduler, deferred: Deferred[T]) -> T:
    """Run the scheduler until `deferred` completes, and return its result.

    The wait ends at once for a transaction that has no work on another thread.
    """
    assert isinstance(scheduler, ImmediateScheduler)
    scheduler.serve(deferred.done, timeout=JOIN_TIMEOUT)
    return deferred.result()


def hmr_class(run_imports: ImportRunner | None) -> type[Hmr]:
    """Return `Hmr`, or a subclass that gives `run_imports` to the service."""
    if run_imports is None:
        return Hmr

    class RunnerHmr(Hmr):
        def __init__(self, ctx: Context, config: HmrConfig | None = None) -> None:
            super().__init__(ctx, config, run_imports=run_imports)

    return RunnerHmr


@pytest.fixture
def import_runner(request: pytest.FixtureRequest) -> Iterator[ThreadRunner | None]:
    """The `ImportRunner` of a test: `None`, the default, or a `ThreadRunner`.

    A test that checks `sys.modules` after an abort or a rollback parametrizes this
    fixture with `indirect=True` over `RUNNERS`, and so runs the same case on both
    paths.
    """
    if getattr(request, "param", "inline") == "inline":
        yield None
        return
    runner = ThreadRunner()
    yield runner
    runner.join()


RUNNERS = ["inline", "thread"]
