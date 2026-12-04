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

**Carried from increment 1**: a `#` comment on `WatchSink._closed` states why the unlocked flag
is safe: it changes only from false to true, and the owner-thread step checks the sink and the
watch again before it dispatches.

**Status**: ✅ Completed (checked on macOS; the Linux and Windows jobs of the feature branch run
the same code, because `watchdog` selects the observer, not this module)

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

- A report names the path the watch holds, not the `watchdog` event path (Decision 1); see
  `fs-watchdog`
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

**Changed**:

- `src/pycordis/hmr/_service.py` — `WatchConfig`, as "Hmr watch (Decisions 5, 7)" describes:
  `enabled` (default `False`), `files` (default `fs.DEFAULT_WATCH_FILES`, which is
  `('.', '!**/.*', '!**/__pycache__')`), `debounce` in seconds (default `0.1`); `HmrConfig.watch`.
  `Hmr.__init__` runs `ctx.inject(["fs", "timer"], self._start_watch)` when `enabled` is set and
  `files` is not empty. `Hmr._start_watch` loads the watch state under the name `hmr.watch`, and
  needs no cleanup of its own: the watch fiber, its handles, and its debounce fiber are effects of
  that load, and a handle made before a failed handle is undone too.
- `src/pycordis/hmr/_service.py` (`_Watch`) — one `fs.watch` per `Hmr` scope entry, with
  `filter=files`; one debounce timer, made once from the `timer` service API before the watches,
  with `DEBOUNCE` from the test file used by each case (0.05 seconds); `_on_change` adds the path
  and restarts the wait, so only the last report of a window arms the timer; `_flush` reloads one
  window: `reconcile` with the retained paths and the stashed paths, the whole batch kept and one
  warning logged when `reconcile` rejects, one warning listing each skipped module and its reason,
  and `retry_paths` keeping the paths of an aborted unit for the next window; each flush waits for
  the flush before it, and the first starts one step after the debounce callback, because
  `reconcile` rejects a call made in the synchronous part of a running transaction
- `src/pycordis/hmr/_modules.py` — `module_files`, `containing_root`, `retry_paths`: the paths a
  retry needs again, from the modules of an aborted unit. `match_roots` now calls `containing_root`,
  so the whole-segment rule has one place
- `src/pycordis/hmr/__init__.py` — `WatchConfig` in the exports
- `tests/fs_fakes.py` — `FakeFs` and `FakeFsWatch`: the in-test `fs` service. `FakeFs.watch` records
  each call as a `FakeFsWatch` (path, options, listeners) in the list `watches`, and `FakeFs.change`
  reports a path to each recorded watch whose path is that path or lies above it, by whole path
  segments. The fake does not apply the filter, does not check a path, and does not remove a listener
  when the fiber of its component ends
- `docs/user_guide.md` ("Reload modules" — `HmrConfig.watch`) and `docs/architecture.md` (the
  `hmr-watch` row: `omission` becomes `adaptation`, with the scope-entry reason and the default
  `files` reason)
- `conformance/ledger.toml` — 25 rows: 7 `ported` cases, 9 `not-applicable` `hmr/watch.spec.ts`
  cases, each with its reason, 9 `hmr/tests/watch.spec.ts` helper rows, each naming the fake service
  or the Python case, and `hmr/src/index.ts:Hmr._watch` `adapted` to `pycordis.hmr._service._Watch`.
  `hmr-watch` is now named only by the adapted row

Three files that the **Files** line did not list carry part of the increment: `hmr/_modules.py`
(the retry rule joins the other module-path rules), `tests/fs_fakes.py` (the in-test service that
increment 5 needs first), and `docs/architecture.md` (the `hmr-watch` row).

**Tests**: `tests/test_hmr_watch.py` — 14 cases from 10 test functions. Only the two cases that use
the `watchdog` provider and the case for the default scope (the module graph reads the working
directory, which takes 0.16 seconds in a full run) are marked `slow`. Each case writes its module
files with the `plugins` fixture of `tests/hmr_fixtures.py`, which gives a fresh directory on
`sys.path` and sets `sys.dont_write_bytecode`: without that, a saved file with the same size and the
same modification second as the file before it is read from the old bytecode, and the case sees no
reload. The `plugins` fixture gives a resolved path, so the path of a reported change equals the
path that `Hmr` computes for the module file. The on-disk case mounts `FsService` with the
`WatchdogProvider` provider of `pycordis.fs.watchdog`, waits 0.5 seconds before it saves the file, so
the provider's first poll reports no older file, and then runs `pump`, which serves the scheduler and
advances the manual clock until the read of the component gives the new value. Each case ends its own
root context, and an autouse fixture ends the contexts that a case left and asserts with
`no_hmr_is_taken` that no `Hmr` instance stays active in the process, so case order does not matter.
The real-clock case makes its own `ThreadingClock` and closes it after the root context is ended: the
thread of that clock lives with the name `pycordis-clock` until it is closed, and the clock case
`test_a_closed_threading_clock_stops_its_thread_and_rejects_new_calls` of `tests/test_timer.py` fails
when a thread of that name is left in the process.

| Case | Upstream case |
|---|---|
| `test_the_watch_covers_the_scope_directories_with_the_configured_filter` (4 cases: two scope directories, no scope, empty `files`, `enabled` off) | `hmr/watch.spec.ts::Hmr with fs::watches \`files\` in \`base\``, `…::base::defaults to the working directory without a context directory`, `…::does not watch with empty \`files\`` |
| `test_the_changes_of_one_debounce_window_reload_in_one_transaction` | `…::reconciles the changes of one debounce window in one transaction` |
| `test_a_failed_batch_retries_its_paths_with_the_next_one` (2 cases: the change is reported as files, or as the directory above them) | `…::retries the changes of a failed batch with the next one` |
| `test_a_change_of_a_host_module_only_reports_the_change` | `…::only reports a change to a host module` |
| `test_a_file_change_on_disk_reloads_the_component` | `…::reloads a component when its file changes on disk` |
| `test_the_watch_reloads_with_a_real_clock` | none — see below |

`test_the_watch_reloads_with_a_real_clock` has no `upstream` marker, because it ports no upstream
result: upstream waits for a poll of `fs.watch`, which `pycordis.fs.watchdog` does not have. The case runs the provider, the clock of the `timer` service, and
a loop that serves the scheduler, and waits for the read of the component to give the new value. The
helper `serve(root, seconds, until=…)` serves until a condition holds, because the end of a root
context whose provider runs a worker thread finishes on work that thread submits.

Five test functions have no upstream case: `test_the_watch_loads_when_both_services_exist` (no service, no
watch, and the load reported as failed), `test_a_transaction_that_rejects_keeps_its_whole_batch`,
`test_a_window_that_opens_while_a_transaction_runs_waits_for_it`,
`test_the_watch_ends_with_the_service` (a window that is open when the fiber of `Hmr` ends does not
reload, and a later report starts none), and the real-clock case above.

Each rule of "Hmr watch (Decisions 5, 7)" fails a case when it is removed, except one: the `_flush`
return for a window that holds no path. Removing the `files` test from the `enabled` gate fails the
empty-`files` case, and removing the `enabled` test fails the `enabled`-off case; arming the debounce
only for the first change of a window fails the batch case, which reports a second change inside the
window; matching a retry path by equality only fails the directory case of the retry test; a debounce
timer that the fiber of `Hmr` does not own fails the case of the end of the service; asking `fs.watch`
without `files` fails 3 cases; dropping the `retry_paths` call fails the retry case; not keeping the
batch when `reconcile` rejects fails the rejection case; and letting a flush start without waiting
for the flush before it fails the waiting case.

**Deviations**:

- The scope path is used as written, not resolved: `pycordis.hmr` does not import `pycordis.fs`, and
  the `fs` service resolves names through its providers (Decision 5). `pycordis.hmr` imports
  `pycordis.fs` for types only, as "Implementation References" states, checked by
  `tests/test_architecture.py`.
- The scope path must be the path part of a mounted provider. When no provider covers it, the watch
  load fails with `FsError` `NoProvider`, and `Hmr` runs on with no watch. The behaviour comes from
  the `fs` service, not from the watch, and is not covered by a case here: upstream has no provider
  roots of its own to compare with.
- `_Watch` is a class loaded as the component `hmr.watch`, and its name is registered with
  `register_component`. The plan named no component; the design section describes "a named load", and
  a component makes the watch an ordinary part of `Hmr`, whose effects end with `Hmr`.
- `files` reaches the `fs` service as `WatchOptions.filter` on each watch, so every report that
  arrives already matches, and the watch state runs no second filter. Upstream checks the changed path
  with `files` in the component as well, because its watch is shared and reports every event.
- The debounce timer is made once, from the `timer` service API, in the fiber that the `timer` service
  gives, as "Watch semantics to keep" requires.
- The upstream case `…::retries the changes of a failed batch with a batch queued behind it` has no
  Python form. It starts its second `reconcile` from a module top level `await`, which module
  evaluation in Python has none of, and `Hmr.reconcile` rejects a call from a fiber of a running
  transaction, so a second call cannot run beside the first. Two cases give the rule in Python form:
  `test_a_window_that_opens_while_a_transaction_runs_waits_for_it` (a window that opens while a
  transaction runs flushes after that transaction, which the test holds open in the unload hook of a
  component), and `test_a_transaction_that_rejects_keeps_its_whole_batch` (upstream's rejection comes
  from its fake service having no provider for the path, which the `fs` service here answers at the
  start of the watch; the case makes `reconcile` reject instead, through the queued errors of the test
  helper).
- A case whose provider stops a worker thread on that thread ends its root context only when the
  scheduler serves the rest of that end. The two cases that use the real provider therefore finish with
  `serve(root, 0.2)`; without it, the `Hmr` slot of the process stays taken for a short time.
- One warning names a host-module change (`skipped changes, which apply after a restart:` then the
  module, `host module`, and its reason), one names skipped modules, and one names an unload failure.
  Upstream text is kept where upstream has it.
- The `base` pair (`watchBase`, `watchPath`), the `node_modules` default, the `package.json` manifest
  watch, the `package.json` shadowing case, and the `path.resolve` and `URL` forms of `base` are
  `not-applicable`, each with a note in `conformance/ledger.toml`. The nine rows of
  `hmr/tests/watch.spec.ts` are the upstream test helpers; the note on each names the fake service in
  `tests/fs_fakes.py` or the Python case.
- Upstream names the disk case in its `hmr.spec.ts` form too; the ledger row is
  `hmr/watch.spec.ts::Hmr with fs::reloads a component when its file changes on disk`, and the case
  uses that marker.
- A host with live events drives its own scheduler, so nothing here can run the debounce for it: the
  scheduler serves the report of the provider, the send of the debounce, and the flush. The case
  `test_the_watch_reloads_with_a_real_clock` and the second session of **Manual validation** give that
  shape: `FsService` with a `WatchdogProvider` for the scope directory, `ThreadingClock` as the root
  `CLOCK` (the clock the `timer` service builds its debounce timer on), and
  `root.scheduler.serve(...)` in the host loop. A host that serves no scheduler gets no reload, because
  both the report and the send of the debounce reach the context as work for the owner thread.

**Manual validation**:

```bash
uv run pytest tests/test_hmr_watch.py tests/test_hmr_reconcile.py tests/test_conformance.py -q
uv run pytest tests/test_hmr_watch.py -q -p no:randomly
```

Watch with the fake service and a manual clock. Save this as `m1.py`, then run `uv run python
m1.py`: the last line prints `new`, which is the value the reloaded module gives.
`sys.dont_write_bytecode` matters: the two files have the same size, so a saved `.pyc` file would
otherwise be read instead of the new source.

```python
import importlib, logging, pathlib, sys, tempfile

sys.dont_write_bytecode = True
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
sys.path.insert(0, "tests")
from fs_fakes import FakeFs

from pycordis import Context, ImmediateScheduler
from pycordis.hmr import Hmr, HmrConfig, WatchConfig
from pycordis.timer import CLOCK, ManualClock, TimerService

SRC = """MARK = {marker!r}


def apply(ctx, config=None):
    ctx.on("hmr-manual/check", lambda: MARK)
"""

d = pathlib.Path(tempfile.mkdtemp()).resolve()
sys.path.insert(0, str(d))
(d / "manual_mod.py").write_text(SRC.format(marker="old"), "utf-8")

root = Context(ImmediateScheduler())
clock = ManualClock()
root.provide(CLOCK, clock)
root.use(TimerService)
root.use(FakeFs)
watch = WatchConfig(enabled=True, files=("*.py",))
root.use(Hmr, HmrConfig(scope=(str(d),), watch=watch))
root.use(importlib.import_module("manual_mod").apply)
print("before:", root.bail("hmr-manual/check"))
print("watches:", [(w.path, w.options.filter) for w in root["fs"].watches])
(d / "manual_mod.py").write_text(SRC.format(marker="new"), "utf-8")
root["fs"].change(str(d / "manual_mod.py"))
clock.advance(0.1)
print("after:", root.bail("hmr-manual/check"))
root.fiber.dispose()
```

The log shows `watching ['*.py'] in <dir>` when the watch loads and `reload component at manual_mod`
when the flush reloads it. The line `reload component at manual_mod` also comes once at the start,
when `Hmr` first reads the module. `change detected at <path>` is the debug line for the report.

The real event source, with a clock that waits on a thread and a host loop that serves the
scheduler. The provider of `pycordis.fs.watchdog` needs the watchdog extra
(`uv sync --extra watchdog`). Save this as `m2.py`, then run `uv run python m2.py`: the last line
prints `new`. The provider thread and the timer thread give their work to the owner thread, which
is why the loop calls `serve`. `root.use(TimerService)` is needed: with no `timer` service, the
watch starts no timer, and its injected fiber reports the load as failed.

````python
import importlib, logging, pathlib, sys, tempfile, time

sys.dont_write_bytecode = True
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

from pycordis import Context, ImmediateScheduler
from pycordis.fs import FsService
from pycordis.fs.watchdog import WatchdogConfig, WatchdogProvider
from pycordis.hmr import Hmr, HmrConfig, WatchConfig
from pycordis.timer import CLOCK, ThreadingClock, TimerService

SRC = """MARK = {marker!r}


def apply(ctx, config=None):
    ctx.on("hmr-live/check", lambda: MARK)
"""

d = pathlib.Path(tempfile.mkdtemp()).resolve()
sys.path.insert(0, str(d))
(d / "live_pkg").mkdir()
(d / "live_pkg" / "__init__.py").write_text(SRC.format(marker="old"), "utf-8")
(d / "live_pkg" / "impl.py").write_text("from . import MARK\n", "utf-8")

root = Context(ImmediateScheduler())
clock = ThreadingClock(root.scheduler)
root.provide(CLOCK, clock)
root.use(TimerService)
root.use(FsService)
WatchdogProvider(root, WatchdogConfig(mount=str(d)))
root.use(Hmr, HmrConfig(scope=(str(d),), watch=WatchConfig(enabled=True, files=("*",))))
root.use(importlib.import_module("live_pkg").apply)


def wait(seconds: float, condition=lambda: False) -> None:
    """Serve the scheduler until `condition` holds or `seconds` pass."""
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        try:
            root.scheduler.serve(lambda: False, timeout=0.1)
        except TimeoutError:
            pass


print("before:", root.bail("hmr-live/check"))
wait(0.6)  # the first poll of the provider reports no file written before it
(d / "live_pkg" / "__init__.py").write_text(SRC.format(marker="new"), "utf-8")
wait(5.0, lambda: root.bail("hmr-live/check") == "new")
print("after:", root.bail("hmr-live/check"))
root.fiber.dispose()
clock.close()  # the code that made the clock closes it, after the context is ended
````

The log shows `watching ['*'] in <dir>` for the watch of the scope directory and
`reload component at live_pkg` for the reload. The same path with a manual clock runs in the suite,
so the two logs can be compared line by line:

```bash
uv run pytest tests/test_hmr_watch.py::test_a_file_change_on_disk_reloads_the_component -q -s -o log_cli=true -o log_cli_level=DEBUG
```

The log shows `watching ...`, then `change detected at <dir>/<name>.py`, then
`reload component at <name>`.

The three failure paths need no session of their own, because a case covers each of them: no service
(`test_the_watch_loads_when_both_services_exist`), an invalid new file
(`test_a_failed_batch_retries_its_paths_with_the_next_one`), and a host module
(`test_a_change_of_a_host_module_only_reports_the_change`).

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
