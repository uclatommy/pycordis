# Build Spec: Report a File That Appears

**Status**: 🚧 In progress. The maintainer approved Decisions 1 to 4; Increment 1 is done and Increment 2 is next.

**Reference**: [#30 `pycordis.fs` (`WatchdogProvider`): a new file is often not reported, and a file moved in from outside the watch never is](https://github.com/uclatommy/pycordis/issues/30)

## Goal

Make `WatchdogProvider` report a `change` for a file that appears at a watched path, on every
platform, and make "a file that appears is a change" part of the `FsProvider.watch` contract.

## Architecture

### The defect

Invariant: when the content at a watched file path can differ from what a listener last read,
the listener gets at least one `change` for that path.

`_Dispatch.dispatch` in `fs/watchdog.py` decides what to report from the event type that the
observer gives. It reports `modified`, `deleted`, and `moved`, and it drops a file `created`.
The reason in its docstring is "a write reports its own modification". The platform does not
keep that rule:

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

The fault is that the label of the platform event decides the report, and not whether a file
is at the path. Deletion already follows the other rule: a file that leaves is a change on
every platform (the `fs-watchdog` divergence). Appearance is the other half of that rule.

### The rule

```mermaid
flowchart LR
    E[file event] --> M{type}
    M -- modified / deleted / created --> R[report src_path]
    M -- moved --> B[report src_path and dest_path]
    M -- attrib / closed / opened --> N[no report]
    S[synthetic event] --> N
    D[directory event] --> F[follow schedules, no report]
```

- A file `created` event that is not synthetic reports its `src_path` through `_report`, with
  the same 50 ms `_ReportWindow` as the other events. A file that is created and then written
  in one window gives one `change`. A file that is created and then deleted in one window gives
  one `change`, and the listener finds no file at the path.
- `attrib`, `closed`, `closed_no_write`, and `opened` stay dropped (Decision 1). The new rule
  covers the Windows case with no `attrib` rule, because the `created` event reports the file.
- Synthetic events stay dropped, and directory events keep their current handling
  (Decision 2).
- `_report` keeps the ownership of the path rules: whether the watch holds the path, the
  watched-file case, and the filter. `dispatch` only selects the events that are changes.

### The public contract

`FsProvider.watch` is the contract that every provider follows, `BaseProvider` and test
providers included. Its docstring changes from "A change of a directory, and the creation of a
file, are not changes" to a rule that a file that appears at or below the location is a
change. The same rule goes into `WatchSink.change`, the `WatchdogProvider` docstring, and the
user guide. This is a change of documented public behavior (Decision 4).

### Sibling cases

| Case | Today | After this spec |
|---|---|---|
| New file, one write (`write_text`) | Reported only if the platform labels the write `modified` | Reported |
| Delete, then write again at the same path | As above | Reported |
| File moved in from outside the watch | Never reported | Reported |
| Rename inside the watch (atomic write) | Reported | Reported, no change |
| `touch` or `chmod` only (`attrib`) | Not reported | Not reported |
| A file that a directory brings in (directory moved in, or a file written in a new directory before its schedule stands on a per-directory observer) | Not reported | Not reported; documented limit (Decision 2) |
| A file that a directory takes away (directory moved out or renamed) | Not reported | Not reported; documented limit (Decision 2) |

## Decisions

The maintainer approved each recommendation.

1. **Default rule, not an option.** The issue offers `WatchOptions.created: bool = False` as an
   alternative.
   - Problem: a client must know about the gap to ask for the fix, and a test provider on
     `BaseProvider` cannot show the gap, so the client's tests pass while the real provider
     drops the event.
   - *Recommendation*: report `created` by default, with no option. Keep `attrib` dropped: it
     does not fix a file moved in from outside, and it adds reports for a metadata change only.
2. **Scope: file events only.** The files that a directory brings or takes away have the same
   effect for a listener, but a different cause: the provider gets no file event for them, or
   only a synthetic one (`generate_sub_created_events`, `generate_sub_moved_events`). A fix
   needs a directory scan in `_DirectoryStrategy.follow` and a rule for synthetic file events
   on the tree observers, with tests on each observer type. The acceptance of the issue keeps
   directory events silent.
   - *Recommendation*: this spec fixes the file events only. The docstrings and the user guide
     state the limit for files that a directory brings or takes away, and replace the sentence
     "the files below a new directory report on their first write", which is not true when the
     write comes before the schedule. Open a separate issue for the directory case.
3. **Divergence record.** Upstream `watchPath` (`fs-node/src/watcher.ts`) passes on only the
   chokidar `change` event and drops `add` and `unlink`, so upstream never reports a new file.
   No contract property in `docs/architecture.md` covers the `fs` package, so an `improvement`
   row has no contract ID to name.
   - *Recommendation*: extend the `fs-watchdog` `adaptation` row. Its reason for deletion ("one
     rule gives one result on every platform") applies to appearance. Do not add a row. The
     ledger entry `fs/src/watcher.ts:WatchEvents` stays `ported`: the event names and their
     arguments do not change, and the rule of which events are changes is the provider rule
     that `fs-node/src/watcher.ts:watchPath` and the `fs-watchdog` row record. Deletion
     already follows this pattern.
4. **Release level.** The documented behavior of `FsProvider.watch` and `WatchSink.change` in
   the public module `pycordis.fs` changes: a listener gets reports that it did not get before,
   and a custom provider must report a file that appears.
   - *Recommendation*: minor. The release branch is `release/0.5.0`.

## File Structure

```
src/pycordis/fs/
├── watchdog.py           # MODIFY: _Dispatch.dispatch reports a file created event;
│                         #         dispatch, WatchdogProvider, and _DirectoryStrategy.follow docstrings
├── _service.py           # MODIFY: FsProvider.watch docstring (the appearance rule)
└── _watcher.py           # MODIFY: WatchSink.change docstring
tests/
├── test_fs_watchdog_events.py  # MODIFY: created events (handler level, deterministic)
└── test_fs_node_watch.py       # MODIFY: new file and move-in on the real observer
docs/
├── user_guide.md         # MODIFY: the change rule of a watch, the watchdog provider section
└── architecture.md       # MODIFY: fs-watchdog row
conformance/
└── ledger.toml           # MODIFY: target and note of fs-node/src/watcher.ts:watchPath
zensical.toml             # MODIFY: generated nav entry of this spec
```

## Implementation References

- **This repository**:
  - `_Dispatch.dispatch` and `_Dispatch._report` (`fs/watchdog.py`): the event selection and
    the path rules.
  - `_ReportWindow`: the coalescing that gives one report for `created` + `modified`.
  - `_Rig` and `_ManualTime` (`tests/test_fs_watchdog_events.py`): the handler rig with the
    test clock. `test_a_move_of_a_directory_reports_no_change` and
    `test_a_watched_file_reports_its_own_path_for_each_side_of_a_move` are the tests that the
    new cases join (see [Testing](#testing)).
  - `test_a_change_of_a_directory_entry_reports_the_changed_file`
    (`tests/test_fs_node_watch.py`): the real-observer test shape (`harness.make`,
    `harness.wait_for_change`, the `native` and `one_directory` harnesses).
  - `Hmr.reconcile` (`hmr/_service.py`): a path changes a loaded module only when the module
    file is the path or is below it. `test_a_changed_module_that_no_component_uses_is_imported_new_on_demand`
    (`tests/test_hmr_reconcile.py`) passes a `data.txt` path and gets no settled unit.
    `_Watch._flush` logs a warning only for a skipped change or a rejected transaction.
- **Upstream**: `watchPath` in `fs-node/src/watcher.ts` and `WatchEvents` in
  `fs/src/watcher.ts`, at the revision in `README.md`. No upstream test covers a new file.
  Upstream does not change, so no ledger hash changes.

## Key Constraints

- `dispatch` keeps one selection of the file events that are changes. Do not add a second
  path that calls `_report` for `created`.
- A synthetic event reports nothing, a directory event reports nothing, and `attrib` reports
  nothing. A test asserts each of these.
- A file that is created and written in one window gives exactly one `change`, as an edit does.
- A watch of a file reports a `created` event of that file, and a `created` event of another
  entry of its directory reports nothing (the `connection.file_path` branch of `_report`).
- The filter applies to a created file as to any other file below a watched directory.
- `Hmr` needs no change. A new file in its scope that no loaded module uses reaches
  `reconcile`, which reloads nothing and logs no warning (see
  [Implementation References](#implementation-references)). The default `WatchConfig.files` (`hmr/_service.py`)
  excludes `__pycache__`, so the bytecode files that a reload writes report nothing and start
  no second reload. Do not add an `Hmr` test: the rule belongs to `reconcile` and has its test.
  If a run shows a reload or a warning for such a file, stop and report it to the maintainer.
- No `time.sleep` in the handler tests: they drive `_ReportWindow` through the test clock of
  the rig.
- A real-observer test of a new file waits with `harness.wait_for_change(changes,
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
- ✅ No new `Hmr` test (see [Key Constraints](#key-constraints))
- ✅ `uv run pytest`, `uv run ruff check .`, `uv run ruff format --check .`, and
  `uv run zensical build --strict` (after `uv run python scripts/gen_ref_pages.py`) are clean,
  and the full suite has no unmarked slow tests

## Documentation

- **Docstrings**:
  - `FsProvider.watch`: a file that appears at or below the location is a change; the limit for
    files that a directory brings or takes away.
  - `WatchSink.change`: "A change is a modification, a replacement, a deletion, or the
    appearance of a file."
  - `_Dispatch.dispatch`: remove the sentence "a write reports its own modification", and state
    which events report.
  - `WatchdogProvider`: the report rule, and the limit for files that a directory brings or
    takes away, in place of "the files below a new directory report on their first write".
  - `_DirectoryStrategy.follow`: the comment about a file written before its schedule states
    the same limit.
- **User guide**: in the file watch section, the `watch.on("change", ...)` bullet and the
  report rules of "The watchdog provider".
- **Architecture**: the `fs-watchdog` row (see [Appendix A](#appendix-a-divergences)).
- **Ledger**: the note of `fs-node/src/watcher.ts:watchPath` states that a file that appears
  reports. Its target becomes `pycordis.fs.watchdog._Dispatch`, which holds the event
  selection (`dispatch`) and the path rules (`_report`).
- **Nav**: run `scripts/gen_ref_pages.py` when the spec is added and when it moves to
  `completed/`.

## Dependencies

- **Required**: none. `watchdog` stays the one optional extra.
- **Follow-up**: a separate issue for the files that a directory brings or takes away
  (Decision 2).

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

### Increment 2: Close-out

**Goal**: The change is checked on every platform and is ready for the release

**Files**: this spec, `zensical.toml` (generated nav)

**Validation**: the CI jobs of the feature branch pass on Linux, Windows, and macOS (the
matrix runs the slow real-observer tests); the full suite has no unmarked slow tests;
`uv run zensical build --strict` is clean

**Docs**: a docstring review of `pycordis.fs` and `pycordis.fs.watchdog`; the move of this spec
to `completed/`; the follow-up issue for Decision 2; the reply on issue #30, posted only after
the maintainer approves the text

**Status**: ⏳ Not started

## Code Standards

- [Python Coding Standards](../../.github/instructions/python-coding-standards.instructions.md):
  the fix names its invariant, `dispatch` stays the one owner of event selection, and the
  regression test fails against the code before the fix.
- [Docstrings & Markdown Style](../../.github/instructions/docstrings-and-markdown.instructions.md):
  the present-tense rule; the docstrings state the rule and its limit.
- [Testing Standards](../../.github/instructions/testing-standards.instructions.md):
  parametrized cases on the existing tests, no `time.sleep` in the handler tests.
- [Upstream Porting](../../.github/instructions/upstream-porting.instructions.md): the
  divergence row and the ledger note.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.

## Appendix A: Divergences

Increment 1 changes the `pycordis` and the reason columns of the `fs-watchdog` row in
`docs/architecture.md`. The other columns do not change.

| Column | Text after the change |
|---|---|
| pycordis (change sentence) | A change is a modification, a deletion, the appearance of a file, or a replacement through a rename of a file, and an event of a directory is never a change. A file that a directory brings into the watch or takes out of it reports nothing. |
| Reason and evidence (first sentences) | A deletion and an appearance are changes because the platforms label them differently: Linux and Windows report a move out of the watched tree as a deletion, every platform reports a move in as a creation, and Windows can label the first write of a new file as an attribute change. One rule gives one result on every platform. |
