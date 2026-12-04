# Build Spec: Hmr Import Off the Owner Thread

**Status**: ✅ Completed — both increments done on `feature/hmr-import-thread`; the pull request is not open
yet; spec 2 of 2 (see [Dependencies](#dependencies)). The release level is a patch (Decision 4).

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

Enforcement point: during the job, a recording finder is first in `sys.meta_path`. Its
`find_spec` records the name when the caller is the job's thread, and returns `None`, so the
normal finders still do the import. The finder records only the names that the job's thread
looked up. A module that another thread imported, or that the job got from `sys.modules`, is
not recorded. `item.loaded` and the rollback use the recorded names (intersected with
`sys.modules`), not the difference. The inline runner uses the same mechanism, so one rule
covers both paths.

- **Install and removal**: bind a new list to `sys.meta_path` (`[finder, *sys.meta_path]`, and
  later the list without the finder). Never use `insert` or `remove` on the list. CPython's
  `_find_spec` iterates over the list object that it read, so an in-place removal on one
  thread can skip a finder for an import on another thread.
- **Scope of the rule** (approved): the transaction removes only the modules that the import
  system found on the job's thread. A module that module code puts into `sys.modules` by hand,
  a module that a finder ahead of the recording finder finds, and a module that a host `graph`
  function imports after the job stay loaded after an abort or a rollback. The `reconcile`
  docstring states this rule.
- `Backup.rollback(loaded: Collection[str]) -> None` removes the names of `loaded` that
  `sys.modules` holds, and then restores every evicted module that is not in `loaded`.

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
- **Disposal during the job** (approved): the `cordis_init` disposer returns the `Deferred` of
  the running transaction (`Disposer` can return a `Deferred`), and clears `Hmr._active` only
  after the transaction ends. A second `Hmr` cannot start, and change `sys.modules`, while a
  job imports.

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
  dispose of `Hmr` waits for the running transaction before another `Hmr` can start. The host
  must not run another reloader that changes `sys.modules` during the job.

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
3. **Divergence row.** pycordis adds behavior that upstream cannot have.
   - *Recommendation*: an `improvement` row, `hmr-import-thread`, with the contract ID
     `REG-WELLFORMED`: every registry change still runs in an owner-thread step, so the
     registry is well formed after every step, also while an import runs. A `divergence` test
     pumps `FramePumpScheduler` while a worker import waits on an event that an owner step
     sets.
4. **Release level.** The change adds a keyword with a default that keeps the behavior. One
   documented rule changes: "The import of a module runs on the owner thread and blocks it"
   becomes "unless `run_imports` runs the job elsewhere". This is not a break.
   - *Recommendation*: patch.

## File Structure

```
src/pycordis/hmr/
├── __init__.py           # MODIFY: export ImportRunner
├── _service.py           # MODIFY: split _apply around one await; run_imports; checks after the job;
│                         #         the init disposer waits for the running transaction
└── _modules.py           # MODIFY: recording finder; Backup.rollback takes the recorded names
tests/
├── hmr_fixtures.py       # MODIFY: a thread runner fake (threading.Thread, timed join)
├── test_hmr_reconcile.py # MODIFY: other-thread import during an inline job; parametrize the
│                         #         sys.modules cases over the inline and thread runners
└── test_hmr_thread.py    # CREATE: worker runner, owner steps during the job, wrong-thread module code
docs/
├── user_guide.md         # MODIFY: "Reload modules": the Blocking rule and the risks
└── architecture.md       # MODIFY: hmr-import-thread row
conformance/
└── ledger.toml           # MODIFY: a note on Hmr._reconcile and Hmr._analyze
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
    to wait for the running transaction.
  - `ImmediateScheduler.serve(until, timeout)`: waits, with no `time.sleep`, for a transaction
    that a thread runner completes.
- **Upstream**: none. Node evaluates modules on the main thread. The ledger entries
  `hmr/src/index.ts:Hmr._reconcile` and `hmr/src/index.ts:Hmr._analyze` keep their status and
  their `divergence = "hmr-modules"`, and get a `note` that names `hmr-import-thread` (an
  entry has one `divergence` field).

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

## Integration

- `pycordis.hmr` exports `ImportRunner`. `Hmr.__init__` gains the keyword `run_imports`.
- Branch: `feature/hmr-import-thread` from `develop`, merged through a pull request.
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
- ✅ A dispose of `Hmr` during the job: a second `Hmr` cannot start until the transaction ends
- ✅ Every thread test joins with a timeout and asserts that the join completed. Tests use
  `threading.Thread`, not `ThreadPoolExecutor`, which cannot be joined with a timeout
- ✅ `uv run pytest`, `uv run ruff check .`, and `uv run ruff format --check .` are clean, and the
  full suite has no unmarked slow tests

## Documentation

- **Docstrings**:
  - `Hmr` documents `run_imports`, and `reconcile` replaces its "Blocking" sentence with the
    runner rule and an `!!! warning` for the risks.
  - `reconcile` states which modules a rollback or an abort removes: the modules that the
    import system found for the transaction's imports (see
    [Loaded-module attribution](#loaded-module-attribution-decision-2)).
  - `Hmr` states that a dispose waits for the running transaction.
  - `ImportRunner` gets a docstring with the thread-pool example and the runner contract.
  - The `_apply` docstring states the two owner blocks and the one `await`.
- **User guide**: in "Reload modules", change the **Blocking** rule, add the runner example,
  and list the risks.
- **Architecture**: the `hmr-import-thread` row.
- **Nav**: none.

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


## Code Standards

The instruction files in `.github/instructions/`:

- Python Coding Standards: the owner-thread rule is enforced by the split and by
  `assert_owner`, not by comments. Attribution has one owner, the recording finder.
- Docstrings & Markdown Style: the present-tense rule, and `!!! warning` for the risks.
- Testing Standards: threads only in thread tests, joins with timeouts, no `time.sleep`.
- Upstream Porting: the divergence row and the ledger notes.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.

## Appendix A: Divergences

This row goes to `docs/architecture.md` in Increment 2, after approval.

| ID | Kind | Upstream | pycordis | Contract | Reason and evidence |
|---|---|---|---|---|---|
| `hmr-import-thread` | improvement | Modules evaluate on the main thread | `run_imports` runs the import stage on a host thread; the registry check, the partition, the restore, and `replace` stay on the owner thread; a recording finder decides which modules the transaction loaded | `REG-WELLFORMED` | A host with a frame loop keeps drawing during a reload. Test: `divergence("hmr-import-thread")` in `tests/test_hmr_thread.py` |
