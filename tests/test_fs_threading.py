"""Thread-rule tests for the file-watch service.

A provider reports from any thread; the listeners run only in scheduler steps
on the owner thread, and an event whose connection ended is dropped. These
tests use a `FramePumpScheduler`, so no step runs while the test does not pump.
"""

import os
import threading

import pytest
from fs_fakes import FakeProvider

from pycordis import Context, FramePumpScheduler
from pycordis.fs import FsService, Watcher, WatchSink

JOIN_TIMEOUT_S = 5

ROOT = os.path.abspath(os.sep)
DATA = os.path.join(ROOT, "data")
A_FILE = os.path.join(DATA, "a.txt")
B_FILE = os.path.join(DATA, "b.txt")


def _fs(root: Context) -> FsService:
    service = root["fs"]
    assert isinstance(service, FsService)
    return service


def _report_from_thread(sink: WatchSink, path: str) -> None:
    """Report one change from another thread, and wait for the report to land."""
    reported = threading.Event()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            sink.change(path)
        except BaseException as error:
            errors.append(error)
        finally:
            reported.set()

    thread = threading.Thread(target=run)
    thread.start()
    assert reported.wait(JOIN_TIMEOUT_S)
    thread.join(JOIN_TIMEOUT_S)
    assert not thread.is_alive()
    assert not errors


@pytest.mark.divergence("fs-owner-thread")
def test_a_provider_thread_reports_and_only_the_owner_thread_listens() -> None:
    scheduler = FramePumpScheduler()
    root = Context(scheduler)
    root.use(FsService)
    scheduler.pump(10)  # finish providing the service
    fs = _fs(root)
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(A_FILE)
    owner = threading.get_ident()
    events: list[tuple[str, int]] = []
    watcher.on("change", lambda _p: events.append(("change", threading.get_ident())))
    watcher.on("ready", lambda: events.append(("ready", threading.get_ident())))

    def report() -> None:
        provider.calls[0].sink.ready()
        provider.calls[0].sink.ready()  # A duplicate ready dispatches nothing.
        provider.calls[0].sink.change(A_FILE)

    thread = threading.Thread(target=report)
    thread.start()
    thread.join(JOIN_TIMEOUT_S)
    assert not thread.is_alive()

    assert events == []  # Reporting from the thread ran no listener.
    scheduler.pump(50)
    assert [name for name, _ in events] == ["ready", "change"]
    assert {identifier for _, identifier in events} == {owner}


@pytest.mark.divergence("fs-owner-thread")
@pytest.mark.contract("EFF-REVERT")
def test_a_queued_event_of_a_moved_connection_never_reaches_a_listener() -> None:
    scheduler = FramePumpScheduler()
    root = Context(scheduler)
    root.use(FsService)
    scheduler.pump(10)  # finish providing the service
    fs = _fs(root)
    outer = FakeProvider()
    inner = FakeProvider()
    fs.mount(ROOT, outer)
    watcher = fs.watch(A_FILE)
    changes: list[str] = []
    watcher.on("change", changes.append)

    _report_from_thread(outer.calls[0].sink, A_FILE)
    assert changes == []  # Queued: no step has run.

    fs.mount(DATA, inner)  # The reroute ends the old connection.

    scheduler.pump(50)
    assert outer.calls[0].stopped
    assert changes == []  # The queued event of the ended connection is dropped.

    inner.calls[0].sink.change(A_FILE)
    scheduler.pump(50)
    assert changes == [A_FILE]


@pytest.mark.divergence("fs-owner-thread")
@pytest.mark.contract("EFF-REVERT")
def test_the_watch_end_waits_and_later_events_are_dropped() -> None:
    scheduler = FramePumpScheduler()
    root = Context(scheduler)
    root.use(FsService)
    scheduler.pump(10)  # finish providing the service
    fs = _fs(root)
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watchers: list[Watcher] = []

    def watch_file(ctx: Context) -> None:
        watchers.append(ctx["fs"].watch(A_FILE))
        watchers.append(ctx["fs"].watch(B_FILE))

    watch_fiber = root.inject(["fs"], watch_file)
    scheduler.pump(10)
    assert len(provider.calls) == 2
    changes: list[str] = []
    watchers[0].on("change", changes.append)
    pending = provider.calls[0].block()  # ending the first provider watch waits

    ended = watch_fiber.dispose()
    for _ in range(20):  # run the end until the provider's end is reached
        scheduler.pump(50)
        if provider.calls[0].stopped:
            break
    assert provider.calls[0].stopped
    assert not ended.done()  # The pending provider end holds the fiber end.

    _report_from_thread(provider.calls[0].sink, A_FILE)
    scheduler.pump(50)
    assert changes == []  # No listener runs after the effect reverted.

    pending.resolve(None)
    scheduler.pump(50)
    assert ended.done()
    assert provider.calls[1].stopped
