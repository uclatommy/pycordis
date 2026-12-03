"""Fakes that give the file system to components under test."""

from collections.abc import Callable
from dataclasses import dataclass, field

from pycordis.deferred import Deferred
from pycordis.fs import WatchOptions, WatchSink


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
