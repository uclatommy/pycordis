# Build Spec: Public Module-Graph Helpers

**Status**: ✅ Completed — Increment 1 done; spec 1 of 1 (no increments remain)

**Reference**: [#25 Make the import-edge helpers of `pycordis.hmr` public](https://github.com/uclatommy/pycordis/issues/25)

## Goal

Export `closure`, `accepted_modules`, and `EdgeCache` from `pycordis.hmr` with a stable,
documented API, so that a host with its own loader can find the modules that a file change
affects without `Hmr`.

## Architecture

### What changes

The three helpers stay in `pycordis.hmr._graph`. `pycordis/hmr/__init__.py` imports them and
adds them to `__all__`, next to `ModuleGraph` and `source_graph`. `Hmr` keeps its import from
`_graph`. Behavior does not change. One signature changes before the name becomes public: the
`stop` default of `closure` (Decision 2). After this change, a change to any of these names needs
a minor increment.

```mermaid
flowchart LR
    G["ModuleGraph<br/>(source_graph or a host function)"] --> C["EdgeCache<br/>snapshot() / peek(unloaded)"]
    C -->|"old edges"| A["accepted_modules(changed, edges, hosts)"]
    A -->|"modules to evict"| H["host loader or Hmr"]
    C -->|"edges"| L["closure(roots, edges, stop)"]
    L -->|"reach of a component"| H
```

### The public contract of each helper

These rules are already true in the code. The docstrings must state them, because they become
the contract:

- `closure(roots, edges, stop=None)`
  - A root that is not a key of `edges` is not in the result.
  - `stop` excludes a module and does not traverse through it. `None` stops at no module.
  - The result is a new `set`.
- `accepted_modules(changed, edges, hosts)`
  - Every name in `changed` is in the result, also a name that is not a key of `edges`.
  - An importer that is in `hosts` is not added, and no traversal goes through it.
  - A changed name that is in `hosts` is still in the result, and so are its importers that
    are not in `hosts` (`accepted_modules(["h"], {"h": (), "p": ("h",)}, {"h"})` gives
    `{"h", "p"}`). The docstring states this rule and tells the caller to remove the host
    names from `changed` first when a changed host module must not reload its importers.
    `Hmr` does this: it reports a changed host module as `SkipReason.HOST_MODULE` and does not
    give it to `accepted_modules`.
- `EdgeCache(graph)`
  - `snapshot()` reads each module object one time. It keeps the edges while the same object
    is in `sys.modules`, and it removes the modules that are no longer loaded.
  - A `sys.modules` value that is not a module, and a module for which `graph` gives `None`,
    are outside the graph: they are not keys of the result.
  - `peek()` gives the same result as `snapshot()`, and it does not change the cache.
    `peek(unloaded)` also gives the edges of the modules in `unloaded`, read again with
    `graph`, so a changed file gives its new edges.
  - Each value in the result is a key of the result.
  - An unreadable file gives `()`, logs a warning, and is read again on the next call.

### The timing rule for a host

`EdgeCache` has the old imports only of the modules that it has already read. A host must call
`snapshot()` after it loads modules and before their files change. Otherwise, the first read of
a changed module gives its new imports. The user guide already states this limit for `Hmr`
("Call `reconcile` with no paths..."). The `EdgeCache` docstring states it for a direct user,
in an `!!! warning` admonition.

### Threads

The helpers do not touch the scheduler or a context. `closure` and `accepted_modules` are pure
functions, and any thread can call them. An `EdgeCache` instance has mutable state, so only one
thread at a time can use it. It reads a copy of `sys.modules`. The docstrings state these rules.
Issue #26 (import off the owner thread) depends on them, so they must be correct now.

## Decisions

The maintainer accepted these decisions.

1. **Names: keep `closure`, `accepted_modules`, and `EdgeCache`.** These are the names that the
   issue asks for. `accepted_modules` also maps to the `Hmr` code and to its ledger entry. The
   user guide does not use the word "accepted", so the docstring defines the result in plain
   terms: the changed modules and every module that imports one of them.
2. **`closure` `stop` default: `stop: Callable[[str], bool] | None = None`.** The current default
   `lambda name: False` shows as `<lambda>` in `inspect.signature` and in the API reference. The
   `Hmr` callers always pass `stop` or use the default, so no call site changes.
3. **`EdgeCache.peek(unloaded)` is public, with `unloaded`.** A host loader that rolls back a
   failed import needs the new edges of the old module objects, as the `Hmr` rollback does.
4. **Divergence record: extend the `hmr-modules` adaptation row.** Upstream keeps `closure`
   private, so the public names are a difference in the public surface. Every upstream scenario
   still gives the same result, which is the evidence that an `adaptation` row needs. A new
   `improvement` row would need a contract ID, and these pure functions keep no lifecycle
   property. Add this text to the pycordis column of the row: "`closure`, `accepted_modules`,
   and `EdgeCache` are public, for a host with its own loader".
5. **Release level: patch.** The change adds names and breaks nothing. After the release, the
   names are stable, so a later rename or signature change needs a minor increment.

## File Structure

```
src/pycordis/hmr/
├── __init__.py          # MODIFY: export closure, accepted_modules, EdgeCache; module docstring
└── _graph.py            # MODIFY: public docstrings with examples; `stop` default `None`
tests/
└── test_hmr_graph.py    # MODIFY: direct tests of the three helpers
conformance/
└── ledger.toml          # MODIFY: targets of closure and Hmr._analyze
docs/
├── user_guide.md        # MODIFY: "Reload modules" — use the graph without Hmr
└── architecture.md      # MODIFY: hmr-modules row (Decision 4)
```

## Implementation References

- **This repository**:
  - `source_graph` and `ModuleGraph` in `_graph.py`: the docstring pattern for a public helper
    of this package.
  - `Hmr._apply` (`_service.py`): the caller that shows the intended use of `snapshot`,
    `accepted_modules`, `peek(backup.unloaded())`, and `closure` with a `stop`, and the
    rollback after a failed import. `Hmr.cordis_init` calls `closure` with the default `stop`.
  - The `plugins` fixture and `PluginDir` in `tests/hmr_fixtures.py`: they write modules under
    `tmp_path` and remove them from `sys.modules` after the test. `tests/test_hmr_graph.py`
    already uses them.
  - `test_a_sys_modules_value_that_is_not_a_module_is_outside_the_graph` in
    `tests/test_hmr_reconcile.py`: an `EdgeCache` rule that a `Hmr` test checks.
- **Upstream**: `closure` in `packages/hmr/src/index.ts` (not exported). Its `edges` argument
  is a function, and it includes a root that has no edges; the `hmr-modules` row already
  covers these differences. The `importers` loop of `Hmr._analyze` in the same file is the
  upstream form of `accepted_modules`. `EdgeCache` exists only in pycordis.

## Key Constraints

- No behavior change. The existing `tests/test_hmr_*.py` tests pass with no change. The `stop`
  default `None` gives the same result as the old default.
- `module_file`, `loaded_module`, `partition`, and `Unit` stay private. Users cannot import them
  from `pycordis.hmr`.
- Every public docstring has an `Examples:` block with a doctest-style example (Docstrings &
  Markdown Style). The docstrings do not name upstream, Node, or `Hmr` internals.
- The `EdgeCache` example does not change the global `sys.modules` in a way that persists.
  `source_graph` excludes the Python installation, so it cannot show a loaded standard-library
  module, and the files of a user project are not known. Use a host graph function (a `dict`
  lookup by module name) over modules that are already loaded, such as `json` and
  `json.decoder`.
- The tests use only public names: `from pycordis.hmr import closure, accepted_modules,
  EdgeCache`. They never read `EdgeCache._known`.

## Integration

- `pycordis.hmr.__all__` adds `EdgeCache`, `accepted_modules`, and `closure`.
- The module docstring of `pycordis.hmr` names the helpers as the tools for a host with its own
  loader.
- The API page `docs/api/hmr.md` renders `::: pycordis.hmr`, so the new names appear with no
  change to that page. Check the rendered page with `uv run zensical build`.
- Conformance: the upstream inventory does not change. `hmr/src/index.ts:closure` is already
  an inventory item. Its ledger `target` changes from `pycordis.hmr._graph.closure` to
  `pycordis.hmr.closure`. The `target` of `hmr/src/index.ts:Hmr._analyze` changes from
  `pycordis.hmr._graph.accepted_modules` to `pycordis.hmr.accepted_modules`. The status,
  divergence, and hash of both entries stay the same. `EdgeCache` has no upstream item.
- Branch: one increment of a few commits, so commit it directly to `develop`.
- The next release is a patch increment (Decision 5). Additive public names are not a breaking
  change.

## Testing

Add the tests to `tests/test_hmr_graph.py`. Use parametrized cases where tests differ only in
input:

- ✅ `closure`: reach along the edges, a root that is not a key, `stop` that excludes and blocks,
  and a cycle (one parametrized test)
- ✅ `accepted_modules`: importers transitively, a changed name that is not a key, a host
  importer that blocks, and a changed host name that is still in the result (one parametrized
  test)
- ✅ `EdgeCache.snapshot`: it keeps the old edges after the file changes, and it reads them
  again after the module object changes
- ✅ `EdgeCache.peek`: it does not update the cache, and `unloaded` gives the new edges of a
  module that is not in `sys.modules`
- ✅ `EdgeCache`: an unreadable file gives `()` and a logged warning, and the next call reads it
  again
- ✅ Public surface: the three names import from `pycordis.hmr`, and `__all__` lists them
- ✅ `uv run pytest`, `uv run ruff check .`, and `uv run ruff format --check .` are clean, and
  `tests/test_conformance.py` passes with the new ledger targets

The helper owns the edges that it returns, and `Hmr` owns the modules that reload. The direct
tests assert the return values of the helpers. The existing `Hmr` tests assert the reload result
and stay as they are, also where they reach the same `EdgeCache` rule
(`test_the_old_graph_of_a_module_decides_which_modules_reload`,
`test_a_file_that_cannot_be_parsed_is_logged_and_has_no_imports`). Build the modules of the
`EdgeCache` tests with the `plugins` fixture and `source_graph`, or with a host graph function.

## Documentation

- **Docstrings**: `closure`, `accepted_modules`, `EdgeCache`, `EdgeCache.snapshot`, and
  `EdgeCache.peek` get full public docstrings: purpose, contract, threads, `Examples:`. The
  `EdgeCache` timing rule goes in an `!!! warning` admonition. Update the module docstring of
  `pycordis.hmr`.
- **User guide**: add a short subsection under "Reload modules" for a host that reloads modules
  with its own loader. Show `source_graph`, then `EdgeCache.snapshot()` at load time, then
  `accepted_modules` on a change. Give the timing rule once.
- **Architecture**: update the pycordis column of the `hmr-modules` row (Decision 4).
- **Nav**: none. `zensical.toml` already lists `api/hmr.md`.

## Dependencies

None. The helpers use only the standard library.

## Migration Strategy

### Increment 1: Public graph helpers

**Goal**: `closure`, `accepted_modules`, and `EdgeCache` import from `pycordis.hmr` with full
public docstrings, direct tests, and user-guide coverage

**Files**: `hmr/__init__.py` (~10), `hmr/_graph.py` (~90, docstrings), `test_hmr_graph.py`
(~120), `ledger.toml` (~4), `user_guide.md` (~30), `architecture.md` (~1)

**Validation**: `uv run pytest tests/test_hmr_graph.py tests/test_hmr_reconcile.py
tests/test_conformance.py`, then in `uv run python`:

- import the three names from `pycordis.hmr`;
- build `source_graph` over a temporary package and call `EdgeCache.snapshot()`;
- rewrite one file, and call `accepted_modules` on the changed module;
- confirm that the old edges come from the cache.

**Docs**: docstrings in `_graph.py` and `hmr/__init__.py`, the user-guide subsection, and the
`hmr-modules` row

**Status**: ✅ Completed
**Changed**:
- `pycordis/hmr/__init__.py`: imports and exports `EdgeCache`, `accepted_modules`, and
  `closure`; the module docstring names the three helpers as the tools for a host that loads
  modules itself.
- `pycordis/hmr/_graph.py`: `closure` takes `stop: Callable[[str], bool] | None = None` and
  skips the `stop` test when it is `None`; `closure`, `accepted_modules`, `EdgeCache`,
  `EdgeCache.snapshot`, and `EdgeCache.peek` have public docstrings with the contract, the
  thread rule, and an `Examples:` block; the `EdgeCache` timing rule is a `!!! warning`
  admonition. `module_file`, `loaded_module`, `partition`, and `Unit` stay private, and no
  behavior changed.
- `conformance/ledger.toml`: the `target` of `hmr/src/index.ts:closure` is
  `pycordis.hmr.closure` and of `hmr/src/index.ts:Hmr._analyze` is
  `pycordis.hmr.accepted_modules`; status, divergence, and hash are unchanged.
- `docs/architecture.md`: the pycordis column of the `hmr-modules` row states that the three
  helpers are public, for a host with its own loader.
- `docs/user_guide.md`: the "Reload modules" section has the subsection "Reload modules with
  your own loader" with `source_graph`, `EdgeCache.snapshot()` at load time,
  `accepted_modules` on a change, the timing rule, and the thread rule.

**Tests**: `tests/test_hmr_graph.py` adds 18 cases: `closure` (8 parametrized: reach, several
roots, a root that is not a key, an edge to a name that is not a key, `stop` that excludes,
`stop` that blocks the traversal, `stop` that applies to the root, and a cycle; `stop=None`
exercises the default and a mutated result stays out of the next call), `accepted_modules` (6
parametrized: a chain of importers, a changed module without importers, a changed name that is
not a key, a host importer that blocks the traversal, a changed host module, and several
changed modules; `hosts=None` exercises the default and a mutated result stays out of the next
call), `EdgeCache` (3: `snapshot` keeps the edges it read, drops an unloaded module, keeps the
edges of a restored module object, and re-reads a replaced module object; `peek` with `unloaded`
gives the new edges, and the old cache edges stay in the cache after the call; an unreadable
file gives `()`, logs a warning, and is read again on the next call), and the `__all__` check.
The tests import `EdgeCache`, `accepted_modules`, and `closure` from `pycordis.hmr` and read no
private attribute. The `Examples:` blocks of `source_graph`, `closure`, `accepted_modules`,
`EdgeCache`, and `EdgeCache.peek` were each run to confirm the written output.
Re-run with no change: `tests/test_hmr_reconcile.py`, `tests/test_hmr.py`,
`tests/test_hmr_contract.py`, `tests/test_conformance.py`, `tests/test_doc_examples.py`,
`tests/test_docstrings.py`, `tests/test_inventory.py`. `uv run pytest` gives 1762 passed, and
`uv run ruff check .` and `uv run ruff format --check .` are clean. `uv run zensical build`
reports no issues, and `site/api/hmr/index.html` renders the three names with the
`stop: Callable[[str], bool] | None` signature.

**Deviations**:
- The full suite ran, not only the three files of the **Validation** command, because
  `tests/test_doc_examples.py` executes every `python` block of `docs/user_guide.md` in one
  process, in order, in one namespace.
- The user-guide example names its modules `demo_core` and `demo_app` and makes the changed file
  a different size. Under `tests/test_doc_examples.py` the example runs with no reload service,
  so any module that it imports stays in `sys.modules` with a directory on `sys.path` for the
  rest of the test session; a change of the same length in the same second also lets the
  bytecode cache win the read. See
  [Reload modules](../../user_guide.md#reload-modules) for the rule that the second point shows.
- The `EdgeCache` docstrings add two rules that the plan did not list: the timing rule says why a
  wrong order is wrong (the old imports cannot be found), and `peek` states the precedence, which
  is that `unloaded` holds a module that `sys.modules` does not hold.
- An `Examples:` block in a docstring is a fenced code block, so `python -m doctest` reads the
  closing fence as part of the last expected line. This is true of the blocks that came before
  this change, and no suite runs doctests, so the blocks were left in the repository format.

**Manual validation**: the **Validation** session ran in `uv run python`:

- `from pycordis.hmr import EdgeCache, accepted_modules, closure, source_graph` worked.
- A temporary package (`core.py`, `mid.py`, `app.py`) built `source_graph([plugins])` over the
  directory and `EdgeCache.snapshot()` gave `{'core': (), 'mid': ('core',), 'app': ('mid',)}`.
- After rewriting `mid.py` (`import core` → no import), `peek()` still gave `mid` the cached
  old edges `('core',)`, while a fresh cache gave `()`.
- `accepted_modules(['core'], edges.snapshot())` gave `['app', 'core', 'mid']` and
  `closure(['app'], edges.snapshot())` gave `['app', 'core', 'mid']`.
- `closure(['app'], edges.snapshot(), lambda n: n == 'mid')` gave `['app']`: the
  traversal stops at `mid` and the reach of `core` is dropped.

## Code Standards

The instruction files in `.github/instructions/`:

- Python Coding Standards: no extraction and no restructure. The change is to the public
  surface only.
- Docstrings & Markdown Style: public docstrings with examples, admonitions, and the
  present-tense rule.
- Testing Standards: coverage without proliferation, public surface only.
- Upstream Porting: ledger targets and the divergence row.

This spec is scaffolding — do not cite it, its filename, or its increment numbers in source,
docstrings, comments, or test names. Docstrings state the present rule, not the change that
introduced it.
