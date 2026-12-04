# Build Spec: File Watch Service

**Status**: ⏳ In progress — increments 1–13 are done except the CI jobs of the pull request; increments 11–13
remediate the review of pull request #27 (five must-fix defects, seven should-fix items); spec 1 of 2 (see
[Dependencies](#dependencies)). The release level is a patch increment (Decision 9).

**Reference**: [#24 Add a file-watch service with the model of `@cordisjs/fs`](https://github.com/uclatommy/pycordis/issues/24)

## Goal

Add the public module `pycordis.fs`, with a service `fs` that watches files through mounted
providers and delivers each event on the owner thread, and the optional provider
`pycordis.fs.watchdog` (extra `pycordis2[watchdog]`). Also add `HmrConfig.watch`, which reloads
changed modules after a debounce window and retries the paths of an aborted unit.

## Architecture

### Parts and their owners

```mermaid
flowchart LR
    P["provider<br/>(WatchdogProvider or host provider)"] -->|"any thread"| S["WatchSink<br/>(one for each connection)"]
    S -->|"Scheduler.submit"| W["Watcher<br/>(owner thread)"]
    F["FsService (fs)<br/>mount · resolve · watch"] -->|"connect / reroute"| P
    F --> W
    W -->|"change(path)"| H["Hmr watch fiber<br/>(injects fs, timer)"]
    H -->|"timer debounce"| R["Hmr.reconcile(paths)"]
```

| Part | Owner of | Upstream |
|---|---|---|
| `FsService` (`provide = "fs"`) | mounts, routing, the connection of each `Watcher`, reroute when the mounts change | `Fs` in `fs/src/index.ts` |
| `Watcher` | listeners, the `ready` latch, error dispatch, the end of the watch as an effect inverse | `Watcher` in `fs/src/watcher.ts` |
| `WatchSink` | the only object that a provider uses to report events; thread-safe; drops the events of a closed connection or watch | none (Decision 4) |
| `WatchOptions` (frozen dataclass) | `filter: WatchFilter \| None = None`; what a provider gets for a watch | `WatchOptions` |
| `FsProvider` (`Protocol`) | the optional method `watch(sink, path, options)` (Decision 12) | `FsProvider.watch` |
| `BaseProvider`, `ProviderConfig` | a provider plugin (`inject = ["fs"]`) that mounts itself at `config.mount` | `BaseFs` |
| `compile_filter(filter) -> Callable[[str, bool], bool]` | glob rules: the last pattern that matches an entry or an ancestor decides | `toPredicate` in `fs-node/src/watcher.ts` |
| `WatchdogProvider`, `WatchdogConfig` (`pycordis.fs.watchdog`) | the local file system through the `watchdog` package; the only module that imports it | `NodeFs.watch`, `watchPath` (Decisions 3, 10, 11) |
| `FsError(code, path, message)` | the error codes that the watch uses | `FsError` in `fs/src/error.ts` |
| `HmrConfig.watch: WatchConfig` | `enabled`, `files`, `debounce`; batching and retry | `Hmr._watch` |

### Signatures

```
FsService.mount(prefix: str | os.PathLike[str], provider: FsProvider) -> EffectHandle
FsService.resolve(path: str | os.PathLike[str]) -> str
FsService.watch(path: str | os.PathLike[str], *, filter: WatchFilter | None = None) -> Watcher
FsProvider.watch(sink: WatchSink, path: str, options: WatchOptions) -> Callable[[], Deferred[None] | None]
Watcher.path: str;  Watcher.options: WatchOptions
Watcher.on(name: Literal["change", "ready", "error"], listener) -> Callable[[], None]
Watcher.dispose() -> Deferred[None] | None            # the effect handle
WatchSink.change(path: str | os.PathLike[str]) -> None;  .ready() -> None;  .error(exc: BaseException) -> None
WatchFilter = Sequence[str] | Callable[[str, bool], bool]
BaseProvider(ctx: Context, config: ProviderConfig);  ProviderConfig(mount: str | os.PathLike[str])
WatchdogProvider(ctx: Context, config: WatchdogConfig | None = None)
WatchdogConfig(mount: str | os.PathLike[str] | None = None)
```

`FsService` and `Watcher` methods run on the owner thread and assert it
(`@owner_thread("ctx.scheduler")`, as `Hmr.reconcile` does). Only the `WatchSink` methods can
be called from any thread.

### Watch semantics to keep

- `FsService.watch` resolves the path and routes it at the call. It raises
  `FsError("NoProvider")` when no mount contains the path, and `FsError("NotSupported")` when
  the provider has no `watch` method. A `TypeError` of the filter comes from the provider
  `watch` call, so it also raises at the call. The watch is an effect of the calling fiber
  (the service reads the caller context through its traceable view, as `TimerService` does),
  with the label `ctx.fs.watch()`. `Watcher.dispose()` and the end of the fiber both end it.
- `FsService.mount` is an effect of the calling fiber, with the label `ctx.fs.mount()`. Prefixes
  are normalized, so `/data` and `/data/` are the same prefix. A path goes to the longest prefix
  that is the path or an ancestor of it, by whole path segments. A change of the mounts moves
  each watch to its new provider. A watch with no provider waits, and resumes when a provider is
  mounted. `ready` is dispatched only once, also after a move. The inverse of a mount returns a
  `Deferred` that waits for the provider disposers of the watches that it moves.
- During a reroute, an error of a provider disposer and an error of a new connection
  (`NotSupported` included) go to the `error` listeners of that watch. A suspended watch logs
  at `DEBUG`.
- `Watcher.on` takes the names `change`, `ready`, and `error`. A `ready` listener added after
  the initial scan runs in a later scheduler step. A listener can return `None`, a coroutine,
  or a `Deferred`. A coroutine runs as a task of the fiber of the watch. An error of a `change`
  or `ready` listener, or a rejection of its task, goes to the `error` listeners. With no
  `error` listener, the error goes to the logger of the fiber of the watch as a warning. An
  error of an `error` listener is logged and is not dispatched again.
- Each dispatch uses the listeners that exist when the dispatch starts, and skips a listener
  that an earlier listener removed.
- A `change` gives the absolute, normalized path of the changed file as `str`. This is the form
  of path that `Hmr.reconcile` takes.

### Thread rule (Decision 4)

A provider thread never calls a listener. The provider gets a `WatchSink`, never the `Watcher`.
`FsService` makes one sink for each connection (one provider serving one watch), and closes it
before it calls the provider disposer: at a move and at the end of the watch. Each sink call
submits one step to `Scheduler.submit`. The step checks that the sink and the watch are still
open before it dispatches. An event that a provider reported before its connection ended, and
that is still in the queue, is dropped. This is the enforcement point: no provider code path
reaches a listener, so an event after the inverse ran cannot be represented.

### Watchdog provider (Decisions 3, 10, 11, 13)

`pycordis/fs/watchdog.py` is a public module, and the only module that imports `watchdog`.
`pycordis` and `pycordis.fs` do not import it. Without the extra, `import pycordis.fs.watchdog`
raises `ImportError` that names `pip install 'pycordis2[watchdog]'`, chained to the original
error.

- **Threads**: each provider has one `watchdog` `Observer`, and one worker thread named
  `pycordis-fs-watchdog` that schedules and unschedules its watches. The owner thread never
  schedules (a schedule walks directories) and never joins. The worker reports `ready` after
  the schedules of a watch return. The disposer returns a `Deferred` that the worker resolves
  after the unschedules. After the last watch, the worker stops the observer, joins it, and
  exits before it resolves that `Deferred`. The provider starts no other thread of its own: the
  `watchdog` emitter threads and the worker are all of them.
- **Schedule strategy** (Decision 13): a directory that the filter excludes gets no OS watch.
  - An observer that watches a tree with one OS handle (`FSEventsObserver` on macOS,
    `WindowsApiObserver` on Windows) gets one recursive schedule for each watched directory,
    and the filter applies to its events.
  - Every other observer (inotify on Linux; kqueue and polling, which `watchdog` selects as
    fallbacks) gets one non-recursive schedule for the watched directory and one for each kept
    directory below it. The worker finds them with a walk that does not enter an excluded
    directory. On a directory event below the watched directory, the worker schedules a new or
    moved-in kept directory and its kept subdirectories, and unschedules a deleted or
    moved-out directory and its subdirectories. After it schedules a new directory, it
    reports nothing for the files that the directory already holds, as upstream reports no
    added file.
  - The provider selects the strategy by the observer class that `watchdog` selects, not by
    `sys.platform`.
- **Events** (Decisions 10, 16, 18, 19): a `FileModifiedEvent` or a `FileDeletedEvent` of a file
  that the watch holds, and each side of a `FileMovedEvent` that the watch holds, report the
  path of that file (Decision 18). A directory event reports nothing, and a created or closed
  file event, and a `watchdog` synthetic event, report nothing. A burst of events for one path
  gives one `change` in one coalescing window, and the window of one path does not hold back
  another path. The worker thread coalesces the reports and holds their due times in one
  place, so the provider starts no thread for a report.
- **Watched file**: a watched path that is not a directory, also a missing path, is watched
  through its directory, with no recursion, and only events of that path are kept. This keeps
  the watch through a replacement by rename (`keeps watching a file replaced through renames`).
- **Filter**: for a watched directory, an event is kept when each directory between the watched
  directory and the file passes the filter as a directory, and the file passes as a file. The
  predicate of `compile_filter` gives this test for every filter, a callable included
  (Decision 17), so the provider asks it once for each event. The recursive strategy needs this
  test; the per-directory strategy gets the same result because it does not watch an excluded
  directory. The filter is never applied to the watched
  directory or to a watched file. A symbolic link to a directory counts as a directory, and the
  walk does not enter a directory that it already visited (same `st_dev` and `st_ino`).
- **Errors**: an exception of `schedule` goes to `sink.error`, also for a directory that the
  worker schedules after a directory event. An emitter failure that `watchdog` does not report
  cannot reach `error`; the docstring states this.
- **Mount**: `WatchdogProvider` is a `BaseProvider`. `WatchdogConfig.mount=None` mounts it at
  `os.path.abspath(os.sep)`, the root of the drive of the working directory.
- **Packaging**: `[project.optional-dependencies] watchdog = ["watchdog>=7.0.0"]`, and the
  `dev` group installs it too, so the suite runs the provider tests. Increment 3 builds the
  recursive strategy, which needs one inotify file descriptor per provider, so it does not
  reach the `max_user_instances` limit. When increment 4 adds the per-directory strategy,
  check the descriptor sharing of the oldest release that still supports Python 3.12 on a
  Linux run, and raise the bound if one emitter needs one instance. The bound is the release
  the development environment resolves (7.0.0 at authoring, 7.1.x current).

### Hmr watch (Decisions 5, 7)

- `HmrConfig.watch = WatchConfig(enabled=False, files=(".", "!**/.*", "!**/__pycache__"),
  debounce=0.1)`. `WatchConfig` is a frozen dataclass. `debounce` is in seconds.
- When `enabled` is set and `files` is not empty, `Hmr` runs `ctx.inject(["fs", "timer"], ...)`.
  The watch starts when both services exist, and ends with them. `pycordis.hmr` imports
  `pycordis.fs` only for type checking. The host mounts a provider, for example
  `WatchdogProvider`.
- There is one watch for each scope directory, with `filter=files`. The scope directories are
  the ones that the default graph uses: `HmrConfig.scope`, or the working directory at the start
  of the service.
- A `change` adds the path to the stash and restarts a `ctx["debounce"]` call. A flush calls
  `reconcile` with a function that returns the retained paths and the stashed paths
  (`reconcile` takes a function, not paths). Flushes run one after another, including the
  handling of their results.
- A changed path is retained for the next batch when the file of an `Abort` module is that path
  or is below it. The modules of an `Abort` are restored, so they are in `sys.modules`. When
  `reconcile` rejects, the error is logged as a warning and every path of the batch is retained.
- Skipped changes are logged as one warning, with one line for each module and its
  `SkipReason`.

## Decisions

The maintainer accepted Decisions 1–19. Decisions 14–19 come from
the review of pull request #27.

1. **Scope: watch only.** Port `mount`, `resolve`, `watch`, `FsError`, and `BaseProvider`.
   Record the file operations (`read`, `write`, `access`, `rename`, `remove`, `FileRef`) as the
   omission `fs-files`: "Python has `pathlib` and `open`; no host has asked for them". They can
   be added later without a breaking change.
2. **Locations are paths, not URLs.** A location is an absolute `str | os.PathLike[str]`, and a
   mount prefix is an absolute directory. There are no scheme mounts. A relative path raises
   `FsError("InvalidPath")`. Comparisons use `os.path.normcase`, so paths that differ in case
   match on Windows. This is the adaptation `fs-paths`. Ledger rules:
   - An upstream case that needs `ctx.baseUrl`, a scheme mount, a URL form, or a drive-relative
     URL is `not-applicable`, with a note. `rejects a relative reference without
     \`ctx.baseUrl\`` is `ported`: pycordis also raises `InvalidPath`.
   - An error text that names `ctx.baseUrl` or a URL form gets pycordis text. Its message item
     is `adapted` with `fs-paths` (the status that an adaptation row takes; see
     `hmr/message:another HMR instance is active in this thread`).
3. **Provider: `watchdog` as an optional extra.** pycordis has no polling code. The provider
   `WatchdogProvider` uses the native events of the operating system through `watchdog`,
   installed with `pycordis2[watchdog]`. Critical Rule 2 permits this extra: only
   `pycordis.fs.watchdog` imports the package. A host without the extra writes its own provider
   on `FsProvider` and `WatchSink`. This is the adaptation `fs-watchdog`.
4. **Owner-thread delivery through `WatchSink`.** The `improvement` row `fs-owner-thread`
   keeps `EFF-REVERT`: after the watch effect reverts, no listener runs, also for an event that
   a provider thread queued before the revert. The ledger items `fs/src/watcher.ts:Watcher.emit`
   and `fs/src/index.ts:FsProvider` are `diverged` with this row. A `divergence` test proves it
   with a provider thread and `FramePumpScheduler`.
5. **Hmr debounce through the timer service.** The watch fiber injects `timer`, and tests
   drive the debounce with `ManualClock`. The `hmr-watch` row changes from `omission` to
   `adaptation`.
6. **No `debounce` option of `watch`.** Batching belongs to the consumer, and
   `ctx["debounce"]` gives it. The user guide shows a host batch in about 10 lines.
7. **Hmr watch roots.** One watch for each scope directory, and no `base` field. Upstream
   `base` cases that resolve URLs, drive letters, or `ctx.baseUrl` are `not-applicable`. The
   "defaults to the working directory" and "watches `files` in `base`" cases are ported against
   `scope`.
8. **Glob filter.** `compile_filter` translates `*`, `**`, `?`, `[...]`, `[!...]`, and `\`
   escapes to `re`, as picomatch does with `posix: true`. Brace and extglob syntax are not
   supported, and no upstream case uses them; the `fs-watchdog` row records this.
   `compile_filter` is in the standard-library part of `pycordis.fs`, so a host provider
   applies the same rules.
9. **Release level: patch.** The change adds a public module and an optional extra, and
   `HmrConfig.watch` has a default that keeps the current behavior. Nothing breaks, so the
   Versioning rule asks for a patch increment. The unreleased public graph helpers of
   `pycordis.hmr` are also a patch change. The maintainer decided that this pull request
   increments the patch version, so the release branch is `release/<next patch>`.
10. **Modified, replaced, and deleted files.** A `change` is a modification of a file, a file
    replaced through a rename, or a deleted file. An added file is not a change: its first write
    is a modification. Linux and Windows report a move out of the watched tree as a deletion, so
    this rule gives one result on every platform. `Hmr` keeps no retry for a module whose file is
    gone. The maintainer changed this decision from "modified files only" during the CI
    remediation of increment 7.
11. **`WatchdogProvider` is a provider plugin.** It subclasses `BaseProvider`, and its default
    mount is the root of the drive of the working directory. A host on Windows mounts another
    drive with a second instance.
12. **A provider without `watch`.** `watch` is an optional method of a provider object.
    `FsService` reads it with `getattr(provider, "watch", None)` (Critical Rule 5 permits this
    for a user-supplied object) and raises or dispatches `FsError("NotSupported")`. The two
    upstream `NotSupported` watch cases are `ported`.
13. **No OS watch below an excluded directory.** On Linux, inotify needs one OS watch for each
    directory, and a recursive `watchdog` schedule calls `os.walk` and watches every directory,
    also `.venv`; its public API has no hook to skip one. So on an observer that needs one OS
    watch for each directory, the provider makes one non-recursive schedule for each kept
    directory and follows directory events itself. It uses only the public `watchdog` API. The
    cost is one `watchdog` emitter thread for each kept directory; the emitters share one inotify
    file descriptor. macOS and Windows watch a tree with one OS handle, so there an excluded
    directory costs no OS resource, and one recursive schedule is kept.
14. **A provider plugin mounts after its constructor.** `BaseProvider` mounts in `cordis_init`,
    which the fiber calls when the subclass constructor has returned. A mount moves the live
    watches to the new provider at once, so a provider has to be complete before the mount: a
    mount in `__init__` runs `watch` on an object whose subclass has not set its state yet. A
    subclass that defines `cordis_init` calls `super().cordis_init()`; the docstring says so.
    The invariant holds for every subclass, not only for `WatchdogProvider`.
15. **`watch` returns a disposer.** The result of `FsProvider.watch` is a callable, as upstream
    requires, and `None` is not valid. `FsService._connect` checks the result before it records
    the connection. When the result is not callable, it closes the sink, so no event of that
    provider reaches a listener, and raises `TypeError`. A provider that has nothing to release
    returns a function that does nothing. `watch` itself stays optional (Decision 12). The
    error text is pycordis text: upstream has no check.
16. **A move reports each side that the watch holds.** A moved event reports its source path
    when the watch keeps it, and its destination path when the watch keeps it. An atomic save
    through a temporary file then reports the target file, and a file that moves out of the
    watched tree on macOS reports its old path, as a deletion does on Linux and Windows.
17. **A filter keeps a path only if it keeps each directory above it.** `compile_filter` tests
    the ancestors of an entry for every rule, also for the negated rules at the end of the
    list, and wraps a callable filter in the same ancestor test, so every provider gets one
    result on every platform. Upstream skips these tests, which is safe there only because `chokidar` does not enter
    a directory that the predicate rejects, so no caller asks about a path below it. A
    provider whose observer reports a whole tree asks about each path. The result is the same
    as upstream for every path that `chokidar` can ask about. Evidence: the `fs-watchdog` row
    and a parametrized test of `compile_filter`.
18. **A `change` names the changed file.** A watch of a directory reports the path of the
    changed file below it, as upstream does and as the "Watch semantics" section says. A watch
    of a file reports that file. The path keeps the form of the watch path: a watch path that
    goes through a symbolic link reports paths through the same link, so `Watcher.path` and the
    reports share one namespace, and `Hmr` finds the module by `module.__file__`. A change in
    the target of a symbolic link to a directory inside the tree reports its path through that
    link; the walk visits a target once, so there is one such path. A provider
    coalesces by reported path: one change of one path gives one report. The report of the
    watched path for any entry below it (the rule of increment 3) is a defect of the first
    implementation; no decision made it.
19. **A directory event is not a change.** An event of a directory never reports a change. A
    created, deleted, or moved directory changes which directories the watch covers, which the
    provider follows for its schedules (Decision 13), but it is not a change of a file. The
    files below a new directory report on their own first write. This is the result of
    `chokidar`, which sends no `change` for a directory.

## File Structure

```
src/pycordis/fs/
├── __init__.py           # CREATE: public exports, module docstring (no watchdog import)
├── _service.py           # CREATE: FsService, BaseProvider, ProviderConfig, mounts, reroute
├── _watcher.py           # CREATE: Watcher, WatchSink, WatchOptions, WatchFilter
├── _filter.py            # CREATE: compile_filter
├── _errors.py            # CREATE: FsError, codes
└── watchdog.py           # CREATE: WatchdogProvider, WatchdogConfig (the extra)
src/pycordis/hmr/
├── __init__.py           # MODIFY: export WatchConfig
└── _service.py           # MODIFY: WatchConfig, HmrConfig.watch, the watch fiber
tests/
├── fs_fakes.py           # CREATE: fake provider (upstream fakeProvider) and fake fs (FakeFs)
├── test_fs.py            # CREATE: fs/index.spec.ts cases; compile_filter rules
├── test_fs_node_watch.py # CREATE: fs-node/watch.spec.ts cases
├── test_fs_threading.py  # CREATE: provider thread delivery, the watchdog threads
└── test_hmr_watch.py     # CREATE: hmr/watch.spec.ts cases
pyproject.toml            # MODIFY: optional dependency watchdog; dev group adds watchdog
conformance/ledger.toml   # MODIFY: 198 pending fs and fs-node entries; hmr watch entries
docs/
├── user_guide.md         # MODIFY: "Watch files"; "Reload modules" watch config
├── getting_started.md    # MODIFY: install with the extra
├── architecture.md       # MODIFY: module map, divergence rows
└── developer_guide.md    # MODIFY: public module list
README.md                 # MODIFY: feature list; "no dependencies" statements name the extra
zensical.toml             # MODIFY: generated API nav (scripts/gen_ref_pages.py)
.github/copilot-instructions.md  # MODIFY: public module list (Critical Rule 4)
```

`docs/api/fs.md` and `docs/api/fs/watchdog.md` are generated by `scripts/gen_ref_pages.py` and
are not committed. The hand-written `docs/api/index.md` lists only core modules and does not
change.

## Implementation References

- **This repository**:
  - `TimerService` and `Scheduled` (`timer.py`): a service whose handles are effects with a
    label, the caller fiber through `real_context`, and `ctx["debounce"]`.
  - `ThreadingClock` (`timer.py`): a named daemon worker that hands work to `Scheduler.submit`.
    Its test checks `threading.enumerate()` for the thread name.
  - `ImmediateScheduler.serve(until, timeout)` (`scheduler.py`): run the steps that other
    threads submit until a condition holds, with a deadline.
  - `Deferred` (`deferred.py`): completion from any thread; `Deferred.from_future` for an async
    provider disposer.
  - `owner_thread` and `Hmr.reconcile` (`hmr/_service.py`): the owner-thread assertion.
  - `Context.inject` (`context.py`): the optional watch fiber of `Hmr`.
  - `match_roots` (`hmr/_modules.py`) and `module_file` (`hmr/_graph.py`): map `Abort.modules`
    to files for the retry.
  - `tests/hmr_fixtures.py`: plugin modules under `tmp_path`. `tests/loader_fakes.py`: the
    pattern of a fakes module.
- **Upstream** (tracked revision):
  - `fs/src/index.ts`: `Fs.mount`, `_match`, `_route`, `_connect`, `_disconnect`, `_reroute`,
    `watch`, `resolve`, `BaseFs`.
  - `fs/src/watcher.ts`: `Watcher.on`, `emit`, `_dispatch`, `_call`, `_error`.
  - `fs-node/src/watcher.ts`: `toPredicate`, `watchPath` (the file-through-directory rule, the
    filter that is never applied to the root, and the `change` event only).
  - `hmr/src/index.ts`: `Hmr._watch`, `Hmr.Config`.
  - Tests: `fs/tests/index.spec.ts`, `fs-node/tests/watch.spec.ts` (its `touch` helper writes
    until the change is seen), `fs-node/tests/file.spec.ts` (file operations),
    `hmr/tests/watch.spec.ts`.

## Key Constraints

- `src/` imports only the standard library, except `pycordis/fs/watchdog.py`, and never
  `asyncio` (Critical Rules 2, 3). `import pycordis` and `import pycordis.fs` work without the
  extra.
- No provider code path calls a listener. Every dispatch runs in a scheduler step on the owner
  thread.
- The owner thread never blocks on a provider: no `schedule`, no scan, and no `join` there.
- A directory that the filter excludes gets no OS watch on an observer that needs one OS watch
  for each directory.
- `Watcher`, `FsService` mounts, and `BaseProvider` mounts are effects. Their inverses end
  provider watches and threads. The disposal of a root leaves no thread of `WatchdogProvider`
  running.
- Keep the upstream error texts: `a provider is already mounted at {}`, the `NoProvider` and
  `NotSupported` texts, and `filter entry {} leads outside the watched directory`
  (`TypeError`). Change only texts that name a URL or `ctx.baseUrl` (Decision 2).
- `Hmr` without `watch.enabled` behaves exactly as it does today. The existing
  `tests/test_hmr_*.py` tests pass with no change.

## Integration

- `pycordis.fs` and `pycordis.fs.watchdog` are new public modules. `import pycordis` imports
  neither, the same as `pycordis.timer` and `pycordis.hmr`. Exports of `pycordis.fs`:
  `FsService`, `FsProvider`, `BaseProvider`, `ProviderConfig`, `Watcher`, `WatchSink`,
  `WatchOptions`, `WatchFilter`, `compile_filter`, `FsError`. Exports of
  `pycordis.fs.watchdog`: `WatchdogProvider`, `WatchdogConfig`.
- `pycordis.hmr` exports `WatchConfig`.
- Add both modules to the public module list in `.github/copilot-instructions.md` (Critical
  Rule 4 and Versioning) and in the Release section of `docs/developer_guide.md`.
- Branch: `feature/file-watch` from `develop`, merged through a pull request (large change).
- Release: see Decision 9.

## Testing

- ✅ `test_fs.py`: every `fs/index.spec.ts` case in the mount, resolve, and watch scope, with
  the fake provider. Scheme, `ctx.baseUrl`, and "another copy of the package" cases are
  `not-applicable`. The `operations` and `file` cases are `diverged` with `fs-files`, as the
  `hmr-watch` omission entries were. One parametrized test of `compile_filter` covers the
  translation of each glob construct, with no upstream marker.
- ✅ `test_fs_node_watch.py`: the path, filter, listener, and symbolic-link cases on
  `WatchdogProvider` with real file changes, under the strategy of the platform. Filter cases
  are one parametrized test. The error cases test rules that `Watcher` owns, so they report
  through the sink of the fake provider; one more `WatchdogProvider` test reports an error of
  `schedule` through `error`. The URL-form and Windows cases are `not-applicable` or ported as
  path cases under `fs-paths`. Every `fs-node/file.spec.ts` case and the file operations of
  `fs-node/src` are `diverged` with `fs-files`. A test that one platform cannot run uses
  `skipif` with a platform condition, which the conformance check still counts as running.
- ✅ Directory changes, on every platform: a file in a kept directory that is created after the
  watch started reports its next modification, and so does a file in a kept directory that is
  moved in; a file in a deleted or moved-out directory reports nothing. On Linux only
  (`skipif`), a test counts the `inotify wd:` lines of `/proc/self/fdinfo/<fd>` and shows that
  an excluded subtree adds no watch and that a deleted directory removes its watch.
- ✅ The tests that wait for an OS event use `ImmediateScheduler.serve(until, timeout)`, never
  `time.sleep`. As the upstream `touch` helper does, a test writes the file again until the
  change arrives, and changes its size each time. A check that an event does not arrive waits
  for a bounded time through `serve`. These tests carry `@pytest.mark.slow`.
- ✅ Dispatch-order cases that check "not yet called" (`calls a ready listener added after the
  initial scan asynchronously`) use `FramePumpScheduler`: `ImmediateScheduler` runs a submitted
  step before the outermost call returns.
- ✅ The extra: a subprocess test shows that `import pycordis` and `import pycordis.fs` do not
  put `watchdog` in `sys.modules`. A test with `sys.modules["watchdog"] = None` (through
  `monkeypatch`) shows that `import pycordis.fs.watchdog` raises `ImportError` that names the
  extra.
- ✅ `test_fs_threading.py`: a provider thread reports through `WatchSink`, and listeners run
  only in owner steps. An event queued before `dispose`, and an event of the old provider
  queued before a move, are dropped (`divergence("fs-owner-thread")`, `contract("EFF-REVERT")`).
  After the disposer `Deferred` of the last watch resolves, `threading.enumerate()` has no
  `pycordis-fs-watchdog` thread and no thread that the test did not start before the watch.
  Every join has a timeout.
- ✅ `test_hmr_watch.py`: the batch of one debounce window, the retry after an abort or a
  rejection, a batch queued behind a failed one, a host-module change, empty `files`, the
  scope roots, and "reloads a component when its file changes on disk" (with
  `WatchdogProvider` and `ManualClock`, marked slow). The other tests use the fake `fs` of
  `fs_fakes.py` and `ManualClock`. The Node manifest and package-shadowing cases are
  `not-applicable`.
- ✅ The ledger has no `pending` entry for `fs` or `fs-node`. Each `hmr/watch.spec.ts` case and
  `hmr/src/index.ts:Hmr._watch` changes from `diverged` (`hmr-watch` omission) to `ported`,
  `adapted`, or `not-applicable`, and the notes of the `hmr/tests/watch.spec.ts` helpers name
  `tests/fs_fakes.py`. Each entry has a hash.
- ✅ The `python` blocks of `docs/user_guide.md` run in one namespace under
  `tests/test_doc_examples.py`. They dispose their root, start no thread that outlives the
  block, and dispose any `Hmr` (one instance is active in each process).
- ✅ `uv run pytest`, `uv run ruff check .`, and `uv run ruff format --check .` are clean. An
  increment that changes `docs/user_guide.md` runs the full suite. The close-out run has no
  unmarked slow tests, and the fast suite (`-m "not slow"`) stays under 30 seconds.
  `uv run python scripts/gen_ref_pages.py` and `uv run zensical build --strict` report no
  issues; add `watchdog` to the `docs` group only if the API build must import it.
- ⏳ Review remediation (increments 8–13). Each regression case fails against the code before its
  fix; revert the fix and run the case to confirm it:
  - `compile_filter` keeps no path below a rejected directory, for a trailing negation and a
    callable filter too; a property case over several filters and paths, and the cases of the
    default `Hmr` filter
  - A provider that sets its state after `super().__init__()` is complete when the mount moves a
    watch to it; a `watch` that returns `None` or a non-callable value raises `TypeError` and
    leaves no open sink; a `WatchdogProvider` that is remounted while a watch exists serves it
  - A change names the changed file, through a symbolic link too (the watch path, and a link
    inside the tree); a directory event, and the
    creation or deletion of a file that the filter does not keep, report nothing; each kept side
    of a move reports
  - `Hmr` with the real provider and two components in one scope: one edit restarts one
    component in one transaction, and the `__pycache__` write that the reload causes starts none
  - `FakeFs` applies the filter and reports file paths, the rule of the real provider
  - During a burst of reports, the provider runs no thread other than its worker and the
    emitters

## Documentation

- **Docstrings**: every public name of `pycordis.fs` and `pycordis.fs.watchdog`, with an
  `Examples:` block that was run once to confirm its output. `WatchSink` states the thread
  rule. `WatchdogProvider` states the extra, its threads (one emitter thread for each kept
  directory on Linux), the two schedule strategies, and the errors that cannot reach
  `error`. `HmrConfig` and `WatchConfig` document `watch`.
- **User guide**: a new section "Watch files" covers mount, watch, listeners, the thread rule,
  a host batch with `ctx["debounce"]`, the `watchdog` extra, and how to write a provider.
  "Reload modules" changes "The host watches its own files" to describe `HmrConfig.watch`, and
  keeps the rule that the edges of a module are read when the module is first seen.
- **Getting started and README**: install with `pycordis2[watchdog]`; the "no dependencies"
  statements say that the base install has none and that one optional extra exists.
- **Architecture**:
  - Module map: `fs/src` maps to `src/pycordis/fs/`, and `fs-node/src` maps to
    `pycordis/fs/watchdog.py` and `_filter.py`.
  - Divergence rows: `fs-paths`, `fs-files`, `fs-watchdog`, `fs-watch-ready`,
    `fs-owner-thread`.
  - Change the `hmr-watch` row.
- **Review remediation**: the `FsProvider.watch`, `WatchSink.change`, and `BaseProvider`
  docstrings state the contract of Decisions 14, 15, 18, and 19; the "Watch files" section of the
  user guide states the reported path; the `fs-watchdog` and `hmr-watch` rows are corrected
  (increment 13); the public docstrings of `watchdog.py` say what a user needs, and `#` comments
  hold the scheduling details.
- **Nav**: `scripts/gen_ref_pages.py` adds the API pages and their nav entries.

## Dependencies

- **Required**: none. The inventory already covers `fs` and `fs-node` (198 `pending` entries).
- **Optional**: `watchdog`, through the extra `pycordis2[watchdog]`. Reason: native file events
  on Linux, macOS, and Windows, with no platform code in pycordis. The maintainer approved it in
  Critical Rule 2. The `dev` group also installs it.
- **Spec 2 of 2**: the [Hmr Import Thread](hmr_import_thread.md) spec changes
  `Hmr._apply`, and this spec does not touch it. The two specs can merge in either order. This
  spec goes first because the issue that asks for it has the higher priority. With
  `run_imports`, owner steps run during a transaction, so `change` events arrive while a flush
  runs; the serial flushes already cover this.

## Migration Strategy

### Increment 1: Service, watcher, and sink

**Goal**: `FsService` mounts providers, routes and reroutes watches, and delivers events through
one `WatchSink` for each connection on the owner thread

**Files**: `fs/__init__.py` (~30), `_service.py` (~220), `_watcher.py` (~180), `_errors.py`
(~50), `fs_fakes.py` (~50), `test_fs.py` (~350), `test_fs_threading.py` (~100), `ledger.toml`,
`user_guide.md` (~70)

**Validation**: `uv run pytest`, then in `uv run python`: mount a fake provider, watch a path,
report a change from a `threading.Thread`, and see that the listener runs only in
`FramePumpScheduler.pump()`

**Docs**: docstrings of the module, `FsService`, `Watcher`, `WatchSink`, `WatchOptions`,
`FsProvider`, `BaseProvider`, and `FsError`; "Watch files" (mount, watch, listeners, the thread
rule, a host batch); the `fs-paths`, `fs-files`, and `fs-owner-thread` rows

**Status**: ✅ Completed

### Increment 2: Glob filter

**Goal**: `compile_filter` gives the upstream keep rules for glob lists and callables

**Files**: `_filter.py` (~120), `test_fs.py` (~60)

**Validation**: `uv run pytest tests/test_fs.py`, then in `uv run python`: compile
`["lib", "src/**/*.ts", "!**/.*", "!src/log[!0-9].ts"]` and check the paths of the upstream
glob case, files and directories

**Docs**: the `compile_filter` docstring

**Status**: ✅ Completed

### Increment 3: Watchdog provider and the extra

**Goal**: `pip install 'pycordis2[watchdog]'` gives `WatchdogProvider` with the recursive
strategy on every observer, which passes the `fs-node/watch.spec.ts` cases and leaves no thread
after the last watch (on Linux it still watches excluded directories until Increment 4)

**Files**: `pyproject.toml` (~4), `fs/watchdog.py` (~150), `fs/_watcher.py` (~3, a comment),
`test_fs_node_watch.py` (~400), `test_fs_threading.py` (~60), `ledger.toml`, `user_guide.md` (~40), `getting_started.md` (~3),
`README.md` (~4)

**Validation**: `uv sync`, `uv run pytest`, then in `uv run python`: use `WatchdogProvider`
with `ImmediateScheduler`, watch a temporary directory with a filter, edit files, call
`scheduler.serve(until=..., timeout=5)`, see the filtered changes, dispose the root, and see
that `threading.enumerate()` has no `pycordis-fs-watchdog` thread

**Docs**: docstrings of `pycordis.fs.watchdog`, `WatchdogProvider`, and `WatchdogConfig`;
"Watch files" (the extra, how to write a provider); the install text of getting started and the
README; the `fs-watchdog` row

**Carried from increment 1**: a `#` comment on `WatchSink._closed` states why the unlocked flag
is safe: it changes only from false to true, and the owner-thread step checks the sink and the
watch again before it dispatches.

**Status**: ✅ Completed (checked on macOS; the Linux and Windows jobs of the feature branch run
the same code, because `watchdog` selects the observer, not this module)

### Increment 4: Skip excluded directories

**Goal**: on an observer that needs one OS watch for each directory, `WatchdogProvider` watches
only the kept directories, and follows directory creation, moves, and deletion

**Files**: `fs/watchdog.py` (~120), `test_fs_node_watch.py` (~120)

**Validation**: `uv run pytest tests/test_fs_node_watch.py tests/test_fs_threading.py`. The
tests put an observer that watches one directory per schedule in place of the observer of the
machine, so this strategy runs on macOS and Windows too. The Linux job of the feature branch
reads the inotify descriptor: in `uv run python`, watch a directory that holds an excluded
`.venv` with many subdirectories, and see that `/proc/self/fdinfo/<fd>` lists only the kept
directories. Create a kept directory with a file in it, then modify the file, and see a
`change` for it.

**Docs**: the `WatchdogProvider` docstring (the two strategies, the threads); the
`fs-watchdog` row

**Carried from increment 3**: the report window of a connection starts a `threading.Timer`
thread for each report. As the worker now handles directory events, let the worker own the
report timers (one thread for all connections), and keep the check that no thread remains after
the last watch. Keep this only if it makes the code smaller.

**Status**: ✅ Completed (checked on macOS, where an observer that watches one directory per
schedule stands in for the observer of `inotify` and of `kqueue`; the Linux job of the feature
branch reads the `inotify` descriptor)

### Increment 5: Hmr watch

**Goal**: `HmrConfig.watch` reloads the changes of one debounce window as a batch, and retries
the paths of an aborted unit

**Files**: `hmr/_service.py` (~90), `hmr/__init__.py` (~2), `test_hmr_watch.py` (~300),
`ledger.toml`, `user_guide.md` (~20)

**Validation**: `uv run pytest`, then in `uv run python`: start `Hmr` with the watch enabled,
the fake `fs` of `tests/fs_fakes.py`, and `ManualClock`. Edit a plugin file, report its change,
call `clock.advance(0.1)`, and see that the fiber runs the new code. Then repeat with
`WatchdogProvider` and `scheduler.serve`

**Docs**: `HmrConfig` and `WatchConfig` docstrings; the "Reload modules" section of the user
guide; the `hmr-watch` row

**Status**: ✅ Completed

### Increment 6: Cross-cutting docs and close-out

**Goal**: the architecture page, the public module lists, and the generated nav describe
`pycordis.fs` and `pycordis.fs.watchdog`; the full suite passes with no unmarked slow tests

**Files**: `architecture.md` (~5, module map), `developer_guide.md` (~2),
`copilot-instructions.md` (~2), `zensical.toml` (generated), `fs/_service.py` and
`fs/_watcher.py` (optional, see below)

**Validation**: `uv run python scripts/gen_ref_pages.py`, `uv run zensical build --strict`,
and read the rendered "Watch files" section and the two API pages

**Docs**: as listed, and a docstring review of `pycordis.fs` and `pycordis.fs.watchdog`

**Carried from increment 1** (optional, decide at close-out): `FsService` calls underscore
members of `Watcher` and `WatchSink` (`watcher._report`, `watcher._closed`,
`connection.sink._close()`). Decide whether to keep this access inside the package or to give
`Watcher` and `WatchSink` a package-internal interface. If the access stays, record it as
accepted. Public methods are the only entry for providers and hosts in both cases.

**Status**: ✅ Completed

### Increment 7: Cross-platform CI

**Goal**: the CI jobs on Linux, Windows, and macOS pass; paths keep the case that the caller gave

**Files**: `fs/_service.py` (~15), `test_fs.py` (~15), `test_fs_node_watch.py` (~60),
`test_hmr_watch.py` (~25), `GitVersion.yml` (~5), `architecture.md` (~2)

**Validation**: `uv run pytest`; then the CI jobs of the pull request on `ubuntu-latest`,
`windows-latest`, and `macos-latest`, which are the first runs of the `inotify` and Windows
observers

**Docs**: the `resolve` docstring; the `fs-paths` row

**Status**: ✅ Completed

### Increment 8: Filter ancestor rule

**Goal**: the predicate that `compile_filter` returns keeps a path only if it keeps each
directory above it, for a pattern sequence and for a callable filter (Decision 17)

**Invariant**: for every filter, `compile_filter(filter)(path, d)` is false when the same
predicate gives false for a directory above `path`. Two code paths broke it. The shortcut that
skips the ancestor test for a trailing negation held only because the upstream observer never
asks about a path below a rejected directory. A callable filter came back unchanged, so the rule
was the caller's. The observers of macOS and Windows give every event to the predicate, so the
owner of the rule (`compile_filter`) keeps it without help from its caller or its provider.

**Siblings**: `["**/*.py", "!build"]`; the default `Hmr` filter `[".", "!**/.*",
"!**/__pycache__"]`; `[".", "!.dbg"]`; `["**", "!.dbg"]`; a callable that rejects a directory and
keeps a file below it; any host provider that calls the public function. The ancestor test in
`compile_filter` is the enforcement point, so it covers all of them, and `WatchdogProvider._kept`
does not repeat it.

**Files**: `fs/_filter.py` (~±25: remove the loop that sets `upward` and the field `upward`;
wrap a callable in the ancestor test), `tests/test_fs.py` (~40), `tests/test_fs_node_watch.py`
(~20)

**Validation**: `uv run pytest tests/test_fs.py tests/test_fs_node_watch.py`; revert `_filter.py`
and confirm that the new cases fail. The Linux jobs use the per-directory strategy and never
reach this rule through a provider, so the `compile_filter` cases in `test_fs.py` are the ones
that run on every platform

**Docs**: the `compile_filter` docstring (a callable filter gets the ancestor test too; an
example with a trailing negation); the ledger entry of
`fs-node/src/watcher.ts:toPredicate`; the sentence of the `fs-watchdog` row for Decision 17

**Status**: ✅ Completed

### Increment 9: Provider contract

**Goal**: a provider is complete before the service calls it, and the service records a
connection only when it can end it (Decisions 14 and 15)

**Invariants**:

- The service can call `watch` on a provider as soon as the provider is mounted, so the mount is
  the last step of the load. `BaseProvider.__init__` mounted before a subclass set its state,
  and the mount moves live watches to the new provider at once
- A recorded connection has a callable disposer. `_connect` accepted `None` and `_disconnect`
  called the disposer without a check: two components held two rules for one value

**Siblings**: a `watch` that returns a non-callable value, and leaves its sink open, when the
reroute calls `_connect`; a provider that unloads and loads again at one mount; a provider
mounted below the mount that serves an existing watch. `WatchdogProvider.__init__` is the only
subclass in the repository that sets state after `super().__init__()`; the `Provider` of
`test_a_component_can_mount_itself_with_a_config` sets none

**Constraint**: `BaseProvider.cordis_init` returns `None`. The fiber reads its result as an
effect form, and the mount handle is callable, so a returned handle would be a second disposer of
the mount

**Files**: `fs/_service.py` (~30), `fs/watchdog.py` (~10), `tests/test_fs.py` (~40),
`tests/test_fs_node_watch.py` (~40)

**Validation**: `uv run pytest tests/test_fs.py tests/test_fs_node_watch.py tests/test_fs_threading.py`;
the mount cases fail against the old constructor with `AttributeError`, and the disposer cases
fail with `TypeError: 'NoneType' object is not callable`

**Docs**: the `FsProvider.watch`, `BaseProvider` (state that a subclass with its own
`cordis_init` calls `super().cordis_init()`, and return a real disposer in the example), and
`FsService.watch` docstrings; the "write a provider" part of the user guide

**Status**: ✅ Completed

### Increment 10: Strategy classes

**Goal**: one class for each schedule strategy in `watchdog.py`; behavior does not change

**Files**: `fs/watchdog.py` (~±150; most lines move), `tests/test_fs_node_watch.py` (~20)

**Plan**:

- Two strategy classes replace the flag `_directory_watch` in `_schedule_plan`,
  `_report_directory`, `_follow_directory`, `_watch`, and the `_Runner` constructor. Each class
  has the operations `plan` and `follow`, and the schedule options (`recursive`,
  `follow_symlink`)
- `_watches_one_directory` becomes the function that selects the strategy from the observer
  class, and keeps its error for an unknown observer. It takes the class, so the selection needs
  no running observer, and `test_an_observer_whose_watch_shape_pycordis_does_not_know_is_refused`
  keeps its assertions

**Validation**: `uv run pytest tests/test_fs_node_watch.py tests/test_fs_threading.py`, and no
existing assertion changes

**Docs**: `#` comments at each strategy class; no public docstring changes

**Status**: ✅ Completed

### Increment 11: Coalescing on the worker

**Goal**: the worker thread coalesces the reports, so the provider starts no thread for a report
window; behavior does not change

**Files**: `fs/watchdog.py` (~±150), `tests/test_fs_threading.py` (~25), `tests/test_fs_node_watch.py` (~60)

**Plan**:

- The handler puts a report request on the worker queue, and the worker waits with
  `Queue.get(timeout=...)` until the next report is due. A release removes the pending reports
  of its connection, and the worker stays alive while a connection is live, so no report is lost
  at the end. The key of a request is the connection in this increment, and increment 12
  changes it to the path
- `_report_timer` and `_report_due` go away; the due times are written from the worker thread
  only, so the unlocked write that the review found cannot occur
- The coalescing rule gets an injected clock, so a test controls it: the worker takes a monotonic
  clock function and a wait function (`Queue.get(timeout=...)` in production), and
  `WatchdogProvider` passes the real ones (the clock is a collaborator, as the Critical Rules
  require). No public name changes
- Tests of the coalescing rule use synthetic `watchdog` events and a fake clock, with no operating
  system and no `time.sleep`. They cover: events of one path inside one window give one report; an
  event after the window gives a second report; the window of one path does not hold back another
  path; a release removes the pending reports of its connection
- `test_several_reports_of_one_file_cause_one_change` stops counting real events: the
  `monkeypatch` of the window constant and the 1 s `settle` go away. It becomes a test that a real
  write reports the path at least once, so one real-system test of the presence of a report remains
  and no test depends on how fast two writes happen
- Review the tests of `test_fs_node_watch.py` that assert "no report" after `settle()`. Where the
  assertion tests a rule of the filter or of the event kind, move it to a synthetic-event test,
  which can prove an absence; where only the real system can show it, keep it and record that a
  late report is not detected

**Validation**: `uv run pytest tests/test_fs_node_watch.py tests/test_fs_threading.py`, and no
existing assertion changes, except the ones that the plan above moves; a new thread test counts
`threading.enumerate()` during a burst of reports and finds the worker and the emitters only. It
fails against the `Timer` code; the coalescing tests run with no sleep and pass on a loaded machine

**Docs**: the module and class docstrings of `watchdog.py` (should-fix 5): keep what a user
needs (the reported paths, the threads, the platform limits), and move the scheduling details to
`#` comments at the code they describe; read each docstring as a new user would, and shorten any
sentence that needs a second reading

**Status**: ✅ Completed

### Increment 12: Report rules

**Goal**: a `change` names the changed file, a directory event reports nothing, and each kept
side of a move reports (Decisions 16, 18, and 19)

**Invariants**:

- A `change` is a change of a file that the watch holds, and its path is the path of that file
  in the namespace of the watch path. `Hmr` finds a module by its file, so a report of a
  directory cannot select the module that changed. The provider kept the path of the connection
  as the subject of every event, and discarded the information that its consumer needs
- A report has no other source than a modified, deleted, or moved file event that the filter
  keeps. The handler treated a `modified` event of a directory as a change of that directory,
  and an observer sends one each time an entry is created or deleted in it
- The tests of `Hmr` and the real provider keep one contract for `change`. `FakeFs` reported the
  path it was given and applied no filter, so it kept a rule that the real provider did not

**Siblings**: a watch of a file (its path is the report); a watch path through a symbolic link;
a symbolic link to a directory inside the tree, on the per-directory strategy (the report goes
through the link, Decision 18); a rename that replaces a file (each side that the filter keeps
reports); the creation and the deletion of a file that the filter does not keep, under
`**/*.py`; a new `__pycache__` directory; the `.pyc` write that a reload causes

**Files**: `fs/watchdog.py` (~80), `tests/fs_fakes.py` (~30), `tests/test_fs_node_watch.py`
(~120: the assertions of `{os.fspath(watched)}` become file paths), `tests/test_hmr_watch.py`
(~60), `conformance/ledger.toml` (~10)

**Changes to tests that assert the old rule**:

- `test_a_change_of_a_directory_entry_reports_the_directory` becomes a test that reports the
  changed file. Its ledger entry changes from `diverged` to `ported` and loses the divergence ID
  in this increment, and so does each other entry whose test now gives the upstream result
- `test_a_directory_made_after_the_schedule_joins_the_watch_when_the_filter_keeps_it` and
  `test_a_deleted_directory_comes_off_the_observer` assert that the new directory reports
  nothing, that its schedule exists, and that a write inside it reports its own file
- `test_a_symlink_inside_the_tree_schedules_its_target_once` also asserts that a write in the
  target reports its path through the link (Linux `skipif`, as the test has now)
- `FakeFs.change(path)` reports to a watch only when the watch holds the path and
  `compile_filter(watch.options.filter)` keeps it, and its docstring states the rule that
  `FsProvider.watch` states

**Validation**: `uv run pytest`; the new `Hmr` test uses `WatchdogProvider` and two components in
one scope, edits one file, and asserts one transaction and no restart of the other component
(slow mark); run the new cases of increments 8–12 on macOS now and on Windows through CI, because
the Linux jobs use the per-directory strategy

**Docs**: the `FsProvider.watch` and `WatchSink.change` docstrings (the rule for `change`, for a
directory event, and for a move); the `WatchdogProvider` and `_Dispatch` docstrings; the
"Watch files" section of the user guide, which says that the report names the directory and has
to say that it names the changed file; the `fs-watchdog` row (its list of tests too); the ledger
entries that name it

**Status**: ✅ Completed (checked on macOS with the native observer and with the polling observer
that stands in for the per-directory strategy; the Linux and Windows jobs of the feature branch run
the rest)

### Increment 13: Hmr scope, records, and close-out

**Goal**: a relative scope entry works, the divergence records are correct, the spec is short,
and the pull request has a reply

**Files**: `hmr/_service.py` (~10), `tests/test_hmr_watch.py` (~20), `docs/architecture.md` (~10),
`conformance/ledger.toml` (~10), the tests that carry markers (~20), this spec

**Plan**:

- `Hmr.__init__` makes each scope entry absolute once, so `_scope`, the graph, and the watch
  share one form of path (should-fix 3). A relative entry is relative to the working directory at
  the start of the service, as the empty-scope default is. The `HmrConfig.scope` docstring says
  so
- The `fs-watchdog` row says that upstream serves a watch through `chokidar` in `watchPath`, and
  drops the sentences about the parent directory and the Node `fs.watch`. The `hmr-watch` row
  drops `DEFAULT_WATCH_FILES`, a name that no code defines, and names the default `files`: dot
  entries and `__pycache__` (should-fix 4)
- Each test that asserts a pycordis result in place of an upstream result carries
  `@pytest.mark.divergence("fs-watchdog")`, and each ledger entry that is `diverged` with
  `fs-watchdog` has such a test. No test carries the marker today; the 19 ledger entries that
  name the row are the list to check
- The main body of this spec shrinks to about half its length (should-fix 7): the `Changed`,
  `Tests`, `Deviations`, and `Manual validation` lists of increments 1–7 and the CI records move
  to Appendix C, and the increments keep their goal, files, validation, docs, and status
- The reply to the reviewer is drafted in the chat for the maintainer, not in a repository file,
  and is not posted: the findings that are fixed with the increment of each, the answers to the
  three questions (the changed file; a directory event is not a change; `hmr_import_thread.md`
  stays as a draft that waits for this merge), and the macOS and Windows checks that ran

**Validation**: `uv run pytest` (no unmarked slow tests), `uv run ruff check .`,
`uv run ruff format --check .`, `uv run python scripts/gen_ref_pages.py`, and
`uv run zensical build --strict`; the CI jobs of the pull request pass on Linux, Windows, and
macOS; then the spec moves to `completed/`

**Docs**: the `HmrConfig.scope` docstring; the two rows; the ledger notes; the nav, through
`gen_ref_pages.py`

**Status**: ✅ Completed, except the CI jobs of the pull request and the reply to the reviewer (the
maintainer runs the first; the reply is in the chat)

**Changed**:

- `src/pycordis/hmr/_service.py` — `Hmr.__init__` makes each scope entry absolute once, so the graph, `_scope`, and the
  watch share one path; the `HmrConfig.scope` docstring states that a relative entry is relative to the working
  directory at the start of the service
- `tests/test_hmr_watch.py` — `test_a_relative_scope_entry_is_relative_to_the_working_directory_at_the_start`, parametrized on the spelling of the entry
- `docs/architecture.md` — the `fs-watchdog` row says that upstream serves a watch through `chokidar` in `watchPath` and
  drops the sentences about the parent directory and the Node `fs.watch`; the `hmr-watch` row names the default `files`
  (dot entries and `__pycache__`), drops `DEFAULT_WATCH_FILES`, and states the rule for a relative scope entry
- `docs/build_specs/file_watch.md` — the records of increments 1–12 (`Changed`, `Tests`, `Deviations`, `Manual
  validation`, and the CI findings of increment 7) are in Appendix C; the main body is 60 KB, was 110 KB

**Tests**:

- `uv run pytest`: 2000 passed (was 1997); `ruff check .` and `ruff format --check .` are clean; no unmarked slow tests
- `tests/test_hmr_watch.py`: 18 passed; the new test has three cases (`plugins`, `./plugins`, `plugins/../plugins`) and fails against the code before the change
- `uv run python scripts/gen_ref_pages.py` and `uv run zensical build --strict`: no issues

**Deviations**:

- No test carries `divergence("fs-watchdog")`, and none is added: `fs-watchdog` is an `adaptation` row, and each of its 16
  ledger entries is `adapted`, not `diverged`. The evidence of an adapted entry is its running `upstream` test, which
  the conformance suite checks; the `divergence` marker is the evidence of an `improvement` or a `correction`. The
  plan said 19 entries and `diverged`; the ledger has 16, all `adapted`
- `conformance/ledger.toml` has no change, because of the previous item and because no note names `DEFAULT_WATCH_FILES`
- Appendix C holds the records of increments 8–12 too: the records of 1–7 alone left the main body at 77 KB, and the
  goal is about half of 110 KB
- The `chokidar` statement of the `fs-watchdog` row follows the plan, Decision 17, and Appendix B; no upstream clone was
  available to check it again

## Code Standards

The instruction files in `.github/instructions/`:

- Python Coding Standards: the reroute logic lives only in `FsService`, the thread rule only in
  `WatchSink`, and the `watchdog` import only in `pycordis/fs/watchdog.py`.
- Docstrings & Markdown Style: public docstrings with examples, admonitions, and the
  present-tense rule.
- Testing Standards: deterministic scheduling where no OS event is involved, threads only in
  thread tests, parametrized filter cases, public surface only, and slow-test marks.
- Upstream Porting: ledger entries in the same increment as the code, test file names for a
  package other than core, and divergence rows.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.

## Appendix A: Issue Claims Checked

These claims were compared with upstream at the tracked revision:

| Claim in #24 | Finding |
|---|---|
| Watching is part of `std:fs` (`@cordisjs/fs`) | Yes. The package is `fs`, the service name is `fs`, and the Node provider is the separate package `fs-node`. |
| `watch(location, { filter })` returns a `Watcher`; the end is an effect | Yes (`Fs.watch`, `Watcher` constructor). |
| Events `change(url)`, `ready()`, `error(error)`; with no listener, an error is logged as a warning | Yes (`WatchEvents`, `Watcher._error`). `change` is a modification only: `watchPath` forwards the chokidar `change` event, not `add` or `unlink`. |
| `filter` is a list of globs or a callable `(path, isDirectory)` | Yes (`WatchFilter`). |
| Providers mounted at prefixes (`node`, `memory`); a watch moves when the mounts change | Moving is correct (`_reroute`). There is **no** `memory` provider. Tests use a fake provider. |
| A conformance suite tests each provider | **Not present** at the tracked revision. |
| `Hmr` `watch` config with `enabled`, `files`, `debounce`, and retry of aborted paths | Yes (`Hmr._watch`, `Hmr.Config`). The default `files` excludes `**/node_modules`, and `debounce` is in milliseconds. |

## Appendix B: Divergences

These rows go to `docs/architecture.md` in the increment named in
[Migration Strategy](#migration-strategy).

| ID | Kind | Upstream | pycordis | Contract | Reason and evidence |
|---|---|---|---|---|---|
| `fs-paths` | adaptation | Locations are URLs, resolved against `ctx.baseUrl`; mounts at schemes or URL prefixes; `NodeFs` mounts at `file:` | Locations are absolute paths; mounts at directories; a relative path raises `InvalidPath`; `WatchdogProvider` mounts at the root of the drive of the working directory | — | Python hosts and `Hmr.reconcile` use paths, and pycordis has no base URL. The routing, move, and resume cases pass |
| `fs-files` | omission | `read`, `write`, `access`, `rename`, `remove`, `FileRef` | Not ported | — | Python has `pathlib` and `open`, and no host has asked for them |
| `fs-watchdog` | adaptation | Node provider on chokidar and picomatch, in the package `fs-node` | `WatchdogProvider` on `watchdog`, in the optional extra `pycordis2[watchdog]`; it reports modified files and files replaced through a rename; no OS watch below an excluded directory; `compile_filter` without braces or extglob | — | No required runtime dependencies. The path, filter, listener, error, and link cases pass |
| `fs-owner-thread` | improvement | A provider calls `watcher.emit` on any call stack | A provider reports through the `WatchSink` of its connection; each event runs in an owner-thread step and is dropped after the connection or the watch ends | `EFF-REVERT` | Python providers run on threads. Test: `divergence("fs-owner-thread")` in `tests/test_fs_threading.py` |
| `hmr-watch` | adaptation | Watch through `fs`, debounce with `setTimeout` in milliseconds, one `base`, default `files` excludes `node_modules` | Watch through `fs`, debounce with the timer service in seconds, one watch for each scope directory, default `files` excludes `__pycache__` | — | Replaces the omission. The batch, retry, host-module, and on-disk cases pass |

## Appendix C: Closure Records of Increments 1–12

The record of each completed increment: what changed, the tests, the deviations, the manual
validation, and the CI findings. The goal, files, validation, docs, and status of each
increment stay in [Migration Strategy](#migration-strategy).

### Increment 1: Service, watcher, and sink

**Changed**:

- `src/pycordis/fs/__init__.py` — public exports of the module.
- `src/pycordis/fs/_errors.py` — `FsError` with `FsErrorCode` and the code and path attributes.
- `src/pycordis/fs/_watcher.py` — `WatchSink` (`change`/`ready`/`error` post to the owner thread
  and drop when the connection is closed), `WatchOptions`, and `Watcher` (one effect
  `ctx.fs.watch()`; `on` returns `None` after dispose; the listener list is copied per event; a
  listener error reaches the `error` listeners, and a failed event with no `error` listener logs
  a warning; an awaitable listener result finishes on the owner thread).
- `src/pycordis/fs/_service.py` — `FsProvider`, `ProviderConfig` and `BaseProvider`, and
  `FsService`: `mount` (conflict check per connection, no global prefix path list), `resolve`
  (`FsError` `INVALID_PATH`, no base-URL fallback), `watch` (owner-thread guard), and the route
  state with `_route`, `_match` (segment boundary), `_connect`, `_disconnect` (sink closed
  before the disposer), and `_reroute` (no aggregate forward, remount failure stays pending,
  suspended watch on teardown).
- `tests/fs_fakes.py` — `FakeProvider`/`FakeWatch` (upstream `fakeProvider`), with a handle that
  makes the disposer return a pending `Deferred`.
- `conformance/ledger.toml` — the 92 `fs/*` entries gave their result: 36 ported, 9 adapted
  (`fs-paths`), 33 diverged (31 `fs-files`, 2 `fs-owner-thread`), 14 not-applicable, each with
  the hash of the upstream revision.
- `docs/architecture.md` — the `fs-paths`, `fs-files`, and `fs-owner-thread` rows; the
  `fs-watchdog` row waits for increment 3.
- `docs/user_guide.md` — the "Watch files" section: mount, watch, listeners, the thread rule,
  and a host batch.

**Tests**:

- `tests/test_fs.py` — 32 cases: 13 with the exact `upstream` marker (11 mount and resolve
  upstream cases, 12 of them through a provider that follows `BaseProvider` semantics, and
  `watch` of `tests/fs_fakes.py` on an `os.PathLike`); 19 cases for the Python surface (path
  objects, listener exceptions to the `error` listeners, the logged warning, the `Deferred`
  contract, async listeners, the `filter` pass-through, the `sink.error` event, the sibling-prefix
  boundary, the relative mount, the type-error contract, and the disposer failure during a move).
- `tests/test_fs_threading.py` — 3 cases with the `fs-owner-thread` divergence marker and the
  `EFF-REVERT` contract marker: a provider-thread event wakes nothing and runs only in `pump()`,
  an event queued before a move does not cross to the second provider, and the fiber end waits
  on a pending disposer.
- Re-run for regression: `tests/test_conformance.py`, `tests/test_doc_examples.py`,
  `tests/test_docstrings.py`, and the full `uv run pytest` (1797 passed); `ruff check` and
  `ruff format --check` are clean.

**Deviations**:

- `docs/architecture.md` was not in the **Files** list; the three rows land with the ledger
  flip that names them, as the **Docs** line requires.
- `tests/fs_fakes.py` ships only the fake provider. The fake `fs` (`FakeFs`) arrives when the
  first test of a later increment uses it, so no dead code remains.
- A component return value is an effect value, and a `Watcher` is not one. A callback that
  watches on a fiber captures the `Watcher` (`inject(["fs"], lambda ctx: ...)` and store it)
  instead of returning it; the effect that ends the watch is the one `watch()` registers, as
  planned.
- The `fs-paths` row names `WatchdogProvider`, which increment 3 adds; the row text is the
  approved final text of the divergence table.
- The `WatchFilter` docstring does not name `compile_filter`, which increment 2 adds; the
  reference lands with that function.

**Manual validation**:

- In an interactive `uv run python` session: `FsService` on a `FramePumpScheduler` root, a
  `FakeProvider` mounted, a watch and listener attached, then a `threading.Thread` reported
  `ready()` and one change. `pump()` on an empty queue returned 0 before the thread ran; the
  thread finished with no listener call; the next `pump()` ran 2 steps and printed the listener
  on the owner thread id.

### Increment 2: Glob filter

**Changed**:

- `src/pycordis/fs/_filter.py` — `compile_filter`, and the glob engine behind it. A filter that
  is a callable comes back unchanged. A sequence of patterns gives a predicate on the relative
  path of an entry and whether it is a directory: each entry is read once into a rule (the
  exclusion flag, the matcher, the base directory the pattern shares, and whether the ancestors
  of an entry are tested), an entry is decided by the last rule that matches it or one of its
  ancestors, and a directory is kept when an including rule after that decision can lead below
  it. A trailing run of excluded rules stops the ancestor test, because no including rule can
  lead below it. `_common_base` gives the literal directory prefix a pattern shares, and
  `_regular_expression` translates the pattern: `*` and `?` stay inside one path segment, `**`
  covers whole segments and also matches the directory above it (`src/**` matches `src`) and no
  segment at all (`**/*.ts` matches `a.ts`), a glob does not reach a name that starts with a
  dot unless the pattern names the dot, `[!abc]` is a negated set, and `\` makes one character
  ordinary. An entry that leads outside the watch (absolute, or a `..` that survives
  normalization) raises `TypeError` with the upstream message.
- `src/pycordis/fs/__init__.py` — `compile_filter` is exported.
- `src/pycordis/fs/_watcher.py` — the `WatchFilter` docstring names `compile_filter` as the
  place the glob syntax and the keep rules are described.

**Tests**:

- `tests/test_fs.py` — 60 cases, no `upstream` marker: one parametrized case over 52
  (filter, path, is-directory, result) rows that give the keep rules — the paths and the results
  of the upstream example filter `["lib", "src/**/*.ts", "packages/*", "!**/.*",
  "!src/log[!0-9].ts"]` file by file, including `packages/a/deep/file.js` kept through the
  directory `packages/a`, a dotted name kept where the pattern names the dot, the ancestor that
  keeps an entry no pattern matches (`lib/file.txt` kept by `lib`), the order of the last two
  rules — `src/gen/keep.ts` kept by the last rule and `src/gen/other.ts` not kept at all, an
  escaped bracket in a directory name, the trailing `**` that also matches the directory above
  it, `**` alone, an unterminated `[` that names itself, and the empty filter that keeps
  nothing; `compile_filter` on a callable gives that callable; the unchanged callable is not
  rebuilt; four out-of-watch entries and two non-string entries raise `TypeError`, with the
  reference message for the first and a plain message for the second; a filter that is a plain
  string raises `TypeError` instead of reading one pattern per character.
- Checked here: `uv run pytest tests/test_fs.py tests/test_docstrings.py` (102 passed), the full
  `uv run pytest` (1850 passed), `ruff check .` and `ruff format --check .` clean.
- The glob translation was checked against the ground truth of the matching library the
  reference uses (the version upstream resolves) over 50 patterns and 55 names, and the keep
  decision over 20 rule lists on every one of those names as a file and as a directory: the
  matcher, the base directory, and the decision agreed on every case but the two divergences
  below. The check script and its case table are in `/tmp/pm` (not in the repository).

**Deviations**:

- `_filter.py` is 339 lines, not ~120. The plan counted the decision rule alone; the file also
  holds the glob-to-regular-expression translation for `*`, `?`, whole-segment `**`, bracket
  sets, and escapes, which no planned file owned.
- `conformance/ledger.toml` is not touched, though the ledger items for `toPredicate`,
  `contains`, and `matchesUpward` now have a Python counterpart. Two of them point at the
  `fs-watchdog` row, and that row lands with increment 3 and 4, which list `ledger.toml`; the
  `fs-node/watch.spec.ts` filter items stay `pending` until the provider-driven filter tests
  that are their Python counterpart arrive there. The unit test here asserts the keep rules and
  carries no `upstream` marker.
- Unsupported glob syntax is stated in the docstring and checked in the table above: a brace
  list such as `{a,b}`, a POSIX class name such as `[[:alpha:]]`, an extglob group such as
  `@(a|b)`, and a `[` that no `]` closes name themselves. Two cases follow from that, and both
  are safe: for a name that carries `[` the reference also tries the name as written, so
  `[abc]` does not match a name written `[abc]` here (escape it); for a pattern whose first glob
  part is an unclosed bracket, such as `a/[a\]`, the base is shorter, so the descent test
  reaches deeper and keeps more directories than the reference does. No entry the reference
  rejects is kept.
- The reference trims one trailing `/` from the pattern after normalizing it. Normalization
  already removes it for every pattern that is accepted, so the trim is not coded.
- A filter that is a plain string raises `TypeError` here. Iterated as a sequence it would give
  the patterns `.`, `.`, `s`..., which keeps almost nothing and hides the mistake.

**Manual validation**:

- In an interactive `uv run python` session: `compile_filter(["lib", "src/**/*.ts", "!**/.*",
  "!src/log[!0-9].ts"])`, then the upstream glob case. Files `lib/file.txt`, `src/index.ts`,
  `src/deep/index.ts`, `src/log1.ts` were kept; `other.txt`, `src/index.js`, `src/logx.ts`,
  `lib/.hidden.txt` were not. Directories `lib`, `src`, `src/deep` were kept, `nodir` was not,
  and `src/.hidden` was not: the rule that matches it is `!**/.*`, and the only rule after that
  one is excluded too, so no including rule can lead below it.
- Same session: `compile_filter(["pkg/*"])("pkg/a/b", False)` and
  `compile_filter(["src", "!src/gen", "src/gen/keep.ts"])("src/gen/keep.ts", False)` gave
  `True`, and the same call on `src/gen/other.ts` gave `False`.

### Increment 3: Watchdog provider and the extra

**Changed**:

- `src/pycordis/fs/watchdog.py` (NEW) — `WatchdogProvider`, `WatchdogConfig` (a frozen
  dataclass), `WORKER_NAME`, `HAS_WATCHDOG`, and the `ImportError` text for a base install
- `src/pycordis/fs/watchdog.py` (`_Dispatch`) — one handler for each connection; it applies the
  compiled filter and starts one report of the watched path for each 50 ms window
- `src/pycordis/fs/watchdog.py` (`_Runner`) — one worker thread and one `Observer` for each
  provider generation; it schedules with `recursive=True` and `follow_symlink=True`, reports
  `ready` after the schedule returns, and stops when no connection is live; a provider with no
  watch holds no thread
- `src/pycordis/fs/watchdog.py` (`_Runner._fail`) — an observer that does not start gives its
  error to each queued watch and completes each queued release
- `src/pycordis/fs/watchdog.py` (`WatchdogProvider.watch`) — compares and schedules the
  `os.path.realpath` form of the path, because the operating system names a change by its
  resolved path; the report names the path the caller passed
- `src/pycordis/fs/_watcher.py` — the comment on `WatchSink._closed`
- `pyproject.toml` — the `watchdog` extra (`watchdog>=7.0.0`), and `watchdog` in the `dev` group
- `conformance/ledger.toml` — 73 `fs-node` entries reviewed: 17 `ported`, 22 `adapted`, 19
  `not-applicable`, 15 `pending` (file operations); each reviewed entry has its hash
- `docs/architecture.md` — rows `fs-watchdog` and `fs-watch-ready`; the `hmr-watch` row names the
  `fs` service
- `docs/user_guide.md` — "The watchdog provider" in "Watch files"
- `docs/getting_started.md`, `README.md` — install lines for `pycordis2[watchdog]`

**Tests**:

- `tests/test_fs_node_watch.py` (NEW) — 31 slow cases on `WatchdogProvider` with real file
  changes: paths, filters, listeners, a symbolic link, a file that does not exist yet, one
  `ready`, a `schedule` failure, one report for a burst, and an observer that does not start
- `tests/test_fs.py` — five added listener-dispatch cases; 17 cases carry `fs-node` `upstream`
  marks, and `tests/test_fs_node_watch.py` carries 11 more
- Re-run: `uv run pytest` (1892 passed), `tests/test_conformance.py`, `tests/test_docstrings.py`,
  and `tests/test_doc_examples.py`; `ruff check` and `ruff format --check` are clean

**Deviations**:

- A report named the path the watch holds, not the path of the changed file, and cited
  Decision 1, which is the scope decision. The review of pull request #27 found no decision for
  it, and Decision 18 sets the rule that the spec already stated: a report names the changed
  file. Increment 12 changes the provider
- A moved event starts a report when its source or its destination reaches the watch: the macOS
  observer names the moved path as the source, and a replacing rename names a temporary path as
  the source
- A closed event and a synthetic event start no report; the macOS observer gives a modified event
  for each write
- A directory-modified event for the watched directory reports for a watch with no `filter`, and
  not for a watch with one; upstream does not meet the case, and a test states the rule
- One report for each connection for each 50 ms window, where upstream reports each event (row
  `fs-watch-ready`)
- The ledger has no kind `not-portable`; those cases are `adapted` or `not-applicable` with a
  note, and the file-operation symbols and the `IsADirectory` and `NotADirectory` codes stay
  `pending`, so no `fs-error-codes` row exists
- `tests/test_fs_threading.py` is unchanged: `WatchSink` already tests the thread rule, and the
  worker-lifecycle cases are in `tests/test_fs_node_watch.py`
- The extra is `watchdog>=7.0.0`, the release the environment resolves, not `>=7.1.0`; increment 4
  checks the inotify descriptor use of the oldest release and raises the bound if needed
- Each report window starts one unnamed `threading.Timer` thread; see the carried item of
  increment 4
- There is no schedule walk: on Linux the recursive strategy still watches excluded directories

**Manual validation**:

- In `uv run python` with `ImmediateScheduler`: the provider held no thread after load and one
  `pycordis-fs-watchdog` thread during a watch; a watch reported a write (once or twice), and a
  `*.md` filter reported only the `.md` write; no worker thread remained after the watches and
  the provider fiber ended. A watch after the provider fiber ends raises `FsError`
  (`NoProvider`).

### Increment 4: Skip excluded directories

**Changed**:

- `src/pycordis/fs/watchdog.py` (`_watches_one_directory`) — tells the two watch shapes apart by
  the module of the observer class or of its nearest known base: one schedule for a whole tree
  (`watchdog.observers.fsevents`), or one operating-system watch for each directory
  (`watchdog.observers.inotify`, `watchdog.observers.kqueue`,
  `watchdog.observers.polling`). An observer of no known module raises `CordisError` when the
  provider loads, because the provider cannot tell how many watches one schedule of it costs
- `src/pycordis/fs/watchdog.py` (`_watched_directories`) — one pass over the watched directory
  that gives back the directories the filter keeps: a directory of a kept-out directory is not
  reached, a symbolic link makes no directory be read twice, and a link to a kept directory is
  followed. The pass can start below the watched directory, where it applies every entry to the
  watched path, so a directory made or moved in deep in the tree costs that subtree and not the
  whole tree
- `src/pycordis/fs/watchdog.py` (`_schedule_plan`) — the directories one connection schedules and
  how: the watched path with one tree schedule, or each kept directory with a schedule of one
  directory. The directory of a watched file and the watched directory of a watch that reports
  nothing keep the schedule they had
- `src/pycordis/fs/watchdog.py` (`_Dispatch`) — one handler for each connection, which reads
  everything through its connection; a directory that two connections need has one schedule with
  one handler of each connection on it. `dispatch` gives the worker a directory that appeared,
  went away, or moved before it applies the report rules, and a move is given as both its paths
- `src/pycordis/fs/watchdog.py` (`_Connection`) — holds the filter, whether the filter has no
  rule, and the directories it stands on, which is what the worker reads to share a directory
  between connections and to take a connection off it
- `src/pycordis/fs/watchdog.py` (`_Scheduled`) — one watched directory of the worker, with the
  connections it serves and the directories below it that it also covers
- `src/pycordis/fs/watchdog.py` (`WatchdogProvider.__init__`) — reads the watch shape of the
  observer once, when the provider loads, and refuses an observer class of an unknown shape
- `src/pycordis/fs/watchdog.py` (`WatchdogProvider._report_directory`) — the hand-off of one
  directory from the observer thread to the worker. No watcher makes the worker start for it: a
  request that arrives when no worker serves the connection is dropped, because the end of a
  watch already took that connection off the connection list
- `src/pycordis/fs/watchdog.py` (`_Runner`) — keeps the connections and the watched directories,
  takes the directory requests in turn, schedules a connection by its plan and takes back a part
  of a schedule that failed, gives one watch to every connection that needs its directory, and
  takes a directory off the observer when no live connection needs it. The end of a connection
  releases each directory of that connection on its own and never a directory inside it; only a
  directory that is deleted or moved out of the kept part of the tree comes off with its whole
  subtree, which the runner finds by path prefix
- `src/pycordis/fs/watchdog.py` — the `WatchdogProvider` docstring states the two strategies and
  the threads
- `docs/architecture.md` — the `fs-watchdog` row states the two strategies, the shared watch, and
  the refused observer class, and names the new tests

**Tests**:

- `tests/test_fs_node_watch.py` — 10 new cases: `test_only_the_directories_the_filter_keeps_go_on_the_observer`,
  `test_a_directory_made_after_the_schedule_joins_the_watch_when_the_filter_keeps_it`,
  `test_a_directory_moved_into_the_tree_of_a_filter_joins_the_watch`,
  `test_a_directory_moved_out_of_the_kept_part_of_the_tree_comes_off_the_observer`,
  `test_a_deleted_directory_comes_off_the_observer`,
  `test_a_symlink_inside_the_tree_schedules_its_target_once`,
  `test_a_failure_of_one_directory_of_the_plan_takes_the_kept_ones_off`,
  `test_two_connections_share_one_watch_of_a_directory`,
  `test_the_end_of_a_connection_leaves_the_directories_inside_it_to_another_connection`, and
  `test_an_observer_whose_watch_shape_pycordis_does_not_know_is_refused`. Every case except the last
  two reads the record of the watches the observer was asked for, so it states the operating-system
  watches and not only the reports. The test of the nested connections fails when the end of an
  outer connection also takes off the directory of an inner one
- `tests/test_fs_node_watch.py` — the 10 delivery cases of a watched directory and of `filter`
  run twice each: on the observer of the machine, and on the observer of one directory per
  schedule. `tests/test_fs_node_watch.py` holds 47 cases in all
- `tests/test_fs_node_watch.py` — the observer that stands in, with a short interval between its
  passes, and the record it writes; the harness waits for the first pass of a new watch when it
  runs on that observer, because a polling observer reports a change only against what it saw on
  the pass before
- Re-run: `uv run pytest tests/test_fs_node_watch.py tests/test_fs_threading.py` (50 passed),
  `uv run pytest` (1908 passed); `ruff check` and `ruff format --check` are clean

**Deviations**:

- The carried item is not taken: each connection keeps its own report timer. One timer for the
  worker needs a lock between the observer thread that starts a report window and the worker that
  owns the timer, and the thread count at the end of the last watch is the same either way, so the
  change does not make the code smaller. Kept as it is by the decision of the user
- A watch of the directories strategy schedules a directory with `follow_symlink=False`. The pass
  over the tree gives every kept directory its own schedule in its resolved form, so a symbolic
  link inside a watched directory costs no separate watch, and a link to a directory outside the
  watched tree is never watched
- The watch shape of the observer is read at provider load, not when the worker starts, so an
  observer class of an unknown shape is refused by `root.use` instead of by the first `change`
- A directory the test makes and the file inside it are two changes the polling observer can put in
  one pass, which would leave the file with no change to report; the harness gives the new
  directory its first pass between the two (`_Harness.make_and_touch`)
- The pass over the tree skips a directory it already visited by its `os.path.realpath`, not by
  `st_dev` and `st_ino` as the spec text says; each directory is given in its resolved form, so the
  two keys name the same directories
- The review of this increment found a defect in the first code: when the last connection left a
  directory, the runner also took off the directories inside it, which another connection could
  still need. The runner keeps no record of the tree now; the end of a connection releases only
  its own directories, and the subtree of a deleted or moved-out directory is found by path prefix
- The test-quality pass folded two duplicates into the test that covers the rule: the idle-thread
  assertion at the start of the worker-thread test, and `test_a_watched_directory_reports_its_own_path`
  into the upstream-marked `test_a_change_of_a_directory_entry_reports_the_directory`. The delivery
  tests count 47 cases in `tests/test_fs_node_watch.py`

**Manual validation**:

- Cross-platform, in `uv run python`: replace `pycordis.fs.watchdog.Observer` with a subclass of
  `watchdog.observers.polling.PollingObserver` made with `timeout=0.05`, whose `schedule` prints
  the path it is asked for. Watch a tree of `pkg/deep`, `pkg/skip` with 13 directories below it,
  and `other`, with `filter=["pkg/**", "!pkg/skip/**"]`: the observer is asked for the watched
  directory, `pkg`, and `pkg/deep`, and for no directory of `pkg/skip` and none of `other`. A
  write to `pkg/deep/d.md` gives one `change`; a write to `pkg/skip/venv7/x.md` and one to
  `other/y.md` give none. A directory made under `pkg` afterwards is put on the watch, and a write
  in it gives a `change`. Moving `pkg/skip` to `pkg/skip2` puts that directory and its 13
  directories on the watch, because the filter keeps the new path; moving it to `out` takes all 14
  off. After the last watch ends, `threading.enumerate()` has no `pycordis-fs-watchdog` thread
- On Linux, in `uv run python`: the same watch of a tree with an excluded `.venv` of many
  directories; `ls -l /proc/self/fd` gives the inotify descriptor, and `cat
  /proc/self/fdinfo/<fd>` lists one `inotify wd:` entry for the watched directory and for each
  kept directory, and none below the excluded one

### Increment 5: Hmr watch

**Changed**:

- `src/pycordis/hmr/_service.py` (`WatchConfig`) — the frozen dataclass of "Hmr watch (Decisions 5,
  7)", used as `HmrConfig.watch`; `Hmr.__init__` starts the watch only when `enabled` is set and
  `files` is not empty
- `src/pycordis/hmr/_service.py` (`Hmr._start_watch`) — loads `_Watch` as the component
  `hmr.watch`; the watches and the debounce fiber are effects of that load, so they end with `Hmr`
  and a failed load undoes the handles that it made
- `src/pycordis/hmr/_service.py` (`_Watch`) — one `fs.watch` for each scope entry with
  `filter=files`, and one debounce timer made from the `timer` service API before the watches;
  `_on_change` stashes the path and restarts the wait; `_flush` reloads one window
- `src/pycordis/hmr/_service.py` (`_Watch._flush`) — flushes run one at a time, and the first
  starts one step after the debounce callback, because `reconcile` rejects a call made in the
  synchronous part of a running transaction; a rejection keeps the whole batch and logs one
  warning; skipped modules give one warning; `retry_paths` keeps the paths of an aborted unit
- `src/pycordis/hmr/_modules.py` — `module_files`, `containing_root`, `retry_paths`;
  `match_roots` calls `containing_root`, so the whole-segment rule has one place
- `src/pycordis/hmr/__init__.py` — exports `WatchConfig`
- `tests/fs_fakes.py` — `FakeFs` records each `watch` call as a `FakeFsWatch`; `FakeFs.change`
  reports a path to each watch at or above it, by whole path segments, and does not apply the
  filter
- `docs/user_guide.md`, `docs/architecture.md` — `HmrConfig.watch` in "Reload modules"; the
  `hmr-watch` row changes from `omission` to `adaptation`, with the reason for the scope entry and
  for the default `files`
- `conformance/ledger.toml` — 26 rows: 7 `ported`, 9 `not-applicable` with a reason, 9 helper
  rows of `hmr/tests/watch.spec.ts` that name the fake service or the Python case, and
  `hmr/src/index.ts:Hmr._watch` `adapted` to `_Watch`

**Tests**:

- `tests/test_hmr_watch.py` (NEW) — 14 cases from 10 functions; 7 cases carry `upstream` marks, and
  5 functions have none: the load with both services, the rejected batch, the window that opens
  during a transaction, the end of the service, and the real-clock case (upstream waits for a poll
  that `pycordis.fs.watchdog` does not have)
- `tests/test_hmr_watch.py` — the 2 `watchdog` cases and the default-scope case are `slow`; the
  `plugins` fixture of `tests/hmr_fixtures.py` gives a resolved directory on `sys.path` and sets
  `sys.dont_write_bytecode`, and an autouse fixture ends each context and asserts that no `Hmr`
  stays active
- Each rule of "Hmr watch (Decisions 5, 7)" fails a case when removed, except the `_flush` return
  for a window with no path
- Re-run: `uv run pytest tests/test_hmr_watch.py tests/test_hmr_reconcile.py
  tests/test_conformance.py` (116 passed); `ruff check` and `ruff format --check` are clean

**Deviations**:

- The scope path is used as written, not resolved: `pycordis.hmr` imports `pycordis.fs` for types
  only, and the `fs` service resolves names through its providers (Decision 5)
- A scope path that no provider covers fails the watch load with `FsError` `NoProvider`, and `Hmr`
  runs with no watch; no case covers this, because it is behavior of the `fs` service
- `_Watch` is a component that `register_component` names, so its effects end with `Hmr`; the plan
  named no component
- `files` reaches `fs.watch` as `WatchOptions.filter`, so the watch state runs no second filter;
  upstream filters again because its watch is shared
- The upstream case `retries the changes of a failed batch with a batch queued behind it` has no
  Python form: it needs a module top-level `await`, and `Hmr.reconcile` rejects a call from a fiber
  of a running transaction. `test_a_window_that_opens_while_a_transaction_runs_waits_for_it` and
  `test_a_transaction_that_rejects_keeps_its_whole_batch` give the rules
- A case whose provider stops a worker thread ends its root context only when the scheduler serves
  the rest of that end, so the two `watchdog` cases finish with `serve(root, 0.2)`
- A host with live events must serve its scheduler: `FsService` with `WatchdogProvider`,
  `ThreadingClock` as `CLOCK`, and `root.scheduler.serve(...)` in the host loop; with no serving
  scheduler, the report and the debounce send never reach the owner thread
- The 9 `not-applicable` upstream cases cover the `base` option, the `node_modules` default, and
  the `package.json` manifest watch; each has a note in `conformance/ledger.toml`
- Three files outside the **Files** line carry part of the increment: `hmr/_modules.py`,
  `tests/fs_fakes.py`, and `docs/architecture.md`

**Manual validation**:

- In an interactive `uv run python` session: `Hmr` with the watch enabled, the fake `fs`, and
  `ManualClock`; an edit of a plugin file, one reported change, and `clock.advance(0.1)` made the
  component return the new value. The same edit with `WatchdogProvider`, `ThreadingClock`, and
  `root.scheduler.serve` gave the new value too.

### Increment 6: Cross-cutting docs and close-out

**Changed**:

- `docs/architecture.md` — the module map maps `fs/src` and `fs-node/src` to `src/pycordis/fs/`,
  and names the `fs-files` omission
- `docs/developer_guide.md`, `docs/contributing.md` — the public module list in the Release and
  public-API rules names `pycordis.fs` and `pycordis.fs.watchdog`
- `.github/copilot-instructions.md` — Critical Rule 4 names the two modules; the file is in the
  dev-infra repository, not in this one
- `zensical.toml` — the generated nav has the API pages `Fs` and `Fs / Watchdog`; the generator
  also lists the two build specs that were not in the nav
- `src/pycordis/fs/` — no change: the docstring review found no upstream name, no history
  statement, and every public name has a page

**Tests**:

- `uv run pytest`: 1922 passed in 55 s, and the summary has no unmarked slow tests
- `uv run pytest -m "not slow"`: 1870 passed in 5 s
- `uv run ruff check .` and `uv run ruff format --check .` are clean
- `uv run python scripts/gen_ref_pages.py` and `uv run zensical build --strict`: no issues; the
  two API pages have every exported name

**Deviations**:

- `docs/contributing.md` is outside the **Files** line: it holds a third copy of the module list
- The carried item is decided: `FsService` keeps its calls of `Watcher._report` and
  `WatchSink._close`, and `WatchSink` keeps its reads of `Watcher._closed` and its call of
  `Watcher._receive`. `FsService`, `Watcher`, and
  `WatchSink` are one package, they are not exported as a way for a host to call these members,
  and the public methods are the only entry for providers and hosts. A package-internal
  interface would add a second name for each call and enforce nothing more. Accepted

**Manual validation**:

- Open `docs/api/fs.md` and `docs/api/fs/watchdog.md` in the built site, and the "Watch files"
  section of the user guide

### Increment 7: Cross-platform CI

**Cause of the failures of the first CI run**:

- `FsService.resolve` folded case (`os.path.normcase`), so on Windows `Watcher.path` and each
  `change` path were lower case. The tests expected the given case, and `Hmr` compares a
  changed path with `module.__file__` as written, so no reload matched. Invariant: folded case
  is a comparison key only, and a path that a program or a provider sees keeps its case
- `Harness.watch` returned before the provider finished its schedule, and a test wrote a file
  once. A write before the OS watch exists gives no event, and the test waited 8 seconds.
  `inotify` and the Windows observer have no history of the change; FSEvents reports a change
  made just before its stream starts, which hid the race on macOS and left one flake there
- `no_hmr_is_taken` expected an error that a taken `Hmr` does not raise (its fiber fails
  and records the error), so the check always passed, and `start_watch` did not register its
  root for the fixture that ends the roots. A failed case left the one `Hmr` slot taken and
  failed `test_restrict` after it
- The push run of a `feature/*` branch calculated `0.4.0-filewatch.1`, which `uv version`
  rejects as not PEP 440. The pull-request run has the label `alpha` already

**Changed**:

- `src/pycordis/fs/_service.py` — `resolve` returns the normalized path in the given case;
  `_Mount` has a `key` of folded case that `mount` and `_match` compare
- `tests/test_fs.py` — a case with `os.path.normcase` patched to fold case: routing is by folded
  case, `watcher.path` and the provider path keep the given case, a second mount in another
  case raises
- `tests/test_fs_node_watch.py` — `Harness.watch` returns after `ready` (`wait_ready=False` for
  the cases that wait for an error); `wait_for_change` changes the last written file again every
  `RETOUCH_SECONDS` while no report arrives (`retouch=False` for the case that counts reports)
- `tests/test_hmr_watch.py` — `no_hmr_is_taken` reads `fiber.error`; `start_watch` registers its
  root; the fixture serves each scheduler until the slot is free
- `src/pycordis/fs/watchdog.py` — a deleted file is a change (the maintainer changed Decision 10);
  Linux and Windows report a file that moves out of the watched tree as a deletion, so one rule
  gives one result on every platform; the docstrings state it
- `src/pycordis/hmr/_modules.py` (`retry_paths`) — a module whose file is gone is not retried, so a
  deleted module file does not return in each batch
- `tests/test_fs_node_watch.py` — a deleted file reports the watch of the file and of its directory
- `tests/test_hmr_watch.py` — a deleted module file is not retried; it fails without the check
- `tests/test_fs_threading.py`, `docs/user_guide.md` — absolute paths built with `os.path`, because
  from Python 3.13 a path without a drive is not absolute on Windows
- `conformance/ledger.toml`, `docs/architecture.md` — the `fs-watchdog` row and the link-replacement
  note state the deletion rule and the limit of an observer of one directory per watch
- `GitVersion.yml` — the `feature` branches use the label `alpha`
- `docs/architecture.md` — the `fs-paths` row states the case rule

**Tests**:

- `uv run pytest`: 1930 passed on macOS; `ruff check`, `ruff format --check`, and
  `zensical build --strict` are clean
- CI of the pull request: every job passes (lint, docs, build, and the test jobs for Python 3.12,
  3.13, and 3.14 on Linux, Windows, and macOS)
- New cases: the case-folding rule of `resolve` (`test_fs.py`), a deleted file reports the watch of
  the file and of its directory, and a deleted file follows the filter of the watch, each on the
  native and the one-directory observer (`test_fs_node_watch.py`), and a deleted module file is
  not retried (`test_hmr_watch.py`). Each fails without its fix; on macOS, the deletion cases fail
  only on the one-directory observer, because FSEvents reports a deletion as a modification
- Changed harness: `Harness.watch` waits for `ready`, and `wait_for_change` writes the file
  again while no report arrives

**Deviations**:

- The plan listed no deletion rule. The first CI run showed that Linux and Windows report a move
  out of the watched tree as a deletion, and the maintainer changed Decision 10: a deleted file
  is a change. `retry_paths` skips a module whose file is gone, so `Hmr` does not retry a deleted
  module file in each batch
- The plan proposed a divergence row and a `skipif` for a watched file that a link to a
  directory replaces. The deletion rule makes the scenario report on every platform, so neither
  is needed; the ledger note and the `fs-watchdog` row state the limit of an observer of one
  directory per watch
- From Python 3.13, a path without a drive is not absolute on Windows. The user guide examples
  and the thread tests build absolute paths with `os.path`
- `test_several_reports_of_one_file_cause_one_change` failed once on Linux 3.13 with two reports,
  and passed on the next run. It stays unchanged; a repeat failure needs a wider coalescing
  window or a looser test
- `GitVersion.yml` is outside the file list: the push run of a `feature/*` branch gave a version
  that `uv version` rejects

### Increment 8: Filter ancestor rule

**Changed**:

- `src/pycordis/fs/_filter.py` — `compile_filter` wraps the decision of a pattern sequence and a
  callable filter in `_keeping_ancestors`, which asks the decision about each directory above the
  path (outermost first) and then about the path; the loop that set `upward` and the field
  `upward` are gone, so each rule matches a path or one of its ancestors; the docstring states the
  ancestor rule for both filter forms, with a trailing-negation example
- `docs/architecture.md` — the `fs-watchdog` row states the ancestor rule (Decision 17) and lists
  the new tests
- `conformance/ledger.toml` — the note of `fs-node/src/watcher.ts:toPredicate` states the rule

**Tests**:

- `uv run pytest tests/test_fs.py tests/test_fs_node_watch.py tests/test_conformance.py
  tests/test_inventory.py tests/test_docstrings.py`: 291 passed; `ruff check` and
  `ruff format --check` are clean
- `tests/test_fs.py` — 12 new cases of `test_the_compiled_filter_gives_the_keep_rules` (the siblings of
  the increment) and the new `test_a_callable_filter_keeps_a_path_only_if_it_keeps_each_directory_above`
  (replaces `test_a_callable_filter_compiles_to_that_callable`); `test_a_directory_of_the_filter_blocks_the_events_below_it`
  in `tests/test_fs_node_watch.py` has two more cases: `["**/*.txt", "!build"]` and a callable filter that rejects `build`
- With the old `_filter.py`, 11 of these cases fail: 7 keep-rule cases, 2 callable cases, and the
  trailing-negation and callable cases on the native observer of macOS

**Deviations**:

- The case `(["a/b", "!a"], "a/b", False, True)` of the keep rules is now `False`: it recorded the
  shortcut that Decision 17 removes. Upstream never asks about `a/b` there, because it rejects
  the directory `a`
- `test_a_callable_filter_compiles_to_that_callable` is replaced, because a callable no longer
  comes back unchanged

**Manual validation**:

- The maintainer confirmed the `compile_filter` session of the increment: a trailing negation and a
  callable filter drop a path below a rejected directory

### Increment 9: Provider contract

**Changed**:

- `src/pycordis/fs/_service.py` — `BaseProvider.__init__` keeps the context and the mount point, and
  `BaseProvider.cordis_init` (returns `None`) mounts; `FsService._connect` calls the provider, checks
  that the result is callable, and only then records the connection; on a non-callable result or an
  exception it closes the sink and raises; `_Connection.disposer` is always callable
- `src/pycordis/fs/watchdog.py` — the `WatchdogProvider.__init__` docstring and a comment state that the
  mount follows the constructor; no other code changes
- `docs/user_guide.md` — the provider paragraph states the mount order, the `super().cordis_init()`
  rule, and the required disposer
- `tests/test_fs_node_watch.py`, `tests/test_hmr_watch.py` — a provider loads through `use`, so its
  mount runs; the harness no longer calls the constructor

**Tests**:

- `uv run pytest tests/test_fs.py tests/test_fs_node_watch.py tests/test_fs_threading.py
  tests/test_conformance.py tests/test_inventory.py tests/test_docstrings.py tests/test_hmr_watch.py`:
  323 passed; `ruff check` and `ruff format --check` are clean
- `tests/test_fs.py` — `test_a_provider_component_is_complete_when_the_mount_moves_a_live_watch` (4
  cases: state set in the constructor or in `cordis_init`; a live watch that moves from an outer
  provider or resumes after the outer provider unloaded),
  `test_a_connection_without_a_disposer_is_not_recorded_and_its_sink_is_closed` (3 cases: `None`, a
  non-callable value, an exception; an event that the provider queued reaches no listener), and
  `test_a_watch_call_fails_when_the_provider_returns_no_disposer` (2 cases), and
  `test_a_provider_component_with_a_bad_mount_fails_its_fiber` (2 cases: a relative mount and a mount
  that is taken fail the fiber, as the constructor mount did)
- `tests/test_fs_node_watch.py` — `test_a_provider_that_loads_after_a_watch_serves_it_complete` moves a
  live watch to a real `WatchdogProvider` and waits for its report
- Against the old `_service.py`, 10 of the new cases fail: the mount cases with `AttributeError`, the
  disposer cases with an event that reaches the listener or with `DID NOT RAISE TypeError`, and the
  real-provider case with a timeout

**Deviations**:

- `_connect` also closes the sink when `provider.watch` raises, not only when it returns a value that is
  not callable: the unrecorded connection has no other owner for the sink (a sibling of the same
  invariant)
- `watchdog.py` changes only a docstring and a comment (the plan said about 10 lines): the constructor
  needs no reorder, because the mount now follows it
- The harness and the two `Hmr` tests that built `WatchdogProvider` by hand now load it with `use`
  (needed by the new mount order); `test_an_observer_whose_watch_shape_pycordis_does_not_know_is_refused`
  still calls the constructor, because it tests the constructor

### Increment 10: Strategy classes

**Changed**:

- `src/pycordis/fs/watchdog.py` — `_Strategy` is the base class, with the operations `plan`, `follows`,
  and `follow` and the options `recursive` and `follow_symlink`; `_TreeStrategy` (one recursive
  schedule, nothing to follow) and `_DirectoryStrategy` (one schedule for each kept directory, follows
  the directory events) hold the code that the flag `_directory_watch` selected
- `src/pycordis/fs/watchdog.py` — `_select_strategy(observer: type)` replaces `_watches_one_directory`,
  keeps the error for an unknown observer, and reads only the class
- `src/pycordis/fs/watchdog.py` — `WatchdogProvider` and `_Runner` hold a strategy in place of the flag;
  `_schedule_plan`, `_Runner._follow_directory`, and the flag test in `_report_directory` are gone;
  `_Runner.watch`, `_Runner.stop_subtree`, and `_Runner.serves` are the calls that a strategy makes
  on the runner

**Tests**:

- `uv run pytest tests/test_fs_node_watch.py tests/test_fs_threading.py tests/test_fs.py
  tests/test_hmr_watch.py tests/test_conformance.py tests/test_inventory.py tests/test_docstrings.py`:
  323 passed (the count before the increment); `ruff check .` and `ruff format --check .` are clean
- No existing assertion changed, and no test was added: the behavior does not change, and the existing
  tests of both strategies (macOS and Linux paths) and of the unknown observer cover the code that moved

**Deviations**:

- `_Strategy` has a third operation, `follows(connection)`, which the plan did not name: the provider
  needs it to skip the queue for a directory event that no strategy follows, and `follow` uses it
  for the same rule, so one place owns the rule
- `tests/test_fs_node_watch.py` has no change (the plan said about 20 lines): the test of the unknown
  observer calls the constructor, which still raises through `_select_strategy`
- `_Runner._watch` and `_Runner._stop_subtree` lose their leading underscore, because a strategy
  calls them

**Manual validation**:

- The maintainer confirmed the `_select_strategy` session of the increment: the three observer classes
  select the tree strategy, the directory strategy, and the unknown-observer error

### Increment 11: Coalescing on the worker

**Changed**:

- `src/pycordis/fs/watchdog.py` — `_ReportWindow` holds the coalescing rule: the first event of a connection
  opens a window, an event inside it adds nothing, and `take_due(now)` and `wait_for(now)` give the due
  reports and the wait; it holds no clock and no lock, because the worker thread is its only caller
- `src/pycordis/fs/watchdog.py` — `_Dispatch` has no timer and no due time; a change of the watched path is a
  `_CHANGED` request through the same `_Notifier` as a change of a directory, and `_Dispatch.stop` is gone
- `src/pycordis/fs/watchdog.py` — `WatchdogProvider._notify` replaces `_report_directory`; it stamps a
  `_CHANGED` request with the provider clock on the dispatch thread and drops a request when no worker is live
- `src/pycordis/fs/watchdog.py` — `_Runner` takes a clock and a wait function; `_serve_until_idle` replaces
  `_drain` and waits for the next request or the next due report, and the worker ends only when no
  connection is live, nothing is queued, and no report is pending; `_end` drops the pending report of the
  connection that ends
- `src/pycordis/fs/watchdog.py` — `WatchdogProvider._clock` and `_wait` are class attributes that default to
  `time.monotonic` and `Queue.get`; a subclass replaces them (no public name changes). The `WatchdogProvider`
  docstring keeps the reported paths, the threads, and the platform limits, and the schedule details stay in
  the docstrings of the strategy classes
- `tests/test_fs_watchdog_events.py` (new) — synthetic `watchdog` events on an observer that watches nothing,
  with a clock that the test sets: the window rule, the end of a watch, the thread count of a burst, and
  the event kinds and filters that report or do not
- `tests/test_fs_node_watch.py` — the five tests of an absent report move out or lose their absence part
- `conformance/ledger.toml`, `docs/architecture.md` — the notes and the `fs-watchdog` test list name the moved tests

**Tests**:

- `uv run pytest`: 1977 passed; `ruff check .` and `ruff format --check .` are clean
- `tests/test_fs_watchdog_events.py`: 25 cases in 0.6 s, with no sleep in a test; repeated runs pass. The cases include the event after the end of a watch, the event after the last watch, and a failed report.
  Removing the `release` call in `_end` fails `test_the_end_of_a_watch_removes_its_pending_report`, and
  removing the fire before a request fails the two window cases that need it
- Moved to synthetic events: `test_a_deleted_file_follows_the_filter_of_the_watch`,
  `test_a_change_outside_the_watched_directory_reports_nothing_to_the_watch`,
  `test_an_empty_filter_reports_no_change` (it keeps its `upstream` marker), and
  `test_a_directory_of_the_filter_blocks_the_events_below_it`; `test_a_filter_selects_the_watches_below_the_directory`
  loses its absence half and keeps its marker
- Real-system tests that still assert an absence after `settle()`: `test_a_ended_watch_reports_no_change`,
  `test_the_provider_reports_ready_once`, `test_two_connections_of_one_tree_keep_their_own_filter`, and
  the first half of `test_an_empty_filter_keeps_the_operating_system_watch`. They test the connection, not a rule
  of the filter or of the event kind, so only the real system can show them, and a late report is not detected

**Deviations**:

- The synthetic tests are in a new file, `tests/test_fs_watchdog_events.py`, not in `test_fs_threading.py` and
  `test_fs_node_watch.py` as the plan said: `test_fs_node_watch.py` carries the module mark `slow`, and the
  new tests take 0.6 s in all
- `test_several_reports_of_one_file_cause_one_change` is deleted and no replacement is added: the plan's
  "a real write reports the path at least once" is `test_a_watched_file_reports_its_own_path`
- The request of a report carries the event time, which the dispatch thread reads from the provider clock, so
  the worker applies the rule to the time of the event and not to the time at which it serves the request. The
  plan did not say this; without it a late worker splits one window into two reports
- The test of the thread count does not fail against the `Timer` code, because it needs the clock seam that
  the old code does not have; it fails the old behavior in principle (pending reports hold no thread now),
  and the mutations above show that the other cases catch their rules

**Manual validation**:

- The maintainer confirmed the burst session of the increment: a burst of writes gives one or two reports of
  the file path and no `Timer` thread

### Increment 12: Report rules

**Changed**:

- `src/pycordis/fs/watchdog.py` — a `change` names the changed file: `_Dispatch._report` replaces `_reached`, `_inside`,
  `_kept`, `_moved`, and `_changed`, and hands `_Notifier` the path to report; a directory event reports nothing and
  only feeds the directory follow; each side of a move that the watch holds reports
- `src/pycordis/fs/watchdog.py` — `_Connection.schedules` is a `dict` from a scheduled directory to its entry (the path
  below the watched directory through which the pass reached it); `_Connection.entry_of` and `report_path` turn an
  observer path into the path of the report in the form of the watch path, and the filter tests the same entry
- `src/pycordis/fs/watchdog.py` — `_watched_directories` gives `(directory, entry)` and visits names in sorted order, so
  a link to a directory outside the tree reports through the link; `_Strategy.plan` gives `(directory, entry, recursive)`;
  `_relative` is gone and `_keeps` takes an entry
- `src/pycordis/fs/watchdog.py` — `_ReportWindow` keys a window by connection and path, `release` drops every pending
  path of a connection, and `_Command.directory` is `path`, which also holds the path of a report
- `src/pycordis/fs/_service.py`, `src/pycordis/fs/_watcher.py`, `src/pycordis/fs/watchdog.py` — the `FsProvider.watch`,
  `WatchSink.change`, `WatchdogProvider`, and `_Dispatch` docstrings state the rule for `change`, for a directory
  event, and for a move
- `tests/fs_fakes.py` — `FakeFs.change` reports to a watch only when the watch holds the path and `compile_filter` of
  its filter keeps it
- `docs/user_guide.md`, `docs/architecture.md` — the "Watch files" section and the `fs-watchdog` row state the report
  rules and list the new tests
- `conformance/ledger.toml` — `reports the changed file of a watched directory`, `selects the files by glob patterns
  relative to the watched directory`, and `applies filter to each watch on its own` are `ported` with no divergence ID;
  the notes of `watchPath`, `NodeFs.watch`, `treats a symbolic link to a directory as a directory`, `does not apply
  filter to the watched directory`, and `keeps watching a file replaced through renames` state the new rule

**Tests**:

- `uv run pytest`: 1997 passed (was 1977); `ruff check .` and `ruff format --check .` are clean; no unmarked slow tests
- `tests/test_fs_watchdog_events.py`: 45 cases in 0.9 s; new cases cover a directory event, a directory made after the schedule, a created or filtered file,
  the `.pyc` write, each side of a move, a move of a directory, a watched file with a move, the window of one path, and
  a link target outside and inside the tree
- `tests/test_fs_node_watch.py`: the assertions of `{os.fspath(watched)}` are file paths; the directory tests assert that
  a new, moved, or deleted directory reports nothing; `test_a_symlink_inside_the_tree_schedules_its_target_once` also
  checks a write in a link target outside the tree
- `tests/test_hmr_watch.py`: `test_a_file_change_on_disk_reloads_only_the_component_of_that_file` (slow) uses
  `WatchdogProvider` and two components in one scope; it asserts one batch of one file and no restart of the other
  component; three runs pass
- Against the code before the change, 17 cases of `tests/test_fs_watchdog_events.py` (before the test review) and the new `Hmr` test fail; with the rule removed one at a time (window by connection, destination side of a move, directory
  `modified` event), the matching case fails

**Deviations**:

- The ledger status of the changed-file item was `adapted`, not `diverged`; it is `ported` now, with the other two items
  whose tests now give the upstream result
- `test_a_symlink_inside_the_tree_schedules_its_target_once` has no `skipif`, because the test has none and the polling
  observer runs on every platform; the link target that reports through the link stands outside the tree, because a
  target inside the tree is reached as itself. A second test, `test_a_link_to_a_directory_inside_the_tree_gives_one_report_of_the_file`,
  checks the inside target on both observers, with a link name that sorts after its target
- The pass over a tree visits names in sorted order, so a directory that two paths reach has the path that comes
  first; the plan did not say this, and without it the report path of a directory with two paths follows the order of
  the file system. A link to a directory outside the tree reported nothing before; it reports through the link now, on the
  per-directory strategy. An observer that watches a whole tree (macOS) still reports nothing for it, which the ledger
  note of the upstream item states
- `test_a_failed_batch_retries_its_paths_with_the_next_one` loses its `directory` case, because a watch no longer
  reports a directory; `retry_paths` and `reconcile` still accept a directory, which is outside this increment
- `test_a_deleted_directory_comes_off_the_observer` asserts that any report names the removed file, and does not wait for
  one: whether an observer reports the files that a removed directory held depends on the observer
- The test review removed three duplicate rows of the event table, and added a synthetic test of a directory made
  after the schedule; the branch of `_DirectoryStrategy.follow` that meets a parent which left the watch has no test

**Manual validation**:

- The maintainer confirmed the session of the increment: a write reports the file path, and a new directory reports nothing
