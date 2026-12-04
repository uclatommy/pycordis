"""Fakes that give the file system to components under test."""

import os
from collections.abc import Callable
from dataclasses import dataclass, field

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.fs import WatchFilter, WatchOptions, WatchSink, compile_filter
from pycordis.service import Service


class FakeWatch:
    """One live watch that a `FakeProvider` serves.

    Attributes:
        sink: The sink the test uses to report events for this watch.
        path: The location the service asked the provider to watch.
        options: The options the service passed with the watch.
        stopped: Whether the service has ended this watch.
    """

    def __init__(self, sink: WatchSink, path: str, options: WatchOptions) -> None:
        self.sink = sink
        self.path = path
        self.options = options
        self.stopped = False
        # A deferred the test creates with block(), so the stop call must return
        # it and the caller must wait for it.
        self._pending: Deferred[None] | None = None

    def block(self) -> Deferred[None]:
        """Make the next stop call return a pending deferred.

        Returns:
            The deferred. Finish it to let the stop complete.
        """
        self._pending = Deferred()
        return self._pending

    def stop(self) -> Deferred[None] | None:
        """End the watch, as a provider's release function does."""
        self.stopped = True
        return self._pending


@dataclass
class FakeProvider:
    """A file-system provider that records its watches.

    The test drives events through the sink of a recorded watch, and ends a
    watch with the test's thread by releasing the deferred from `block()`.
    """

    calls: list[FakeWatch] = field(default_factory=list)

    def watch(
        self, sink: WatchSink, path: str, options: WatchOptions
    ) -> Callable[[], Deferred[None] | None]:
        """Record the watch and give its release function."""
        watch = FakeWatch(sink, path, options)
        self.calls.append(watch)
        return watch.stop


class FakeFsWatch:
    """One watch that a `FakeFs` recorded, with the listeners its component added.

    Attributes:
        path: The location `FakeFs.watch` was asked to watch.
        options: The options that came with the watch, including its filter.
        listeners: The listeners that were added for each event name.
    """

    def __init__(self, path: str, options: WatchOptions) -> None:
        self.path = path
        self.options = options
        self.listeners: dict[str, list[Callable[..., object]]] = {
            "change": [],
            "ready": [],
            "error": [],
        }

    def on(self, name: str, listener: Callable[..., object]) -> Callable[[], None]:
        """Add `listener` for the event `name`, and return its remover."""
        listeners = self.listeners[name]
        listeners.append(listener)

        def remove() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return remove


class FakeFs(Service):
    """The `fs` service of a test, which reports the changes a test asks for.

    Use it where a test needs the `fs` service but no real watch: the service
    records each `watch` call, and the test reports a change with `change`, so no
    provider, no thread, and no file-system event is involved.

    Attributes:
        watches: The watches the service recorded, in the order of the calls.
    """

    provide = "fs"

    def __init__(self, ctx: Context, config: None = None) -> None:
        super().__init__(ctx)
        self.watches: list[FakeFsWatch] = []

    def watch(
        self, path: str | os.PathLike[str], *, filter: WatchFilter | None = None
    ) -> FakeFsWatch:
        """Record a watch on `path`, as `FsService.watch` does.

        Args:
            path: The location to watch.
            filter: Which entries below a watched directory to keep. The service
                keeps the filter as the caller gave it, and does not apply it.

        Returns:
            The recorded watch.
        """
        watch = FakeFsWatch(os.fspath(path), WatchOptions(filter=filter))
        self.watches.append(watch)
        return watch

    def change(self, path: str | os.PathLike[str]) -> None:
        """Report a change of the file at `path` to every watch that holds it.

        A watch holds the file when the watch path is the file, or when the file
        lies below the watch path, by whole path segments, and the filter of the
        watch keeps it. This is the rule that `FsProvider.watch` states: a report
        names a changed file, never a directory, and the filter applies to the
        files below a watched directory and never to the watch path. A directory
        that a test passes is a file to this method, so a test reports files.
        """
        text = os.path.normpath(os.fspath(path))
        for watch in self.watches:
            if not self._holds(watch, text):
                continue
            for listener in list(watch.listeners["change"]):
                listener(text)

    @staticmethod
    def _holds(watch: FakeFsWatch, path: str) -> bool:
        """Tell whether `watch` holds the file at the normalized `path`."""
        root = os.path.normpath(watch.path)
        if path == root:
            return True
        if not path.startswith(root + os.sep):
            return False
        if watch.options.filter is None:
            return True
        entry = os.path.relpath(path, root).replace(os.sep, "/")
        return compile_filter(watch.options.filter)(entry, False)
