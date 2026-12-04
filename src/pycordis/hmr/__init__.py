"""Reload changed modules and move the live fibers of their components to the new code.

A development tool or an interactive host that knows which files changed can ask this
package to find the loaded modules that the change affects, import them again, and
replace the components that they export.

Move the components of a running context to the new code with `Hmr`: `Hmr.reconcile`
takes the changed paths and returns a `ReloadResult`. With `HmrConfig.watch` set from
`WatchConfig`, the service watches its own scope directories through the `fs` service
and reloads each batch of changes by itself. With an `ImportRunner`, a host runs the
import stage of a transaction on another thread, so that its frame loop goes on during a
reload. `source_graph` gives the default `ModuleGraph`, the function that lists the
modules that a loaded module imports.

Load the modules yourself with the graph helpers. `EdgeCache` keeps the imports of the
loaded modules as they were when each module was first read, `accepted_modules` gives
the modules that must load again when a module changes, and `closure` gives the modules
that a module reaches along its imports.

This module is not imported by `pycordis`: import it when you need it.
"""

from pycordis.hmr._graph import (
    EdgeCache,
    ModuleGraph,
    accepted_modules,
    closure,
    source_graph,
)
from pycordis.hmr._service import (
    Abort,
    Hmr,
    HmrConfig,
    ImportRunner,
    ReloadResult,
    Skip,
    SkipReason,
    WatchConfig,
)

__all__ = [
    "Abort",
    "Hmr",
    "HmrConfig",
    "ImportRunner",
    "ReloadResult",
    "Skip",
    "SkipReason",
    "WatchConfig",
    "EdgeCache",
    "ModuleGraph",
    "accepted_modules",
    "closure",
    "source_graph",
]
