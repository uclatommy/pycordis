"""Tests for the file-watch service: mounts, routing, and watch delivery."""

import logging
import os
from collections.abc import Callable, Sequence

import pytest
from fs_fakes import FakeProvider

from pycordis import Context, CordisError, Deferred, FramePumpScheduler
from pycordis.fs import (
    BaseProvider,
    FsError,
    FsService,
    ProviderConfig,
    Watcher,
    WatchOptions,
    WatchSink,
    compile_filter,
)

ROOT = os.path.abspath(os.sep)
DATA = os.path.join(ROOT, "data")
FILE = os.path.join(DATA, "a.txt")


def _fs(root: Context) -> FsService:
    """Give the file service of a root context that uses it."""
    service = root["fs"]
    assert isinstance(service, FsService)
    return service


@pytest.fixture
def fs(root: Context) -> FsService:
    root.use(FsService)
    return _fs(root)


def _pump_fs() -> tuple[FramePumpScheduler, FsService]:
    """A service on a `FramePumpScheduler`, finished through the provider fiber."""
    scheduler = FramePumpScheduler()
    root = Context(scheduler)
    root.use(FsService)
    scheduler.pump(10)  # finish providing the service
    return scheduler, _fs(root)


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::forwards a location to the provider of the"
    " longest prefix that contains it"
)
@pytest.mark.parametrize(
    "inner_first", [False, True], ids=["outer-first", "inner-first"]
)
def test_watches_go_to_the_mount_with_the_longest_prefix(
    fs: FsService, inner_first: bool
) -> None:
    outer = FakeProvider()
    inner = FakeProvider()
    mounts = [(ROOT, outer), (DATA + os.sep, inner)]
    for prefix, provider in reversed(mounts) if inner_first else mounts:
        fs.mount(prefix, provider)

    fs.watch(os.path.join(DATA, "a.txt"))
    fs.watch(DATA)
    fs.watch(os.path.join(ROOT, "database", "a.txt"))

    assert [call.path for call in outer.calls] == [
        os.path.join(ROOT, "database", "a.txt")
    ]
    assert [call.path for call in inner.calls] == [FILE, DATA]


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::rejects a second provider at the same prefix"
)
def test_the_second_mount_at_the_same_prefix_raises(fs: FsService) -> None:
    fs.mount(DATA, FakeProvider())
    with pytest.raises(CordisError, match="a provider is already mounted at"):
        fs.mount(DATA + os.sep, FakeProvider())


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::throws `NoProvider` for a location without a provider"
)
def test_a_watch_without_a_provider_raises_no_provider(fs: FsService) -> None:
    with pytest.raises(FsError) as excinfo:
        fs.watch(os.path.join(ROOT, "a.txt"))
    assert excinfo.value.code == "NoProvider"
    assert "no provider is mounted" in str(excinfo.value)


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::throws `NotSupported` for an operation"
    " the provider does not implement"
)
def test_a_provider_without_watch_raises_not_supported(fs: FsService) -> None:
    class ProviderOnly:
        pass

    fs.mount(DATA, ProviderOnly())
    with pytest.raises(FsError) as excinfo:
        fs.watch(FILE)
    assert excinfo.value.code == "NotSupported"
    assert "does not support watch()" in str(excinfo.value)


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::stops the watches of a mount with the calling"
    " fiber, and keeps them"
)
def test_mount_ending_stops_serving_its_watches(root: Context) -> None:
    root.use(FsService)
    fs = _fs(root)
    provider = FakeProvider()
    mount_fiber = root.inject(["fs"], lambda ctx: ctx["fs"].mount(DATA, provider))
    watcher = fs.watch(FILE)
    errors: list[BaseException] = []
    watcher.on("error", errors.append)

    mount_fiber.dispose()

    assert provider.calls[0].stopped
    assert not errors
    # The service has no provider for the path now; a new watch fails.
    with pytest.raises(FsError):
        fs.watch(os.path.join(ROOT, "elsewhere.txt"))


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::resumes a watch on a provider mounted again,"
    " without another `ready`"
)
def test_a_remounted_provider_resumes_the_watch_without_a_second_ready(
    root: Context,
) -> None:
    root.use(FsService)
    fs = _fs(root)
    first = FakeProvider()
    mount_fiber = root.inject(["fs"], lambda ctx: ctx["fs"].mount(DATA, first))
    watcher = fs.watch(FILE)
    ready = 0
    changes: list[str] = []

    def on_ready() -> None:
        nonlocal ready
        ready += 1

    watcher.on("ready", on_ready)
    watcher.on("change", changes.append)
    first.calls[0].sink.ready()
    assert ready == 1

    mount_fiber.dispose()
    second = FakeProvider()
    fs.mount(DATA, second)

    assert second.calls[0].path == FILE
    second.calls[0].sink.change(FILE)
    assert changes == [FILE]
    second.calls[0].sink.ready()
    assert ready == 1  # A resumed watch is not a new watch.


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::moves a watch to the provider of a longer"
    " prefix mounted later, and back when it ends"
)
def test_a_longer_mount_later_serves_the_watch_until_it_ends(
    root: Context,
) -> None:
    root.use(FsService)
    fs = _fs(root)
    outer = FakeProvider()
    inner = FakeProvider()
    fs.mount(ROOT, outer)
    watcher = fs.watch(FILE)
    changes: list[str] = []
    watcher.on("change", changes.append)

    mount_fiber = root.inject(["fs"], lambda ctx: ctx["fs"].mount(DATA, inner))

    assert outer.calls[0].stopped
    assert inner.calls[0].path == FILE
    inner.calls[0].sink.change(FILE)
    assert changes == [FILE]

    # The deeper stop is pending, so the end of the mount does not complete.
    pending = inner.calls[0].block()
    ended = mount_fiber.dispose()
    assert not ended.done()
    pending.resolve(None)
    assert ended.done()

    assert inner.calls[0].stopped
    stopped = [call.stopped for call in outer.calls]
    assert stopped == [True, False]  # Watched again through the provider for "/".
    outer.calls[1].sink.change(FILE)
    assert changes == [FILE, FILE]


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::reports an error of a provider that takes"
    " over a watch"
)
def test_a_provider_takeover_failure_reaches_the_error_listeners(
    root: Context,
) -> None:
    root.use(FsService)
    fs = _fs(root)
    provider = FakeProvider()
    mount_fiber = root.inject(["fs"], lambda ctx: ctx["fs"].mount(DATA, provider))
    watcher = fs.watch(FILE)
    errors: list[BaseException] = []
    watcher.on("error", errors.append)

    mount_fiber.dispose()
    fs.mount(DATA, object())  # The replacement provider cannot watch.

    assert len(errors) == 1
    assert isinstance(errors[0], FsError)
    assert errors[0].code == "NotSupported"


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::stops the watch of the provider when the"
    " calling fiber ends"
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::stops calling a listener once the calling "
    "fiber is disposed"
)
def test_ending_the_watch_fiber_ends_the_watch(root: Context) -> None:
    root.use(FsService)
    fs = _fs(root)
    provider = FakeProvider()
    fs.mount(DATA, provider)

    def watch_file(ctx: Context) -> None:
        ctx["fs"].watch(FILE)

    watch_fiber = root.inject(["fs"], watch_file)
    watch_fiber.dispose()

    assert provider.calls[0].stopped

    other = FakeProvider()
    fs.mount(os.path.join(ROOT, "other"), other)
    assert other.calls == []  # The ended watch is not connected again.


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::mount::mounts a subclass of `BaseFs` at `config.mount`"
)
def test_a_component_can_mount_itself_with_a_config(root: Context) -> None:
    root.use(FsService)
    fs = _fs(root)
    fake = FakeProvider()

    class Provider(BaseProvider):
        def watch(self, sink, path, options):  # type: ignore[no-untyped-def]
            return fake.watch(sink, path, options)

    other = os.path.join(ROOT, "other")
    fiber1 = root.use(Provider, ProviderConfig(mount=DATA))
    fiber2 = root.use(Provider, ProviderConfig(mount=other))
    changes1: list[str] = []
    changes2: list[str] = []
    fs.watch(os.path.join(DATA, "a.txt")).on("change", changes1.append)
    fs.watch(os.path.join(other, "a.txt")).on("change", changes2.append)

    assert [call.path for call in fake.calls] == [FILE, os.path.join(other, "a.txt")]
    fake.calls[1].sink.change(os.path.join(other, "a.txt"))
    assert changes2 == [os.path.join(other, "a.txt")]
    assert changes1 == []

    fiber1.dispose()
    fiber2.dispose()
    assert [call.stopped for call in fake.calls] == [True, True]


@pytest.mark.parametrize(
    ("mount", "error_type", "text"),
    [
        ("data", FsError, "cannot resolve the relative path"),
        (DATA, CordisError, "a provider is already mounted at"),
    ],
    ids=["relative", "taken"],
)
def test_a_provider_component_with_a_bad_mount_fails_its_fiber(
    root: Context, mount: str, error_type: type[Exception], text: str
) -> None:
    root.use(FsService)
    _fs(root).mount(DATA, FakeProvider())

    class Provider(BaseProvider):
        def watch(self, sink, path, options):  # type: ignore[no-untyped-def]
            return lambda: None

    fiber = root.use(Provider, ProviderConfig(mount=mount))

    assert isinstance(fiber.error, error_type)
    assert text in str(fiber.error)


@pytest.mark.parametrize("result", ["none", "not-callable", "raises"])
def test_a_connection_without_a_disposer_is_not_recorded_and_its_sink_is_closed(
    root: Context, result: str
) -> None:
    """A provider call without a callable disposer is not kept, and its sink closes."""
    root.use(FsService)
    fs = _fs(root)
    fs.mount(ROOT, FakeProvider())
    watcher = fs.watch(FILE)
    errors: list[BaseException] = []
    changes: list[str] = []
    watcher.on("error", errors.append)
    watcher.on("change", changes.append)

    class Faulty:
        def watch(self, sink, path, options):  # type: ignore[no-untyped-def]
            sink.change(path)  # Queued before the service sees the result.
            if result == "raises":
                raise ValueError("boom")
            return None if result == "none" else 42

    fs.mount(DATA, Faulty())  # The reroute connects the watch to the faulty provider.

    assert changes == []
    assert len(errors) == 1
    if result == "raises":
        assert isinstance(errors[0], ValueError)
    else:
        assert isinstance(errors[0], TypeError)
        assert "function that disposes the watch" in str(errors[0])


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::resolve::rejects a relative reference without `ctx.baseUrl`"
)
def test_resolve_rejects_a_relative_path(fs: FsService) -> None:
    assert fs.resolve(FILE) == FILE
    with pytest.raises(FsError, match="cannot resolve the relative path") as excinfo:
        fs.resolve("a.txt")
    assert excinfo.value.code == "InvalidPath"


@pytest.mark.upstream(
    "fs/index.spec.ts::Fs::resolve::takes an absolute URL independently of"
    " `ctx.baseUrl`"
)
def test_resolve_normalizes_an_absolute_path_without_any_base(fs: FsService) -> None:
    messy = os.path.join(ROOT, "app", "..", "data", "b.txt", "..", "a.txt")
    assert fs.resolve(messy) == FILE
    assert fs.resolve(ROOT) == ROOT


@pytest.mark.divergence("fs-paths")
def test_a_case_insensitive_file_system_routes_by_folded_case_and_keeps_the_given_case(
    fs: FsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Folded case is a comparison key only: a path reads the same as it was given."""
    monkeypatch.setattr(os.path, "normcase", str.lower)
    provider = FakeProvider()
    fs.mount(os.path.join(ROOT, "Data"), provider)

    watcher = fs.watch(os.path.join(ROOT, "DATA", "Sub", "..", "A.txt"))

    assert watcher.path == os.path.join(ROOT, "DATA", "A.txt")
    assert [call.path for call in provider.calls] == [watcher.path]
    with pytest.raises(CordisError, match="a provider is already mounted at"):
        fs.mount(os.path.join(ROOT, "dATA"), FakeProvider())


@pytest.mark.upstream("fs/index.spec.ts::Fs::resolve::watches the resolved location")
def test_watch_resolves_the_location_it_routes(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(os.path.join(ROOT, "app"), provider)

    watcher = fs.watch(os.path.join(ROOT, "app", "sub", "..", "a.txt"))

    assert watcher.path == os.path.join(ROOT, "app", "a.txt")
    assert provider.calls[0].path == os.path.join(ROOT, "app", "a.txt")


# Python surface: path objects, listener failures, and async results.


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::error::passes an error of a `change` "
    "listener to the `error` listeners"
)
@pytest.mark.parametrize("disposes", [False, True], ids=["live", "disposed-first"])
def test_a_sync_listener_failure_goes_to_the_error_listeners(
    fs: FsService, disposes: bool
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    boom = ValueError("boom")
    errors: list[BaseException] = []

    def fail(_path: str) -> None:
        if disposes:
            watcher.dispose()
        raise boom

    watcher.on("change", fail)
    watcher.on("error", errors.append)

    provider.calls[0].sink.change(FILE)

    # A listener that ends the watch before it fails reports to no listener.
    assert errors == ([] if disposes else [boom])


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::error::logs an error of an `error` listener"
)
def test_a_failing_error_listener_does_not_loop(
    fs: FsService, caplog: pytest.LogCaptureFixture
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls = 0

    def error_listener(_error: BaseException) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("second boom")

    def fail(_path: str) -> None:
        raise ValueError("boom")

    watcher.on("change", fail)
    watcher.on("error", error_listener)

    with caplog.at_level(logging.WARNING, logger="pycordis"):
        provider.calls[0].sink.change(FILE)

    assert calls == 1  # The failure of a listener is the last word, not a new event.
    assert any("second boom" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("disposed", [False, True], ids=["live", "disposed"])
def test_a_pending_deferred_failure_reports_later(
    fs: FsService, disposed: bool
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    deferred = Deferred[None]()
    errors: list[BaseException] = []

    def return_pending(_path: str) -> Deferred[None]:
        return deferred

    watcher.on("change", return_pending)
    watcher.on("error", errors.append)

    provider.calls[0].sink.change(FILE)
    assert errors == []
    if disposed:
        watcher.dispose()
    boom = ValueError("boom")
    deferred.reject(boom)

    # A watch that has ended reports nothing.
    assert errors == ([] if disposed else [boom])


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::does not call a listener removed by another "
    "one in the same dispatch"
)
def test_a_removed_listener_is_skipped_during_dispatch(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    order: list[str] = []

    def on_second(_path: str) -> None:
        order.append("second")

    def remove_second(_path: str) -> None:
        order.append("first")
        stop_second()

    watcher.on("change", remove_second)  # runs first, and removes the other one
    stop_second = watcher.on("change", on_second)

    provider.calls[0].sink.change(FILE)

    assert order == ["first"]
    stop_second()  # A second removal does nothing.
    provider.calls[0].sink.change(FILE)
    assert order == ["first", "first"]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::stops calling a listener once the watch is "
    "disposed"
)
def test_dispose_ends_the_watch_and_drops_queued_events(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    changes: list[str] = []
    watcher.on("change", changes.append)
    provider.calls[0].sink.change(FILE)
    assert changes == [FILE]

    assert watcher.dispose() is None

    assert provider.calls[0].stopped
    provider.calls[0].sink.change(FILE)
    assert changes == [FILE]
    for name in ("change", "ready", "error"):
        with pytest.raises(CordisError):
            watcher.on(name, lambda *_args: None)  # type: ignore[arg-type]


def test_a_listener_for_an_unknown_event_raises_value_error(fs: FsService) -> None:
    fs.mount(DATA, FakeProvider())
    watcher = fs.watch(FILE)
    with pytest.raises(ValueError, match="not a watch event: 'changes'"):
        watcher.on("changes", lambda *_args: None)  # type: ignore[call-overload]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::calls a `ready` listener added by another "
    "one once"
)
def test_a_listener_added_during_a_dispatch_runs_in_the_next_one(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls: list[str] = []

    def add(_path: str) -> None:
        calls.append("add")
        watcher.on("change", lambda path: calls.append("added"))

    watcher.on("change", add)
    provider.calls[0].sink.change(FILE)
    assert calls == ["add"]  # Not run by the dispatch that added it.

    calls.clear()
    provider.calls[0].sink.change(FILE)
    # The list a dispatch runs is the list of its start, so the added listener
    # runs once, in the dispatch after the one that added it.
    assert calls == ["add", "added"]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::calls a function added again after its removal"
    " once for `ready`"
)
def test_a_listener_removed_and_added_again_in_one_dispatch_runs_once(
    fs: FsService,
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls: list[str] = []
    stop_target: list[Callable[[], None]] = []
    replaced = False

    def target(_path: str) -> None:
        calls.append("target")

    def first(_path: str) -> None:
        nonlocal replaced
        calls.append("first")
        if replaced:
            return
        replaced = True
        stop_target[0]()  # Remove it, then add it again, in the same dispatch.
        stop_target.append(watcher.on("change", target))

    watcher.on(
        "change", first
    )  # Runs first in a dispatch, so it can replace the other.
    stop_target.append(watcher.on("change", target))

    provider.calls[0].sink.change(FILE)
    assert calls == ["first"]

    provider.calls[0].sink.change(FILE)
    assert calls == ["first", "first", "target"]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::calls a function added again in the same "
    "dispatch"
    " once for `ready`"
)
def test_a_listener_added_and_removed_in_one_dispatch_never_runs(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls: list[str] = []

    def never(_path: str) -> None:
        calls.append("never")

    def first(_path: str) -> None:
        calls.append("first")
        stop = watcher.on("change", never)
        stop()

    watcher.on("change", first)
    provider.calls[0].sink.change(FILE)
    provider.calls[0].sink.change(FILE)

    assert calls == ["first", "first"]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::error::does not call an `error` listener removed"
    " by another one in the same dispatch"
)
def test_an_error_listener_removed_during_the_dispatch_is_skipped(
    fs: FsService,
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls: list[str] = []

    def remove_second(_error: BaseException) -> None:
        calls.append("first")
        stop_second()

    def second(_error: BaseException) -> None:
        calls.append("second")

    watcher.on("error", remove_second)
    stop_second = watcher.on("error", second)

    provider.calls[0].sink.error(ValueError("boom"))

    assert calls == ["first"]


def test_an_async_listener_runs_only_on_the_watch_fiber() -> None:
    scheduler, fs = _pump_fs()
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    calls: list[str] = []
    errors: list[BaseException] = []
    boom = ValueError("late boom")

    async def on_change(path: str) -> None:
        calls.append(path)

    def fail(_path: str) -> None:
        raise boom

    watcher.on("change", on_change)
    provider.calls[0].sink.change(FILE)
    assert calls == []  # Nothing runs outside pump().
    scheduler.pump(50)
    assert calls == [FILE]

    watcher.on("change", fail)
    watcher.on("error", errors.append)
    provider.calls[0].sink.change(FILE)
    scheduler.pump(50)
    assert calls == [FILE, FILE]
    assert errors == [boom]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::calls a `ready` listener added after the "
    "initial scan asynchronously"
)
@pytest.mark.parametrize(
    ("end", "expected"),
    [
        (lambda watcher, stop: None, 1),
        (lambda watcher, stop: stop(), 0),
        (lambda watcher, stop: watcher.dispose(), 0),
    ],
    ids=["kept", "removed-before-the-step", "disposed-before-the-step"],
)
def test_a_ready_listener_added_later_runs_in_a_later_step(
    end: Callable[[Watcher, Callable[[], None]], object], expected: int
) -> None:
    scheduler, fs = _pump_fs()
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    provider.calls[0].sink.ready()
    scheduler.pump(10)

    calls = 0

    def count() -> None:
        nonlocal calls
        calls += 1

    stop = watcher.on("ready", count)
    assert calls == 0  # The listener is not run synchronously.
    end(watcher, stop)
    scheduler.pump(10)
    assert calls == expected


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (123, "expected str, bytes or os.PathLike object, not int"),
        (b"/data/a", "path must be str or os.PathLike\\[str\\], not bytes"),
    ],
    ids=["int", "bytes"],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda fs, path: fs.resolve(path),
        lambda fs, path: fs.watch(path),
        lambda fs, path: fs.mount(path, FakeProvider()),
    ],
    ids=["resolve", "watch", "mount"],
)
def test_a_path_that_is_not_text_raises_type_error(
    fs: FsService,
    call: Callable[[FsService, object], object],
    path: object,
    message: str,
) -> None:
    with pytest.raises(TypeError, match=message):
        call(fs, path)


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::error::passes an error of the watcher to "
    "the `error` listeners instead of logging it"
)
def test_a_sink_error_event_goes_to_the_error_listeners(fs: FsService) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    watcher = fs.watch(FILE)
    boom = ValueError("boom")
    errors: list[BaseException] = []
    watcher.on("error", errors.append)

    provider.calls[0].sink.error(boom)

    assert errors == [boom]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::error::logs an error of the watcher without "
    "an `error` listener"
)
def test_a_sink_error_event_without_an_error_listener_is_logged(
    fs: FsService, caplog: pytest.LogCaptureFixture
) -> None:
    provider = FakeProvider()
    fs.mount(DATA, provider)
    fs.watch(FILE)

    with caplog.at_level(logging.WARNING, logger="pycordis"):
        provider.calls[0].sink.error(ValueError("boom"))

    assert any("boom" in record.getMessage() for record in caplog.records)


class _ValueDisposer(FakeProvider):
    """A provider whose disposer returns a value that is neither a Deferred nor None."""

    def watch(
        self, sink: WatchSink, path: str, options: WatchOptions
    ) -> Callable[[], Deferred[None] | None]:
        super().watch(sink, path, options)
        return lambda: 42  # type: ignore[return-value]


@pytest.mark.parametrize("rejects", [True, False], ids=["rejects", "returns-a-value"])
def test_a_disposer_failure_during_a_move_reaches_the_error_listeners(
    root: Context, rejects: bool
) -> None:
    root.use(FsService)
    fs = _fs(root)
    outer = FakeProvider() if rejects else _ValueDisposer()
    inner = FakeProvider()
    fs.mount(ROOT, outer)
    watcher = fs.watch(FILE)
    errors: list[BaseException] = []
    watcher.on("error", errors.append)

    pending = outer.calls[0].block()
    fs.mount(DATA, inner)  # The reroute ends the outer connection.

    assert inner.calls[0].path == FILE
    if rejects:
        boom = ValueError("boom")
        pending.reject(boom)
        assert errors == [boom]
    else:
        assert [str(error) for error in errors] == [
            "the provider disposer must return a Deferred or None"
        ]


# ---------------------------------------------------------------------------
# Filter compilation
# ---------------------------------------------------------------------------

# The keep rules of a filter, as the path of an entry below a watch and the
# type of that entry. Every line is the answer the rules of the filter give:
# the path with the last match decides, and no path that no rule describes is
# kept.
_KEEP_RULES: list[tuple[Sequence[str], str, bool, bool]] = [
    # The example filter of the user guide, file by file.
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "lib/file.txt",
        False,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/index.ts",
        False,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/deep/index.ts",
        False,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/log1.ts",
        False,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "packages/a/deep/file.js",
        False,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "lib/.hidden.txt",
        False,
        False,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/index.js",
        False,
        False,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/logx.ts",
        False,
        False,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "other.txt",
        False,
        False,
    ),
    # A directory is kept for what may lie below it.
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "packages",
        True,
        True,
    ),
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src",
        True,
        True,
    ),
    # A dotted name, and the directory above it.
    (
        ["lib", "src/**/*.ts", "packages/*", "!**/.*", "!src/log[!0-9].ts"],
        "src/.hidden",
        True,
        False,
    ),
    ([], "a", False, False),
    ([], "a", True, False),
    (["."], "any/name/at/all", False, True),
    # A trailing `**` segment carries the separator, so a pattern that starts
    # there reaches a name with no directory in front of it, and no name that
    # starts with a dot.
    (["**/*.ts"], "a.ts", False, True),
    (["**/*.ts"], "src/a.ts", False, True),
    (["**/*.ts"], ".hidden.ts", False, False),
    (["**/*.ts"], "src/.hidden/a.ts", False, False),
    (["src/**/*.ts"], "src/a.ts", False, True),
    (["src/**/*.ts"], "a/src/b.ts", False, False),
    # A pattern that names the dot reaches a dotted name, and its ancestors
    # reach the entries below it.
    (["**/.*"], ".hidden", True, True),
    (["**/.*"], "src/.hidden", True, True),
    (["**/.*"], "x/.y.ts", False, True),
    (["**/.*"], "a/.hidden/b", False, True),
    # An ancestor of the path decides the entry: `pkg/*` matches `pkg/a`.
    (["pkg/*"], "pkg/a/b", False, True),
    (["pkg/a"], "pkg/a/b/c.ts", False, True),
    (["pkg/*"], "pkg", True, True),
    # A rule whose base is a deeper directory reaches only below that base.
    (["pkg/a"], "other/b", False, False),
    # An ancestor decides an entry that no pattern matches itself.
    (["!x", "y"], "x", False, False),
    (["!x", "y"], "y", False, True),
    (["!x", "y"], "z", False, False),
    (["!a/b", "a/b/c"], "a/b", True, True),
    (["!a/b", "a/b/c"], "a/b/c", False, True),
    # The last match, and the descent that follows it.
    (["src", "!src/gen", "src/gen/keep.ts"], "src/gen/keep.ts", False, True),
    (["src", "!src/gen", "src/gen/keep.ts"], "src/gen/other.ts", False, False),
    (["src", "!src/gen", "src/gen/keep.ts"], "src/index.ts", False, True),
    (["a/b", "!a"], "a/b", False, False),
    # A path below a dropped directory is dropped, also when the dropping
    # pattern is the last one and no pattern after it can lead below.
    (["**/*.py", "!build"], "a.py", False, True),
    (["**/*.py", "!build"], "build/a.py", False, False),
    (["**/*.py", "!build"], "build/deep/a.py", False, False),
    (["**/*.py", "!build"], "src/build/a.py", False, True),
    ([".", "!**/.*", "!**/__pycache__"], "pkg/a.py", False, True),
    ([".", "!**/.*", "!**/__pycache__"], "pkg/__pycache__/a.pyc", False, False),
    ([".", "!**/.*", "!**/__pycache__"], ".git/config", False, False),
    ([".", "!**/.*", "!**/__pycache__"], "a/.git/objects/x", False, False),
    ([".", "!.dbg"], ".dbg/a.txt", False, False),
    ([".", "!.dbg"], "b/.dbg/a.txt", False, True),
    (["**", "!.dbg"], ".dbg/a.txt", False, False),
    (["**", "!.dbg"], "a/b.txt", False, True),
    # A trailing `**` matches the directory above it as well, and `**` alone
    # matches the path without naming the separator.
    (["src/**"], "src", True, True),
    (["src/**"], "src/a/b", False, True),
    (["src/**"], "other", False, False),
    (["**"], "a/b/c", False, True),
    (["**"], ".hidden", False, False),
    (["**"], "a/.hidden", False, True),
    # An unterminated `[` names itself.
    (["[abc"], "[abc", False, True),
    (["[abc"], "abc", False, False),
    # One escaped character names itself, and `?` takes one character that is
    # not the separator.
    (["pkg\\[one\\]/*.ts"], "pkg[one]/file.ts", False, True),
    (["pkg\\[one\\]/*.ts"], "pkg[other]/file.ts", False, False),
    (["?ain.ts"], "main.ts", False, True),
    (["?ain.ts"], ".main.ts", False, False),
    (["log[!0-9].ts"], "logx.ts", False, True),
    (["log[!0-9].ts"], "log1.ts", False, False),
    # A class takes one of its characters. A `]` right after the `[` is one of
    # them, and an escaped character inside a class names itself.
    (["v[12].ts"], "v2.ts", False, True),
    (["v[12].ts"], "v3.ts", False, False),
    (["v[]x].ts"], "v].ts", False, True),
    (["v[]x].ts"], "vy.ts", False, False),
    (["v[a\\]].ts"], "v].ts", False, True),
    (["v[a\\]].ts"], "vb.ts", False, False),
]


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::decides an entry by the last pattern that matches it or one of its ancestors"  # noqa: E501
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::descends into a directory whose name a pattern escapes"  # noqa: E501
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::keeps no entry with an empty `filter`"  # noqa: E501
)
@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::selects the files by glob patterns relative to the watched directory"  # noqa: E501
)
@pytest.mark.parametrize(
    ("filter", "path", "is_directory", "expected"),
    _KEEP_RULES,
    ids=[f"{i}-{case[1]}" for i, case in enumerate(_KEEP_RULES)],
)
def test_the_compiled_filter_gives_the_keep_rules(
    filter: Sequence[str], path: str, is_directory: bool, expected: bool
) -> None:
    assert compile_filter(filter)(path, is_directory) is expected


@pytest.mark.upstream(
    "fs-node/watch.spec.ts::Fs::watch::rejects a `filter` entry leading outside the watched directory"  # noqa: E501
)
@pytest.mark.parametrize(
    "entry",
    ["../outside", "!../outside", "a/../../outside", "/absolute"],
)
def test_an_entry_outside_the_watched_directory_raises(entry: str) -> None:
    with pytest.raises(TypeError, match="leads outside the watched directory"):
        compile_filter([entry])


@pytest.mark.parametrize("entry", [None, 123])
def test_a_non_string_entry_raises(entry: object) -> None:
    with pytest.raises(TypeError, match="a filter entry is a string"):
        compile_filter([entry])  # type: ignore[list-item]


def test_a_filter_that_is_a_plain_string_raises() -> None:
    with pytest.raises(TypeError, match="not a string"):
        compile_filter("src/**/*.ts")  # type: ignore[arg-type]
