# Build Spec: Introspection Signals

**Status**: ✅ Completed — the maintainer approved the [Decisions](#decisions); all increments are complete

**Reference**: [#34 Add a notification event that pycordis emits when a fiber adds a top-level effect or reverts one.](https://github.com/uclatommy/pycordis/issues/34)

## Goal

Give a host a change signal and a public read for each part of the fiber introspection: an
`internal/effect` event for `get_effects()`, a `Fiber.unresolved` read of the services that a
fiber waits for, and an `EffectMeta.fiber` link from a `ctx.use()` effect to its child fiber.
First, fix the two lifecycle bugs that these signals make easier to reach: a `dispose` during
the creation of a fiber, and a `restrict` rejection that a later load ignores.

## Architecture

### The gaps

A host that shows or checks the live tree caches a model and builds it again on a change
signal. Three parts of the introspection have no signal or no public read (issue #34 and its
second comment):

| Part | Read | Signal | Gap |
|---|---|---|---|
| Fiber tree | `Fiber.children` | `internal/plugin` | — |
| State | `Fiber.state`, `Fiber.error` | `internal/status` | — |
| Component | `Fiber.runtime` | `internal/replace` | — |
| Providers | `Context.get`, `reflect.find` | `internal/service` | — |
| Effects | `Fiber.get_effects()` | none | [Effect events](#effect-events) |
| Services that a fiber waits for | none: `reflect.find` does not apply `Impl.check` | — | [Unresolved services](#unresolved-services) |
| Effect that loads a child | none: only the label `ctx.use()` and the order of two lists | — | [Child link](#child-link) |

### Lifecycle calls during creation

Each new signal gives a listener a fiber at more points, and some of those points are inside
`Fiber.__init__`. Probes at `develop` `3a03236` show two bugs there:

1. Invariant: **`Fiber.dispose` on a fiber that is not the root ends the fiber, at any time
   that code can reach the fiber.** It breaks because `dispose` takes `self._handle is None`
   to mean "root", and `Fiber.__init__` assigns `_handle` only when the `ctx.use()` effect
   returns. During creation, a child fiber passes the root test, and `dispose` restarts it.
   Upstream assigns `fiber.dispose` at the same point, so a call in the window raises
   `TypeError` there.
2. Invariant: **a fiber whose `inject` a restriction rejects never runs its component.** It
   breaks because `Fiber._check_inject` decides the rejection only in `_attach` and
   `_replace`, and stores it in `_error`, which `update` clears. The epoch gate
   (`_set_epoch` does not load a fiber that has an error) is correct, but the error is not
   always in place.

| Call | Point | Result at `develop` |
|---|---|---|
| `dispose()` | an `internal/plugin` or `internal/status` listener during creation | the fiber restarts and stays `ACTIVE` |
| `dispose()` | the parent's `internal/effect` listener (new) | the same |
| `update(None)` | after a rejection, or an `internal/status` listener of the `FAILED` change | the error clears and the rejected component runs |
| `restart()` or `update()` | an `internal/plugin` listener, once the checks run before the emit (see [Unresolved services](#unresolved-services)) | a load starts before `_attach` rejects, and the component runs (probe on a patched copy) |
| `restart()` | after a rejection | stays `FAILED` (correct) |

Enforcement points:

- **Root**: `Fiber.dispose` takes `self.runtime is None` as the root test, the same fact as
  `Fiber.__init__`.
- **Deferred dispose**: a `dispose` call while `_handle` is not yet assigned records the
  request as one `Deferred[None]`, which a second call returns too. As its last step,
  `Fiber.__init__` calls the handle and completes that `Deferred` with the result of the
  handle. So the fiber is `DISPOSED` before `ctx.use` returns. If the `ctx.use()` effect
  raises, `Fiber.__init__` rejects the recorded `Deferred` with that error before it raises.
- **Rejection owner**: `Fiber._rejection() -> CordisError | None` keeps the rule of
  `_check_inject` and returns the error instead of raising it. `_check_inject` goes.
  `Fiber.__init__` sets `self._error = self._rejection()` before the first event and before
  `_check_impl`. `update` sets `self._error = self._rejection()` where it set `None`.
  `_replace` sets it right after `self.inject = inject`, before the `internal/replace` event,
  because a `restart` from that listener would otherwise load a component that the
  restriction rejects. `_attach` reports an error that is already set with `_fail` (the log, and
  `internal/status` to `FAILED`), as it does now. Then no caller of `_refresh` can start a
  load of a rejected fiber, at any time.
- An `internal/plugin` listener of a rejected fiber reads `error` set and `state` `PENDING`.
  The `internal/status` change to `FAILED` follows in `_attach`, as it does now. A
  `restart` or `update` during the creation of a fiber that has no rejection starts the load
  at once, and `_attach` finds the epoch already set.

### Effect events

Invariant: **each change of the result of `fiber.get_effects()` is followed by an
`internal/effect` event for that fiber, and a listener of the event reads the changed result.**
An event can also follow writes that leave the result the same (see *What changes counts*
below).

Limit: a setup can return a handle that the context of another fiber made. That handle's
meta is then a child in this fiber's result, and the handle stays in the list of the fiber
that made it. A later collect into that handle reports on the fiber that made the handle
only. A probe at `develop`: the setup of an effect of fiber A returns
`root.effect(async_gen)`; when `async_gen` yields a child, `A.get_effects()` changes and the
root fiber gets the event. See [Decisions](#decisions).

#### How the effect list changes

The top-level list is `Fiber._disposables`, filtered to `EffectHandle` entries. Probes at
`develop` `3a03236` show six ways that the result changes. The issue names only the first two:

| Change | Site | Example |
|---|---|---|
| A handle enters the list | `Fiber.effect` (`self._disposables.push(handle)`) | An effect that an event listener adds to an `ACTIVE` fiber; `ctx.use` adds a `ctx.use()` entry to the parent fiber |
| A handle leaves because it is reverted | the remover in the inverses of `Fiber.effect` | An early call of an `EffectHandle`; `fiber.dispose()` removes the `ctx.use()` entry of the parent fiber |
| A handle leaves because another effect collects it | `collect` in `Fiber.effect` (`self._disposables.delete`) | An async setup that awaits between `ctx.on(...)` and `yield`: the child is top-level until the `yield` |
| The `children` of an entry grows | `collect` in `Fiber.effect` (`meta.children.append`) | The same async setup: `EffectMeta.children` of the parent gets the child |
| A handle enters the list a second time | the fiber runner's `collect` in `Fiber.__init__` | A component that returns or yields the handle of an effect: `get_effects()` lists the handle twice, as upstream does. The second entry leaves only at unload |
| Every handle leaves at once | `Fiber._unload` (`self._disposables.clear()`) | Unload, restart, dispose, root restart |

Three facts follow from the probes:

- A setup that raises does not add its own entry, but an effect that the setup registered and
  did not return stays in the list (it belongs to the fiber). So a raising setup can change
  the list.
- A call of a handle whose async setup is still running leaves the entry in the list until the
  setup ends. The entry leaves at that time, not at the call.
- The growth of `children` is not a write to the list: it changes `EffectMeta` objects that the
  list holds. A child from another fiber, or a child that collects a grandchild, changes the
  result with no list write. The collect reports on the fiber whose effect collects (see the
  limit above).

#### Enforcement point

Every write to the top-level list, and every collect into the `children` of an effect, goes
through one private owner in `fiber.py`. No other code holds the `DisposableList`, so a change
without an event cannot occur.

```mermaid
flowchart LR
    E["Fiber.effect<br/>(push, collect)"] --> L["_EffectList"]
    R["fiber runner<br/>(push)"] --> L
    H["EffectHandle()<br/>(remover)"] --> L
    U["Fiber._unload<br/>(clear)"] --> L
    L -->|"handle entry or children changed"| B{"batch open?"}
    B -->|yes| D["mark dirty"]
    B -->|no| X["ctx.emit('internal/effect', fiber)"]
    D -->|"outermost batch closes"| X
```

- **Owner**: `_EffectList(report: Callable[[], None])`. `report` is a bound method of the fiber
  that reads `self.ctx` when it runs, because `Fiber.__init__` builds the list before the
  context. Methods:
  - `push(value: Disposer) -> Callable[[], None]`: the remover reports only when it removed an
    entry. A remover call after `clear` removes nothing and gives no event. The remover of
    `DisposableList` returns `None`, so the owner compares `len` before and after the call;
    `DisposableList` does not change.
  - `collect(meta: EffectMeta, inverse: Disposer) -> None`: the `collect` of `Fiber.effect`
    (delete from the list, and append to `meta.children` for an `EffectHandle`).
  - `clear() -> list[Disposer]` and `__iter__`, as `DisposableList`. `clear` reports only
    when it removed an `EffectHandle`.
  - `__enter__`/`__exit__`: open and close a batch.
- **Batch**: `Fiber._execute` (component `apply` and effect setups) and the body of
  `Fiber.effect` (setup and push) each open a batch on the fiber. `Fiber._reload` is a
  `mirror = true` item, so the batch for a component `apply` is in `_execute`, not in
  `_reload`. `_execute` is not a `mirror` item; the batch makes it `adapted`. The batches
  nest. When the outermost batch closes, also through an exception, the
  fiber emits once if a change was marked. The batch clears the mark before it emits, so a
  change that a listener makes gives its own event. So a synchronous nested effect gives one
  event, and a component `apply` that registers many effects gives one event, not one per
  effect.
- **Unload**: `clear` is one change, so the unload of a fiber that has effects gives one event.
  The listener reads an empty list. The inverses run after the event, and `internal/status`
  reports the end of the unload. A `dispose` also gives an event on the parent fiber, when the
  remover of the `ctx.use()` entry runs, before the unload of the disposed fiber.
- **What changes counts**: a push or a removal of an `EffectHandle`, and a `collect` of an
  `EffectHandle`. A plain disposer (for example the one that a component returns) is not in
  `get_effects()` and gives no event. A batch does not compare the result before and after, so
  writes that cancel each other in one batch (a setup that yields a child and then raises) give
  one event with no net change. A listener must not assume that the result differs.

#### Event shape

`internal/effect(fiber)`. The listener receives the fiber and reads `fiber.get_effects()`. The
event does not carry an `EffectMeta` or a kind, because one event can cover more than one
change (a batch, an unload), and the six changes above do not reduce to "added" and
"reverted". See [Decisions](#decisions).

### Unresolved services

`Fiber.unresolved -> tuple[str, ...]` (a property, a snapshot like `Fiber.children`): the names
of `inject`, in order, that have no accepted provider in the fiber's current resolution. The
fiber's own store (`Fiber._store`, which `Fiber._check_impl` keeps) is the authority: the read
does not repeat the realm, `ACTIVE`, and `Impl.check` rules. It is `()` for a `DISPOSED`
fiber and for the root fiber, and `()` for an `ACTIVE` fiber because `_refresh` leaves `ACTIVE`
when a name has no provider. A `LOADING`, `UNLOADING`, or `FAILED` fiber can have names in
it. `FiberView.unresolved` delegates, and joins the names that a view gives (the `FiberView`
class docstring and the `restrict` docstring in `context.py` list them).

Invariant: **each change of `fiber.unresolved` is followed by an `internal/plugin`,
`internal/replace`, or `internal/service` event, and a listener of that event reads the new
result.** The store changes only at the three callers of `_check_impl` and at disposal:

| Change | Site | Event after it |
|---|---|---|
| The fiber is created | `Fiber.__init__` | `internal/plugin` |
| A provider appears, goes, or changes state | `ReflectService.notify` | `internal/service` |
| The component changes | `Fiber._replace` | `internal/replace` |
| The fiber is disposed (the read gives `()`) | `Fiber._left` (`_uid = None`) | `internal/plugin` |

Today `Fiber.__init__` and `Fiber._replace` emit before they run `_check_impl`, as upstream
does. A probe at `develop`: a fiber injects `a` (provided) and `b` (missing); an
`internal/plugin` listener sees no provider for either, the fiber then accepts `a`, and no event
follows, because the fiber stays `PENDING`. So both methods run the checks before they emit.
The only other effect of the new order: an `Impl.check` callback runs before the listeners of
those two events. The loader's `internal/plugin` listener returns early for a new fiber, so it
does not depend on the order.

`internal/service` uses a realm filter (`_Filter`): a listener hears it only when its context
uses the same realm of the name. A host that watches every realm registers with
`EventOptions(is_global=True)`.

### Child link

`EffectMeta.fiber: Fiber | FiberView | None`: the child fiber that the effect loads, set for
the `ctx.use()` effect of each child fiber, `None` for every other effect. The field is
keyword-only, defaults to `None`, and has `compare=False` and `repr=False`, so `==` stays
label and `children`, a `repr` does not print the fiber,
and existing constructors and comparisons stay valid.

- **Set before the event**: the meta carries the fiber when it is made: `Fiber.effect`
  delegates to a private `Fiber._effect(execute: Callable[[], EffectForm], meta: EffectMeta,
  call_site: CallSite) -> EffectHandle`, and `Fiber.__init__` passes
  `EffectMeta("ctx.use()", fiber=self)`. `Fiber.effect` keeps its public signature and its
  `CallSite.capture`; `Fiber.__init__` resolves its own default site with
  `CallSite.capture()` (`skip=0`), so the note of a setup error names the same frame as
  before.
- **Dispose from the event**: the parent's `internal/effect` for the `ctx.use()` entry fires
  inside `Fiber.__init__`, before the child has its handle. A listener that disposes
  `meta.fiber` makes a call during creation, which takes effect when the creation ends (see
  [Lifecycle calls during creation](#lifecycle-calls-during-creation)). No batch around the
  handle is needed.
- **Restriction** (`context-restriction`): today `FiberView.get_effects()` returns the real
  metas, and `expose` passes an `EffectMeta` unchanged. With the field, a restricted reader
  would get a real `Fiber` that it does not own, through `internal/effect` or through any
  value that carries metas (`root.emit("x", fiber.get_effects())`). `EffectMeta` gets a
  `cordis_expose(receiver: Context) -> EffectMeta` hook, as `Fiber.cordis_expose` does: it
  returns a copy whose `fiber` is a `FiberView` for the scope and chain of the receiver, at
  every depth of `children`. `FiberView.get_effects()` builds the same copies from its own
  scope and chain through one private helper. `receive` gives a copy back unchanged; it holds
  views, not real fibers.
- **Lifetime**: a meta holds its fiber strongly. A host that keeps an old meta keeps the
  disposed fiber alive. State it in the docstring.

## File Structure

```
src/pycordis/
├── __init__.py     # exports EventOptions
├── fiber.py        # the deferred dispose and Fiber._rejection; _EffectList, Fiber._effect,
│                   #   Fiber.unresolved, EffectMeta.fiber and cordis_expose; check order in
│                   #   Fiber.__init__ and _replace; FiberView.unresolved and get_effects
├── context.py      # restrict docstring: the names that a FiberView gives
└── events.py       # InternalEventName and _NOTIFICATION_EVENTS gain "internal/effect"
tests/
├── test_fiber.py       # dispose during creation; the effect-change cases, the unresolved
│                       #   cases, the child link
├── test_events.py      # a SITES entry for internal/effect
├── test_restrict.py    # a rejection that holds through update and restart; an "effect"
│                       #   case in the restricted-listener table; views in metas
└── test_invariants.py  # NOTIFICATIONS gains internal/effect; the seeded checks
docs/
├── user_guide.md   # Host Contract, Failure
└── architecture.md # a creation-dispose row; host-introspection and context-restriction rows
conformance/ledger.toml  # Fiber.constructor, Fiber.update, Fiber.effect, Fiber._execute,
                         #   Fiber._unload, Fiber._replace, EffectMeta
```

## Implementation References

- Emit pattern: `Fiber._update_state` (`self.ctx.emit("internal/status", self, old_state)`).
- Notification containment: `EventsService.emit` and `_NOTIFICATION_EVENTS`; the event needs no
  new code there.
- Restricted listeners: the listener boundary already turns a `Fiber` argument into a
  `FiberView`. A `FiberView` method that returns other fibers builds views itself
  (`FiberView.children`); `FiberView.get_effects` needs the same. `expose` calls the
  `cordis_expose` hook of the class of a value (`traceable._hook`, `Fiber.cordis_expose`);
  without a hook it passes an `EffectMeta` unchanged.
- Existing list writers: `Fiber.effect` (`collect`, `push`, the remover in `inverses`),
  `Fiber._unload` (`clear`), and the fiber runner's `collect` in `Fiber.__init__` (root and
  component). No module other than `fiber.py` reads `Fiber._disposables`.
- Provider resolution: `Fiber._check_impl`, `Fiber._refresh`, and `ReflectService.notify` (the
  realm check and the `internal/service` emit).
- Seeded schedules: `watch_notifications` and `NOTIFICATIONS` in `tests/test_invariants.py`.
- Upstream: `packages/core/src/fiber.ts` has no effect event, no read of unresolved services,
  and no fiber on `EffectMeta`; `Fiber.constructor` and `Fiber._replace` emit before
  `_checkImpl`.

## Key Constraints

- `Fiber._unload` and `Fiber._reload` are `mirror = true` ledger items. `_unload` changes only
  the target of the `clear` call: extend its existing `note` (one `note` key per item).
  `_reload` does not change.
- A ledger item names one divergence, and the conformance check lets an `adapted` entry name
  only an `adaptation` row. An item that an `improvement` row changes is `diverged` (as
  `ReflectService.get` is, for `checked-get`). `Fiber.constructor` (upstream assigns
  `fiber.dispose` there) is `diverged` with `creation-dispose`; its note names the rejection,
  and later the check order and the child link (`host-introspection` has no entry of its
  own there). `Fiber.update` stays `adapted` (`update-result`) and has a note on the
  rejection. `Fiber._replace`, `Fiber._execute`, and `EffectMeta` become `diverged` with
  `host-introspection`; `_replace` has a note on the check order and the rejection,
  `_execute` on the batch, and `EffectMeta` on the `fiber` field and the exposure hook.
  `Fiber.effect` stays `adapted` (`async-effects`) and gains a note on the owner and
  `_effect`.
- `creation-dispose` is an `improvement` (no upstream issue): its row names `LIFE-CONFLUENT`
  (a `dispose` in a creation listener and a `dispose` after `use` reach the same state) and
  `EFF-REVERT`, and its test carries `divergence("creation-dispose")`. The rejection fix
  belongs to the existing `context-restriction` row, which has no upstream behavior.
- Every event fires after the change, never before. A listener reads the new result.
- `EFF-ISOLATE`, `LIFE-FAILURE`, `LIFE-PROGRESS`: `internal/effect` is a notification event, so
  `emit` logs a listener error and the change completes. An event inside an unload or a setup
  never changes the lifecycle result.
- `EFF-REVERT`: the event does not change the order or the result of a revert.
- `LIFE-CONFLUENT`: a `dispose` during creation and a `dispose` after `use` returns reach the
  same quiescent state. `context-restriction`: no lifecycle call, at any time, runs a
  component whose `inject` a restriction rejects.
- The fix does not touch a `mirror = true` item: `_refresh`, `_set_epoch`, and `_reload`
  stay as they are, and the gate in `_set_epoch` blocks a rejected fiber.
- `LIFE-ORDER`: `unresolved` reports the wait that the property defines; the new check order
  does not change when a fiber loads.
- `context-restriction`: no read that this spec adds gives a restricted component a real
  `Fiber`: an `EffectMeta` that crosses the boundary is a copy with views.
- A listener that `ctx.on` registers gets the event of its own registration, because the
  registration is an effect and the listener is in place when the batch closes. Document it.
- A listener that adds an effect to the fiber of the event for each call never ends. Document
  it as a warning; no guard (no other notification event has one).
- With no listener, the extra cost per batch is the depth counter and, if a change was marked,
  one `emit` that finds no hooks. `unresolved` costs one pass over `inject`.
- Every fiber, the root fiber too, emits `internal/effect`.

## Integration

- `InternalEventName` gains `"internal/effect"`; `_NOTIFICATION_EVENTS` gains it.
- New public surface: `Fiber.unresolved`, `FiberView.unresolved`, `EffectMeta.fiber`,
  `EffectMeta.cordis_expose`, and the
  export of `EventOptions` from `pycordis` (the type of an argument of `Context.on`, which
  `pycordis` does not export, and which a host needs for a global `internal/service`
  listener). `EffectMeta` and `FiberView` are also exported, because a host that types its
  status view needs the record of `Fiber.get_effects()` and the type of `EffectMeta.fiber`.
- `copy.copy` and `copy.deepcopy` of a `Fiber` give the same fiber, so a host can take a
  deep copy of `get_effects()` as a snapshot. A pickled `EffectMeta` has `fiber=None`.
- The change adds to the public API and breaks nothing: a patch increment. The two fixes make
  `dispose` and `restrict` do what their docstrings already state, so they are not breaking
  changes. `Fiber.update` and `Fiber.restart` on a fiber that a restriction rejects leave it
  `FAILED`, and their `Deferred` rejects with the rejection.
- The change is one spec with increments, so it starts on `feature/introspection-signals` from
  `develop`.
- After the merge, close #34 with a comment that answers both requests of its second comment.

## Testing

Lifecycle calls during creation:

- ✅ `dispose()` from an `internal/plugin` listener and from an `internal/status` listener
  during creation: the fiber is `DISPOSED` when `use` returns, it is not in the parent's
  `children`, the component's effects are reverted, and the returned `Deferred` resolves; a
  second call in the window returns the same `Deferred` (one parametrized test, marked
  `divergence("creation-dispose")` and `contract("LIFE-CONFLUENT")`)
- ✅ `dispose()` of the root fiber still restarts it (the existing root case)
- ✅ A fiber that a restriction rejects stays `FAILED`, and its component never runs, after
  `update(None)`, after `restart()`, after `update(None)` from an `internal/status` listener,
  and after `restart()` from an `internal/plugin` listener; `update` rejects with the
  rejection (an `act` axis on `test_inject_outside_the_rule_fails_the_fiber`, with a recorder
  in the component)
- ✅ A `restart` from an `internal/plugin` listener of a fiber with no rejection loads it once

Effect events:

- ✅ The issue reproduction: `root.emit("open")` gives one event, and `handles[0]()` gives one
  event; each listener call reads the changed list
- ✅ A second call of a handle gives no event
- ✅ A synchronous nested effect gives one event, and the entry's `children` holds the nested
  effect
- ✅ A setup that raises gives no event when it registers no effect, and one event when it
  leaves an effect that it did not return
- ✅ An async setup that collects a child after the handle is registered gives an event at the
  collect, and the listener reads the child in `children`, not in the list
- ✅ A handle called while its async setup runs gives its event when the setup ends
- ✅ An unload, a restart, and a dispose of a fiber that has effects each give one event on that
  fiber, and the listener reads an empty list
- ✅ `ctx.use` and `dispose` each give one event on the parent fiber (the `ctx.use()` entry)
- ✅ A component `apply` that registers several effects gives one event
- ✅ An async component that returns the handle of an effect gives an event at the collect
- ✅ The root fiber emits the event
- ✅ A setup that returns a handle of another fiber gives an event on the collecting fiber at
  the collect; a later collect into that handle gives an event on the fiber that made it (the
  limit)
- ✅ A listener error is logged, and the change completes (a `SITES` entry in
  `tests/test_events.py`; `internal/effect` in `NOTIFICATIONS` in `tests/test_invariants.py`)
- ✅ A restricted listener receives a `FiberView` (a case in the restricted-listener table)

Unresolved services:

- ✅ The second comment's reproduction: a provider that `check` rejects gives `("svc",)` for a
  `PENDING` fiber
- ✅ A fiber with one provided and one missing service: an `internal/plugin` listener at
  creation reads the missing name only
- ✅ A provider that appears, goes, or leaves `ACTIVE`: an `internal/service` listener reads the
  new result; with `is_global`, also for an isolated realm
- ✅ A replace to a new `inject` while `PENDING`: an `internal/replace` listener reads the new
  result
- ✅ `()` for an `ACTIVE` fiber, the root fiber, and a disposed fiber

Child link:

- ✅ The second comment's reproduction: each `ctx.use()` meta's `fiber` is the matching child,
  also when a component registers an effect with the label `ctx.use()`; every other meta has
  `None`
- ✅ An `internal/effect` listener of the parent reads `fiber` on the new `ctx.use()` entry,
  and a `dispose` of that fiber in the listener disposes the child
- ✅ `EffectMeta("x", [])` equals a meta with the same label and children; the existing
  comparisons pass unchanged
- ✅ A restricted listener reads a `FiberView` in `fiber`, also in a nested `children` entry,
  and its `dispose` raises `does not own`; through `internal/effect`, and through a user event
  whose argument is `get_effects()` of a host fiber (a case in the restricted-listener table)

Seeded schedules and the suite:

- ✅ After quiescence, the list that the last `internal/effect` listener call read for each live
  fiber equals its `get_effects()` (an empty list for a fiber with no event). The root fiber
  pushes the watcher's `ctx.use()` entry before the watcher's listeners exist, so the watcher
  records the root's list when it registers them
- ✅ After quiescence, a live fiber with no error is `PENDING` exactly when `unresolved` is not
  empty
- ✅ The existing suite passes with no change to an existing assertion

The change cases are parametrized tests in `tests/test_fiber.py`, marked
`divergence("host-introspection")`: one for the effect changes, one for `unresolved`, one for
the child link. A case records the read inside the listener (labels of `get_effects()` copied
as nested tuples, or the `unresolved` tuple) and compares the records for the fiber under test
with the read after the action. A case registers the listener before the action and clears the
records after the registration, because the listener hears the event of its own
registration. The seeded checks are assertions in existing seeded
tests in `tests/test_invariants.py`, which gain the `divergence("host-introspection")` marker.
The restricted cases extend the existing tables in `tests/test_restrict.py`.

## Documentation

- `Fiber.dispose` and `FiberState.DISPOSED` docstrings: a call during creation takes effect
  when the creation ends, before `use` returns. `Fiber.update` docstring: a fiber that a
  restriction rejects stays `FAILED`. `Fiber._rejection` docstring (for a maintainer): it owns
  the rule, and the error stays in place at all times.
- `InternalEventName` docstring: the list of notification events, and a short paragraph on
  `internal/effect`: when it fires, what it carries, one event per batch and per unload, that an
  event can come with no net change, that a change inside a handle that another fiber made is
  reported on that fiber, that a listener gets the event of its own registration, and a
  warning about a listener that adds an effect to the fiber of the event.
- `Fiber.get_effects` docstring: the event that reports a change.
- `Fiber.unresolved` and `FiberView.unresolved` docstrings: the rule, the value per state, and
  the events that report a change. The `FiberView` class docstring and the `restrict`
  docstring in `context.py` add `unresolved` to the names that a view gives.
- `EffectMeta` docstring: the `fiber` attribute, that `==` ignores it, that a meta keeps its
  fiber alive, and that a restricted reader gets a copy with views. `FiberView.get_effects`
  docstring: the metas carry views.
- `docs/user_guide.md`: the notification list in **Failure** gains `internal/effect`; the
  **Introspection** item of [The Host Contract](../../user_guide.md#the-host-contract) names the
  read and the event for each part (the [gaps table](#the-gaps)), with a short listener
  example and the `is_global` rule for `internal/service`.
- `docs/architecture.md`: the `host-introspection` row adds `internal/effect`,
  `fiber.unresolved` with the check order, and `EffectMeta.fiber`; its contract column becomes
  `LIFE-FAILURE`, `EFF-REVERT`, `LIFE-ORDER` (see [Decisions](#decisions)). The
  `notification-errors` row does not change: its upstream column lists the upstream events, and
  upstream has no `internal/effect`. The `context-restriction` row adds that a rejection holds
  through every lifecycle call, and that an `EffectMeta` crosses as a copy whose `fiber` is a
  `FiberView`. A new `creation-dispose` row (`improvement`): upstream raises `TypeError` for a
  `dispose` during creation; pycordis defers it to the end of the creation.
- `zensical.toml`: the nav comes from `scripts/gen_ref_pages.py`; run it when the spec moves to
  `completed/`.

## Dependencies

None.

## Decisions

The maintainer approved these decisions.

1. **Payload `(fiber)`, not `(fiber, meta, kind)`** (pushback on requirement 3 of the issue).
   One event can cover more than one change, and two kinds do not describe a collect or a
   growth of `children`. A client reads `fiber.get_effects()` for one fiber, which is the cost
   that the issue's use cases need.
2. **One event per batch and per unload** (answer to question 1 of the issue). A per-revert
   event during unload would report a list that `get_effects()` no longer gives, because the
   list is empty before the first inverse runs.
3. **Async setups** (answer to question 2): the entry enters the list when the synchronous part
   of the setup returns, before the task ends. A later collect is a change of the list and of
   `children`, so it gives an event.
4. **Requirement 5 is restated**: a setup that raises gives an event only when it writes to the
   list, for example when it leaves an effect on the fiber.
5. **Divergence row**: extend `host-introspection` (an `improvement`) with the three additions,
   and add `EFF-REVERT` and `LIFE-ORDER` to its contract column. The reason is the same as for
   `fiber.error` and `fiber.children`.
6. **No change is missed; an event can come with no net change**. A batch marks a change at
   each write and does not compare snapshots. The clients in the issue use a dirty flag or a
   revision counter, which an extra event does not affect.
7. **The two requests of the second comment are accepted in this spec**, not in new issues.
   Both are gaps of the same kind, and the child link depends on the effect batch (the meta must
   carry its fiber before the event).
8. **Check before emit** (correction of "no new event is needed"): `Fiber.__init__` and
   `Fiber._replace` run `_check_impl` before they emit, so the existing events report every
   change of `unresolved`. No new event.
9. **`EffectMeta.fiber` has `compare=False`**, so the equality of a meta does not change.
10. **`EffectMeta` has an exposure hook**, not only a `FiberView.get_effects` copy. Any value
    that carries metas crosses the boundary, so the rule goes on the class that the boundary
    asks, as for `Fiber`.
11. **A change inside a handle of another fiber is reported on that fiber only** (a documented
    limit of the invariant). The case needs a handle from the context of another fiber, and a
    report to each collector needs a back-link from each handle.
12. **A `dispose` during creation is deferred** to the end of `Fiber.__init__`, not refused.
    It fixes every creation listener (`internal/plugin`, `internal/status`, the parent's
    `internal/effect`) in one place, so the parent's `internal/effect` needs no batch around
    the handle.
13. **The creation and rejection bugs are fixed in this spec**, in the first increment, and not
    in a new issue: the new signals reach them, and the check-order change would otherwise
    open a second way to run a rejected component.
14. **One owner decides a rejection** (`Fiber._rejection`), and the error stays in place at all
    times, so the epoch gate blocks every load. No `mirror = true` item changes.

## Migration Strategy

### Increment 1: Lifecycle calls during creation, and rejections that hold

**Goal**: a `dispose` during creation ends the fiber when the creation ends, and no lifecycle
call runs a component whose `inject` a restriction rejects.

**Files**: `fiber.py` (~40), `tests/test_fiber.py` (~40), `tests/test_restrict.py` (~25),
`conformance/ledger.toml` (~4: `Fiber.constructor`, `Fiber.update`), `docs/architecture.md`
(1 new row, 1 row)

**Validation**: `uv run pytest tests/test_fiber.py tests/test_restrict.py tests/test_dispose.py tests/test_replace.py tests/test_loader.py tests/test_invariants.py tests/test_conformance.py`;
show that each new case fails at `develop`

**Docs**: `Fiber.dispose`, `FiberState.DISPOSED`, `Fiber.update`, and `Fiber._rejection`
docstrings; the new `creation-dispose` row and the `context-restriction` row
**Status**: ✅ Completed

**Changed**:

- `fiber.py`: `Fiber.dispose` tests `runtime is None` for the root and returns one recorded `Deferred` while `_handle` is not assigned; `Fiber.__init__` completes or rejects it after the `ctx.use()` effect (`Fiber._forward`)
- `fiber.py`: `Fiber._rejection` replaces `_check_inject`; `__init__`, `update`, and `_replace` store its result in `_error`, and `_attach` reports a set error with `_fail`
- `fiber.py`: docstrings of `Fiber.dispose`, `FiberState.DISPOSED`, `Fiber.update`, `Fiber._rejection`
- `tests/test_fiber.py`: the creation-dispose case (plugin and status listener), and the restart-from-a-plugin-listener case
- `tests/test_restrict.py`: an `act` axis on `test_inject_outside_the_rule_fails_the_fiber`, with `db` provided and a recorder in each component
- `conformance/ledger.toml`: `Fiber.constructor` is `diverged` (`creation-dispose`); `Fiber.update` has a note on the rejection
- `docs/architecture.md`: the new `creation-dispose` row; the `context-restriction` row

**Tests**:

- 19 new cases: 2 creation-dispose, 1 restart from a plugin listener, and 16 cases of the rejection test (5 `act` values for 4 `via` values, 4 existed)
- 10 fail at `develop`: both creation-dispose cases, and `update after the rejection` and `update from a status listener` for each of the 4 `via` cases. The other new cases document the guarantee and pass at `develop` too
- `uv run pytest tests/test_fiber.py tests/test_restrict.py tests/test_dispose.py tests/test_replace.py tests/test_loader.py tests/test_invariants.py tests/test_conformance.py`: 637 passed; `tests/test_doc_examples.py` and `tests/test_docstrings.py` also pass; ruff check and format are clean

**Deviations**:

- `Fiber.constructor` is `diverged`, not `adapted`: the conformance check requires an `adapted` entry to name an `adaptation` row, and `creation-dispose` is an `improvement` (precedent: `ReflectService.get`, `checked-get`). Increments 2 and 4 hit the same rule for `Fiber._execute`, `Fiber.effect`, `Fiber._replace`, and `EffectMeta` with `host-introspection`
- `Fiber._replace` sets `_error = _rejection()` right after `self.inject = inject`, before the `internal/replace` emit, not where it set `None`: a `restart` from that listener would otherwise load a component that the restriction rejects
- The restart-from-a-plugin-listener case of the rejection test passes at `develop` too, because the check order has not changed yet (see Increment 3)
- `docs/architecture.md`: the `creation-dispose` row names the `internal/plugin` and `internal/status` listeners only; the parent's `internal/effect` listener joins in Increment 2

**Manual validation**:

- The `internal/plugin` listener `dispose` probe leaves the fiber `DISPOSED`, with `uid` `None` and no children on the root fiber (confirmed by the maintainer)

### Increment 1b: A rejected replacement unloads the old component

**Goal**: a fiber that a restriction rejects holds no effects, also when the rejection comes
from a replacement of a component that the fiber had loaded.

**Invariant**: a `FAILED` fiber holds no effects (the `FiberState.FAILED` docstring). It broke
because `Fiber._replace` calls `_fail` and returns before `_refresh`, and `_set_epoch` does not
change the epoch of a fiber that has an error, so the epoch of the old load stays. Siblings:
the replacement of a `PENDING` fiber (nothing is loaded), and of a fiber that is loading
(the load ends in an unload).

**Files**: `fiber.py` (~15), `tests/test_restrict.py` (~30), `docs/architecture.md` (1 row)

**Validation**: `uv run pytest tests/test_restrict.py tests/test_replace.py tests/test_fiber.py tests/test_invariants.py tests/test_conformance.py`;
show that the new assertions fail at the code of Increment 1

**Docs**: `Fiber._fail` and `Fiber._abandon` docstrings; the `context-restriction` row

**Status**: ✅ Completed

**Changed**:

- `fiber.py`: `Fiber._fail` runs `Fiber._abandon` through `_update_state`; `_abandon` sets the epoch to `INACTIVE` and starts the unload of a fiber that holds a load (the transition that `_set_epoch` makes for a fiber with no error), and leaves the state of a fiber that is loading or unloading until that task ends
- `tests/test_restrict.py`: the `a replacement` case registers an effect in the old component, and the rejection test asserts that `get_effects()` is empty and that the effect was reverted; a test for a rejected replacement during a running load
- `docs/architecture.md`: the `context-restriction` row

**Tests**:

- 5 replacement cases fail at the code of Increment 1 on the new assertions, and the new test for a running load fails too; all pass now
- `uv run pytest tests/test_fiber.py tests/test_restrict.py tests/test_dispose.py tests/test_replace.py tests/test_loader.py tests/test_invariants.py tests/test_conformance.py tests/test_doc_examples.py tests/test_docstrings.py`: 657 passed; ruff check and format are clean
- Full suite after both increments: `uv run pytest` 1715 passed; `uv run ruff check .` and `uv run ruff format --check .` are clean

**Deviations**:

- The spec's Key Constraints say that no `mirror = true` item changes. `_set_epoch` stays as it is, so `_abandon` repeats its unload transition for a fiber that has an error. A comment on `_abandon` states why

**Manual validation**:

- A rejected replacement of a loaded fiber prints the revert of the old effect, and leaves the fiber `FAILED` with `get_effects()` empty (confirmed by the maintainer)

### Increment 2: The event for every change of the effect list

**Goal**: `internal/effect` is a notification event that fires once per batch, per collect,
per revert, and per unload, and a listener reads the changed list.

**Files**: `fiber.py` (~60), `events.py` (~5), `tests/test_fiber.py` (~120),
`tests/test_events.py` (~15), `tests/test_restrict.py` (~5), `tests/test_invariants.py`
(~20), `conformance/ledger.toml` (~5: `Fiber.effect`, `Fiber._execute`, `Fiber._unload`),
`docs/architecture.md` (1 row), `docs/user_guide.md` (Failure list)

**Validation**: `uv run pytest tests/test_fiber.py tests/test_events.py tests/test_restrict.py tests/test_effect_forms.py tests/test_invariants.py tests/test_conformance.py`

**Docs**: `InternalEventName` and `Fiber.get_effects` docstrings; the `host-introspection` row;
the notification list in **Failure** of the user guide

**Status**: ✅ Completed

**Changed**:

- `fiber.py`: `_EffectList` owns the top-level effect list (`push`, `collect`, `clear`, batch); `Fiber._effects` replaces `_disposables`, and `Fiber._report_effects` emits `internal/effect(fiber)`
- `fiber.py`: `Fiber.effect` and `Fiber._execute` each run in a batch; the runner `collect` of the root and of a component, and `Fiber._unload`, write through the owner
- `fiber.py`: `Fiber.get_effects` docstring names the event
- `events.py`: `InternalEventName` and `_NOTIFICATION_EVENTS` gain `internal/effect`; the docstring states the event rules and the warning
- `tests/test_fiber.py`: one parametrized test for the 16 effect-change cases, a test for the event of a listener's own registration, and a test for the limit (a handle of another fiber)
- `tests/test_events.py`: `site_effect` in `SITES`; `tests/test_restrict.py`: an `effect` row in the restricted-listener table
- `tests/test_invariants.py`: `internal/effect` in `NOTIFICATIONS`; a seeded test that the last event of each live fiber read its current effects
- `conformance/ledger.toml`: `Fiber._execute` is `diverged` (`host-introspection`); `Fiber.effect` and `Fiber._unload` have notes
- `docs/architecture.md`: the `host-introspection` row; `docs/user_guide.md`: the notification list in **Failure**

**Tests**:

- 50 new cases: 16 effect-change cases, 2 single tests, 1 `SITES` case, 1 restricted-listener case, 30 seeds. The 3 cases that the test review added: a plain disposer gives no event, a component that fails after an effect, and a change that a listener makes gives its own event
- 48 fail when `Fiber._report_effects` emits nothing; the 2 cases that expect no event (a setup that raises with no effect, a plain disposer) pass both ways. Each of these changes of the code fails a case: no report at `collect`, no report at `clear`, no batch in `Fiber.effect`, no batch in `Fiber._execute`, a plain disposer that counts as a change, and a mark that is cleared after the report
- `uv run pytest tests/test_fiber.py tests/test_events.py tests/test_restrict.py tests/test_effect_forms.py tests/test_invariants.py tests/test_conformance.py tests/test_docstrings.py tests/test_doc_examples.py`: 703 passed, with no unmarked slow test; ruff check and format are clean
- Full suite: `uv run pytest` 1765 passed; `uv run ruff check .` and `uv run ruff format --check .` are clean

**Deviations**:

- The `host-introspection` row gains `EFF-REVERT` only. `LIFE-ORDER` joins with the check order in Increment 3
- A coroutine setup starts after `Fiber.effect` returns, so an async setup that registers a child and then collects it gives three events (the entry, the child, the collect), not two

**Manual validation**:

- A `use`, a first and a second call of a handle, and a `dispose` give the events that the spec states (confirmed by the maintainer)

### Increment 3: The services that a fiber waits for

**Goal**: `Fiber.unresolved` gives the names with no accepted provider, and the existing events
report each change of it.

**Files**: `fiber.py` (~25), `context.py` (~1), `__init__.py` (~2), `tests/test_package.py`
(~1: `PUBLIC_API` gains `EventOptions`), `tests/test_fiber.py` (~60),
`tests/test_invariants.py` (~5), `tests/test_restrict.py` (~3),
`conformance/ledger.toml` (~6: the note of `Fiber.constructor`, `Fiber._replace`), `docs/architecture.md`
(1 row)

**Validation**: `uv run pytest tests/test_fiber.py tests/test_replace.py tests/test_reflect.py tests/test_service.py tests/test_isolate.py tests/test_restrict.py tests/test_invariants.py tests/test_loader.py tests/test_conformance.py`

**Docs**: `Fiber.unresolved` and `FiberView.unresolved` docstrings; the names of a view in the
`FiberView` and `restrict` docstrings; the `host-introspection` row
**Status**: ✅ Completed

**Changed**:

- `fiber.py`: `Fiber.unresolved` gives the `inject` names that have no entry in the fiber's own store, and `()` for a disposed fiber; `FiberView.unresolved` delegates
- `fiber.py`: `Fiber.__init__` and `Fiber._replace` resolve the providers before they emit `internal/plugin` and `internal/replace`
- `fiber.py`, `context.py`: the `FiberView` and `restrict` docstrings name `unresolved`
- `__init__.py`: exports `EventOptions`; `tests/test_package.py`: `PUBLIC_API` gains it
- `tests/test_fiber.py`: one parametrized test for the 8 change cases, a test for `()` (root, `ACTIVE`, disposed), and a test for the realm of `internal/service` with and without `is_global`
- `tests/test_restrict.py`: the view test reads `unresolved` of a view; `tests/test_invariants.py`: the quiescence test checks that a fiber is `PENDING` exactly when `unresolved` is not empty (marked `host-introspection`)
- `conformance/ledger.toml`: `Fiber._replace` is `diverged` (`host-introspection`) with a note; the `Fiber.constructor` note names the check order
- `docs/architecture.md`: the `host-introspection` row adds `fiber.unresolved` and the check order, and `LIFE-ORDER`

**Tests**:

- 10 new cases in `tests/test_fiber.py`, and 2 existing tests with new assertions (the view test, and 60 seeds of the quiescence test)
- 2 cases fail with the old order of emit and check (`created_with_one_missing_service`, `replace_to_a_provided_inject`); the other cases fail without `unresolved`
- `uv run pytest tests/test_fiber.py tests/test_replace.py tests/test_reflect.py tests/test_service.py tests/test_isolate.py tests/test_restrict.py tests/test_invariants.py tests/test_loader.py tests/test_conformance.py tests/test_package.py tests/test_docstrings.py tests/test_doc_examples.py tests/test_inventory.py`: 851 passed; ruff check and format are clean
- Full suite: `uv run pytest` 1776 passed
- The check order makes the restart-from-a-plugin-listener case of the rejection test a guard: without `Fiber._rejection` in `Fiber.__init__`, 16 cases of `tests/test_restrict.py` fail, among them both restart-from-a-plugin-listener cases

**Deviations**:

- `Fiber._replace` also becomes `diverged`, as the Key Constraints state; the plan lists only its note in the files line
- The `Fiber.__init__` reorder also moves `_check_impl` before `internal/plugin` for a rejected fiber; the error is already set at that point, so nothing loads

**Manual validation**:

- A fiber that injects one provided and one missing service reads `('b',)` in an `internal/plugin` listener; a provider that appears gives `()`, and a provider that goes gives `('b',)` in an `internal/service` listener with `is_global`; a disposed fiber reads `()` (confirmed by the maintainer)

### Increment 4: The link from a `ctx.use()` effect to its child

**Goal**: the `ctx.use()` meta of each child fiber carries the complete fiber before the
parent's event, and every restricted reader of a meta gets a view.

**Files**: `fiber.py` (~55), `tests/test_fiber.py` (~45), `tests/test_restrict.py` (~30),
`conformance/ledger.toml` (~4: `EffectMeta`, the `Fiber.constructor` and `Fiber.effect`
notes), `docs/architecture.md` (2 rows)

**Validation**: `uv run pytest tests/test_fiber.py tests/test_restrict.py tests/test_dispose.py tests/test_component.py tests/test_effect_forms.py tests/test_conformance.py`

**Docs**: `EffectMeta` and `FiberView.get_effects` docstrings; the `host-introspection` and
`context-restriction` rows
**Status**: ✅ Completed

**Changed**:

- `fiber.py`: `EffectMeta.fiber` (keyword-only, `compare=False`, `repr=False`) holds the child fiber of a `ctx.use()` effect; `EffectMeta.cordis_expose` and the private `EffectMeta._viewed` give a copy whose `fiber` is a `FiberView`, at every depth of `children`
- `fiber.py`: `Fiber.effect` captures the call site and delegates to `Fiber._effect(execute, meta, call_site)`; `Fiber.__init__` passes `EffectMeta("ctx.use()", fiber=self)` and `CallSite.capture()`
- `fiber.py`: `FiberView.get_effects` gives the copies of its own scope and chain; the `EffectMeta` and `FiberView.get_effects` docstrings state the field, the equality, the lifetime, and the copy
- `tests/test_fiber.py`: a test for the link on each `ctx.use()` meta (also for a label-only `ctx.use()`), an `internal/effect` case on the creation-dispose test (the parent's listener reads the child from the new entry and disposes it), and a test for equality, `repr`, and the keyword-only field
- `tests/test_restrict.py`: a test for a restricted reader through `FiberView.get_effects` and through a user event (a meta gives a view or `None`, never a `Fiber`), and a test for `expose` and `receive` of a nested meta, with a child that has no fiber
- `conformance/ledger.toml`: `EffectMeta` is `diverged` (`host-introspection`); the `Fiber.constructor` and `Fiber.effect` notes name the link and `_effect`
- `docs/architecture.md`: the `host-introspection` row, the `context-restriction` row, and the `creation-dispose` row (the parent's `internal/effect` listener)

**Tests**:

- 6 new cases: 3 in `tests/test_fiber.py` (2 tests, 1 case of the creation-dispose test), 3 in `tests/test_restrict.py` (1 test with 2 cases, 1 test)
- All 6 fail at the code of Increment 3. Without the `cordis_expose` hook, the user-event case and the nested case fail; without the copy in `FiberView.get_effects`, the view case fails
- `uv run pytest tests/test_fiber.py tests/test_restrict.py tests/test_dispose.py tests/test_component.py tests/test_effect_forms.py tests/test_conformance.py`: 299 passed; `tests/test_docstrings.py`, `tests/test_doc_examples.py`, and `tests/test_inventory.py` also pass
- Full suite: `uv run pytest` 1782 passed; `uv run ruff check .` and `uv run ruff format --check .` are clean

**Deviations**:

- The restricted cases are a new test and a new function in `tests/test_restrict.py`, not a case in the restricted-listener table: that table checks the arguments of a listener, and a meta is a value inside an argument
- `Fiber._effect` calls `assert_active` itself, so `ctx.use` on a disposed parent still raises `CordisError`; `Fiber.effect` keeps the owner-thread check

**Manual validation**:

- A `ctx.use()` meta names its child, and `repr` hides the fiber; a restricted listener reads a `FiberView` in `fiber`, and its `dispose` raises `does not own`; a `dispose` from the parent's `internal/effect` listener leaves the child `DISPOSED` before `use` returns (confirmed by the maintainer)

### Increment 5: The host guide and the close-out

**Goal**: the user guide tells a host how to read and observe each part of the introspection,
and the change passes the full checks.

**Files**: `docs/user_guide.md` (~35)

**Validation**: `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`; the
full-suite slow-test check

**Docs**: `docs/user_guide.md` (Host Contract); a docstring review of `fiber.py`, `events.py`,
and `__init__.py`; the spec moves to `completed/` and the nav is generated again

**Status**: ✅ Completed

**Changed**:

- `docs/user_guide.md`: the **Introspection** item of the Host Contract points to the new section **Show the live tree**: a table of the read and the signal for each part, the rules of the listeners (`is_global` for `internal/service`, one event for each batch, no net change, own registration, the warning, the lifetime of a meta, the limit), and a listener example that the doc-example test runs
- The docstrings of `fiber.py`, `events.py`, and `__init__.py` agree with the code: no reference to the spec, its increments, or a replaced implementation
- The spec moves to `docs/build_specs/completed/` and its relative links follow; `scripts/gen_ref_pages.py` generates the nav

**Tests**:

- `uv run pytest`: 1782 passed, and the pytest summary lists no unmarked slow test; `uv run ruff check .` and `uv run ruff format --check .` are clean
- `tests/test_doc_examples.py` runs the new example of the user guide

**Deviations**:

- The user guide gets a new section **Show the live tree**, and the Host Contract item links to it; the plan names the Host Contract item only. The Host Contract is a list of contracts, and the table and the example are too long for one item

**Manual validation**:

- The listener example of the user guide runs, and an interactive session shows the `internal/plugin`, `internal/service`, and `internal/effect` events, `unresolved`, and `EffectMeta.fiber` as the guide states (confirmed by the maintainer)

## Code Standards

- [Contributing](../../contributing.md): the test and docstring standards, with the pull request
  checklist
- [Developer Guide](../../developer_guide.md): the upstream review procedure, branches, and release
  rules
- [Architecture](../../architecture.md): the semantic contract and the divergence table
- The instruction files in `.github/instructions/`: Python Coding Standards, Docstrings &
  Markdown Style, Testing Standards, and Upstream Porting

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.
