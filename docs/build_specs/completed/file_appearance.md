# Build Spec: Report a File That Appears

**Status**: ✅ Completed. The scope includes the files that a directory brings into the watch or takes out of it (Decision 2). The maintainer approved Decisions 1 to 6. The maintainer posts the reply on issue #30.

**Reference**: [#30 `pycordis.fs` (`WatchdogProvider`): a new file is often not reported, and a file moved in from outside the watch never is](https://github.com/uclatommy/pycordis/issues/30)

## Goal

Make `WatchdogProvider` report a `change` for each file that appears at a watched path or
leaves it, also when a directory brings the file in or takes it away, on every platform. Make
this rule part of the `FsProvider.watch` contract.

## Architecture

### The defect

Invariant: when the content at a watched file path can differ from what a listener last read,
the listener gets at least one `change` for that path.

`_Dispatch.dispatch` in `fs/watchdog.py` decides what to report from the event type that the
observer gives. Before Increment 1 it reported `modified`, `deleted`, and `moved`, and it dropped
a file `created`. The reason in its docstring was "a write reports its own modification". The
platform does not keep that rule:

- **Windows, `watchdog` 7**: `winapi._parse_extended_event_buffer` marks a
  `FILE_ACTION_MODIFIED` record as an attribute change when
  `LastChangeTime > LastModificationTime`. The first write of a new file often meets that
  condition. The events of the file are then `created` + `attrib`, with no `modified`, and the
  provider drops both.
- **Every platform**: a file that moves in from a directory outside the watch gives one
  `created` event for the destination (`inotify` gives a `created` for an unpaired
  `IN_MOVED_TO`, and `read_directory_changes`, `fsevents`, and the polling observer give a
  `created` too). It gives no `modified`. Only `inotify` with `generate_full_events` gives a
  `moved` event with an empty source, which the provider reports already.

The same fault applies to the files of a directory. The observer gives one event for the
directory and no event for the files in it, and `dispatch` treats each event of a directory as
no change:

- **A directory that arrives** (moved in from outside, or renamed inside the watch) gives one
  `created` event of the directory, or the destination of a `moved` event. The tree observers
  (`fsevents`, `read_directory_changes`) add synthetic `created` or `moved` events for its
  files (`watchdog.events.generate_sub_created_events`, `generate_sub_moved_events`), which the
  provider drops. The provider gives the per-directory observers (`inotify`, `kqueue`, polling)
  schedules that are not recursive, so they add no events. On a per-directory observer, a file
  that is written in a new directory before the provider schedules the directory gives no
  event at all.
- **A directory that leaves** (moved out, or renamed inside the watch) gives one `deleted`
  event of the directory, or the source of a `moved` event. No observer gives an event for its
  files: they are gone when the event arrives. Windows names a removed path as a deleted file
  (`read_directory_changes.WindowsApiEmitter.queue_events`: the event has no type), so on
  Windows the file rule reports the directory path already, and on the other platforms nothing
  reports.

The fault is that the label of the platform event decides the report, and not whether a file
is at the path. Deletion already follows the other rule: a file that leaves is a change on
every platform (the `fs-watchdog` divergence). Appearance is the other half of that rule, and a
directory that moves is the same rule for many files with one event.

### The rule

```mermaid
flowchart LR
    E[file event] --> M{type}
    M -- modified, deleted, created --> R[report src_path]
    M -- moved --> B[report src_path and dest_path]
    M -- attrib, closed, opened --> N[no report]
    S[synthetic event] --> N
    D[directory event] --> K{side}
    K -- deleted, moved source --> L[report the directory path, follow schedules]
    K -- created, moved destination --> W[worker walks the directory, reports its kept files, follows schedules]
```

- A file `created` event that is not synthetic reports its `src_path` through `_report`, with
  the same 50 ms `_ReportWindow` as the other events. A file that is created and then written
  in one window gives one `change`. A file that is created and then deleted in one window gives
  one `change`, and the listener finds no file at the path.
- `attrib`, `closed`, `closed_no_write`, and `opened` stay dropped (Decision 1). The new rule
  covers the Windows case with no `attrib` rule, because the `created` event reports the file.
- A directory that leaves the watch (a `deleted` event, or the source of a `moved` event)
  reports one `change` that names the directory, when the filter keeps the directory
  (Decision 6). The change of a directory covers each file at or below its path.
- A directory that arrives (a `created` event, or the destination of a `moved` event) goes to
  the worker. The worker walks it and reports each file below it that the filter keeps
  (Decision 5). On a per-directory observer, the same walk puts each kept directory on the
  observer before it reads the files of that directory, so a file that is written during the
  walk has an event or is in the walk. A new empty directory reports nothing.
- Synthetic events stay dropped. The walk of the worker gives the same files on every
  observer, and the handler reads no directory.
- `_report` keeps the ownership of the path rules: whether the watch holds the path, the
  watched-file case, and the filter. `dispatch` only selects the events that are changes.

### The public contract

`FsProvider.watch` is the contract that every provider follows, `BaseProvider` and test
providers included. After Increment 1, its docstring states that a file that appears at or
below the location is a change. After Increments 2 and 3, it states that:

- a file that a directory brings into the location is a change of that file, and
- a directory that leaves the location is one change that names the directory. A listener
  reads the change of a directory as a change of each path at or below it.

A watch of a file does not change: it reports only its own path. The same rule goes into
`WatchSink.change`, the `WatchdogProvider` docstring, and the user guide. This is a change of
documented public behavior (Decision 4).

### Sibling cases

| Case | Before this spec | After this spec |
|---|---|---|
| New file, one write (`write_text`) | Reported only if the platform labels the write `modified` | Reported |
| Delete, then write again at the same path | As above | Reported |
| File moved in from outside the watch | Never reported | Reported |
| Rename inside the watch (atomic write) | Reported | Reported, no change |
| `touch` or `chmod` only (`attrib`) | Not reported | Not reported |
| Directory with files moved in from outside the watch | Not reported | Each kept file reported |
| File written in a new directory before its schedule stands (per-directory observer) | Not reported | Reported, through the walk |
| New empty directory (`mkdir`) | Not reported | Not reported: the walk finds no file |
| Directory moved out of the watch | Not reported (Windows: the directory path, through the file rule) | The directory path |
| Directory renamed inside the watch | Not reported | The old directory path, and each kept file at the new path |
| Directory deleted with its files (`rmtree`) | Each file, through its own `deleted` event | Each file, and the path of each removed directory that the filter keeps |
| Empty directory removed (`rmdir`) | Not reported (Windows: the directory path) | The directory path: the observer cannot tell a deletion from a move out |
| A directory that the filter does not keep, moved in or out | Not reported | Not reported |
| A directory that the filter keeps, with no kept file below it, moves out (filter `["*.py"]`, directory `sub`) | Not reported | The directory path: the filter keeps a directory when a later pattern can lead below it; documented extra report (Decision 6) |
| A tree that arrives directory by directory on a tree observer (an archive is extracted) | Not reported | Each kept file, at least once: each directory `created` event starts a walk (Decision 5) |
| Windows: a directory that leaves | The directory path, if the filter keeps it as a file | The same: the event has no type, so the filter tests the path as a file; documented limit |
| The watched directory itself, deleted or moved | Not reported | Not reported; out of scope (Decision 2) |

## Decisions

The maintainer approved each recommendation, and changed the scope of Decision 2 after
Increment 1.

1. **Default rule, not an option.** The issue offers `WatchOptions.created: bool = False` as an
   alternative.
   - Problem: a client must know about the gap to ask for the fix, and a test provider on
     `BaseProvider` cannot show the gap, so the client's tests pass while the real provider
     drops the event.
   - *Recommendation*: report `created` by default, with no option. Keep `attrib` dropped: it
     does not fix a file moved in from outside, and it adds reports for a metadata change only.
2. **Scope: file events, and the files that a directory brings or takes away.** The first
   approved scope was the file events only, with a separate issue for the directory case. The
   maintainer moved the directory case into this spec (Increments 2 and 3), so no follow-up
   issue opens.
   - Out of scope: the watched directory itself, when it is deleted or moved. The observer
     ends its schedule (`fsevents` stops its emitter, and `inotify` gets `IN_DELETE_SELF`), so
     the case is the end of a watch, not a change below it. `_Connection.entry_of` has no
     schedule above the watched directory, so its event reports nothing, as before.
3. **Divergence record.** Upstream `watchPath` (`fs-node/src/watcher.ts`) passes on only the
   chokidar `change` event and drops `add`, `unlink`, `addDir`, and `unlinkDir`, so upstream
   never reports a new file or a directory that leaves. No contract property in
   `docs/architecture.md` covers the `fs` package, so an `improvement` row has no contract ID
   to name.
   - *Recommendation*: extend the `fs-watchdog` `adaptation` row. Its reason for deletion ("one
     rule gives one result on every platform") applies to appearance and to a directory that
     moves. Do not add a row. The ledger entry `fs/src/watcher.ts:WatchEvents` stays `ported`:
     the event names and their arguments do not change, and the rule of which events are
     changes is the provider rule that `fs-node/src/watcher.ts:watchPath` and the
     `fs-watchdog` row record. Deletion already follows this pattern.
4. **Release level.** The documented behavior of `FsProvider.watch` and `WatchSink.change` in
   the public module `pycordis.fs` changes: a listener gets reports that it did not get before,
   a `change` can name a directory, and a custom provider must report a file that appears and
   a directory that leaves.
   - *Recommendation*: minor. The release branch is `release/0.5.0`.
5. **A directory that arrives: the worker walks it.**
   - Problem: only the tree observers give events for the files of a directory that arrives,
     and those events are synthetic. The per-directory observers give none, and a file that is
     written before the schedule of its directory gives no event on any per-directory
     observer.
   - Option A: report the synthetic file `created` and `moved` events. Only the tree observers
     give them, so the per-directory observers still lose the files, and the rule "a synthetic
     event reports nothing" gets an exception.
   - Option B: the worker walks a directory that arrives and reports each file below it that
     the filter keeps.
   - *Recommendation*: B. One rule gives one result on every observer, the synthetic-event
     rule stays, and the handler still reads no directory. `_DirectoryStrategy.follow` walks
     the arriving directory already to schedule its kept directories; the same walk gives the
     files. A new empty directory reports nothing. Cost: the tree observers read the arriving
     tree, pruned by the filter, which they do not do now. A tree observer gives a real
     `created` event for each directory of a tree that arrives directory by directory, and
     each event starts a walk, so the worker can read a subtree once for each directory above
     it. A walk that takes longer than the report window can report a file two times. The
     maintainer accepted this cost: the invariant is at least one `change`, and the
     `WatchdogProvider` docstring states the cost.
6. **A directory that leaves: one change that names the directory.**
   - Problem: the files of a directory that leaves are gone when its event arrives, and the
     provider keeps no list of files, so it cannot name them.
   - Option A: keep a list of the kept files of each connection, made at connect and updated
     by each event. The tree observers would read the whole tree at connect, which they do not
     do now, and a list that misses one event gives a wrong report.
   - Option B: report one `change` that names the directory, and state in the contract that
     the change of a directory covers each path at or below it.
   - *Recommendation*: B. `Hmr.reconcile` reads its paths that way already ("absolute paths of
     files or directories"; a module changes when its file is a path or is below one), and
     Windows reports this path already through the file rule. The directory reports when the
     filter keeps it (`keep(entry, True)`): the filter keeps a file only when it keeps each
     directory above it, so a directory that the filter does not keep had no kept file. A
     deleted directory reports its path in addition to the files that its deletion removed,
     and a removed empty directory reports its path too. The provider cannot prevent these
     extra reports: `inotify`, `fsevents`, and Windows label a move out as a deletion. The
     rule is one-way: `compile_filter` also keeps a directory when a later pattern can lead
     below it, so a kept directory can have no kept file (with the filter `["*.py"]`,
     `keep("sub", True)` is true and `keep("sub/a.py", False)` is false). Such a directory
     reports its path when it leaves. The maintainer accepted this extra report, and the
     `FsProvider.watch` and `WatchdogProvider` docstrings state it.

## File Structure

```
src/pycordis/fs/
├── watchdog.py           # MODIFY: _Dispatch.dispatch reports a file created event (Increment 1)
│                         #         and a directory that leaves (Increment 2); the walk of the
│                         #         worker reports the files of a directory that arrives
│                         #         (Increment 3); the docstrings of dispatch, WatchdogProvider,
│                         #         _DirectoryStrategy.follow, and the walk
├── _service.py           # MODIFY: FsProvider.watch docstring (the appearance and departure rule)
└── _watcher.py           # MODIFY: WatchSink.change docstring
tests/
├── test_fs_watchdog_events.py  # MODIFY: handler level, deterministic
└── test_fs_node_watch.py       # MODIFY: real observer, native and one_directory
docs/
├── user_guide.md         # MODIFY: the change rule of a watch, the watchdog provider section
└── architecture.md       # MODIFY: fs-watchdog row
conformance/
└── ledger.toml           # MODIFY: target and note of fs-node/src/watcher.ts:watchPath
zensical.toml             # MODIFY: generated nav entry of this spec
```

## Implementation References

- **This repository**:
  - `_Dispatch.dispatch`, `_Dispatch._hand_off_directory`, and `_Dispatch._report`
    (`fs/watchdog.py`): the event selection, the hand-off of a directory event, and the path
    rules. `_report` tests a path with `keep(entry, False)`; a directory that leaves needs the
    same rules with `keep(entry, True)`.
  - `_Connection.entry_of`: gives the entry of a directory path as well as of a file path. It
    is also the entry rule of an arriving directory on both strategies: on a tree observer
    only the root is in `schedules`, so the parent lookup of `_DirectoryStrategy.follow`
    (`schedules.get(os.path.dirname(directory))`) finds no entry for a nested directory. A
    directory with no entry is outside the watch and reports nothing.
  - `_Strategy`, `_TreeStrategy`, and `_DirectoryStrategy`: the arrival walk and its reports
    are one rule for both strategies, so they do not go into one strategy only. The strategy
    decides only whether each walked directory goes on the observer (`_Strategy.recursive`
    already tells this). `_Strategy.follows` and `_TreeStrategy.follow` change with it.
  - `_watched_directories`: the one walk of the provider. It owns the filter pruning, the
    symbolic-link rule (follow, visit each target once), and the sorted order. It gives each
    directory before `os.walk` reads that directory, which is the order that Increment 3
    needs. `_DirectoryStrategy.follow` and `_Strategy.plan` call it.
  - `WatchdogProvider._notify`: drops a directory request when `_Strategy.follows` is false,
    which is always on a tree observer. Increment 3 needs the arrival on every observer, and
    the strategy still decides whether a schedule follows.
  - `_Runner._serve`: sends a `_DIRECTORY` request to `_Strategy.follow`.
  - `_ReportWindow`: the coalescing that gives one report for `created` + `modified`, and for
    a file that the walk and an event both name. The walk requests a report with the time of
    the provider clock (`_Runner._clock`), as `_Runner._serve` does for an event, so the
    handler tests drive it with the test clock.
  - `_Rig` and `_ManualTime` (`tests/test_fs_watchdog_events.py`): the handler rig with the
    test clock. The rig's inert observer is a `PollingObserver`, so it runs the per-directory
    strategy. It records the handlers that it gets but not the paths that it schedules; the
    arrival test needs that record, as `_Schedules` in `tests/test_fs_node_watch.py` gives it.
    The `native` harness of `tests/test_fs_node_watch.py` runs the tree strategy on macOS and
    Windows in CI, and is the only test of the tree branch of the arrival walk.
  - Tests that the directory rules change (see [Testing](#testing)):
    `test_a_directory_that_leaves_the_tree_comes_off_the_observer` (drives the departure
    events), `test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it`
    (drives the arrival events), the `directory-move` case of
    `test_an_event_that_is_not_a_change_reports_nothing` (`tests/test_fs_watchdog_events.py`),
    and `test_a_deleted_directory_comes_off_the_observer` (`tests/test_fs_node_watch.py`),
    which asserts that only the removed file reports.
  - `test_a_change_of_a_directory_entry_reports_the_changed_file` and
    `test_a_file_that_appears_in_a_watched_directory_is_reported`
    (`tests/test_fs_node_watch.py`): the real-observer test shape (`harness.make`,
    `harness.wait_for_change`, the `native` and `one_directory` harnesses).
  - `Hmr.reconcile` (`hmr/_service.py`): takes absolute paths of files or directories, and a
    module changes when its file is a path or is below one. `Hmr` scopes and excludes paths with
    `Path.is_relative_to` (`hmr/_graph.py`).
- **`watchdog` 7.1**: `generate_sub_created_events` and `generate_sub_moved_events`
  (`watchdog/events.py`) make the synthetic events (`is_synthetic=True`). `fsevents` and
  `read_directory_changes` call them for the recursive schedules that the provider gives
  them; `inotify` and `kqueue` call them only for a recursive schedule, which the provider
  does not give them.
  `WindowsApiEmitter.queue_events` gives `FileDeletedEvent` for every removed path.
- **Upstream**: `watchPath` in `fs-node/src/watcher.ts` and `WatchEvents` in
  `fs/src/watcher.ts`, at the revision in `README.md`. No upstream test covers a new file or a
  directory that moves. Upstream does not change, so no ledger hash changes.

## Key Constraints

- `dispatch` keeps one selection of the events that are changes. Do not add a second path that
  calls `_report` for `created`, or a second filter rule for a directory that leaves.
- The handler reads no directory. The report of a directory that leaves needs no read. The walk
  of a directory that arrives runs on the worker.
- One walk owns the filter pruning, the symbolic-link rule, and the order of the tree. The
  schedules of a per-directory observer and the reports of an arriving directory come from one
  pass, and each directory goes on the observer before the pass reads its files.
- The walk of the plan at connect reports nothing: a file that stands when a watch starts is
  not a change.
- A watch of a file, and a watch whose filter has no rule, report nothing for an event of a
  directory.
- A synthetic event, an `attrib` event, and an event of a directory that only changes (a
  directory `modified` event) report nothing. A test asserts each of these.
- A file that is created and written in one window gives exactly one `change`, as an edit does.
  A file that the walk and an event both name in one window gives one `change`.
- A watch of a file reports a `created` event of that file, and a `created` event of another
  entry of its directory reports nothing (the `connection.file_path` branch of `_report`).
- The filter applies to a created file, to a file of an arriving directory, and to a directory
  that leaves, as it applies to any other path below a watched directory.
- No code for the Windows naming of a removed directory: the file rule reports it, and the
  filter tests the path as a file. The `WatchdogProvider` docstring states this limit.
- `Hmr` needs no change. A new file in its scope that no loaded module uses reaches
  `reconcile`, which reloads nothing and logs no warning. A directory of loaded modules that
  leaves gives `reconcile` the directory path, which has the result of a deletion of each module
  file. The default `WatchConfig.files` (`hmr/_service.py`) excludes `__pycache__`, so the
  bytecode files that a reload writes report nothing and start no second reload. Do not add an
  `Hmr` test: the rule belongs to `reconcile` and has its test. If a run shows a reload or a
  warning for such a file, stop and report it to the maintainer.
- No `time.sleep` in the handler tests: they drive `_ReportWindow` through the test clock of
  the rig.
- A real-observer test that counts reports waits with `harness.wait_for_change(changes,
  retouch=False)`. The default wait writes the file again, and the `modified` event of that
  write makes the test pass against the code before the change.
- A test of a report that upstream does not give carries `@pytest.mark.divergence("fs-watchdog")`,
  so it is a protected test.

## Integration

- No new public name. The change is to the documented behavior of `FsProvider.watch`,
  `WatchSink.change`, and `WatchdogProvider`.
- Branch: `feature/fs-file-appears` from `develop` (with the 0.4.0 release merged in), merged
  through a pull request.
- Release: minor, on `release/0.5.0` (Decision 4).
- Reply on issue #30 when the pull request is open, after the maintainer approves the text.
  The reply covers the directory case too.

## Testing

- ✅ One new parametrized handler test, marked `divergence("fs-watchdog")`: the events of a
  new file in one window give exactly one `change`. Cases: `created`, `created` + `modified`,
  `created` + `attrib`, and `created` + `deleted`
- ✅ One new parametrized handler test: an event that is not a change reports nothing. Cases:
  a file `attrib`, `opened`, `closed`, and `closed_no_write` event, a synthetic file `created`
  event, a file `created` event that the filter does not keep, and a directory move.
  `test_a_move_of_a_directory_reports_no_change` becomes its directory-move case. A directory
  `created` event already reports nothing in
  `test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it`
- ✅ `test_a_watched_file_reports_its_own_path_for_each_side_of_a_move` is parametrized over
  the event that brings the watched file (a move onto it, a `created` of it), sends a
  `created` of another entry of the directory too, and gets a name for the broader behavior
- ✅ One new real-observer test in `tests/test_fs_node_watch.py`, marked
  `divergence("fs-watchdog")`, on the `native` and `one_directory` harnesses: a new file that
  one call writes, and a file moved in with `os.replace` from a directory below `tmp_path`
  outside the watch, each give a `change` of the file
- ✅ The `created` and `created` + `attrib` handler cases, and the move-in case of the
  real-observer test, fail against the code before the change
- ✅ `test_a_directory_that_leaves_the_tree_comes_off_the_observer` drives the departure
  events already, so it takes the report assertion (an existing test with a stronger check,
  not a new function), the `divergence("fs-watchdog")` marker, and a name for both behaviors.
  Cases that report one `change` of the directory path and take the directory off the
  observer: a directory `deleted` event, a `moved` event with an empty destination, and the
  source of a `moved` event inside the watch. Cases that report nothing and take nothing off
  the observer: a directory that the filter does not keep, and a directory event on a watch of
  a file. The `directory-move` case of `test_an_event_that_is_not_a_change_reports_nothing`
  moves into this test, and a directory `modified` event becomes a case of that test
- ✅ `test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it`
  drives the arrival events already, so it becomes the arrival test, marked
  `divergence("fs-watchdog")`, with a name for the arrival rule. The files and a nested
  directory are made under `tmp_path` before the event, and the test asserts the reports of
  the walk with no file event. Event cases: a directory `created` event, a `moved` event with
  an empty source, and a `moved` event inside the watch (which also reports its source
  directory). Tree cases: a kept directory reports each kept file below it and nothing for a
  file below a kept-out nested directory, an empty kept directory reports nothing, and a
  kept-out directory reports nothing. The nested kept directory goes on the observer, which
  the rig's record of scheduled paths shows. The second assertion of the old test (a file
  event in a kept directory reports) goes: the `created-and-kept` case of
  `test_the_events_of_a_new_file_in_one_window_report_one_change` covers that filter rule
- ✅ `test_a_deleted_directory_comes_off_the_observer` accepts the removed directories as
  reports, in addition to the removed file, and its docstring states that rule
- ✅ `test_a_file_that_appears_in_a_watched_directory_is_reported` takes the arrival cases on
  the `native` and `one_directory` harnesses: a directory with two files moved in with
  `os.replace` from outside the watch reports both files, and a file written directly after
  the `mkdir` of its directory reports. The test waits until each expected path reports, with
  no retouch, and asserts the set
- ✅ One new parametrized real-observer test in `tests/test_fs_node_watch.py`, marked
  `divergence("fs-watchdog")`, on the `native` and `one_directory` harnesses, for a directory
  that leaves: a directory moved out reports the directory path, and a directory renamed
  inside the watch reports the old directory path and the files at the new path
- ✅ The new handler cases for a directory that arrives or leaves fail against the code before
  the change
- ✅ No new `Hmr` test (see [Key Constraints](#key-constraints))
- ✅ `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, and
  `uv run zensical build --strict` (after `uv run python scripts/gen_ref_pages.py`) are clean,
  and the full suite has no unmarked slow tests

## Documentation

- **Docstrings**:
  - `FsProvider.watch`: a file that appears at or below the location is a change, also when a
    directory brings it in; a directory that leaves is one change of its path, which covers
    each path at or below it, also when the filter keeps no file below it. The sentence about
    the limit for files that a directory brings or takes away goes.
  - `WatchSink.change`: "A change is a modification, a replacement, a deletion, or the
    appearance of a file, or a directory that left the watch."
  - `_Dispatch` (class), `_Dispatch.dispatch`, and `_Dispatch._report`: which events report,
    the departure rule of a directory, and the hand-off of an arrival to the worker. The class
    docstring states "An event of a directory reports nothing", and `_report` names only a
    file.
  - `WatchdogProvider`: the report rule; the walk of an arriving directory and its cost on a
    tree observer, with the repeated walks of a tree that arrives directory by directory; the
    report of a kept directory with no kept file below it; the Windows limit for a directory
    that leaves. The sentence about the limit for files that a directory brings or takes away
    goes.
  - `_Strategy`, `_TreeStrategy`, `WatchdogProvider._notify`, `_DirectoryStrategy.follow`, and
    the walk: an arrival is work on every observer; the walk gives the files of an arriving
    directory, each directory before its files. `_TreeStrategy` states "nothing is followed".
- **User guide**: in the file watch section, the `watch.on("change", ...)` bullet (a change can
  name a directory, and a listener reads it as a change of each path below it), and the report
  rules of "The watchdog provider".
- **Architecture**: the `fs-watchdog` row (see [Appendix A](#appendix-a-divergences)).
- **Ledger**: the note of `fs-node/src/watcher.ts:watchPath` states that a file that appears
  reports, and that a directory that leaves reports its path. Its target is
  `pycordis.fs.watchdog._Dispatch`, which holds the event selection (`dispatch`) and the path
  rules (`_report`).
- **Nav**: run `scripts/gen_ref_pages.py` when the spec moves (it moved back from `completed/`
  when the scope changed) and when it moves to `completed/` again.

## Dependencies

- **Required**: none. `watchdog` stays the one optional extra.
- **Follow-up**: none. The directory case is in scope (Decision 2).

## Migration Strategy

### Increment 1: Report a file that appears

**Goal**: A file `created` event reports a `change`, and the contract, the guide, the
divergence row, and the ledger state the rule

**Files**: `fs/watchdog.py` (~25, mostly docstrings), `fs/_service.py` (~8), `fs/_watcher.py`
(~3), `test_fs_watchdog_events.py` (~50), `test_fs_node_watch.py` (~25), `user_guide.md`
(~10), `architecture.md` (row), `ledger.toml` (target and note), `zensical.toml` (generated
nav)

**Validation**: `uv run pytest tests/test_fs_watchdog_events.py tests/test_fs_node_watch.py
tests/test_fs.py tests/test_hmr_watch.py tests/test_hmr_reconcile.py tests/test_conformance.py
tests/test_docstrings.py`; in `uv run python`, the reproduction of issue #30 on macOS prints 0
for lines 1, 2, and 4, and `['moved.txt']` for line 3. On macOS, lines 1, 2, and 4 can print 0
before the change too, so the run proves line 3 only. The `created` + `attrib` handler case
proves the Windows case

**Docs**: all docstrings, the user guide, the `fs-watchdog` row, and the ledger note in
[Documentation](#documentation)

**Status**: ✅ Completed

**Changed**:
- `fs/watchdog.py`: `_Dispatch.dispatch` reports a file `created` event through `_report`, with `modified` and `deleted`, from the new constant `_FILE_CHANGES`; the `dispatch`, `_Dispatch`-selection, `WatchdogProvider`, and `_DirectoryStrategy.follow` text state the rule and the limit for files that a directory brings or takes away
- `fs/_service.py`: the `FsProvider.watch` docstring states that a file that appears is a change, that an attribute change is not, and the limit for files that a directory brings or takes away
- `fs/_watcher.py`: the `WatchSink.change` docstring names the appearance of a file as a change
- `docs/user_guide.md`: the `watch.on("change", ...)` bullet and the report rules of "The watchdog provider"
- `docs/architecture.md`: the change sentence and the reason of the `fs-watchdog` row (Appendix A)
- `conformance/ledger.toml`: `fs-node/src/watcher.ts:watchPath` has the target `pycordis.fs.watchdog._Dispatch` and a note that a file that appears reports
- `zensical.toml`: the generated nav entry of this spec

**Tests**:
- `tests/test_fs_watchdog_events.py`: new `test_the_events_of_a_new_file_in_one_window_report_one_change` (5 cases, one of them a created file that the filter keeps, `divergence("fs-watchdog")`), new `test_an_event_that_is_not_a_change_reports_nothing` (7 cases, with the old directory-move test as a case), and `test_a_watched_file_reports_its_own_path_and_no_other_entry_of_its_directory` (2 cases, replaces the old watched-file test)
- `tests/test_fs_node_watch.py`: new `test_a_file_that_appears_in_a_watched_directory_is_reported` (written and moved-in, on `native` and `one_directory`, `divergence("fs-watchdog")`)
- Against the code before the change, the `created` and `created-attrib` handler cases, the `created` watched-file case, and both move-in cases fail
- The validation command passes (345 passed): `test_fs_watchdog_events.py`, `test_fs_node_watch.py`, `test_fs.py`, `test_hmr_watch.py`, `test_hmr_reconcile.py`, `test_conformance.py`, `test_docstrings.py`; `ruff check .` and `ruff format --check .` are clean
- The full suite passes (1658 passed). The check for unmarked slow tests stays for the close-out increment

**Deviations**:
- None

**Manual validation**:
- A script on macOS watched a directory: a file written with one call reported `['new.txt']`, and a file moved in with `os.replace` from a directory outside the watch reported `['moved.txt']`. The text of issue #30 is not in the repository, so this is not its exact reproduction

### Increment 2: Report a directory that leaves

**Goal**: A directory that leaves the watch reports one `change` that names it, and the
contract states that a `change` can name a directory, which covers each path below it

**Files**: `fs/watchdog.py` (~15 code, ~25 docstrings: `dispatch` reports the source side of a
directory event through the path rules with `keep(entry, True)`, and still hands it to the
worker), `fs/_service.py` (~6), `fs/_watcher.py` (~3), `test_fs_watchdog_events.py` (~40),
`test_fs_node_watch.py` (~35), `user_guide.md` (~8), `architecture.md` (row), `ledger.toml`
(note)

**Validation**: the validation command of Increment 1; in `uv run python` on macOS, a watch of a
directory reports the path of a subdirectory that `os.replace` moves outside the watch, and
reports the old path of a subdirectory that is renamed inside the watch

**Docs**: the departure rule in the `FsProvider.watch`, `WatchSink.change`, `_Dispatch`,
`dispatch`, `_report`, and `WatchdogProvider` docstrings (with the Windows limit and the
report of a kept directory with no kept file below it); the user guide bullet and the provider
section; the `fs-watchdog` row; the ledger note

**Status**: ✅ Completed

**Changed**:
- `fs/watchdog.py`: `_Dispatch.dispatch` reports the source path of a directory `deleted` or `moved` event through `_report(path, directory=True)`, and still hands the event to the worker; `_report` tests the path with `keep(entry, directory)` and reports no directory for a watch of a file; the new constant `_DIRECTORY_DEPARTURES` selects the events; the `_Dispatch`, `dispatch`, `_report`, and `WatchdogProvider` text state the departure rule, the Windows limit, and the report of a kept directory with no kept file
- `fs/_service.py`: the `FsProvider.watch` docstring states that a directory that leaves is one change of its path, which covers each path at or below it; the limit for a file that a directory brings in stays until Increment 3
- `fs/_watcher.py`: the `WatchSink.change` docstring names a directory that left the watch as a change
- `docs/user_guide.md`: the `watch.on("change", ...)` bullet and the report rules of "The watchdog provider"
- `docs/architecture.md`: the report sentence and the reason of the `fs-watchdog` row (interim text; Increment 3 writes the final text of Appendix A)
- `conformance/ledger.toml`: the note of `fs-node/src/watcher.ts:watchPath` states that a directory that leaves reports its path

**Tests**:
- `tests/test_fs_watchdog_events.py`: `test_a_directory_that_leaves_the_tree_comes_off_the_observer` became `test_a_directory_that_leaves_the_tree_is_one_change_and_comes_off_the_observer` (6 cases, `divergence("fs-watchdog")`, asserts the report and the release); the old `directory-move` case of `test_an_event_that_is_not_a_change_reports_nothing` became a `directory-modified` case, and a `watched-directory-deleted` case joined it; `test_an_empty_filter_reports_no_change` also dispatches a directory `deleted` event
- `tests/test_fs_node_watch.py`: new `test_a_directory_that_leaves_a_watched_directory_reports_its_path` (moved out and renamed inside, on `native` and `one_directory`, `divergence("fs-watchdog")`); `test_a_deleted_directory_comes_off_the_observer` asserts that the removed directory reports its path, and accepts the files and nested directory below it as reports
- Against the code before the change, 4 handler cases and all 4 real-observer cases fail
- The validation command passes (355 passed): `test_fs_watchdog_events.py`, `test_fs_node_watch.py`, `test_fs.py`, `test_hmr_watch.py`, `test_hmr_reconcile.py`, `test_conformance.py`, `test_docstrings.py`; `ruff check .` and `ruff format --check .` are clean
- The full suite passes (1667 passed). The check for unmarked slow tests stays for the close-out increment

**Deviations**:
- The real-observer test of a rename inside the watch asserts the old directory path only. The files at the new path are an arrival, and Increment 3 adds that assertion
- The real-observer test asserts that the directory path is among the reports, not that it is the only report: on macOS the observer also names the files of a directory that moves (for example `gone/a.txt`), at timing that the test cannot control

**Manual validation**:
- A script on macOS watched a directory: a subdirectory moved out with `os.replace` reported `gone`, and a subdirectory renamed inside the watch reported `renamed_from`. The report set also held `gone/a.txt` and `renamed_from/b.txt`

### Increment 3: Report the files of a directory that arrives

**Goal**: A directory that arrives reports each file below it that the filter keeps, on every
observer, and the files that a per-directory observer can miss before a schedule stands report

**Files**: `fs/watchdog.py` (~40 code and docstrings: the walk gives the kept files of each
directory after the directory; `_notify` passes an arrival to the worker on every observer for a
watch of a directory that reports; the worker reports the files of the walk through the report
window, and the strategy still decides the schedules), `test_fs_watchdog_events.py` (~50),
`test_fs_node_watch.py` (~45), `user_guide.md` (~5), `architecture.md` (row), `ledger.toml`
(note)

**Validation**: the validation command of Increment 1; in `uv run python` on macOS, a watch of a
directory reports both files of a directory that `os.replace` moves in from outside the watch,
and, with the polling observer, reports a file written directly after its `mkdir`

**Docs**: the arrival rule in the `FsProvider.watch`, `dispatch`, `WatchdogProvider` (with the
cost of repeated walks), `_Strategy`, `_TreeStrategy`, `_notify`, `_DirectoryStrategy.follow`,
and walk docstrings; the removal of the limit sentences; the user guide provider section; the
`fs-watchdog` row; the ledger note

**Status**: ✅ Completed

**Changed**:
- `fs/watchdog.py`: `_watched_tree` (the renamed `_watched_directories`) gives the kept files below each directory on request, after the directories of the same listing, and `_keeps` takes the type of the path; `_Strategy.follows(connection, change)` and `_Strategy.follow` hold the one rule for both strategies: an arrival is work on every observer, a departure only on an observer with one schedule for each directory; `_Strategy.follow` finds the entry with `_Connection.entry_of`, walks the arriving directory, schedules each walked directory when the strategy is not recursive, and hands the files to `_Runner.report`; `_Runner.report` requests each file through the report window with the clock of the provider; `_report` uses `_keeps`; `_TreeStrategy` has no `follow` of its own and `_DirectoryStrategy` has only its plan; the `_Dispatch`, `dispatch`, `_Strategy`, `_TreeStrategy`, `_DIRECTORY_CHANGES`, and `WatchdogProvider` text state the arrival rule and its cost
- `fs/_service.py`: the `FsProvider.watch` docstring states that a file that a directory brings in, or that is written in a new directory, is a file that appears
- `docs/user_guide.md`: the `watch.on("change", ...)` bullet and the report rules of "The watchdog provider"
- `docs/architecture.md`: the report sentence and the reason of the `fs-watchdog` row (the final text of Appendix A)
- `conformance/ledger.toml`: the note of `fs-node/src/watcher.ts:watchPath` states that a directory that arrives is read and its kept files report

**Tests**:
- `tests/test_fs_watchdog_events.py`: `test_a_directory_made_after_the_schedule_reports_its_files_when_the_filter_keeps_it` became `test_a_directory_that_arrives_reports_the_kept_files_below_it` (18 cases: 3 events, 3 trees, and the observer shape, a schedule for each directory or one schedule for a tree; `divergence("fs-watchdog")`; asserts the reports and the scheduled directories, with a file that the filter keeps out); the departure test also runs on the tree shape; new `test_a_file_that_the_walk_and_an_event_both_name_in_one_window_reports_once`, `test_the_walk_of_an_arriving_directory_follows_each_link_once`, and `test_a_directory_that_arrives_outside_the_watch_reports_nothing`; `test_the_end_of_a_watch_removes_its_pending_report`, `test_an_empty_filter_reports_no_change`, and the watched-file test also dispatch an arriving directory that holds a file; the rig records the paths that it schedules, can stand in for a tree observer, and has `serve`
- `tests/test_fs_node_watch.py`: `test_a_file_that_appears_in_a_watched_directory_is_reported` has the cases `directory-moved-in` and `written-after-mkdir`; `test_a_directory_that_leaves_a_watched_directory_reports_its_path` also asserts the file at the new path of a renamed directory
- Against the code before the change, 10 handler cases and 5 real-observer cases fail. The cases that expect no report, the one-window test, and the outside-the-watch test pass both ways, as they should. A mutation test (the tree strategy schedules a walked directory, the walk keeps every file, the entry guard is removed) fails the tests of each rule
- The validation command passes (382 passed): `test_fs_watchdog_events.py`, `test_fs_node_watch.py`, `test_fs.py`, `test_hmr_watch.py`, `test_hmr_reconcile.py`, `test_conformance.py`, `test_docstrings.py`; `ruff check .` and `ruff format --check .` are clean
- The full suite passes (1694 passed). The check for unmarked slow tests stays for the close-out increment

**Deviations**:
- `_Strategy.follows` takes the change as a second argument, so a tree observer does not queue a departure that it ignores
- A directory whose parent directory is not on the observer now has an entry through `_Connection.entry_of`, so a nested directory that is made in one step goes on a per-directory observer too (before, only a directory whose parent stood on the observer did)
- The `runner.serves` guard in `_Strategy.follow` is redundant for an arrival: `_Runner._end` clears the schedules of an ended connection, so `entry_of` finds no entry. The guard comes from before this increment and stays; Increment 4 decides in its vestigial analysis whether it goes
- The handler test calls `rig.serve()` before it moves the clock: the worker reads the clock for the walk, and the dispatch thread reads it for an event

**Manual validation**:
- A script on macOS, with the native observer and with the polling observer, watched a directory: a directory with two files moved in with `os.replace` reported both files, and a file written directly after the `mkdir` of its directory reported. Both runs gave `['late/c.txt', 'pkg/a.txt', 'pkg/b.txt']`

### Increment 4: Close-out

**Goal**: The change is checked on every platform and is ready for the release

**Files**: this spec, `zensical.toml` (generated nav)

**Validation**: the CI jobs of the feature branch pass on Linux, Windows, and macOS (the
matrix runs the slow real-observer tests); the full suite has no unmarked slow tests;
`uv run zensical build --strict` is clean

**Docs**: a docstring review of `pycordis.fs` and `pycordis.fs.watchdog`; the move of this spec
to `completed/`; the reply on issue #30, posted only after the maintainer approves the text

**Status**: ✅ Completed

**Changed**:
- `fs/watchdog.py`: `_Strategy.follow` no longer asks `_Runner.serves` before it follows a change of a directory, because a connection that has ended holds no schedule, so `_Connection.entry_of` finds no entry for a directory of an arrival, and a departure only takes directories off the observer; the `follow` text states the reason
- `fs/watchdog.py`: the `_Connection.entry_of` docstring names a file or a directory, as the arrival rule and the departure rule use it
- `docs/build_specs/completed/file_appearance.md`: this spec moved here from `docs/build_specs/`
- `zensical.toml`: the generated nav entry of this spec

**Tests**:
- The CI jobs of the feature branch passed on the tested platforms after the commit of the arrival increment
- The full suite passes (1694 passed) and has no unmarked slow tests
- The validation command passes after the change to `follow` (382 passed): `test_fs_watchdog_events.py`, `test_fs_node_watch.py`, `test_fs.py`, `test_hmr_watch.py`, `test_hmr_reconcile.py`, `test_conformance.py`, `test_docstrings.py`; `ruff check .` and `ruff format --check .` are clean
- `uv run zensical build --strict`, after `uv run python scripts/gen_ref_pages.py`, is clean

**Deviations**:
- The `runner.serves` guard of `_Strategy.follow` is removed (the vestigial analysis of Increment 3 left this open). No test fails without it
- The docstring review of `pycordis.fs` and `pycordis.fs.watchdog` found no reference to a spec, an increment, or a replaced behavior

**Manual validation**:
- None: this increment changes no behavior that a script can show

## Code Standards

The instruction files in `.github/instructions/`:

- Python Coding Standards: the fix names its invariant, `dispatch` stays the one owner of event
  selection, the walk stays the one owner of the tree rules, and the regression test fails
  against the code before the fix.
- Docstrings & Markdown Style: the present-tense rule; the docstrings state the rule and its
  limit.
- Testing Standards: parametrized cases on the existing tests, no `time.sleep` in the handler
  tests.
- Upstream Porting: the divergence row and the ledger note.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.

## Appendix A: Divergences

Increments 1 to 3 change the `pycordis` and the reason columns of the `fs-watchdog` row in
`docs/architecture.md`. The other columns do not change. Increment 1 wrote the first text; the
text after Increment 3 is:

| Column | Text after the change |
|---|---|
| pycordis (report and change sentences) | A report names the changed file, or a directory that left the watch, in the form of the watch path. A change is a modification, a deletion, the appearance of a file, or a replacement through a rename of a file. A file that a directory brings into the watch is a file that appears. A directory that leaves the watch is one change of its own path, which covers each path below it. No other event of a directory is a change. |
| Reason and evidence (first sentences) | A deletion and an appearance are changes because the platforms label them differently: Linux and Windows report a move out of the watched tree as a deletion, every platform reports a move in as a creation, Windows can label the first write of a new file as an attribute change, and a directory that moves gives one event of the directory and, on some observers only, synthetic events of its files. One rule gives one result on every platform. A directory that leaves reports its own path because its files are gone when the event arrives. |
