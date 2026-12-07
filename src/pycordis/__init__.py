"""Plugin and service composition from revertible effects.

pycordis is for a host application that loads plugins while it runs, such as a
desktop application, a game, a server, or a development tool. In such a program,
plugins come and go: a user enables or disables a plugin, a developer edits its code
and reloads it, or a service that the plugin uses is replaced. Two problems follow:

- **Cleanup.** A plugin starts things: event listeners, timers, threads, file
  watches, and services that other plugins use. When the plugin leaves, all of them
  must stop. Otherwise the old plugin keeps running next to its replacement. Cleanup
  code written by hand is easy to forget and hard to test.
- **Dependencies.** A plugin needs services that other plugins provide. Those services
  can appear after the plugin, disappear before it, or be replaced while it runs. The
  plugin must start only when its services exist, and stop before they go.

pycordis solves both problems in the runtime, so a plugin needs no cleanup code and
no load order:

- Every change that a plugin makes goes through its `Context` as an *effect*: a setup
  function that returns its own inverse. The plugin runs in a `Fiber`, which records
  the inverses and runs them, newest first, when the plugin leaves.
- A plugin declares the services that it needs in `inject`. Its fiber loads when
  every one of them has a provider, unloads when one of them goes, and loads again
  against a new provider.

Stated precisely: pycordis composes plugins and services from revertible effects and
declared dependencies. A component declares what it needs before it loads, and
disposing a component reverts the effects it registered. The first property makes a
component removable at any time (temporal composability). The second lets components
that do not know about each other work together through named services (spatial
composability). Both properties hold for a whole tree of fibers, not only for one
component. The API reference overview gives the formal model, the guarantees, and
their exact conditions.

Start with `Context`: create a root context with a scheduler (`ImmediateScheduler` or
`FramePumpScheduler`), then call `Context.use` to run a component in a `Fiber`.
A `Service` and a `Key` give a component access to the services of other components.

All work of one root context runs on one thread, the owner thread. The scheduler runs
that work in steps that the host drives, so the host keeps control of its own thread
and frame loop, and pycordis needs no event loop. Other threads hand work to the
owner thread with `Scheduler.submit`, or by completing a `Deferred`.

The optional modules build on the core and are imported only when needed:
`pycordis.loader` loads plugins from data, `pycordis.timer` gives timers that stop
with their plugin, `pycordis.fs` shares file watches between plugins, and
`pycordis.hmr` reloads changed modules in a running program.

Attributes:
    __version__: The version of the installed distribution `pycordis2`, which
        provides the `pycordis` package.
"""

import importlib.metadata

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError, Issue, ValidationError
from pycordis.events import EventOptions
from pycordis.fiber import (
    Disposer,
    EffectHandle,
    EffectMeta,
    Fiber,
    FiberState,
    FiberView,
)
from pycordis.keys import Key, Keyable
from pycordis.registry import Component, inject
from pycordis.scheduler import FramePumpScheduler, ImmediateScheduler, Scheduler
from pycordis.service import Service

# The import needs an installed distribution (`uv sync` installs it). There is no
# fallback: pyproject.toml holds the placeholder 0.0.0, so a fallback would report a
# false version. The distribution name differs from the import name.
__version__ = importlib.metadata.version("pycordis2")

__all__ = [
    "Component",
    "Context",
    "CordisError",
    "Deferred",
    "Disposer",
    "EffectHandle",
    "EffectMeta",
    "EventOptions",
    "Fiber",
    "FiberState",
    "FiberView",
    "FramePumpScheduler",
    "ImmediateScheduler",
    "Issue",
    "Key",
    "Keyable",
    "Scheduler",
    "Service",
    "ValidationError",
    "__version__",
    "inject",
]
