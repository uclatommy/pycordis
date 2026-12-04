# Build Spec: Hmr Import Off the Owner Thread

**Status**: ✅ Completed — Increments 1 to 4 are done on `feature/hmr-import`, in
[PR #28](https://github.com/uclatommy/pycordis/pull/28). The review of PR #28 found two defects.
Increment 3 fixed the first (Decision 2); Increment 4 fixed the second (Decision 5). Spec 2 of 2 (see [Dependencies](#dependencies)).
The release level is a patch (Decision 4).

**Reference**: [#26 Let `Hmr` import modules off the owner thread](https://github.com/uclatommy/pycordis/issues/26)

## Goal

Let a host give `Hmr` a runner that runs the import stage of a transaction on another thread,
so that a frame loop on the owner thread keeps running during a reload. Everything else in the
transaction stays on the owner thread.

## Architecture

### The transaction today

`_transaction` calls `Hmr._apply` in one `_Running.synchronous()` block on the owner thread.
`_apply` does these steps:

1. snapshot the old graph, classify, and find the stale components;
2. evict the accepted modules;
3. import each stale component (`Hmr._import`);
4. read the new graph, partition into units, restore the kept units;
5. `RegistryService.replace`.

The `_apply` docstring says "The method ... has no `await`". Nothing else runs on the owner
thread while the accepted modules are evicted.

### The split

```mermaid
sequenceDiagram
    participant O as Owner thread (scheduler steps)
    participant W as Import runner (host thread)
    O->>O: snapshot, classify, stale, evict, invalidate caches
    O->>W: run(job)
    Note over O: other steps run: frames, timers, fibers
    W->>W: import entries of each stale item, record loaded names
    W-->>O: Deferred resolves (or rejects)
    O->>O: check new values against the registry
    O->>O: peek new graph, partition, restore, replace
```

- **The job** imports the modules of each stale item in order, reads each new value with
  `Exporter.read`, and records an import error for each item. It makes no registry call, no
  context call, and no logger call through a fiber. These calls are owner-thread only, so they
  move after the `await`.
- **The registry check** (`resolve(value) is None`, `_holds_other_value`) runs on the owner
  thread after the job. A failed check sets `item.error` or `item.skip` as it does today.
- **`ImportRunner`**: `type ImportRunner = Callable[[Callable[[], None]], Deferred[None] | None]`,
  with an attribute docstring, as `ModuleGraph` has in `hmr/_graph.py`. `None` means that the
  runner ran the job inline. The default runner calls the job inline, so the behavior and the
  step count do not change. A host passes, for example,
  `lambda job: Deferred.from_future(pool.submit(job))`.
- **Runner contract**: the returned `Deferred` settles only after the job has returned or
  raised, or when the job will never start (a future that was cancelled before it started).
  The rollback depends on this rule, because it must not run while the job imports.
  `Deferred.from_future(pool.submit(job))` obeys it.
- `Hmr(ctx, config=None, *, graph=None, run_imports=None)`. The constructor keyword follows
  `graph`, and a host passes it the same way, from the `__init__` of a subclass (see
  `test_a_host_graph_decides_which_modules_reload`). A callable is not config data
  (Decision 1).

### Loaded-module attribution (Decision 2)

Two parts of the transaction use the modules that a job loaded: `item.loaded` and
`Backup.rollback(present)`. Today both use the difference of `sys.modules` before and after.
While the job runs on a worker, the owner thread and other threads can import modules, and the
difference then contains their modules too. The issue requires that a rollback never removes
a module that another thread imported.

Invariant: a name is in the loaded set only if the module that `sys.modules` holds for it was
created from a spec that the import system found on the job's thread. A lookup is not a load.
`importlib.util.find_spec(name)`, or an `import name` that fails, makes the import system call
the finders, but it creates no module. Another thread can then import `name`, and that module
is not the transaction's.

Enforcement point: during the job, a recording finder is first in `sys.meta_path`. On the job's
thread, its `find_spec` asks the finders after it in the `sys.meta_path` list that it reads,
skips a finder that has no `find_spec` (as the import system does), and returns the first spec
that one of them finds, so the import system loads the module as it would without the
recorder. If the list that it reads does not hold the recorder, it returns `None`. On another
thread it returns `None` and keeps nothing. The recorder keeps each spec object that it returns
to the job's thread, except for a reload: a lookup with a `target` module keeps its spec only
when `target.__spec__` is a kept spec. A module is loaded by the job when
`sys.modules[name].__spec__` is one of the kept spec objects:

- A module that another thread imports has its own spec object, so it is not loaded by the job.
  This is also true when the job looked the name up first.
- A lookup that creates no module, or an import that fails, leaves no module with a kept spec.
- `importlib.reload` keeps the module object and sets its `__spec__` to the new spec. A module
  that existed before the job, and that module code reloads, is not loaded by the job. A module
  that the job created, and then reloaded, stays loaded by the job.
- An import on another thread that waits for the job's per-module import lock gets the job's
  module, which is loaded by the job. Removing it is correct. The waiting thread finds the
  module in `sys.modules` and asks no finder, so this case needs no recorder code.

Interface: `ImportRecorder.loaded(start: int = 0) -> list[str]` gives the names of the loaded
modules, in the order of their finds, from the `start`-th kept spec on; `len(recorder)` is the
number of kept specs, which `_import_stale` reads before each item. The rollback calls
`loaded()` on the owner thread, after the job.

The recorder is the one owner of this rule: it gives the loaded names, and `item.loaded` and the
rollback both use them. The inline runner uses the same mechanism, so one rule covers both
paths. The recorder does not wrap loaders, so `__loader__` and `__spec__.loader` of a module do
not change.

- **Install and removal**: bind a new list to `sys.meta_path` (`[finder, *sys.meta_path]`, and
  later the list without the finder). Never use `insert` or `remove` on the list. CPython 3.12
  and 3.13 `_find_spec` iterates over the list object that it read (3.14 copies it), so an
  in-place removal on one thread can skip a finder for an import on another thread.
- **Scope of the rule** (approved): the transaction removes only the modules that it created
  from a spec found on the job's thread. These modules stay loaded after an abort or a rollback:
  a module that another thread imports, also after a lookup on the job's thread; a module that
  module code puts into `sys.modules` by hand, also in place of its own module, unless its
  `__spec__` is a spec that the import system found on the job's thread (the
  `find_spec`/`module_from_spec` recipe creates a module that the transaction removes); a module
  that existed before the job and that module code reloads, with the code of the reload; a module
  that a finder ahead of the recording finder finds; and a module that a host `graph` function
  imports after the job. The `reconcile` docstring states this rule.
- `Backup.rollback(loaded: Collection[str]) -> None` does not change: it removes the names of
  `loaded` that `sys.modules` holds, and then restores every evicted module that is not in
  `loaded`. The caller gives it the names that the recorder reports as loaded.

### Nested calls and threads

- Module code that runs on the worker and calls `reconcile`, `ctx.use`, or any other
  owner-thread method raises `CordisError("WRONG_THREAD")` from `assert_owner`. The import of
  that item fails, and its unit aborts. This is not a new rule: the existing fail-fast check
  enforces it.
- `_apply` sets `inside` for its two owner blocks. The call `run_imports(job)` is in the first
  block, so an inline job runs with `inside` set, and a `reconcile` call from module code
  rejects at once, as the `reconcile` docstring states. Only the `await` is outside: while a
  worker job runs, `inside` is `False`, because other owner steps are not part of the
  transaction. A `reconcile` from such a step waits for the running transaction, as a call
  from outside does.
- During the job, owner steps can create or dispose fibers of a stale component. The block
  after the `await` uses the live registry: `RegistryService.replace` moves a fiber that was
  created during the job, and returns `[]` for a component that has no live fiber now.

### The place belongs to one instance (Decision 5)

Invariant: only the `Hmr` instance that holds the one place of the process changes
`sys.modules`, and the place stays taken until `sys.modules` is final.

- `Hmr._active` holds the owning instance (`ClassVar[Hmr | None]`), not a `bool`.
- The release starts when the `cordis_init` disposer runs. From that time, `reconcile` on the
  instance rejects at once with `CordisError("Context has been disposed")`, the text that the
  timer service uses for an operation on a disposed context. The same check runs when a queued
  transaction starts and at the start of `_apply`, so a transaction that has not evicted a
  module rejects with that error and changes nothing.
- A transaction whose job runs when the release starts does not commit. After the `await`, the
  second owner block sees the release, rolls `sys.modules` back as for any other error that ends
  the transaction, and the transaction rejects with the same error. The fibers keep the old code.
- The disposer waits only for the running `_apply` to roll back or to finish, which is the time
  when `sys.modules` is final. It does not wait for `changes`, for queued transactions, or for
  the moved fibers. With the default runner, `_apply` has no `await`, so a dispose from outside
  the transaction ends at once, and the dispose behavior is the same as without `run_imports`.
- A watch flush whose transaction rejects keeps its batch, as for any rejected transaction. The
  watch ends with the fiber, so this needs no new watch code.

### Risks to document

These risks belong in the `reconcile` docstring (`!!! warning`) and in the user guide:

- During the job, the accepted modules are not in `sys.modules`. Owner-thread code that
  imports one of them gets the new module. If the worker imports that module at the same
  time, Python's per-module import lock makes the owner thread wait. Code that the host runs
  during a reload must not import modules in `scope`.
- Module code that needs the main thread (GUI setup, `signal.signal`) fails on a worker. The
  unit aborts, and the old modules come back.
- Because of the GIL, a CPU-bound import still slows the frames, but it does not stop them.
- Two transactions never overlap: `reconcile` serializes the transactions of one `Hmr`, and a
  dispose of `Hmr` waits until the running import job ends and `sys.modules` is rolled back
  before another `Hmr` can start. The host must not run another reloader that changes
  `sys.modules` during the job.

## Decisions

The maintainer approved each recommendation below.

1. **API shape: a job runner, not a per-module importer.** The issue proposes an importer that
   returns a module or a `Deferred` of one.
   - Problem: a stale item imports several modules in a fixed order, and the transaction must
     know which modules each import loaded.
   - *Recommendation*: the runner shape above (`run_imports`). It needs one hop to the worker
     and back for each transaction. Import order, error capture, and attribution stay inside
     pycordis. It is a constructor keyword, the same as `graph`.
2. **Attribution through a recording finder.** The other option is a host precondition that no
   other thread imports during the job.
   - A GUI host cannot meet that precondition, because the owner thread runs frame code during
     the job.
   - *Recommendation*: the recording finder. It is stdlib-only (`importlib.abc.MetaPathFinder`),
     it is installed only for the duration of the job, and the inline path uses it too.
   - **What the finder records.** A record of the looked-up names is not enough: the review of
     PR #28 showed that a `find_spec` lookup, or a failed import, on the job's thread followed
     by an import of the same name on the owner thread makes the rollback remove the owner
     thread's module. Wrapping the loader of each spec records a load, but it changes
     `__loader__` and `__spec__.loader`, and it has more edge cases (namespace packages,
     zipimport).
   - *Recommendation*: the finder returns the spec that the finders after it find, and keeps the
     spec object. A module is loaded by the job when its `__spec__` is a kept spec object (see
     [Loaded-module attribution](#loaded-module-attribution-decision-2)).
3. **Divergence row.** pycordis adds behavior that upstream cannot have.
   - *Recommendation*: an `improvement` row, `hmr-import-thread`, with the contract ID
     `REG-WELLFORMED`: every registry change still runs in an owner-thread step, so the
     registry is well formed after every step, also while an import runs. A `divergence` test
     pumps `FramePumpScheduler` while a worker import waits on an event that an owner step
     sets.
   - The row also covers the place rule of Decision 5: upstream releases its place at once
     when the instance is disposed, also while a transaction runs, and its `reconcile` has no
     check for a disposed instance. The `divergence` marker also goes on the place tests.
4. **Release level.** The change adds a keyword with a default that keeps the behavior. One
   documented rule changes: "The import of a module runs on the owner thread and blocks it"
   becomes "unless `run_imports` runs the job elsewhere". This is not a break. For a host that
   does not use the keyword, two behaviors change: a rollback removes only the modules that the
   job created (Decision 2), and `reconcile` on a disposed instance rejects (Decision 5). Neither
   breaks a documented name, signature, or behavior. With Decision 5, a dispose with the default
   runner ends at once, as before.
   - *Recommendation*: patch.
5. **The place belongs to one instance.** The review of PR #28 showed two defects. A kept
   reference to a disposed `Hmr` can start a job while a second `Hmr` is active. A dispose that
   waits for the whole transaction (`changes`, the queue, and the moved fibers) can keep the
   place for the life of the process, also with the default runner.
   - The invariant needs only this: no `Hmr` changes `sys.modules` unless it holds the place.
   - *Recommendation*: the rule in
     [The place belongs to one instance](#the-place-belongs-to-one-instance-decision-5). A
     released instance rejects `reconcile`. A transaction whose job runs when the release starts
     rolls back and does not commit, because an instance that is not active does not replace
     components. The dispose waits only until `sys.modules` is final.

## File Structure

```
src/pycordis/hmr/
├── __init__.py           # MODIFY: export ImportRunner
├── _service.py           # MODIFY: split _apply around one await; run_imports; checks after the job;
│                         #         the place belongs to one instance; a released instance rejects
└── _modules.py           # MODIFY: recording finder that keeps the specs it returns and reports the
                          #         loaded names; Backup.rollback takes those names
tests/
├── hmr_fixtures.py       # MODIFY: a thread runner fake (threading.Thread, timed join)
├── test_hmr_reconcile.py # MODIFY: other-thread import during an inline job, also after a lookup;
│                         #         parametrize the sys.modules cases over the inline and thread runners
└── test_hmr_thread.py    # CREATE: worker runner, owner steps during the job, wrong-thread module code,
                          #         lookup then owner import, the place rule
docs/
├── user_guide.md         # MODIFY: "Reload modules": the Blocking rule, the risks, the dispose rule
└── architecture.md       # MODIFY: hmr-import-thread row
conformance/
└── ledger.toml           # MODIFY: a note on Hmr._reconcile, Hmr._analyze, Hmr.reconcile,
                          #         Hmr.constructor, and Hmr.[Service.init]
```

## Implementation References

- **This repository**:
  - `Hmr._apply`, `Hmr._import`, `_holds_other_value`, `Backup.rollback` (`hmr/`): the code to
    split.
  - `EntryTree.import_function` and `Entry._import` (`loader/`): the precedent for a host
    function whose result can be a `Deferred`.
  - `Deferred.from_future`: the host-side adapter for a thread pool.
  - `Scheduler.assert_owner` and `owner_thread`: the existing wrong-thread enforcement.
  - `EdgeCache` thread rules (one thread at a time): the cache is used only in the owner
    blocks.
  - `Disposer` (`fiber.py`): a disposer can return a `Deferred`, which the init disposer uses
    to wait until `sys.modules` is final.
  - `CordisError("Context has been disposed")` in `timer.py`: the error text for an operation
    on a disposed context.
  - `ImmediateScheduler.serve(until, timeout)`: waits, with no `time.sleep`, for a transaction
    that a thread runner completes.
- **Upstream**: none. Node evaluates modules on the main thread. The ledger entries
  `hmr/src/index.ts:Hmr._reconcile` and `hmr/src/index.ts:Hmr._analyze` keep their status and
  their `divergence = "hmr-modules"`, and get a `note` that names `hmr-import-thread` (an
  entry has one `divergence` field). For Decision 5, read `activate` in
  `hmr/src/runtime/patches.ts` (the release clears `patches.active` at once) and `Hmr.reconcile`
  in `hmr/src/index.ts` (no check for a disposed instance). The entries
  `hmr/src/index.ts:Hmr.reconcile` and `hmr/src/index.ts:Hmr.[Service.init]` get the same kind
  of `note`. Upstream takes the place in the constructor (`ctx.effect(() => activate())`), so
  `hmr/src/index.ts:Hmr.constructor` gets the note too. The translated case
  `hmr/reconcile.spec.ts::Hmr.reconcile::starts one instance at a time in a thread` must still
  pass.

## Key Constraints

- With the default runner, every existing `tests/test_hmr_*.py` test passes, and its
  assertions do not change. Parametrization adds the thread-runner case.
- Registry, context, fiber, and logger calls run only in the owner blocks. The job touches only
  `importlib`, `sys.modules`, and the stale items.
- `_apply` becomes one coroutine with one `await`. Do not extract the owner blocks into more
  stages than the two that the `await` makes. With the inline runner there is no `await`, so
  the step count does not change.
- `run_imports(job)` is called inside the first owner block (see
  [Nested calls and threads](#nested-calls-and-threads)).
- Any error that ends the transaction after eviction still rolls back `sys.modules`: a rejected
  runner `Deferred`, a `BaseException` from the job, or an error in the owner block after it.
- The rollback runs only after the job has ended, which the runner contract gives. The
  `ImportRunner` docstring states that contract.
- The recording finder is removed in a `finally`, also when the job raises. Install and
  removal bind a new `sys.meta_path` list; they never change the list in place.
- The recorder alone decides which names are loaded. `_import_stale` (for `item.loaded`) and
  the rollback ask it, and do not filter `sys.modules` again. Both leave out the `accepted`
  names, because the job imports each accepted module again and `Backup.rollback` restores an
  evicted module only when `loaded` does not name it. On the job's thread, its `find_spec`
  gives the import system the same spec that the finders after it give.
- The recorder compares specs by identity (`is`). `ModuleSpec.__eq__` compares by value, so a
  spec that another thread finds for the same file is equal to a kept one, and `ModuleSpec` is
  unhashable. Key the kept specs by `id()` and hold each spec object, so that no id is used
  again while the recorder lives.
- A module object can lack `__spec__` (module code that puts another object into
  `sys.modules`). Read it with `getattr(module, "__spec__", None)`: it is an optional attribute
  of a user object, as Critical Rule 5 permits.
- One check decides whether the instance holds the place and its release has not started.
  `reconcile`, the start of a queued transaction, and both owner blocks of `_apply` use it.
- With the default runner and no dispose during the transaction, the step count does not
  change.

## Integration

- `pycordis.hmr` exports `ImportRunner`. `Hmr.__init__` gains the keyword `run_imports`.
- Branch: `feature/hmr-import` from `develop`, merged through
  [PR #28](https://github.com/uclatommy/pycordis/pull/28).
- Release: patch (Decision 4).

## Testing

- ✅ A module that another thread imports during an inline job (module code starts that thread
  and joins it with a timeout) stays loaded after an abort and after a rollback. The test
  fails with the `sys.modules` difference.
- ✅ The existing reconcile tests pass with the inline runner and with the thread runner fake.
  Parametrize the cases that check `sys.modules` after an abort and after a rollback (for
  example `test_an_error_that_ends_the_transaction_leaves_the_modules_as_they_were` and
  `test_a_unit_that_fails_to_import_or_exports_no_component_is_aborted`). The fake and the
  wait (`ImmediateScheduler.serve`) are in `tests/hmr_fixtures.py`, so a case changes only by
  its parameter.
- ✅ A worker runner: owner steps run while the job waits (`divergence("hmr-import-thread")`,
  `contract("REG-WELLFORMED")`)
- ✅ A module that the owner thread imports during the job stays loaded after an abort and
  after a rollback
- ✅ Module code that calls an owner-thread method on the worker aborts its unit with
  `WRONG_THREAD`
- ✅ A runner `Deferred` that rejects rolls back `sys.modules` and rejects the transaction
- ✅ A `reconcile` call from an owner step during the job waits, and is not a nested call
- ✅ A fiber of a stale component that an owner step disposes during the job does not stop
  the transaction, and a fiber that an owner step creates during the job moves
- ✅ Every thread test joins with a timeout and asserts that the join completed. Tests use
  `threading.Thread`, not `ThreadPoolExecutor`, which cannot be joined with a timeout
- ✅ A module that the job only looked up (`importlib.util.find_spec`, or a failed import that
  module code catches), and that another thread then imports, stays loaded after an abort and
  after a rollback, with the inline runner and with the thread runner. Add them as `BYSTANDERS`
  entries of `test_a_module_that_the_import_system_did_not_find_for_the_imports_stays_loaded`,
  and as a lookup-first case of
  `test_a_module_that_the_owner_thread_imports_during_the_job_stays_loaded` (the review case).
  The cases fail against a recorder that keeps names
- ✅ A module that existed before the job, and that module code reloads, stays loaded after an
  abort and after a rollback: a `BYSTANDERS` entry. It fails against a recorder that keeps the
  spec of every lookup
- ✅ `reconcile` on an instance whose release has started or ended rejects with
  `CordisError("Context has been disposed")`, and `sys.modules` does not change; a queued
  transaction rejects in the same way
- ✅ A dispose of `Hmr` during a worker job: a second `Hmr` cannot start until the job ends; the
  running transaction then rolls back and rejects, the fibers keep the old code, and a new
  `Hmr` starts after the dispose `Deferred` completes. This replaces the assertions of
  `test_a_dispose_of_hmr_during_the_job_keeps_the_place_until_the_transaction_ends` (its queued
  transaction now rejects), and the test gets a name for the new rule
- ✅ With the default runner, a dispose ends at once while a transaction waits for a `changes`
  `Deferred` that never completes, or for a moved fiber that waits for a call that does not end,
  and a new `Hmr` becomes `ACTIVE`: one test in `test_hmr_reconcile.py`, parametrized over the
  two waits, which also checks `reconcile` on the kept reference
- ✅ Each test of the place rule carries `divergence("hmr-import-thread")` (Decision 3)
- ✅ `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, and
  `uv run zensical build --strict` (after `uv run python scripts/gen_ref_pages.py`) are clean,
  and the full suite has no unmarked slow tests

## Documentation

- **Docstrings**:
  - `Hmr` documents `run_imports`, and `reconcile` replaces its "Blocking" sentence with the
    runner rule and an `!!! warning` for the risks.
  - `reconcile` states which modules a rollback or an abort removes: the modules that the
    transaction created from a spec found on the job's thread, and the list of modules that
    stay loaded (see [Loaded-module attribution](#loaded-module-attribution-decision-2)).
  - `ImportRecorder` states the same rule: what it keeps, and what "loaded" means.
  - `reconcile` states the rejection of a released instance in **Returns**, and that a
    transaction whose job runs at the release rolls back.
  - `Hmr` states that a dispose waits only while an import job runs on another thread, and
    that a released instance does not reload.
  - `ImportRunner` gets a docstring with the thread-pool example and the runner contract.
  - The `_apply` docstring states the two owner blocks and the one `await`.
- **User guide**: in "Reload modules", change the **Blocking** rule, add the runner example,
  list the risks, and state the dispose rule.
- **Architecture**: the `hmr-import-thread` row (see [Appendix A](#appendix-a-divergences)).
- **Nav**: the build-spec nav block in `zensical.toml` comes from `scripts/gen_ref_pages.py`.
  Run it after the spec moves.

## Dependencies

- **Required**: none. The thread rules of `EdgeCache`, `closure`, and `accepted_modules` are
  already documented.
- **Spec 1 of 2**: [File Watch Service](file_watch.md) adds `HmrConfig.watch` and does not
  change `_apply`. Either order works. This spec goes second because the issue that asks for it
  has a low priority.

## Migration Strategy

### Increment 1: Split the transaction and record loaded modules

**Goal**: `_apply` runs the import job between two owner blocks, with the default inline
runner. A recording finder gives `item.loaded` and the rollback set. The behavior changes only
by the approved attribution rule.

**Files**: `hmr/_service.py` (~80), `hmr/_modules.py` (~50), `test_hmr_reconcile.py` (~40)

**Validation**: `uv run pytest tests/test_hmr_reconcile.py tests/test_hmr_contract.py
tests/test_hmr.py tests/test_hmr_watch.py`, and an interactive reload in `uv run python` that
gives the same result as before

**Docs**: the `_apply`, `Backup.rollback`, and `reconcile` docstrings (the attribution rule)

**Status**: ✅ Completed

**Changed**:

- `hmr/_modules.py`: `ImportRecorder` is a `MetaPathFinder` that records the names that the import system looks up on the thread that entered `recording()`, and finds nothing; `recording()` binds a new `sys.meta_path` list at install and at removal (in a `finally`)
- `hmr/_modules.py`: `Backup.rollback(loaded)` removes the names of `loaded` that `sys.modules` holds, and then restores every evicted module that `loaded` does not name
- `hmr/_service.py`: the module function `_import_stale(stale, accepted, recorder)` is the import job: it imports the entries of each item inside `recorder.recording()`, stores `item.value` or `item.error`, and sets `item.loaded` from the recorded names (in `sys.modules`, not `accepted`); it makes no registry, context, or logger call
- `hmr/_service.py`: `Hmr._check(item)` runs after the job: the registry check, `_holds_other_value`, and the "failed to import" warning; it replaces `Hmr._import`
- `hmr/_service.py`: `_apply` calls the job and then the checks; an error that ends the transaction calls `backup.rollback` with the recorded names that are not `accepted`
- `hmr/_service.py`: `_Stale.value` holds the value that the job read; `_Stale.replacement` gets it after the check
- `hmr/_service.py`: the `_apply` and `reconcile` docstrings state the job and the attribution rule

**Tests**:

- `test_hmr_reconcile.py`: `test_a_module_that_the_import_system_did_not_find_for_the_imports_stays_loaded`, parametrized over the bystander (another thread imports it, or module code puts it into `sys.modules`) and over the end (an abort, a rollback); it also asserts that `sys.meta_path` is as it was; three of the four cases fail against the original code, and the fourth records the scope rule
- `test_hmr_reconcile.py`: `test_an_error_that_ends_the_transaction_leaves_the_modules_as_they_were` loads a module for the first time in the job, so a rollback that removes the recorded modules is tested; it also asserts `sys.meta_path`
- 2004 passed in the full suite; 213 of them in `test_hmr_reconcile.py`, `test_hmr_contract.py`, `test_hmr.py`, `test_hmr_watch.py`, `test_docstrings.py`, and `test_conformance.py`; `ruff check` and `ruff format --check` are clean

**Deviations**:

- `_apply` stays synchronous and calls `_import_stale` directly, with no runner: Increment 2 adds `run_imports`, the `await`, and the second owner block, so this increment adds no indirection that has only one implementation
- `_apply` passes the recorded names without the accepted modules to `Backup.rollback`: the job imports each accepted module again, so the finder records it, and a rollback that removed it would not put the old module back
- `_Stale` has a new field `value`, because the job reads the new value and the owner-thread check decides whether it becomes `replacement`

**Manual validation**:

- In `uv run python`, a reload of a plugin changed `v1` to `v2` and moved its fiber; a reload whose module code starts a thread that imports another module, and then raises, aborted the unit, kept `v2`, kept the module of the thread in `sys.modules`, and left the original first finder in `sys.meta_path`

### Increment 2: Import runner

**Goal**: `Hmr(..., run_imports=...)` runs the job on a host thread while owner steps continue

**Files**: `hmr/_service.py` (~40), `hmr/__init__.py` (~2), `hmr_fixtures.py` (~30),
`test_hmr_reconcile.py` (~20), `test_hmr_thread.py` (~200), `user_guide.md` (~30),
`architecture.md` (~1), `ledger.toml` (notes)

**Validation**: In `uv run python`, with `FramePumpScheduler` and a `ThreadPoolExecutor`
runner, reconcile a plugin whose import waits on an event, call `pump()` and see that the
owner steps run, then set the event and see the fiber move

**Docs**: the `Hmr`, `reconcile`, and `ImportRunner` docstrings; the user guide; the
divergence row

**Status**: ✅ Completed

**Changed**:

- `hmr/_service.py`: `ImportRunner` is a type alias with an attribute docstring (the thread-pool example and the runner contract); `Hmr(ctx, config=None, *, graph=None, run_imports=None)` stores the runner, and the default `_run_inline` calls the job on the owner thread
- `hmr/_service.py`: `Hmr._apply` is a coroutine with two owner blocks and one `await` of the runner `Deferred`, which only a runner that returns one makes; one `try` covers both blocks and the `await`, so a rejected `Deferred` or any error rolls back `sys.modules`
- `hmr/_service.py`: `_apply` takes the `_Running` and sets `inside` for the owner blocks only; `_transaction` awaits `_apply`
- `hmr/_service.py`: the `cordis_init` disposer is `Hmr._release`; it returns a `Deferred` that completes after the last queued transaction, and clears `Hmr._active` then
- `hmr/_service.py`: the `Hmr` and `reconcile` docstrings state the runner rule, the dispose wait, and the risks (`!!! warning`)
- `hmr/__init__.py`: exports `ImportRunner`
- `tests/hmr_fixtures.py`: `ThreadRunner` (a `threading.Thread` for each job, `join` with a timeout), `settle` (`ImmediateScheduler.serve`), `hmr_class`, and the `import_runner` fixture, which a test parametrizes with `indirect=True` over `RUNNERS`
- `tests/test_hmr_reconcile.py`: `Env.reload` waits with `settle`; the abort, rollback, and bystander cases run with the inline runner and the thread runner
- `tests/test_hmr_thread.py`: the thread tests (see **Tests**)
- `docs/user_guide.md`: the **Blocking** rule, the **Rollback** rule, and the section "Import on another thread" with the example and the risks
- `docs/architecture.md`: the `hmr-import-thread` row
- `conformance/ledger.toml`: a `note` on `Hmr._reconcile` and on `Hmr._analyze`

**Tests**:

- `test_hmr_thread.py`: `test_owner_steps_run_while_the_import_waits_on_another_thread` (`FramePumpScheduler`; carries `divergence("hmr-import-thread")` and `contract("REG-WELLFORMED")`)
- `test_hmr_thread.py`: `test_a_module_that_the_owner_thread_imports_during_the_job_stays_loaded`, over an abort and a runner `Deferred` that rejects after its job (rejects the transaction and rolls back `sys.modules`)
- `test_hmr_thread.py`: `test_a_runner_that_never_starts_the_job_rejects_and_the_modules_are_as_they_were` (a runner `Deferred` that rejects before the job starts; the next transaction runs)
- `test_hmr_thread.py`: `test_module_code_that_calls_the_context_on_the_worker_aborts_its_unit`
- `test_hmr_thread.py`: `test_a_reconcile_call_from_an_owner_step_during_the_job_waits_for_the_transaction`
- `test_hmr_thread.py`: `test_an_owner_step_can_dispose_and_create_fibers_of_the_stale_component_meanwhile`
- `test_hmr_thread.py`: `test_a_dispose_of_hmr_during_the_job_keeps_the_place_until_the_transaction_ends` (also with a transaction queued behind the running one)
- `test_hmr_reconcile.py`: `test_a_call_from_module_code_during_the_import_rejects` (the inline job runs with `inside` set)
- A disposer that clears the place at once or waits only for the first transaction, a rollback set that is the `sys.modules` difference, and a job that runs without `inside`, each make the matching test fail
- 2021 passed in the full suite, with no unmarked slow tests; 232 of them in `test_hmr_reconcile.py`, `test_hmr_contract.py`, `test_hmr.py`, `test_hmr_watch.py`, `test_hmr_thread.py`, `test_docstrings.py`, `test_conformance.py`, and `test_doc_examples.py`; `ruff check` and `ruff format --check` are clean

**Deviations**:

- `_apply` has a third `with running.synchronous()` block after the `try`: the abort, skip, and replace code must not roll `sys.modules` back, so it stays outside the `try`, and the `await` is still the only split
- `_apply` creates `backup`, `recorder`, and an empty `accepted` before the `try`, so that one rollback covers an error in the first block, in the `await`, and in the second block; a rollback with no evicted module changes nothing
- The disposer waits for the last queued transaction (`Hmr._tail`), not only for the running one, so that a queued transaction cannot start after the place is free
- The `import_runner` fixture is parametrized for the three `sys.modules` cases only; the other `test_hmr_reconcile.py` cases keep the default runner

**Manual validation**:

- In `uv run python`, with `FramePumpScheduler` and a `ThreadPoolExecutor` runner, three frames ran while the import waited, the old code kept answering, and the fiber moved to the new code after the release

### Increment 3: Record loads, not lookups

**Goal**: The rollback and `item.loaded` contain only the modules that the job created, so a
module that another thread imports after a lookup on the job's thread stays loaded

**Files**: `hmr/_modules.py` (~40), `hmr/_service.py` (~15), `test_hmr_reconcile.py` (~25),
`test_hmr_thread.py` (~40), `user_guide.md` (~5)

**Validation**: `uv run pytest tests/test_hmr_reconcile.py tests/test_hmr_thread.py
tests/test_hmr_contract.py tests/test_hmr.py`; in `uv run python`, the reviewer's case (a
`find_spec` lookup in the job, an owner-thread import of the same name, a runner that rejects)
keeps the module in `sys.modules`

**Docs**: the `ImportRecorder` and `reconcile` docstrings (the attribution rule and the modules
that stay loaded); the **Rollback** rule in the user guide

**Status**: ✅ Completed

**Changed**:

- `hmr/_modules.py`: `ImportRecorder.find_spec` asks the finders after the recorder in the `sys.meta_path` list that it reads, skips a finder without `find_spec`, returns the first spec found, and keeps it by `id()` when the lookup is on the job's thread and (for a reload) `target.__spec__` is a kept spec; it returns `None` on another thread
- `hmr/_modules.py`: `ImportRecorder.loaded(start=0)` gives the names whose `sys.modules` module has a kept spec as `__spec__`; `len(recorder)` is the number of kept specs; `names` is removed
- `hmr/_service.py`: `_import_stale` sets `item.loaded` from `recorder.loaded(start)` without the `accepted` names; the rollback passes `recorder.loaded()` without the `accepted` names
- `hmr/_service.py`: the `reconcile` docstring states the scope rule and the modules that stay loaded
- `docs/user_guide.md`: the **Rollback** rule states the same rule

**Tests**:

- `test_hmr_reconcile.py`: `BYSTANDERS` gets `lookup-first`, `failed-import-first`, and `reloaded`; `BYSTANDER_SOURCE` raises `ImportError` once for the failed-import case; the `reloaded` case imports the module before the transaction
- `test_hmr_thread.py`: `test_a_module_that_the_owner_thread_imports_during_the_job_stays_loaded` gets the parameter `looked_up` (the review case)
- `test_hmr_reconcile.py`: `BYSTANDERS` also gets `finder-ahead` (a finder that module code puts ahead of the recorder); `test_an_error_that_ends_the_transaction_leaves_the_modules_as_they_were` gets the parameter `quirk` (`reloaded`: the job reloads a module that it created; `finder-without-find-spec`: a finder after the recorder has no `find_spec`); a recorder that never keeps a reload spec fails the four `reloaded` cases, and one that does not skip a finder without `find_spec` fails eight
- 11 of the new cases fail against the recorder that keeps names; 258 passed in `test_docstrings.py`, `test_conformance.py`, `test_doc_examples.py`, `test_hmr_reconcile.py`, `test_hmr_thread.py`, `test_hmr_contract.py`, `test_hmr.py`, and `test_hmr_watch.py`; 2047 passed in the full suite; `ruff check` and `ruff format --check` are clean

**Deviations**:

- The `reloaded` case with `RuntimeError` (an abort) also passes against the old recorder, because an abort does not remove a module that is not in the closure of a restored module; the `KeyboardInterrupt` cases (a rollback) fail against it
- The `lookup-first` case of `test_hmr_thread.py` fails against the old recorder only for the `rollback` end, for the same reason
- After this increment, a branch-arc test prune removed 452 cases (275 functions, 30 files) from the suite: 2047 tests became 1595, and the verified run lost 0 arcs
- The prune removed five of the seven tests in `test_hmr_thread.py`, because other tests run the same arcs; `test_a_module_that_the_owner_thread_imports_during_the_job_stays_loaded` (the `looked_up` review case, over `end`) is restored as a parametrized function, and the other four stay removed
- The `test_hmr_reconcile.py` cases of this increment (`BYSTANDERS` and `quirk`) stay, because the prune keeps a partly redundant parametrized function whole; no test now sets a runner that never starts the job
- The prune keeps a test by the arcs it runs, not by its assertions: the removed tests failed against the old recorder, and no check shows that a kept test fails against it for the same case

**Manual validation**:

- In `uv run python`, with a thread runner, a job that looks up `bystander` with `importlib.util.find_spec` and waits, and an owner-thread import of `bystander` during the wait, `bystander` stays in `sys.modules` after an abort and after a runner `Deferred` that rejects; the old recorder removes it after the rejection

### Increment 4: The place belongs to one instance

**Goal**: A released `Hmr` rejects `reconcile`, a job that runs at the release rolls back, and a
dispose waits only until `sys.modules` is final

**Files**: `hmr/_service.py` (~40), `test_hmr_thread.py` (~60), `test_hmr_reconcile.py` (~25),
`user_guide.md` (~10), `architecture.md` (row), `ledger.toml` (notes)

**Validation**: `uv run pytest tests/test_hmr_thread.py tests/test_hmr_reconcile.py
tests/test_hmr_watch.py tests/test_conformance.py`; in `uv run python`, the reviewer's two
cases: `reconcile` on a kept reference after the dispose rejects, and a default-runner dispose
with a `changes` `Deferred` that never completes ends at once, and a new `Hmr` becomes `ACTIVE`

**Docs**: the `Hmr` and `reconcile` docstrings; the dispose rule in the user guide; the
`hmr-import-thread` row; the ledger notes. Close-out: a docstring review of `pycordis.hmr`, the
full-suite slow-test check, the move of this spec to `completed/` with
`scripts/gen_ref_pages.py` for the nav, and a reply to each point of the PR #28 review, posted
only after the user approves the text

**Status**: ✅ Completed

**Changed**:

- `hmr/_service.py`: `Hmr._active` holds the owning instance (`ClassVar["Hmr | None"]`); `cordis_init` takes the place with `self`, and `Hmr._check_place` is the one check: it raises `CordisError("Context has been disposed")` unless `Hmr._active` is the original object of `self` and the release has not started
- `hmr/_service.py`: `_check_place` runs in `reconcile` (a released instance rejects at once, before it touches the queue), when a queued transaction starts, at the start of `_apply`, and in the second owner block after the `await`, where a failure rolls `sys.modules` back through the existing `except BaseException`
- `hmr/_service.py`: `_Running.applying` is a `Deferred` that `_Running.changing_modules()` creates and resolves when `_apply` ends; `_apply` runs inside that block, so the `Deferred` completes when `sys.modules` is final
- `hmr/_service.py`: `Hmr._release` sets the release flag and waits only for `_Running.applying`; with no running `_apply` it clears the place at once, so it no longer waits for `changes`, queued transactions, or moved fibers
- `hmr/_service.py`: the `Hmr`, `reconcile`, `cordis_init`, and `_apply` docstrings state the place rule
- `docs/user_guide.md`: "Import on another thread" states the place rule and the dispose rule
- `docs/architecture.md`: the `hmr-import-thread` row has the place rule and the second test file
- `conformance/ledger.toml`: a `note` on `Hmr.[Service.init]`, `Hmr.constructor`, and `Hmr.reconcile`

**Tests**:

- `test_hmr_thread.py`: `test_a_dispose_of_hmr_during_the_job_rolls_back_and_frees_the_place_after_it` replaces the old dispose test: the kept reference rejects, a second `Hmr` fails while the job runs, the transaction rolls back and rejects, the queued transaction rejects, the dispose ends after the rollback, and a new `Hmr` starts
- `test_hmr_reconcile.py`: `test_a_released_hmr_rejects_reconcile_and_changes_no_module`, parametrized over a call after the dispose and queued transactions; it also asserts that a transaction that starts after the release does not call `changes`
- `test_hmr_reconcile.py`: `test_an_hmr_that_failed_to_start_rejects_reconcile_and_changes_no_module`: a second instance that fails at start while the first is active rejects `reconcile` (the `Hmr._active` half of the check)
- `test_hmr_reconcile.py`: `test_a_dispose_ends_at_once_while_a_transaction_waits_for_something_else`, parametrized over a `changes` `Deferred` and a moved fiber that waits; a new `Hmr` becomes `ACTIVE`, and the kept reference rejects
- Each new test carries `divergence("hmr-import-thread")`; the six new cases fail against the code before the change, and a check without the `Hmr._active` half, or without the check at the start of a transaction, fails one of them
- 1604 passed in the full suite, with no unmarked slow tests; `ruff check`, `ruff format --check`, and `zensical build --strict` are clean

**Deviations**:

- `_check_place` compares `get_original(self)`, because a call through `ctx["hmr"]` runs the method with a shadow of the instance as `self`
- `_release` sets a `_releasing` flag besides `Hmr._active`, because the place stays taken after the release starts and the check needs both facts
- `changing_modules()` wraps the whole `_apply` after the first check, so that the `Deferred` completes also for the third block; the third block does not change `sys.modules`

**Manual validation**:

- In `uv run python`, `reconcile` on a kept reference after the dispose rejects, and a default-runner dispose with a `changes` `Deferred` that never completes ends at once, and a new `Hmr` becomes `ACTIVE`


## Code Standards

The instruction files in `.github/instructions/`:

- Python Coding Standards: the owner-thread rule is enforced by the split and by
  `assert_owner`, not by comments. Attribution has one owner, the recording finder. The place
  has one owner, `Hmr._active`, and one check. Each fix names its invariant, and its regression
  test fails against the code before the fix.
- Docstrings & Markdown Style: the present-tense rule, and `!!! warning` for the risks.
- Testing Standards: threads only in thread tests, joins with timeouts, no `time.sleep`.
- Upstream Porting: the divergence row and the ledger notes.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.

## Appendix A: Divergences

Increment 2 adds this row to `docs/architecture.md`, and Increment 4 extends it with the place
rule (Decision 5).

| ID | Kind | Upstream | pycordis | Contract | Reason and evidence |
|---|---|---|---|---|---|
| `hmr-import-thread` | improvement | Modules evaluate on the main thread; the place of an instance is free as soon as the instance is disposed, and `reconcile` on a disposed instance runs | `run_imports` runs the import stage on a host thread; the registry check, the partition, the restore, and `replace` stay on the owner thread; a recording finder decides which modules the transaction created; a released instance rejects `reconcile`, a job that runs at the release rolls back, and the place stays taken until `sys.modules` is final | `REG-WELLFORMED` | A host with a frame loop keeps drawing during a reload, and an import on another thread never runs while another instance holds the place. Tests: `divergence("hmr-import-thread")` in `tests/test_hmr_thread.py` |
