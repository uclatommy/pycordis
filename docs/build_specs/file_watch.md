# Build Spec: File Watch Service

**Status**: 📝 Reviewed — Decisions 1–8 and 10–13 accepted; Decision 9 is open until the
release; spec 1 of 2 (see [Dependencies](#dependencies))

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
  exits before it resolves that `Deferred`.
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
- **Events** (Decision 10): a `FileModifiedEvent` or a `FileMovedEvent` whose path or rename
  destination reaches the watched path starts one report of the path the watch holds; a
  `DirModifiedEvent` for the watched directory reaches an unfiltered watch, and a directory
  event reaches no filtered watch, because a filter names the entries below the directory. A
  created, deleted, or closed file event, and a `watchdog` synthetic event, report nothing, as
  upstream. The report timer holds one report per connection, so a burst of events for one
  watch gives one `change` (see Decision 1).
- **Watched file**: a watched path that is not a directory, also a missing path, is watched
  through its directory, with no recursion, and only events of that path are kept. This keeps
  the watch through a replacement by rename (`keeps watching a file replaced through renames`).
- **Filter**: for a watched directory, an event is kept when each directory between the watched
  directory and the file passes the filter as a directory, and the file passes as a file. The
  recursive strategy needs this test; the per-directory strategy gets the same result because
  it does not watch an excluded directory. The filter is never applied to the watched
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

The maintainer accepted Decisions 1–8 and 10–13. Decision 9 is open.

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
9. **Release level (open).** The change adds a public module and an optional extra, and
   `HmrConfig.watch` has a default that keeps the current behavior. Nothing breaks, so the
   Versioning rule asks for a patch increment. The unreleased public graph helpers of
   `pycordis.hmr` are also a patch change, so the next release is a patch unless the maintainer
   selects a minor increment.
10. **Modified files only.** As upstream, a `change` is a modification of a file, or a file
    replaced through a rename. An added or removed file is not a change. This keeps
    `fs-watchdog` an adaptation, and `Hmr` does not retry a deleted module file in each batch.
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

**Goal**: `compile_filter` gives the upstream keep rules for glob lists and callables

**Files**: `_filter.py` (~120), `test_fs.py` (~60)

**Validation**: `uv run pytest tests/test_fs.py`, then in `uv run python`: compile
`["lib", "src/**/*.ts", "!**/.*", "!src/log[!0-9].ts"]` and check the paths of the upstream
glob case, files and directories

**Docs**: the `compile_filter` docstring

**Status**: ✅ Completed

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

**Carried from increment 1**: the worker and emitter threads of `WatchdogProvider` call
`WatchSink` from other threads. Add a `#` comment on `WatchSink._closed` that states why the
unlocked flag is safe: it changes only from false to true, and the owner-thread step checks the
sink and the watch again before it dispatches.

**Status**: ✅ Completed (checked on macOS; the Linux and Windows jobs of the feature branch run
the same code, because `watchdog` selects the observer, not this module)

**Changed**:

- `src/pycordis/fs/watchdog.py` (NEW, 594 lines): `WatchdogProvider`, `WatchdogConfig`,
  `WORKER_NAME`, `HAS_WATCHDOG`, and the `ImportError` text for a base install. One `_Dispatch`
  handler per connection applies the compiled filter and starts one report of the watched path;
  one `_Runner` per provider generation owns the worker thread and the `Observer`, schedules a
  path with `recursive=True` and `follow_symlink=True`, reports `ready` once that schedule
  returns, and stops the observer when the queue is empty and no connection is live. A provider
  with no watch holds no runner, so it holds no thread.
- `pyproject.toml`: the `watchdog` extra (`watchdog>=7.0.0`), and `watchdog` in the `dev` group.
- In `WatchdogProvider.watch`, the scheduled path and the paths the handler compares are the
  `os.path.realpath` form of the watch path. The operating system names a change by its resolved
  path, so a watch path that goes through a symbolic link compared equal to no event, and the
  watch reported nothing (`test_a_watch_of_a_path_through_a_linked_directory_reports`). The report
  still names the path the watch holds, which is the path the caller passed.
- `src/pycordis/fs/_watcher.py`: the comment on `WatchSink._closed` (the carried item above).
- A worker whose observer fails to start gives the error to each queued watch, completes each
  queued release, and detaches itself, so no watch waits for a worker that is gone.
- The worker receives the provider lock and a detach function, and does not read the private
  members of the provider. `WatchdogConfig` is a frozen dataclass, as `ProviderConfig` is.
- `docs/architecture.md`: rows `fs-watchdog` (the two-thread shape, the report path, the filter
  compilation, and platform failures) and `fs-watch-ready` (no scan step, one owner-thread step
  per report); the `hmr-watch` row states the `fs` service as it now exists.
- `conformance/ledger.toml`: 73 `fs-node` entries reviewed — 17 `ported`, 22 `adapted`, 19
  `not-applicable` with a note, 15 file-operation symbols back to `pending`; each non-`pending`
  entry carries its inventory `hash`.
- `docs/user_guide.md`: "The watchdog provider" in the "Watch files" section, with an example that
  disposes the watch it starts (the first version left a watchdog worker thread running, and
  the `doc_examples` test asserted no output from it), and prose naming the `ready` event.
- `docs/getting_started.md`, `README.md`: install lines for `pycordis2[watchdog]`, and the
  feature bullet.

**Tests**:

- `tests/test_fs_node_watch.py` (NEW): 31 cases with module-level `slow` and a `skipif` on the
  extra. One fixture mounts one provider for each test, ends every watch of the test, and
  waits for the worker to exit. The negative cases drain the replay of the first stream before
  they assert.
  - A watch of a path through a symbolic link to a directory. The case builds its own link,
    because `pytest` resolves `tmp_path`.
  - A watch of a file that does not exist yet, `ready` reported once, a failure of `schedule`
    reaching the `error` listeners, and one report for a burst of events.
  - A watch whose observer does not start gets the error, can end, and leaves no worker thread.
    The test fails when the start failure is not handled.
- `tests/test_fs.py`: four listener-dispatch cases (a listener added during a dispatch; removed
  and added again; added and removed; an `error` listener removed during the dispatch), and a
  `caplog` check on the failing-`error`-listener case. 17 cases carry `upstream` marks with
  `fs-node` ids here, and `tests/test_fs_node_watch.py` carries the other 11.
- Checked here: `uv run pytest` (1892 passed), `uv run pytest tests/test_conformance.py`, and
  `uv run ruff check .` and `uv run ruff format --check .` are clean.

**Deviations**:

- A report of a change of a watched file names the path of the watch, where the plan's Events
  bullet had the `watchdog` event path, which is the parent directory for a change below a
  watched directory. Every report names the path the watch holds, which is Decision 1: a
  listener never sees a path it did not ask for. See row `fs-watchdog`.
- A `FileMovedEvent` starts a report when its source reaches the watch, or when its destination
  does, where the plan had only the destination. The macOS observer names the moved path as the
  source, so a move of the watched path away has no event at the destination; and a rename that
  replaces a watched file names a temporary path as the source, so only the destination reaches
  the watch. One rule covers both: does either path reach the watch.
- A `FileCloseEvent` starts no report, as the plan says. The first build reported `closed` as
  well; the macOS observer gives a `modified` event for every content write too, so a report is
  never lost. A `watchdog` synthetic event starts no report either: it is the handler's guess
  about a rename, not a notification.
- A `DirModifiedEvent` for the watched directory starts a report for a watch with no `filter`,
  and starts none for a watch with one, because a `filter` names entries below the directory.
  Upstream marks this interaction `filter = "not-applicable"`: its watch reports the changed
  entry, so the question does not arise there. pycordis states the rule and tests it.
- One report per connection per 50 ms window, where upstream reports each event (row
  `fs-watch-ready`): see `test_several_reports_of_one_file_cause_one_change`. Two watches of one
  path give one report each.
- The plan's ledger kind `not-portable` is not one of the statuses the conformance checks
  accept. The delivery cases the plan listed there are `adapted` or `not-applicable` with a
  note, on the rows `fs-watchdog` and `fs-watch-ready`. The `fs-node/src/{error,index}.ts`
  file-operation symbols, and the `IsADirectory` and `NotADirectory` codes, are `pending`: they
  belong to the port of the file operations, which has no code and no test yet. The drafted row
  `fs-error-codes` became unnecessary once those two entries went back to `pending`, so it is
  not in the table, and the error text of the provider is part of `fs-watchdog`.
- `tests/test_fs_threading.py` is unchanged, though the increment listed it. `WatchSink` already
  states and tests the thread rule (increment 1), and this provider reports only through a sink.
  The worker-thread lifecycle cases need the provider, so they are in
  `tests/test_fs_node_watch.py`, which holds the worker-name check.
- The extra is `watchdog>=7.0.0`, the release this environment resolves, not the `>=7.1.0` of
  the plan. Increment 3 keeps one inotify file descriptor per provider, so the
  `max_user_instances` reason belongs to increment 4: raise the bound there if a Linux run shows
  that one emitter needs its own instance.
- The schedule walk is absent, as planned: the recursive strategy on every observer leaves an
  excluded directory watched, and on Linux that costs one inotify entry per directory.
- Each report window starts one unnamed `threading.Timer` thread. It ends within the window
  and `release` cancels it, so no thread remains after the last watch. Increment 4 rewrites the
  worker, and it decides there whether the worker owns one timer in place of a thread for each
  report (see Increment 4, carried items).
- `pycordis.fs.watchdog` is a new public module, and `pycordis.fs` does not re-export from it, so
  a base install never imports `watchdog`. Import it as
  `from pycordis.fs.watchdog import WatchdogProvider`.

**Manual validation**, run with `uv run python <file>`. The watched directory exists before the
watch, so the first stream has nothing to replay:

```python
import pathlib, shutil, threading, time
from pycordis import Context, ImmediateScheduler
from pycordis.fs import FsService
from pycordis.fs.watchdog import WORKER_NAME, WatchdogConfig, WatchdogProvider

base = pathlib.Path("/tmp/pycordis-demo")
shutil.rmtree(base, ignore_errors=True)
(base / "notes").mkdir(parents=True)

scheduler = ImmediateScheduler()
ctx = Context(scheduler)
ctx.use(FsService)
provider = ctx.use(WatchdogProvider, WatchdogConfig(mount=str(base)))
fs = ctx["fs"]


def workers():  # the provider starts no thread before the first watch
    return [t.name for t in threading.enumerate() if t.name == WORKER_NAME]


def serve_for(seconds=2.0):  # run the owner-thread scheduler, so posted events dispatch
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            scheduler.serve(lambda: False, timeout=0.1)
        except TimeoutError:
            pass


print("threads after load:", workers())  # []

seen = []
watch = fs.watch(base / "notes")
watch.on("ready", lambda: print("ready"))
watch.on("change", seen.append)
serve_for(0.5)
print("threads after the watch:", workers())  # ['pycordis-fs-watchdog']
serve_for()  # "ready" prints

(base / "notes" / "a.md").write_text("1")
serve_for(5)
print("reports:", seen)  # one or two reports of '/tmp/pycordis-demo/notes'

filtered_seen = []
filtered = fs.watch(base / "notes", filter=["*.md"])
filtered.on("change", filtered_seen.append)
serve_for()
filtered_seen.clear()
(base / "notes" / "b.txt").write_text("1")
serve_for(2)
print("filtered watch after a .txt write:", filtered_seen)  # []
(base / "notes" / "a.md").write_text("2")
serve_for(5)
print(
    "filtered watch after a .md write:", filtered_seen
)  # ['/tmp/pycordis-demo/notes']

end = watch.dispose()  # a Deferred
scheduler.serve(lambda: end.done(), timeout=5)
end2 = filtered.dispose()
scheduler.serve(lambda: end2.done(), timeout=5)
serve_for()
print("threads after both watches end:", workers())  # []

end3 = provider.dispose()  # the provider fiber
scheduler.serve(lambda: end3.done(), timeout=5)
serve_for()
print("threads after the provider ends:", workers())  # []
```

A watch started after the provider fiber ends raises `FsError` with the code `NoProvider`,
because no mount serves the path. Load the provider again to start a new generation of watches.

### Increment 4: Skip excluded directories

**Goal**: on an observer that needs one OS watch for each directory, `WatchdogProvider` watches
only the kept directories, and follows directory creation, moves, and deletion

**Files**: `fs/watchdog.py` (~120), `test_fs_node_watch.py` (~120)

**Validation**: the Linux CI job of the feature branch, or `uv run pytest
tests/test_fs_node_watch.py tests/test_fs_threading.py` in a Linux container. On Linux in
`uv run python`: watch a directory that holds an excluded `.venv` with many subdirectories,
and see that `/proc/self/fdinfo/<fd>` of the inotify descriptor lists only the kept
directories. Create a kept directory with a file in it, then modify the file, and see a
`change` for it. macOS and Windows run the recursive strategy, so the local suite on macOS
does not reach this code.

**Docs**: the `WatchdogProvider` docstring (the two strategies, the threads); the
`fs-watchdog` row

**Carried from increment 3**: the report window of a connection starts a `threading.Timer`
thread for each report. As the worker now handles directory events, let the worker own the
report timers (one thread for all connections), and keep the check that no thread remains after
the last watch. Keep this only if it makes the code smaller.

**Status**: ⏳ Not started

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

**Status**: ⏳ Not started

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

**Status**: ⏳ Not started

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
