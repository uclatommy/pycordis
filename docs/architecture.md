# Architecture

## Design Principles

1. **The semantic contract decides correctness**: pycordis implements the programming model of
   the Cordis paper. The [semantic contract](#semantic-contract) states the paper's guarantees in
   Python terms, and each guarantee has tests. Code that breaks a contract property is wrong,
   also when upstream has the same code.
2. **Upstream is the reference implementation**: the Cordis core package (`packages/core`) and
   the other upstream packages that pycordis ports (`packages/loader`) at the tracked revision
   supply the observable behavior, the state names, the event names, and the error messages. The [conformance ledger](#conformance) records how each upstream test and
   symbol maps to pycordis, and an automatic check finds every upstream change that has not been
   reviewed.
3. **Python first at the surface**: where a Python feature gives a better API or a stronger
   guarantee, pycordis uses it and records the difference as a
   [divergence](#divergences-from-upstream). pycordis does not copy upstream code structure for
   its own sake.
4. **No required runtime dependencies**: the library uses only the standard library. An
   optional extra adds a package that only its adapter module imports.
5. **No event loop**: pycordis does not use asyncio. A scheduler that the host selects drives
   the lifecycle on one owner thread. Other threads can only submit work to the scheduler and
   complete a `Deferred`.
6. **Static typing**: services are reached through typed keys, not through dynamic attributes.
7. **Host neutrality**: the library does not know about a specific application or GUI toolkit.
   A host adapts pycordis through public contracts: the scheduler protocol, thread-safe submit,
   and read-only introspection.

## Background

The paper *A Programming Paradigm for Spatiotemporal Composability* (arXiv `2608.25512`) defines
the model. A component has **temporal composability** when the runtime can revert all of its
side effects when the component is removed. A component has **spatial composability** when it
declares the services it depends on and the runtime loads and unloads it as those services
change. The paper gives a calculus for both and proves its properties in Section 4.3. Section
4.4 extends the calculus with asynchrony, failure, configuration, and isolation. Cordis is the
reference implementation of the calculus (Section 5).

## Module Map

Each core module has the responsibilities of one upstream module, so that the
[conformance ledger](#conformance) is easy to read. Upstream `utils.ts` divides into three
modules.

| Upstream (`packages/core/src`) | pycordis (`src/pycordis/`) |
|---|---|
| `context.ts` | `context.py` |
| `fiber.ts` | `fiber.py` |
| `reflect.ts` | `reflect.py` |
| `registry.ts` | `registry.py` |
| `service.ts` | `service.py` |
| `events.ts` | `events.py` |
| `logger.ts` | `logger.py` |
| `utils.ts` | `disposables.py`, `traceable.py`, `errors.py` |
| — (Python runtime) | `keys.py`, `scheduler.py`, `deferred.py` |

The Python-runtime modules (`keys`, `scheduler`, `deferred`, `disposables`, `errors`) import no
other pycordis module except `errors`. The core modules import each other only where the
upstream modules do.

The upstream package `loader` maps to the public package `pycordis.loader`. It is not part of
the core, and no core module imports it.

| Upstream (`packages/loader/src`) | pycordis (`src/pycordis/loader/`) |
|---|---|
| `index.ts` | `_service.py` |
| `config/tree.ts` | `_tree.py` |
| `config/group.ts` | `_group.py` |
| `config/entry.ts`, `config/utils.ts` (`validateOptions`, `EntryValidationError`) | `_entry.py` |
| `internal.ts`, `resolve.ts` (Node module resolution) | Not ported |

The upstream package `timer` maps to the public module `pycordis.timer`. It is not part of
the core, and no core module imports it.

| Upstream (`packages/timer/src`) | pycordis (`src/pycordis/`) |
|---|---|
| `index.ts` | `timer.py` |

The upstream package `hmr` maps to the public package `pycordis.hmr`. It is not part of the
core, and no core module imports it.

| Upstream (`packages/hmr/src`) | pycordis (`src/pycordis/hmr/`) |
|---|---|
| `index.ts` | `_service.py` (the service and the transaction), `_graph.py` (the module graph, the edge cache, the closure), `_modules.py` (the match of files, eviction, component discovery) |
| `runtime/*.ts`, `error.ts` (Node module-loader internals) | Not ported |

The upstream packages `fs` and `fs-node` map to the public module `pycordis.fs` and its optional
module `pycordis.fs.watchdog`. They are not part of the core, and no core module imports them.
Only `pycordis.fs.watchdog` imports the `watchdog` package, which the extra
`pycordis2[watchdog]` installs.

| Upstream | pycordis (`src/pycordis/fs/`) |
|---|---|
| `fs/src/index.ts` (`Fs`, `BaseFs`) | `_service.py` (`FsService`, `BaseProvider`, `ProviderConfig`, the mounts and the reroute) |
| `fs/src/watcher.ts` | `_watcher.py` (`Watcher`, `WatchSink`, `WatchOptions`, `WatchFilter`) |
| `fs/src/error.ts` | `_errors.py` (`FsError`) |
| `fs-node/src/watcher.ts` (`toPredicate`) | `_filter.py` (`compile_filter`) |
| `fs-node/src/watcher.ts` (`watchPath`), `fs-node/src/index.ts` (`NodeFs.watch`) | `watchdog.py` (`WatchdogProvider`, `WatchdogConfig`) |
| The file operations of `fs` and `fs-node` | Not ported (`fs-files`) |

## Semantic Contract

Each row is a guarantee that pycordis keeps. The ID is stable: tests refer to it with
`@pytest.mark.contract("<ID>")`, and divergence rows refer to it. Every ID has at least one
test.

| ID | Guarantee | Paper |
|---|---|---|
| `EFF-REVERT` | Reverting a fiber's effects runs their inverses in reverse order of registration, and each revert restores the context state that its effect ran against. | Theorem 16, Theorem 68, Corollary 69 |
| `EFF-ISOLATE` | Operations at different keys are independent: the effects of different components can interleave, and the result is the same as if they ran one after the other. | Theorem 45, Theorem 47, Lemma 66 |
| `REG-WELLFORMED` | After every step, the fiber registry is well formed: a key has at most one provider in a realm, and each parent link names a live fiber. | Theorem 64 |
| `LIFE-ORDER` | A fiber starts to load only when every key it requires has a provider. A provider does not revert its effects while an installed dependent resolves a key to it. | Theorem 70 |
| `LIFE-COHERENT` | Every iteration of one load runs against one resolution of the fiber's dependencies. A change in that resolution during the load sends the fiber through unloading before it loads again. | Theorem 71 |
| `LIFE-PROGRESS` | With acyclic dependencies, every schedule reaches quiescence, and no fiber waits forever while a lifecycle step can run. | Theorem 73 |
| `LIFE-CONFLUENT` | Two schedules that make the same `use` and `dispose` calls reach the same quiescent state: the same fiber tree, the same provider for each key, and the same effects per fiber. A failed fiber is outside this guarantee. | Theorem 80 |
| `LIFE-FAILURE` | An `apply` that raises leaves its fiber with no installed effects and with the error recorded on the fiber. The error does not go to the parent or to siblings, and the fiber is not retried until its component or configuration changes. | Section 4.4, "Failure" |
| `LOAD-OPTIONS` | The loader changes the options of an entry only for a host call (`create`, `update`, a move, `remove`) or when the entry's own component disposes its own fiber. The loss of a group, a tree, or a dependency, and a rebuild, never change the options of an entry that stays in the tree. | — (loader extension) |

## Conformance

pycordis measures its agreement with upstream at the level of behavior, in three layers:

| Layer | Question | Evidence |
|---|---|---|
| Semantic contract | Does pycordis keep the paper's guarantees? | Tests marked `contract`, including the seeded random-schedule suite |
| Upstream conformance | Does pycordis give the upstream result in each upstream test scenario? | Tests marked `upstream`, and the conformance ledger |
| Python surface | Is the API correct and clear for a Python developer? | The docstrings, the user guide, and their tests |

The conformance data is in `conformance/`:

- `upstream.json` is a generated inventory of the tracked upstream revision. It lists each
  upstream test case, each exported symbol, and the error messages, event names, and state
  names, with a hash of each item's normalized source. It holds no upstream code. The inventory
  always covers core, and it covers each other package that the `[inventory] packages` list of
  `ledger.toml` names. An ID of core has no prefix (`src/fiber.ts:Fiber._unload`,
  `fiber.spec.ts::Fiber::title`). An ID of another package starts with the package directory:
  `loader/src/config/entry.ts:Entry.update`, `loader/group.spec.ts::Group: basic
  support::initialize`, `loader/message:…`.
- `ledger.toml` has one entry for each inventory item. An entry gives the item's status
  (`pending` before review; `ported`, `adapted`, `diverged`, or `not-applicable` after it), the
  pycordis symbol that covers it (a `target`; a test case is linked by its `upstream` marker),
  the divergence ID where there is one, and the upstream hash at the time of review. A `pending`
  entry has no hash and no target. The inventory has `case`, `symbol`, `member`, `rest`,
  `message`, `event`, and `state` items. A marker ID is a string literal, because the checks
  read markers with `ast`.

A test in the suite checks this data with no network access. It fails when:

- the inventory revision differs from the revision in `README.md`;
- an inventory item has no ledger entry;
- a ledger hash differs from the inventory hash, which means that upstream changed the item
  after its review;
- a ledger entry names a pycordis symbol or test that does not exist, or a `ported` test case
  has no test with its `upstream` marker that runs;
- an upstream error message, event name, or state name does not occur in pycordis and has no
  divergence;
- a contract ID has no test, or a divergence row does not have the evidence its kind requires.

pycordis copies upstream control flow only where a contract proof depends on the exact
algorithm: the fiber state machine and the epoch digest (`LIFE-ORDER`, `LIFE-COHERENT`). For
these items the ledger entry sets `mirror = true`, and an upstream change to them is ported
with the same structure.

The tests that measure conformance are protected from automated test removal. A process that
removes tests, such as a cover-set reduction, never removes a test that carries an `upstream`,
`contract`, or `divergence` marker, or a test of the conformance checks themselves. Use
`-m "upstream or contract or divergence"` to select the marked tests. A process that merges
tests keeps one marker on the merged test for each case that it covers.

## Divergences from Upstream

A divergence is an intended difference from upstream in observable behavior or public surface.
Each row has a kind, and each kind needs its own evidence:

| Kind | Use when | Required evidence |
|---|---|---|
| `adaptation` | A Python construct replaces a TypeScript construct, and every upstream scenario gives the same result. | The affected upstream tests pass. |
| `improvement` | A Python feature gives a stronger guarantee or a clearer API, or upstream breaks a contract property and no upstream issue exists. Some upstream scenario gives a different result. | The contract IDs it keeps, and a test marked `divergence("<ID>")`. |
| `correction` | Upstream breaks a contract property, and pycordis keeps the property. | The contract ID, a link to the upstream issue or pull request, and a test marked `divergence("<ID>")` that fails with the upstream behavior. |
| `omission` | pycordis does not port an upstream feature. | The reason. |

A new divergence needs the maintainer's approval before it is implemented. When an upstream
change removes the reason for a divergence, remove the divergence and its row.

| ID | Kind | Upstream | pycordis | Contract | Reason and evidence |
|---|---|---|---|---|---|
| `error-notes` | adaptation | `composeError` string changes | `BaseException.add_note` | — | Native Python mechanism |
| `async-effects` | adaptation | `AsyncIterable`, `Promise<Disposable>`, thenable `AsyncDisposable` | Async generator / coroutine that awaits `Deferred`; `EffectHandle.__await__` | — | Same semantics without asyncio |
| `fiber-wait` | adaptation | `ctx.use()` is `PromiseLike`; `fiber.await()` | `fiber.wait()` returns `Deferred[Fiber]`; `Fiber.__await__` | — | `await` is a keyword; explicit wait for sync code |
| `hook-names` | adaptation | `Service.init`, `Context.filter`, `symbols.*`, `Context.is` | `cordis_*` attributes; `isinstance(value, Context)` | — | No symbols in Python; no new dunders |
| `async-model` | adaptation | Promise, microtasks | `Deferred` + scheduler task trampoline | — | A GUI main thread with a frame loop has no event loop |
| `exception-group` | adaptation | `AggregateError` | `ExceptionGroup` | — | Native Python type |
| `event-dispatch-args` | adaptation | `emit(thisArg, name, ...args)` with the argument type deciding which is the `this` value; symbol event names; listeners run with `this` | `emit(name, *args, this=obj)`; any hashable event name; listeners never receive `this`; an internal event passes its receiver as the first argument | — | Python has no symbols and no way to tell a `this` value from an event name by type |
| `service-access` | adaptation | `ctx.foo` through Proxy; `internal/get` and `internal/set` listeners receive an `error` placeholder | `ctx[key]` (checked in a component's context, unchecked at the root), `ctx.get(key)` (checked in a component's context, as `ctx[key]` is; see `checked-get`), `Key[T]`, accessor callbacks `get(ctx)` and `set(ctx, value)`; `internal/get` and `internal/set` listeners receive no `error` argument; a `RegistryService` method takes the calling context as its first argument | — | Static typing; no `__getattr__` fallback; the placeholder exists only to build a JavaScript stack |
| `config-schema` | adaptation | `Component.Config` is a Standard Schema | `Config` is an object with `model_validate` or a function from the raw config to the validated config; a failure becomes `ValidationError` | — | No runtime dependencies; pydantic-compatible |
| `traceable-view` | adaptation | `getTraceable` returns a `Proxy` of the service. The proxy shows the use-site context as `ctx`, runs methods with a shadow `this`, and is callable when the service has `symbols.invoke`. `Service[Symbol.hasInstance]` and `createCallable` serve the proxy | `get_traceable` returns a forwarding view (`TraceableView`). A method runs with a shadow object as `self`. `isinstance` works through `__class__`. A service class that defines `cordis_invoke` is callable through `__call__`. `cordis_extend` creates an extension that reads from its parent | — | Python has no `Proxy`. The view gives the same results in the upstream scenarios, and a name that starts with `cordis_` is the port of a symbol-keyed property |
| `update-result` | adaptation | `Fiber.update` returns `undefined` when an `internal/update` listener takes the update, and a `Promise` otherwise | `Fiber.update` always returns a `Deferred[None]`; it is already resolved when a listener takes the update | — | A task can await only a `Deferred`, so a result that may be `None` would raise `TypeError` in a task. The affected upstream tests pass |
| `stdlib-logging` | adaptation | `LoggerService` over its own `Logger`, `Message`, exporters with a level table, and a buffer exporter; the default name is `hyphenate(fiber.name)`; a logger takes its level from the exporter or the intercept; an error with a `cause` logs the cause too | `LoggerService` over `logging`: a `Logger` is a `LoggerAdapter` for `pycordis.<name>` that adds the fiber to each record; an exporter is a `logging.Handler` that sees only the records of its root context; `buffer` keeps the newest `LogRecord` objects of the root context; the default name is `fiber.name`; the host sets levels with `logging`; an `ExceptionGroup` logs its members | — | Integration with host logging, with no second logging system. The upstream cases pass after the host sets the level of `pycordis`. The library adds no handler to `pycordis`: each `Logger` carries a filter that fills the buffers, so the default `logging` output for a host without handlers stays |
| `logger-format` | omission | `Logger.format`, `defaultFormatters`, `Formatter`, `LoggerLevel`, `LoggerOptions`, the exporter fields `levels`, `formatters`, and `maxLength`, and the `level` of the intercept configuration | Not ported | — | `logging.Formatter`, the `logging` levels, and `logging` filters give the same function. `ColorFormatter` gives the colors |
| `root-late-effect` | improvement | An effect registered on the root during root teardown stays, with no report | It stays and is logged at `DEBUG` with its label | `EFF-REVERT` | The host sees the one effect that root disposal does not revert. Test: `divergence("root-late-effect")` |
| `owner-thread` | improvement | A single-threaded runtime with no thread check | Every `Context`, `Fiber`, and core-service method raises `CordisError("WRONG_THREAD")` when another thread calls it; `Scheduler.submit` and `Deferred` completion are allowed from any thread | `REG-WELLFORMED` | A Python host has worker threads. A call from the wrong thread fails at once and does not corrupt the registry. Test: `divergence("owner-thread")` in `tests/test_threading.py` |
| `host-introspection` | improvement | `state`, `uid`, `parent`, and `getEffects()` are public; the children of a fiber are in `runtime.fibers` | `fiber.error` and `fiber.children` are also public | `LIFE-FAILURE` | A host status view reads the failure cause and the fiber tree without the internals of the registry. Test: `divergence("host-introspection")` in `tests/test_fiber.py` |
| `step-reports` | improvement | No timing or owner information for scheduled work | `pycordis.scheduler.observe_steps` reports the duration, kind, owner (fiber name and uid), effect label, and error of each step; a report holds no fiber, and a callback cannot call pycordis | `LIFE-CONFLUENT` | A host finds the plugin that makes a slow frame. The callback observes only, and the report gives no fiber to keep, so the reports do not change a lifecycle result. Test: `divergence("step-reports")` in `tests/test_scheduler.py` |
| `checked-get` | improvement | `ctx.get(name)` returns the provider that the context sees, with no inject check | In a component's context, `ctx.get(key)` admits the read as `ctx[key]` does, raises `CordisError` when no fiber in the chain injects or provides `key`, and returns the provider that the admitting fiber committed (`None` where `ctx[key]` raises for an unloaded fiber, or where `strict` hides it); a root context is not checked; `ctx.reflect.get(ctx, key)` is the unchecked lookup | `LIFE-ORDER`, `LIFE-COHERENT` | A read that is not declared is outside the lifecycle: its provider can revert under it, and a change of provider does not reload it. Test: `divergence("checked-get")` in `tests/test_reflect.py` |
| `error-code` | omission | `CordisError(code, message?)`: `code` keys a message table that has one entry, and the instance keeps `code` | `CordisError(message)`: the instance has no `code` | — | The message states the rule, and a Python caller catches `CordisError` and reads the message. No upstream case reads `code` |
| `deprecated-aliases` | omission | `ctx.plugin` / `registry.plugin`, `events.dispatch`, `TimerService.setTimeout` and `setInterval` | Not ported | — | No vestigial API |
| `timer-api` | adaptation | Delays in milliseconds, with a delay below 1 ms clamped to 1 ms; `timeout(delay)` and `interval(delay)` overloads; `noTrailing`; a wrapper function with a `dispose` property; `return(value)` on the iterator; the global timers of the runtime | Delays in seconds; a negative delay, and a zero `interval` or `ticks` delay, raise `ValueError`; `sleep(delay)` and `ticks(delay)`; `trailing=True`; a `Scheduled` object; `aclose()` with no value; a `Clock` that the host provides as the service `clock` | — | Python time units, no overload on argument type, Python iterator protocol, and host neutrality: the library has no global clock. The upstream cases pass with `ManualClock` |
| `timer-callback-errors` | improvement | An error from a timer callback is uncaught and goes to the runtime | The timer service logs it with the logger of the calling fiber, and the other timers continue | `EFF-ISOLATE` | A failed callback of one plugin does not stop `ManualClock.advance` or the scheduler drain for other plugins. Test: `divergence("timer-callback-errors")` in `tests/test_timer.py` |
| `loader-expressions` | omission | JavaScript expressions in `disabled`, `config`, `inject`, and `intercept`, evaluated against the entry context | `disabled` is a `bool`; every option value is plain data | — | No `eval` of config data in a library; a host that needs a condition computes the tree before it calls the loader |
| `loader-isolate-rebuild` | omission | A change of `isolate`, or a move into a group with a different isolation, moves the live provider to the new realm and notifies both sides; a change that no service of the entry uses reloads nothing | A change of `isolate`, or a move that changes the isolation, intercepts, or `meta` of the entry context, rebuilds the entry | — | The in-place move needs a core API that only the loader uses; a rebuild keeps `LIFE-ORDER` with no new core state |
| `loader-tree-owner` | adaptation | An entry fiber is a child of its group's fiber; a move swaps the parent of the entry context, and the disposal stays with the old group fiber | An entry fiber is a child of its tree's fiber; a group stops its members explicitly | — | A pycordis context cannot change its parent, and a fiber cannot change its owner; the move cases pass with no new core operation |
| `loader-cross-tree-rebuild` | omission | A move to another tree keeps the fiber running | A move to another tree loads the component again in a new fiber under the target tree's fiber. A moved group loads its members again | — | The owner fiber changes, and a fiber cannot change its owner. Tests: `divergence("loader-cross-tree-rebuild")` in `tests/test_loader_commit.py` |
| `loader-import` | adaptation | Import by module specifier, resolved through Node and a project helper | Import by `module` or `module:attribute` through an injected function; `importlib` by default. A missing entry module and a missing module of the component give different errors | — | Python import names; the upstream cases with a component table, and "leave a module imported by another one to Node", pass. Test: `divergence("loader-import")` in `tests/test_loader_import.py` |
| `loader-entry-link` | adaptation | `fiber.entry` property on `Fiber` | `Loader.entry_of(fiber)` | — | No attributes added to a core class from outside it |
| `loader-locations` | omission | Source locations of entry options, outer stack frames, `traceValidation` | Not ported | — | They serve the config file include, which pycordis does not port |
| `loader-process` | omission | `envData`, `CORDIS_SHARED`, the `exit` event | Not ported | — | Process management of the upstream command line |
| `loader-move-dispose` | improvement | After a move out of group A, the removal of A disposes the moved entry, and the loader reports that as a self-dispose: it writes `disabled: true` to the entry options and calls `commit` | The moved entry keeps running, and its options and `commit` reports do not change | `LOAD-OPTIONS` | Upstream breaks `LOAD-OPTIONS` here, and no upstream issue exists. Test: `divergence("loader-move-dispose")` in `tests/test_loader_commit.py` |
| `notification-errors` | improvement | An error that a listener of `internal/plugin`, `internal/replace`, `internal/status`, `internal/service`, `internal/commit`, or `internal/dispatch` raises goes to the code that emits the event, in the middle of the lifecycle change | `emit` of these events logs a listener `Exception` with the logger of the listener's fiber, and calls the next listener; the lifecycle change completes. Interceptor events and other events send a listener error to the caller | `EFF-REVERT`, `LIFE-FAILURE`, `LIFE-PROGRESS` | An observer's error stops a lifecycle change halfway: a dispose that does not revert the effects, or a fiber that fails with another plugin's error. Upstream has no fix, and pycordis does not wait for one. Test: `divergence("notification-errors")` in `tests/test_events.py` |
| `hmr-modules` | adaptation | Modules by URL in the Node caches; edges from the module loader; the default export as the component; `native-addon` skip reason; one instance in each thread; a nested call found through the async context | Modules by `sys.modules` name; edges from `ast` over the modules in `scope`, cached when first seen, or a host function; components by module attribute; `extension-module` skip reason; one instance in each process; a nested call found through the caller fiber; `closure`, `accepted_modules`, and `EdgeCache` are public, for a host with its own loader | — | The Python import system and the pycordis scheduler. The upstream transaction, unit, abort, skip, and nested-call cases pass |
| `hmr-resolution` | omission | Resolution of moved modules through package manifests and links; `ambiguous-import` skip reason; `require()` modules; `data:` URLs; the sweep of failed module jobs | An import by name finds a moved module; a failed import leaves no module | — | Python has no package manifests or module jobs, and an import by name has one result |
| `hmr-watch` | adaptation | The HMR package owns the watch: `WatchConfig { enabled, base, files, debounce }` with `debounce` in milliseconds, one watch on `base`, where `base` is the pair `[context directory, module root]`, and watch paths resolved through the module loader and the package manifests. A change to a host module is reported and not reloaded, and the paths that concern a module of an aborted unit come back in the next batch | `HmrConfig.watch` takes a `WatchConfig { enabled, files, debounce }` with `debounce` in seconds. `Hmr` starts the watch in the fiber that injects `fs` and `timer`, asks the `fs` service for one watch per scope entry, and reloads one debounce window in one transaction; the flush of a window waits for the transaction that runs. The batch belongs to `Hmr`, so a new provider of `fs` or `timer` restarts the watch and keeps the batch. Batch, retry, host-module, and on-disk behavior follows upstream | — | A scope entry replaces the `base` pair: a Python module is a name that `sys.path` resolves, and one scope entry is one file system path that both names the directory to watch and selects the modules to reload, so it needs no second value and no resolution through a manifest. `node_modules` is not a Python module directory, so the default `files` excludes dot entries and `__pycache__` instead. A relative scope entry is relative to the working directory at the start of the service. Tests: the `hmr/watch.spec.ts::Hmr with fs::` cases in `tests/test_hmr_watch.py`, and `test_a_failed_batch_retries_its_paths_with_the_next_one`, `test_a_transaction_that_rejects_keeps_its_whole_batch`, and `test_the_batch_outlives_a_change_of_the_fs_or_timer_provider` |
| `hmr-import-thread` | improvement | Modules evaluate on the main thread; the place of an instance is free as soon as the instance is disposed, and `reconcile` on a disposed instance runs | `run_imports` runs the import stage on a host thread; the registry check, the partition, the restore, and `replace` stay on the owner thread; a recording finder decides which modules the transaction created; a released instance rejects `reconcile`, a job that runs at the release rolls back, and the place stays taken until `sys.modules` is final | `REG-WELLFORMED` | A host with a frame loop keeps drawing during a reload, and an import on another thread never runs while another instance holds the place. Tests: `divergence("hmr-import-thread")` in `tests/test_hmr_thread.py` and `tests/test_hmr_reconcile.py` |
| `fs-paths` | adaptation | Locations are URLs, resolved against `ctx.baseUrl`; mounts at schemes or URL prefixes; `NodeFs` mounts at `file:` | Locations are absolute paths; mounts at directories; a relative path raises `InvalidPath`; routing compares paths with `os.path.normcase`, so paths that differ in case reach one provider on a file system that ignores case, and every path that a program or a provider sees keeps the case it was given; `WatchdogProvider` mounts at the root of the drive of the working directory | — | Python hosts and `Hmr.reconcile` use paths, and pycordis has no base URL. The routing, move, and resume cases pass. Test: `test_a_case_insensitive_file_system_routes_by_folded_case_and_keeps_the_given_case` in `tests/test_fs.py` |
| `fs-files` | omission | `read`, `write`, `access`, `rename`, `remove`, `FileRef` | Not ported | — | Python has `pathlib` and `open`, and no host has asked for them |
| `fs-owner-thread` | improvement | A provider calls `watcher.emit` on any call stack | A provider reports through the `WatchSink` of its connection; each event runs in an owner-thread step and is dropped after the connection or the watch ends | `EFF-REVERT` | Python providers run on threads. Test: `divergence("fs-owner-thread")` in `tests/test_fs_threading.py` |
| `fs-watchdog` | adaptation | `NodeFs` holds the file operations and the watches in one class, mounted as `fs`, and serves a watch through `chokidar` in `watchPath`, on the calling thread. A rename gives a report for its source and one for its destination. `filter` is a `WatchOptions` field that upstream compiles into the platform schedule: the patterns with a literal prefix select the directories it watches | `FsService` owns the mounts, the routing, and the listeners; `WatchdogProvider` owns the operating-system connection through the `watchdog` package, and runs it on one worker thread that the provider stops when its last watch ends. Every report names the changed file: a watch of a directory reports the path of the file below it, with the watch path as its prefix, and a watch of a file reports that file. The provider compares each event with the resolved form of the watched path, because the operating system names a change by its resolved path, and it writes the report in the form of the watch path, so a watch path that goes through a symbolic link reports paths through the same link; one change of one path gives one report, and the window of one path does not hold back another path. On an observer that needs one operating-system watch for each directory, a link to a directory is followed, and a change inside its target reports the path through the link; the pass over the tree visits names in sorted order, so a directory that two paths reach has the path that comes first. A change is a modification, a replacement through a rename, or a deletion of a file, and an event of a directory is never a change: a new, moved, or deleted directory changes which directories the watch covers, and the files below it report on their own first write. A move reports each side that the watch holds, so an atomic save through a temporary file reports the target file. A file that moves out of the watched tree is a deletion on Linux and Windows and a move on macOS, and both give the report. A watched file that a link to a directory replaces reports its removal; an observer of one directory per watch does not then report the changes inside the directory. A failure of the platform watch of one connection reaches the `error` listeners of that watch, and a mount point that is not an absolute path raises `FsError` `InvalidPath`. The provider compiles `filter` once per connection with `compile_filter` and applies the rule to each event, so the rule decides which events reach the watch; an empty `filter` array compiles to the rule that keeps nothing, so `filter: []` gives a watch that reports nothing and keeps its platform watch. `compile_filter` keeps a path only if it keeps each directory above it, for a pattern filter and for a callable filter, so every provider gets one result on every platform (Decision 17): upstream skips this test for a negated pattern at the end of the list and for a callable, which is safe there because `chokidar` does not enter a directory that the predicate rejects, so no caller asks about a path below it, and the result is the same for every path that `chokidar` can ask about. The provider reads the watch shape of the observer it runs when it loads, and refuses an observer class whose shape it does not know. On an observer that watches a whole tree with one schedule, the provider gives it the whole watched path, so an excluded directory still costs a directory scan of the observer. On an observer that needs one operating-system watch for each directory, the provider reads the watched directory once and puts only the directories the filter keeps on the operating-system watch: a kept-out directory and everything inside it cost no operating-system watch and no scan of the observer. There the provider keeps one watch of one directory shared by the connections that need it, follows a kept directory that is made or moved in after the schedule, and takes a directory off the watch when it moves out or is removed | — | The file operations of `NodeFs` are not part of the watch service, and a filter cannot select the paths to watch, because a rule needs a name, and a directory that does not exist yet has no name to select. A deletion is a change because Linux and Windows report a move out of the watched tree as a deletion, so one rule gives one result on every platform. One report per changed path and per watch also keeps one report when the platform reports a source and a destination of one path, or replays an earlier write. Tests: `test_a_change_of_a_directory_entry_reports_the_changed_file`, `test_a_link_to_a_directory_inside_the_tree_gives_one_report_of_the_file`, `test_atomic_replace_leaves_the_watch_in_place`, `test_the_filter_gets_the_entry_path_and_its_type`, `test_an_empty_filter_keeps_the_operating_system_watch`, `test_a_watch_of_a_file_that_does_not_exist_yet_reports_when_it_appears`, `test_the_provider_reports_ready_once` and `test_a_schedule_failure_reaches_the_error_listeners` in `tests/test_fs_node_watch.py`; `test_events_inside_one_window_give_one_report_and_the_next_event_opens_a_window` in `tests/test_fs_watchdog_events.py`; `test_the_compiled_filter_gives_the_keep_rules` and `test_a_callable_filter_keeps_a_path_only_if_it_keeps_each_directory_above` in `tests/test_fs.py`; `test_an_event_reports_when_its_kind_and_the_filter_keep_it`, `test_each_side_of_a_move_that_the_watch_holds_reports`, `test_a_move_of_a_directory_reports_no_change`, `test_the_window_of_one_path_does_not_hold_back_another_path`, and `test_a_file_below_the_target_of_a_link_reports_through_the_first_path_of_the_pass` in `tests/test_fs_watchdog_events.py`; the per-directory strategy: `test_only_the_directories_the_filter_keeps_go_on_the_observer`, `test_a_directory_made_after_the_schedule_joins_the_watch_when_the_filter_keeps_it`, `test_a_directory_moved_into_the_tree_of_a_filter_joins_the_watch`, `test_a_directory_moved_out_of_the_kept_part_of_the_tree_comes_off_the_observer`, `test_a_deleted_directory_comes_off_the_observer`, `test_a_symlink_inside_the_tree_schedules_its_target_once`, `test_a_failure_of_one_directory_of_the_plan_takes_the_kept_ones_off`, `test_two_connections_share_one_watch_of_a_directory`, and `test_an_observer_whose_watch_shape_pycordis_does_not_know_is_refused` in `tests/test_fs_node_watch.py`, which also runs the delivery tests of a filtered watch on an observer of one directory per watch instead of the observer of the machine |
| `fs-watch-ready` | adaptation | A watch has a scan phase and a live phase, each with its own listener list, and a two-step dispatch that swaps them; `close()` removes the watcher from the table before the end, and no listener runs during the close | pycordis has no scan phase: `ready` arrives when the platform watch covers the path. The service runs each event of a connection in one owner-thread step, and a step reads the listener list once, so a listener that another listener removes and adds again in the same step runs in the next step, and one that it adds and removes in the same step does not run | — | The two listener lists and the scan cover a gap of the Node watcher; a sink that drops the events of an ended connection needs no scan. `dispose()` of pycordis is the end of an effect, so it runs no listener. Tests: `test_a_ready_listener_added_later_runs_in_a_later_step` and `test_a_removed_listener_is_skipped_during_dispatch` in `tests/test_fs.py`, and `test_a_ended_watch_reports_no_change` in `tests/test_fs_node_watch.py` |
| `context-restriction` | improvement | No access rule; `ctx.root`, `ctx.reflect`, `ctx.registry`, `ctx.events`, and `ctx.fiber` are always public | `pycordis.context.restrict` gives a context whose inject keys, service and accessor reads and writes, and provide keys follow data rules, for every derived context. A restricted component holds a `ContextView`, whose members are an allow-list: `root`, `reflect`, `registry`, `events`, `intercept_layer`, and `intercept_through` raise `CordisError`, a dispatch of an `internal/` event raises, and every other member passes its arguments and its result across one boundary (the component of `use` passes unchanged and runs with its own view). Across that boundary, and through every function, listener, callback, and service view that crosses it in either direction, a `Fiber` becomes a `FiberView`, and no context, provider record, or lifecycle method of a fiber that the component does not own reaches the component in a value whose type the boundary recognizes or whose class declares an `Exposure`; a value that the component gives back is the real object again. A filter hook (`cordis_filter`) of a restricted object reads only the isolation labels of each listener context | `LIFE-FAILURE`, `EFF-REVERT`, `EFF-ISOLATE`, `LIFE-CONFLUENT` | A host states which services a plugin can use or replace, and, through any value that the boundary recognizes or that its class marks, a restricted plugin cannot register an effect that outlives it or end a fiber that it does not own. The ownership rule uses only facts fixed at fiber creation. Event dispatch with a restricted-provided service as the filter reaches the listeners of its realm. A guard, not a sandbox: an object that is not recognized and not marked passes unchanged, as the `restrict` warning lists. No gap breaks a contract property: an effect on any fiber still reverts with that fiber. Test: `divergence("context-restriction")` in `tests/test_restrict.py` |

A change that adds a divergence adds its row in the same change.
