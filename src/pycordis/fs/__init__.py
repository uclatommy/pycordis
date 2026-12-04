"""Watch files, and react to their changes from one place.

Multiple plugins often need to know when the same files change. This package
centralizes that: a file-system provider is mounted at a path prefix, and each
watch on a path below the mount is served by that provider. A plugin gets no
os-level file watches of its own; the provider serves every watch mounted
below its prefix.

Mount a provider with `FsService.mount`, or load a provider component built
on `BaseProvider`. Start a watch with `FsService.watch`: it resolves and
routes the path, gives a `Watcher` whose listeners see `change`, `ready`, and
`error`, and ends with the fiber that started it. A change of the mounts
moves every watch to the provider that serves its path after the change; a
watch without a provider waits, and resumes without a second `ready`.

A provider reports events through a `WatchSink`, from any thread; the sink's
event delivery runs on the owner thread of the context, and events of an
ended connection never reach a listener. See the user guide for the full
thread rule.

Examples:
    ```python
    >>> from pycordis.fs import FsService
    >>> root.use(FsService)
    >>> root.use(Notes, ProviderConfig(mount="/notes"))
    >>> watcher = root["fs"].watch("/notes/ideas.md")
    >>> stop = watcher.on("change", lambda path: print("changed", path))
    ```

This module is not imported by `pycordis`: import it when you need it.
"""

from pycordis.fs._errors import FsError
from pycordis.fs._filter import compile_filter
from pycordis.fs._service import (
    BaseProvider,
    FsProvider,
    FsService,
    ProviderConfig,
)
from pycordis.fs._watcher import Watcher, WatchFilter, WatchOptions, WatchSink

__all__ = [
    "FsProvider",
    "BaseProvider",
    "FsError",
    "FsService",
    "ProviderConfig",
    "WatchFilter",
    "WatchOptions",
    "WatchSink",
    "Watcher",
    "compile_filter",
]
