# User Guide

pycordis runs a program as a tree of **fibers**. Each fiber owns the **effects** that its
**component** registers. When a fiber ends, pycordis reverts its effects. A component declares
the **services** that it needs, and pycordis loads and unloads the component when those services
appear and disappear.

## Concepts

| Term | Meaning |
|---|---|
| Context | The object from which code registers effects. `Context(scheduler)` creates the root context. |
| Component | A function, a class, or an object with an `apply` method that `ctx.use()` runs. |
| Fiber | The runtime record of one component. It has a state, a parent, children, and effects. |
| Effect | An action that returns its inverse. The fiber calls the inverse when it ends. |
| Service | A value that one component provides under a name, and other components inject. |
| Key | A `Key[T]` is a service name that carries the type of its value. A plain `str` also works. |
| Scheduler | The object that runs the lifecycle steps on the owner thread. |

### Fibers and effects

`ctx.use(component)` creates a fiber for the component and returns it. The fiber runs the
component with a context of its own. Each call that registers something through that context,
such as `ctx.on(...)`, `ctx.provide(...)`, or `ctx.effect(...)`, is an effect of the fiber.

When the fiber is disposed, pycordis calls the inverses in the reverse order of registration.
A child fiber ends before its parent.

```python
from pycordis import Context, ImmediateScheduler

root = Context(ImmediateScheduler())


def greeter(ctx: Context, config: object) -> None:
    print("start")
    ctx.effect(lambda: lambda: print("stop"))


fiber = root.use(greeter)  # prints "start"
fiber.dispose()  # prints "stop"
```

### Services and dependencies

A component that needs a service declares it with `inject`. The fiber stays in the `PENDING`
state until a provider exists, and it unloads when the provider goes away.

```python
from pycordis import Context, ImmediateScheduler, Service, inject


class Database(Service):
    provide = "db"

    def cordis_init(self):
        print("database open")
        return lambda: print("database closed")


@inject("db")
class Report:
    def __init__(self, ctx: Context, config: object) -> None:
        print("report loads with", ctx["db"])


root = Context(ImmediateScheduler())
report = root.use(Report)  # PENDING: nothing provides "db"
database = root.use(Database)  # prints "database open", then the report loads
database.dispose()  # the report unloads first, then "database closed"
```

The fiber states are `PENDING`, `LOADING`, `ACTIVE`, `FAILED`, `UNLOADING`, and `DISPOSED`
(see `FiberState`).

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> LOADING: every injected service has a provider
    LOADING --> ACTIVE: apply returns
    LOADING --> FAILED: apply raises
    ACTIVE --> UNLOADING: a provider changes
    UNLOADING --> PENDING: effects reverted
    PENDING --> DISPOSED: dispose
    ACTIVE --> DISPOSED: dispose
    FAILED --> DISPOSED: dispose
```

Read a service through the context, with `ctx["db"]` or `ctx.get("db")`. A component can read
only a service that its fiber, or an ancestor fiber, declares in `inject` or provides. For any
other service, both reads raise `CordisError`, and a note on the error names the two ways to
declare the read. The two reads differ only when the fiber that declares the service is not
loaded, or when `strict` hides a provider whose fiber is not `ACTIVE`: then `ctx["db"]` raises,
and `ctx.get("db")` returns `None`. Both reads give the provider that the fiber loaded against,
also after the provider changes, until the fiber loads again. A read from the root context is
not checked.

A component receives its context and its configuration: `apply(ctx, config)`. A
`Key[Database]("db")` gives a type checker the type of the value.

A host can see which provider a context resolves, with no check, through
`ctx.reflect.get(ctx, "db")`.

#### Optional services

A component that can work without a service does not put the service in its own `inject`,
because then the component waits for a provider. It reads the service in a child fiber that
injects it. The child fiber loads when a provider is visible, and unloads when the provider goes
away. The component itself loads at once.

```python
from pycordis import Context, ImmediateScheduler


def apply(ctx: Context, config: object) -> None:
    ctx.inject(["metrics"], lambda inner: print("metrics:", inner.get("metrics")))


root = Context(ImmediateScheduler())
fiber = root.use(apply)  # ACTIVE: the component does not wait for "metrics"
root.provide("metrics", {"count": 0})  # prints "metrics: {'count': 0}"
```

For a service in another realm, isolate the name first:
`ctx.isolate("metrics", label).inject(["metrics"], callback)`. An `inject` of an ancestor does
not admit a read across an isolate, so `ctx.isolate("metrics", label).get("metrics")` raises.

### Failure

If `apply` raises, the fiber goes to `FAILED`, pycordis reverts the effects that the component
registered, and `fiber.error` holds the exception. The error does not reach the parent or the
siblings. The fiber does not load again until its component or configuration changes.

An error in a listener of a notification event (`internal/plugin`, `internal/replace`,
`internal/status`, `internal/service`, `internal/effect`, `internal/commit`, or
`internal/dispatch`) does not stop the change that the event reports. pycordis logs the
error with the logger of the listener's fiber, and calls the next listener.

### Configuration

A component can have a `Config` attribute: an object with `model_validate`, or a function from
the raw configuration to the validated one. `ctx.use(component, config)` validates `config`
before `apply` runs. An invalid configuration fails the fiber with a `ValidationError`. The
validator must be synchronous: a validator that returns an awaitable raises `TypeError`.

## Choose a Scheduler

pycordis does not use `asyncio`. The host selects the scheduler when it creates the root
context.

| Scheduler | Use it when |
|---|---|
| `ImmediateScheduler` | Tests and headless programs. Lifecycle work runs to completion when the outermost call returns. |
| `FramePumpScheduler` | A host with a frame loop. Call `scheduler.pump(max_steps)` or `scheduler.pump(budget=seconds)` once per frame. A call stops at its step limit or its time budget, and never blocks. |

A frame loop that limits lifecycle work by time passes a budget, and reads `pending` to see
whether steps remain:

```python
from pycordis import Context, FramePumpScheduler

scheduler = FramePumpScheduler()
root = Context(scheduler)


def on_frame() -> None:
    scheduler.pump(budget=0.002)  # no later step starts after 2 ms
    if scheduler.pending:
        ...  # work remains for the next frame
```

When the queue has work, the first step of a call always runs, so a frame can be late by at
most one step. The budget measures the scheduler clock (`time.monotonic` by default). Pass
`FramePumpScheduler(clock=manual_clock.now)` to use the clock of a `ManualClock`. A blocking
wait, such as `ImmediateScheduler.serve`, uses real time.

An asynchronous effect is an `async def` coroutine or an async generator that awaits only a
`Deferred` or a `Fiber`. Use `fiber.wait()` to get a `Deferred` that completes when a fiber
becomes active.

## The Host Contract

A host program uses only these public contracts:

- **Owner thread**: the thread that creates the scheduler owns the root context. Every call to
  a `Context`, a `Fiber`, or a core service must come from that thread. A call from another
  thread raises `CordisError("WRONG_THREAD")`.
- **Thread-safe entry points**: `Scheduler.submit(fn)` and the completion of a `Deferred` are
  the only operations that another thread can call. `submit` runs `fn` on the owner thread in
  a later step.
- **Introspection**: the reads of a fiber (`fiber.state`, `fiber.error`, `fiber.children`,
  `fiber.parent`, `fiber.unresolved`, and `fiber.get_effects()`) are read-only. Each part
  of the live tree has a change signal. See [Show the live tree](#show-the-live-tree).
- **Logging**: pycordis writes to the standard `logging` logger `pycordis` and its children.
  The host sets the handlers and the levels. The library does not set them.

## Show the live tree

A host that shows or checks the fiber tree keeps a model of it, and builds the model again
when a part changes. Each part has a read and a signal. The signal is a notification event
(see [Failure](#failure)): it fires after the change, and the listener reads the new result.

| Part | Read | Signal |
|---|---|---|
| Fiber tree | `fiber.children` | `internal/plugin` |
| State | `fiber.state`, `fiber.error` | `internal/status` |
| Component | `fiber.runtime` | `internal/replace` |
| Providers | `ctx.get(name)` | `internal/service` |
| Effects | `fiber.get_effects()` | `internal/effect` |
| Services that the fiber waits for | `fiber.unresolved` | `internal/plugin`, `internal/replace`, `internal/service` |
| Fiber of a `ctx.use()` effect | `EffectMeta.fiber` | `internal/effect` |

`fiber.unresolved` is a tuple of the names of `inject` that have no accepted provider. It is
empty for an `ACTIVE` fiber, for a disposed fiber, and for the root fiber. The `ctx.use()`
entry of each child in `get_effects()` has the child in `EffectMeta.fiber`; the field is
`None` for every other effect.

A listener of these events can follow these rules:

- `internal/plugin`, `internal/replace`, `internal/status`, and `internal/effect` give the
  fiber as the first argument. `internal/service` gives the service name and its new value.
- `internal/service` reaches only a listener whose context uses the same realm of the
  name. A host that watches every realm registers with `EventOptions(is_global=True)`.
- `internal/effect` fires once for the synchronous part of each setup and of each `apply`
  of a component, and once for each unload, so one event can cover many changes. An async
  setup or `apply` gives one more event for each change that it makes after an `await`, so
  do not count events to count loads. An event can also come with no net change. Do not
  assume that the result differs; mark the fiber as changed and read it again later.
- A listener that `ctx.on` registers gets the event of its own registration.
- A listener must not add an effect to the fiber of an `internal/effect` event for each
  call, because each effect gives a new event.
- An `EffectMeta` keeps its fiber alive. A host that stores old metas also keeps the disposed
  fibers.
- A collect changes the `children` of an `EffectMeta` in place. To keep a snapshot for a
  later comparison, store `copy.deepcopy(fiber.get_effects())`. The copy refers to the same
  fibers.
- A change inside an effect handle that the context of another fiber made is reported on
  that other fiber.

This example marks a fiber as stale on each signal, and then reads the stale fibers:

```python
from types import SimpleNamespace

from pycordis import Context, EventOptions, Fiber, ImmediateScheduler

host = Context(ImmediateScheduler())
stale: set[Fiber] = set()  # the fibers whose row in the status view is out of date


def walk(fiber: Fiber) -> list[Fiber]:
    return [fiber, *(row for child in fiber.children for row in walk(child))]


def mark(fiber: Fiber, *_: object) -> None:
    stale.add(fiber)


for event in (
    "internal/plugin",
    "internal/replace",
    "internal/status",
    "internal/effect",
):
    host.on(event, mark)
# A provider change does not name the fibers that it affects: mark all of them.
host.on(
    "internal/service",
    lambda *_: stale.update(walk(host.fiber)),
    EventOptions(is_global=True),
)


def show() -> None:
    for fiber in sorted(stale, key=lambda f: f.name):
        effects = [meta.label for meta in fiber.get_effects()]
        print(fiber.name, fiber.state.name, fiber.unresolved, effects)
    stale.clear()


def app(ctx: Context, config: object) -> None:
    ctx.effect(lambda: lambda: None, "cache")


host.use(SimpleNamespace(name="app", inject=["db"], apply=app))
show()  # app PENDING ('db',) [], and a row for root
host.provide("db", object())
show()  # app ACTIVE () ['cache'], and a row for root
```

## Bind a Service for the Lifetime of Its Provider

A change of the service at a key reloads every dependent. Use this rule to keep the program
stable:

1. Bind a service at a key for the whole life of its provider. Do not rebind a key to show a
   new value.
2. Keep a value that changes often inside a stable service. The service publishes change events
   (`ctx.emit(...)`), and dependents listen with `ctx.on(...)`.

```python
class Settings(Service):
    provide = "settings"

    def __init__(self, ctx: Context, config: object) -> None:
        super().__init__(ctx)
        self.values: dict[str, object] = {}

    def update(self, **changes: object) -> None:
        self.values.update(changes)
        self.ctx.emit("settings/changed", self.values)
```

Here `update` changes the value in place and sends an event. No dependent reloads.

## Load Plugins from Data

A host whose plugin set comes from data (a list of dicts that it parsed from a file, for
example) can give the data to the loader. The loader makes the `use`, `dispose`, and `update`
calls. `pycordis.loader` is a public module that `import pycordis` does not import.

Each entry is a dict. These fields are the options of an entry:

| Field | Meaning |
|---|---|
| `id` | The name of the entry in its tree. It cannot contain `:`. The loader gives a random `id` to an entry that has none. |
| `name` | The component: `"package.module"` or `"package.module:attribute"`. |
| `config` | The config that the component receives. For a group, the list of child entries. |
| `group` | `True` for a structure. A group is always enabled, and its `disabled` value applies to its children. Its `name` is `"pycordis.loader:Group"`. |
| `disabled` | `True` keeps the component unloaded. It is a `bool`: the loader does not evaluate expressions. |
| `inject` | The services that must exist before the component loads. |
| `intercept` | The intercept configuration by service name. A change reaches the running component with no reload. |
| `isolate` | A realm for each service name: `True` for a realm of the entry, or a label that entries share. |

```python
from pycordis.loader import Group, Loader


def hello(ctx, config):
    def start():
        print("hello", config["who"])
        return lambda: print("bye", config["who"])

    ctx.effect(start)


components = {"hello": hello, "pycordis.loader:Group": Group}
loader = Loader(Context(ImmediateScheduler()), import_function=components.__getitem__)
loader.read(
    [
        {"id": "a", "name": "hello", "config": {"who": "a"}},
        {
            "id": "box",
            "name": "pycordis.loader:Group",
            "group": True,
            "config": [{"id": "b", "name": "hello", "config": {"who": "b"}}],
        },
    ]
)
loader.update("a", {"disabled": True})
loader.remove("box")
print(loader.root.data)
```

The loader follows these rules:

- **Import**: by default, the loader resolves `name` with `importlib`. A host can give its own
  function with the `import_function` argument. A missing module of the entry and a missing
  module that the component imports are different errors.
- **Ownership**: the loader copies the dicts that the host gives, and it owns the fibers that
  it creates. A later change to a host dict has no effect. Use `read`, `create`, `update`, and
  `remove` to change the tree.
- **Options**: the loader changes the options of an entry only for a host call, or when the
  component of the entry disposes its own fiber (the loader then sets `disabled: True`). The
  loss of a group or of a dependency never changes them.
- **Saving**: a host that saves changes overrides `EntryTree.commit`. It receives an
  `EntryChange` after each change, with copies of the new and the previous options. `commit`
  must not raise. If it raises for a change that a fiber makes itself (`fiber.update`, or a
  component that disposes its own fiber), the loader logs the error with the logger of its
  fiber, and the change stays applied in memory but is not saved. If it raises for a call of
  `create`, `update`, or `remove`, the error goes to the caller.
- **Moves**: `update(id, {}, parent)` moves an entry. The component keeps running when the new
  group has the same isolation, intercepts, and `meta` as the old one. Otherwise, and for a
  move to another tree, the loader loads the component again. A change of `isolate`, `name`,
  or `inject` also loads it again.
- **Groups**: a group takes members after its own component has started. With a
  `FramePumpScheduler`, pump the scheduler after you create a group and before you move an
  entry into it.
- **Waiting**: `loader.wait()` returns a `Deferred` that completes when no entry loads or
  unloads. An entry that waits for a service is not busy.

## Timers

A timer that a plugin starts and does not stop runs after the plugin unloads. The timer
service avoids this: each timer is an effect of the fiber that starts it, so the fiber stops the
timer when it unloads. `pycordis.timer` is a public module that `import pycordis` does not
import.

1. The host provides a clock as the service `clock`. The timer service reads it.
2. The host uses `TimerService`.
3. A plugin that injects `timer` reads the timer methods from its context, for example
   `ctx["timeout"]`.

```python
from pycordis import Context, ImmediateScheduler
from pycordis.timer import CLOCK, ManualClock, TimerService

clock = ManualClock()
root = Context(ImmediateScheduler())
root.provide(CLOCK, clock)
root.use(TimerService)


def reminder(ctx: Context, config: object) -> None:
    ctx["timeout"](lambda: print("time is up"), 1.0)


reminder.inject = ["timer"]
fiber = root.use(reminder)
clock.advance(1.0)
```

The timer methods, with delays in seconds:

| Method | Result |
|---|---|
| `timeout(callback, delay)` | Calls `callback` once. It returns the effect handle. |
| `interval(callback, delay)` | Calls `callback` every `delay` seconds. It returns the effect handle. |
| `sleep(delay)` | Returns a `Deferred` that a task awaits. |
| `ticks(delay)` | Returns an async iterator for a task: `async for _ in ctx["ticks"](1.0)`. |
| `throttle(callback, delay, trailing=True)` | Returns a function that runs `callback` at most once in each `delay` seconds. |
| `debounce(callback, delay)` | Returns a function that runs `callback` after `delay` seconds with no call. |

- **Unload**: when the fiber unloads, its timers stop. A `sleep` that is pending rejects with
  `CordisError("Context has been disposed")`, and so do the pending reads of `ticks`. Call the
  handle of a timer, or `dispose()` on the result of `throttle` or `debounce`, to stop one timer
  earlier.
- **Early exit from a loop**: `break` or an exception in `async for` does not close `ticks`.
  Use `contextlib.aclosing` to stop the timer at the exit.
- **Lost ticks**: `ticks` does not buffer. A tick that comes while no read is pending is lost.
- **Errors**: an `Exception` from a callback that the clock runs is logged with the logger of
  the plugin's fiber, and the other timers continue.
- **A change of clock**: when the host provides a different clock, the timer service reloads,
  and so does every plugin that injects `timer`. No timer runs on the old clock.

Choose the clock for the host:

- `ManualClock` moves only when the host calls `advance(seconds)` on the owner thread. Use it
  in tests, and in a host with a frame loop: call `advance` each frame with the elapsed time.
- `ThreadingClock(scheduler)` uses one worker thread, and the scheduler runs each callback on
  the owner thread. Use it in a headless host. Call `close()` after the root context is
  disposed. With `ImmediateScheduler`, the callbacks of `timeout`, `interval`, `throttle`,
  and `debounce` run only while the owner thread serves submitted work: call
  `scheduler.serve(until, timeout)`, which runs that work until `until()` gives `True`.

```python
from pycordis import Context, ImmediateScheduler
from pycordis.timer import CLOCK, ThreadingClock, TimerService

scheduler = ImmediateScheduler()
root = Context(scheduler)
clock = ThreadingClock(scheduler)
root.provide(CLOCK, clock)
root.use(TimerService)
ticks: list[int] = []


def poller(ctx, config=None):
    ctx["interval"](lambda: ticks.append(1), 0.01)


poller.inject = ["timer"]
root.use(poller)
scheduler.serve(lambda: len(ticks) >= 3, timeout=10)
root.fiber.dispose()
clock.close()
```

## Watch files

Plugins that react to changed files each need a file watch. When each plugin opens its
own watch, the same file is watched several times, and the program has no list of the
open watches. The file service keeps the watches in one place: the host mounts one
file-system provider at a path, and the service gives every file watch below that path to
that provider. A plugin asks the service for a watch, and a provider reports events to
the service. `pycordis.fs` is a public module that `import pycordis` does not import.

A watch belongs to the fiber that creates it, the same way effects do: the fiber ends the
watch when it unloads, and `watch.dispose()` ends it early. A mount is an effect too: the
provider is mounted for as long as its fiber lives, and a change of the mounts moves every
watch to the provider that now serves its path.

```python
import os
from collections.abc import Callable

from pycordis import Context, ImmediateScheduler
from pycordis.fs import FsService, WatchOptions, WatchSink

# A path is absolute only with its drive on Windows, so this builds the absolute form.
NOTES = os.path.abspath("/notes")


class ManualProvider:
    """A provider that reports what the code below tells it to."""

    def __init__(self) -> None:
        self.sinks: list[WatchSink] = []

    def watch(
        self, sink: WatchSink, path: str, options: WatchOptions
    ) -> Callable[[], None]:
        self.sinks.append(sink)

        def stop() -> None:
            self.sinks.remove(sink)

        return stop


provider = ManualProvider()
root = Context(ImmediateScheduler())
root.use(FsService)
root["fs"].mount(NOTES, provider)


def notes_plugin(ctx: Context, config: object) -> None:
    watch = ctx["fs"].watch(os.path.join(NOTES, "ideas.md"))
    watch.on("ready", lambda: print("notes scan finished"))
    watch.on("change", lambda path: print("changed:", path))


notes_plugin.inject = ["fs"]
root.use(notes_plugin)

provider.sinks[0].ready()
provider.sinks[0].change(os.path.join(NOTES, "ideas.md"))
root.fiber.dispose()
```

A watch resolves its path (an absolute `str` or `os.PathLike`; a relative path raises
`FsError` with the code `InvalidPath`), routes it to the mount with the longest containing
prefix, and starts the provider watch. It gives a `Watcher`:

- `watch.on("change", listener)` — after each modification, replacement, deletion, or
  appearance of a watched file. A file that appears is a file that is made at the path,
  moved there from outside the watch, or brought in by a directory that moves in. A
  directory that leaves a watched directory also gives a `change` that names the
  directory. A listener reads it as a change of each path at or below the directory. The
  listener takes the path.
- `watch.on("ready", listener)` — once, after the provider finished its initial scan. A
  `ready` listener that joins later runs in a later scheduler step.
- `watch.on("error", listener)` — on a failed listen, or on the error of a `change` or
  `ready` listener. The listener takes the error. Without an `error` listener, the error
  goes to the fiber's logger as a warning.

Each `on` returns a function that removes the listener. A listener can return `None`, a
coroutine, or a `Deferred`: the service runs a coroutine as a task of the watch's fiber,
and sends a failed task or a rejected `Deferred` to the `error` listeners.

Provider changes move watches:

- A mount below another mount takes the watches of its range: mounting `/notes/work` moves
  the watch of `/notes/work/todo.md` there, and ending the deeper watch moves it back.
- A watch that loses its provider waits. The service logs it at `DEBUG`. When a provider
  is mounted again for the path, the watch resumes without a second `ready`.
- An error of a new connection goes to the `error` listeners of the watches that the move
  touches.
- In a move, the old provider gets the stop call for the watch, and the new provider gets
  a `watch` call for the same path.

### The watchdog provider

`pycordis.fs.watchdog` gives a provider that uses the change notifications of the
operating system. It is an extra, because it needs the `watchdog` package:

```sh
pip install 'pycordis2[watchdog]'
```

Load the provider as a component, with the directory it serves. It mounts itself at that
directory, so a program that loads it needs no mount call of its own:

```python
import pathlib
import tempfile

from pycordis import Context, ImmediateScheduler
from pycordis.fs import FsService
from pycordis.fs.watchdog import WatchdogConfig, WatchdogProvider

notes = pathlib.Path(tempfile.mkdtemp())  # the directory the program watches
root = Context(ImmediateScheduler())
root.use(FsService)
root.use(WatchdogProvider, WatchdogConfig(mount=str(notes)))

watch = root["fs"].watch(notes / "ideas.md")
watch.on("change", lambda path: print("changed:", path))
watch.dispose()  # end the watch; the provider thread ends when the last watch ends
```

The provider reports the path of the file that changed. A watch of a directory reports the
path of the changed file below it, written with the watch path as its prefix. A watch of a
file reports that file, and a rename that replaces the file reports the same file. A rename
gives one report for each side that the watch holds: the file that went away and the file
that took its place. A file that appears at the path of a watch is a change, also when it
is moved in from outside the watch. A change of only the attributes of a file (its mode or
its times) is not a change.

A directory that leaves the watch, by a deletion, a move out of the watched tree, or a
rename inside it, is one change that names the directory, because its files are gone when
the observer reports the event. A listener reads that change as a change of each path at or
below the directory. The provider reports the directory when the filter keeps it, so a kept
directory with no kept file below it also reports its path, and a directory that is deleted
with its files reports its own path in addition to each file. On Windows, the filter tests
a removed directory as a file, so a filter that keeps the directory only by its rule for
directories does not report it there. A directory that only changes, and the watched
directory itself, report nothing.

A directory that arrives, by a creation, a move in from outside the watch, or a rename
inside it, reports each file below it that the filter keeps, because the observer names the
directory and not its files. The provider reads the kept part of the directory to find
them, so a file that is written in a new directory before the provider schedules the
directory also reports, and a new directory with no kept file reports nothing. A tree that
arrives directory by directory, as an archive is extracted, starts one read for each
directory that the observer names, so a file can report more than once.

A watch path that goes through a symbolic link reports paths through the same link. On an
observer that needs one operating-system watch for each directory (inotify, kqueue,
polling), a symbolic link to a directory is followed, and a change of a file inside its
target reports the path through the link. An observer that watches a whole tree (macOS and
Windows) reports what the operating system reports for that tree, and the operating system
does not report a change inside a link target that stands outside it. On such an observer,
the provider follows no link either, so a directory that arrives reports no file below a
symbolic link that it holds.

`filter` decides which events of a directory watch reach the watch, and the provider
applies it to every watch of its own connection: two watches of one directory with
different filters ask for their own paths. A compiled filter is a function of an entry
name relative to the watched directory and the type of that entry;
`pycordis.fs.compile_filter` builds one from glob patterns, and owns the matching rules.

The provider owns one worker thread, named `pycordis-fs-watchdog`, and the `watchdog`
emitter threads of its schedules. A provider with no watch holds no thread: the worker
starts when a watch arrives, and ends when the last watch of the provider ends. The
worker also does the schedule work, so a program that watches many directories does not
read directories on the owner thread. A watch call returns before the worker schedules the
path. `ready` dispatches once per watch, after the schedule of the watch returns, so a
listener for `ready` knows that the platform watch covers the path; `change` dispatches with
the path of a changed file that the watch holds, and never with a path that the watch does
not hold.

### The thread rule

A provider reports events through the `WatchSink` it received in its `watch` call. The sink
accepts the calls (`change(path)`, `ready()`, `error(error)`) from any thread, so a provider
can report from a worker thread. A listener never runs on the provider thread: each event
runs in one scheduler step on the owner thread of the context. With a `FramePumpScheduler`,
a listener for an event that a provider thread reported runs in the next `pump()` call.

Ending a connection closes the sink before the provider's stop function runs: an event that
the provider reports after that point is dropped, and an event that is still queued is
dropped too, because a change after the revert of a watch effect must not reach a listener.
The stop function may return a `Deferred`; the end waits for the `Deferred`, so a provider
can finish a worker thread before the end completes.

### Batching changes

A program that reacts to changes often wants one action for a burst of changes, not one
action per event. Batching belongs to the consumer, and the timer service gives it:

```python
from pycordis.timer import CLOCK, ManualClock, TimerService

clock = ManualClock()
root = Context(ImmediateScheduler())
root.provide(CLOCK, clock)
root.use(TimerService)
root.use(FsService)
provider = ManualProvider()
root["fs"].mount(NOTES, provider)


def todo_plugin(ctx: Context, config: object) -> None:
    paths: set[str] = set()

    def flush() -> None:
        print("changes:", ", ".join(sorted(paths)))
        paths.clear()

    send = ctx["debounce"](flush, 0.2)
    watch = ctx["fs"].watch(NOTES)

    def on_change(path: str) -> None:
        paths.add(path)
        send()

    watch.on("change", on_change)


todo_plugin.inject = ["fs", "timer"]
root.use(todo_plugin)

provider.sinks[0].change(os.path.join(NOTES, "a.md"))
provider.sinks[0].change(os.path.join(NOTES, "b.md"))
clock.advance(0.2)
root.fiber.dispose()
```

A provider component can mount itself: subclass `pycordis.fs.BaseProvider` (it injects
`fs`) and implement `watch(sink, path, options)`. `ProviderConfig` gives the config with the
`mount` field. The provider mounts after the constructor of the whole class has returned,
so a subclass constructor sets its state after `super().__init__()` and `watch` finds that
state. A subclass that defines `cordis_init` calls `super().cordis_init()`; the mount is the
last step of its own load.

`watch` returns a function that ends the watch. A provider that has nothing to release
returns a function that does nothing: `None` is not valid, and the call of `FsService.watch`
raises `TypeError`. The function can return a `Deferred` that completes when the provider has
released the watch.

## Reload modules

A development tool or an interactive host can load new code into a running system. The `Hmr`
service takes the paths of the files that changed, imports the changed modules again, and moves
the live fibers of their components to the new code. A fiber keeps its identity, its config,
and its place in the fiber tree. `pycordis.hmr` is a public module that `import pycordis` does
not import. A production host can restart instead.

`Hmr` can also watch the files itself. `HmrConfig.watch` takes a `WatchConfig`. With
`WatchConfig(enabled=True)`, the service asks the service for `fs` for one watch per scope entry
of `HmrConfig.scope`, with `files` as the filter of each watch and `debounce` in seconds, and
reloads the changes that one debounce window collected in one transaction. The watch needs a
provider for `fs` and one for `timer`, which serves the debounce. When one of these providers
changes, the watch starts again and keeps the changes that it has not reloaded yet. If
`files` is empty, no watch starts, and with `enabled=True` the service logs a warning.

Without `watch`, the host watches its own files and calls `reconcile` with the changed paths.
`reconcile` takes a function that returns the paths (absolute paths of files or directories), and
it returns a `Deferred` of a `ReloadResult`.

```python
import sys
import tempfile
from pathlib import Path

from pycordis import Context, ImmediateScheduler
from pycordis.hmr import Hmr, HmrConfig

plugins = Path(tempfile.mkdtemp())
sys.path.insert(0, str(plugins))
source_file = plugins / "greeter.py"
template = "def apply(ctx, config=None):\n    ctx.on('greet', lambda: {!r})\n"
source_file.write_text(template.format("hello"))

import greeter

root = Context(ImmediateScheduler())
hmr_fiber = root.use(Hmr, HmrConfig(scope=(str(plugins),)))
fiber = root.use(greeter.apply)
print(root.bail("greet"))

source_file.write_text(template.format("hi"))
result = root.get("hmr").reconcile(lambda: [source_file]).result()
print(root.bail("greet"), result.settled == [fiber])
hmr_fiber.dispose()
```

A reload follows these rules:

- **What reloads together**: a changed module is a loaded module whose file is a changed path or
  is below a changed directory. Every module that imports a changed module reloads too, also
  when no component uses it, so that a later import gets the new code.
- **Which modules**: the service sees the modules below `HmrConfig.scope` (by default the
  working directory) that are not part of the Python installation. Other modules never reload.
- **Components**: a component of a module is a value in the module namespace, or the module
  itself, that the registry knows. Its replacement is the value of the same attribute in the new
  module. The registry moves the fibers with `RegistryService.replace`.
- **Units**: components that share a changed module form one unit. A unit applies as a whole,
  or not at all.
- **One transaction at a time**: a second call waits for the running one. A call from inside the
  running transaction rejects with `CordisError`.
- **Blocking**: an import runs on the owner thread and blocks it until the import ends, unless
  `run_imports` runs it on another thread (see
  [Import on another thread](#import-on-another-thread)).
- **Rollback**: an error that ends the transaction, and an abort, remove only the modules that
  the transaction created from a spec that the import system found on the thread that ran the
  imports. These modules stay loaded: a module that another thread imported, also when the
  imports looked the name up first; a module that module code put into `sys.modules` by hand; a
  module that existed before the imports and that module code reloaded; and a module that the
  host `graph` function imported.

The `ReloadResult` has three lists:

| Field | Meaning |
|---|---|
| `settled` | The moved fibers that still exist after they settled. A fiber whose new component raised in `apply` is in the list, in the state `FAILED`. The next change of its file retries it. |
| `aborted` | A unit whose new modules failed to import, or whose new value is not a component. Its old modules are in `sys.modules` again, and its fibers are as before. A later change of the files retries the unit. |
| `skipped` | A change that needs a restart. The reason is a `SkipReason`: a host module (`HOST_MODULE`), a C extension (`EXTENSION_MODULE`), or components of one unit that now hold different values (`AMBIGUOUS_EXPORT`). The other changes apply. |

A module that the `__main__` module imports, and the names in `HmrConfig.host_modules`, are host
modules. The host holds their objects, so they never reload.

These limits apply to every host:

- An object that the host holds, and a name that a host module imported with
  `from plugin import name`, keep the old code.
- The module globals of a reloaded module start again from the module source. A C extension
  does not reload.
- `sys.modules` belongs to the process, so only one `Hmr` is active in a process. A reload also
  affects other root contexts and other libraries that imported the module.
- Python checks a bytecode cache file against the modification time of the source in whole
  seconds and against its size. A change in the same second that keeps the size can load the old
  bytecode.
- The old imports of a module that was imported after the last transaction, and that changed
  before the next one, come from its new source. Call `reconcile` with no paths after the host
  loads modules to record them.
- `reconcile` finds a nested call only through a view of the service that `ctx["hmr"]` returns.
  A component that calls `reconcile` reads `hmr` this way, so it, or an ancestor, must inject
  `hmr`. If a moved fiber waits for a call through another reference, the transaction does not
  end.

### Import on another thread

A host with a frame loop can keep it running while the modules import. `Hmr` takes the keyword
`run_imports`, an `ImportRunner`: a function that gets the import job and runs it. The job
imports the new modules and touches only `sys.modules` and the import system. The registry
check, the partition into units, the restore of the old modules, and `RegistryService.replace`
stay on the owner thread, in steps of the scheduler, so the registry is well formed after every
step, also while an import runs. The default runner runs the job at once on the owner thread.

A runner returns `None` when it ran the job before it returned. Otherwise it returns a
`Deferred` that completes after the job has returned or raised, or when the job will never start.
The rollback depends on this rule: it must not run while the job imports.
`Deferred.from_future` gives the `Deferred` of a thread pool:

```python
from concurrent.futures import ThreadPoolExecutor

from pycordis import Context, Deferred, FramePumpScheduler
from pycordis.hmr import Hmr, HmrConfig

pool = ThreadPoolExecutor(max_workers=1)


class ThreadedHmr(Hmr):
    def __init__(self, ctx: Context, config: HmrConfig | None = None) -> None:
        super().__init__(
            ctx, config, run_imports=lambda job: Deferred.from_future(pool.submit(job))
        )
```

A host that passes the keyword from the `__init__` of a subclass uses the subclass in `ctx.use`.
The host calls `pump` once for each frame, and the transaction continues on the owner thread in
the first `pump` call after the job ended. While the job runs, a call of `reconcile` from another
step waits for the running transaction.

The place of `Hmr` in the process belongs to one instance, because only that instance changes
`sys.modules`. A dispose of `Hmr` starts its release: from then on `reconcile` rejects with
`CordisError("Context has been disposed")`, also on a reference that the host kept, and a queued
transaction rejects when it starts. A transaction whose job runs at that time does not commit. It
puts the old modules back, its fibers keep the old code, and it rejects with the same error. The
dispose waits only for this rollback, and not for `changes`, for queued transactions, or for the
moved fibers. So another `Hmr` cannot start, and change `sys.modules`, while a job imports, and a
dispose with the default runner ends at once.

These risks apply to a runner that uses another thread:

- While the job runs, the accepted modules are not in `sys.modules`. Code that the owner thread
  runs in that time must not import a module of the scope: it gets the new module, and it waits
  for the import lock if the job imports the same module.
- Module code that needs the main thread, such as GUI setup or `signal.signal`, fails on a
  worker thread. The unit aborts, and its old modules come back. Module code that calls a method
  of a context, a fiber, or a service fails with `WRONG_THREAD` in the same way.
- A CPU-bound import slows the frames, because of the global interpreter lock, but it does not
  stop them.
- The host must not run another reloader that changes `sys.modules` while the job runs.

### Reload modules with your own loader

A host that imports and evicts modules itself uses the graph helpers and leaves the reload to
Python. `EdgeCache` keeps the imports that each loaded module had when the cache first read it.
`accepted_modules` gives the changed modules and the modules that import them, which are the
modules to evict and import again. `closure` gives the modules that a module reaches along its
imports, for a host that needs the reach of one component.

Call `snapshot` after the host loads its modules and before a file of them changes. The cache
reads each module object one time, so the first read of a file that changed already gives the
imports of the new source.

```python
import importlib
import sys
import tempfile
from pathlib import Path

from pycordis.hmr import EdgeCache, accepted_modules, source_graph

plugins = Path(tempfile.mkdtemp())
sys.path.insert(0, str(plugins))
(plugins / "demo_core.py").write_text('value = "one"\n')
(plugins / "demo_app.py").write_text("import demo_core\n\nprint(demo_core.value)\n")

importlib.invalidate_caches()
importlib.import_module("demo_app")  # prints one

edges = EdgeCache(source_graph([str(plugins)]))
edges.snapshot()  # record the imports of the loaded modules

(plugins / "demo_core.py").write_text('value = "second"\n')
changed = accepted_modules(["demo_core"], edges.snapshot())
print(sorted(changed))  # ['demo_app', 'demo_core']

for name in sorted(changed):
    sys.modules.pop(name)
importlib.invalidate_caches()
importlib.import_module("demo_app")  # prints second
```

The helpers do not touch a context or a scheduler. `closure` and `accepted_modules` are pure
functions, so any thread can call them. One `EdgeCache` instance has mutable state, so one
thread at a time uses it.

## Where to Go Next

- The [API Reference](api/index.md) has the full contract of every public name.
- [Architecture](architecture.md) states the guarantees that pycordis keeps and the differences
  from the upstream implementation.
