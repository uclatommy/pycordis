"""The `Hmr` service: a transaction that reloads modules and moves component fibers."""

import contextlib
import functools
import importlib
import importlib.machinery
import json
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar

from pycordis.context import Context
from pycordis.deferred import Deferred
from pycordis.errors import CordisError
from pycordis.fiber import Disposer, Fiber
from pycordis.hmr._graph import (
    EdgeCache,
    ModuleGraph,
    Unit,
    accepted_modules,
    closure,
    loaded_module,
    module_file,
    partition,
    source_graph,
)
from pycordis.hmr._modules import (
    Backup,
    Exporter,
    ImportRecorder,
    find_components,
    match_roots,
    retry_paths,
)
from pycordis.logger import Logger
from pycordis.registry import Component, RegistryService
from pycordis.scheduler import owner_thread, spawn, start
from pycordis.service import Service
from pycordis.traceable import Exposure, get_original

type Changes = Callable[
    [], Iterable[str | os.PathLike[str]] | Deferred[Iterable[str | os.PathLike[str]]]
]

type ImportRunner = Callable[[Callable[[], None]], Deferred[None] | None]
"""A function that runs the import job of a transaction, on any thread.

The import of many changed modules can take long enough to freeze a frame of the host.
A runner lets the host move that import to another thread, while the rest of the
reload stays on the owner thread.

`Hmr` calls it with the job, a function that imports the new modules and takes no
argument. The runner runs the job, and returns `None` when it ran the job before it
returned. Otherwise it returns a `Deferred` that completes after the job has returned or
raised, or when the job will never start. The `Deferred` rejects with the error that the
job raised. `Hmr` rolls the modules back only after the `Deferred` completes, so a
`Deferred` that completes while the job still imports breaks the rollback.

The job touches only `sys.modules` and the import system, so it can run on a worker
thread while the owner thread goes on with other steps. Everything else in the
transaction runs on the owner thread.

Examples:
    ```python
    >>> from concurrent.futures import ThreadPoolExecutor
    >>> pool = ThreadPoolExecutor(max_workers=1)
    >>> run_imports: ImportRunner = lambda job: Deferred.from_future(pool.submit(job))
    >>> pool.shutdown()
    ```
"""


class SkipReason(StrEnum):
    """Why a change cannot apply without a restart.

    Attributes:
        HOST_MODULE: The module is one of the host modules (see `Hmr.host_modules`).
            The host holds its objects, so it never reloads.
        EXTENSION_MODULE: The module is a C extension. A process cannot load an
            extension module again.
        AMBIGUOUS_EXPORT: The modules that exported one component now export
            different values for it, and the fibers of the component do not record
            which module each one came from.
    """

    HOST_MODULE = "host-module"
    EXTENSION_MODULE = "extension-module"
    AMBIGUOUS_EXPORT = "ambiguous-export"


@dataclass(frozen=True, slots=True)
class Abort:
    """A unit of modules whose new version failed to load, so the old version stays.

    Nothing in the unit applies. The old modules are in `sys.modules` again, and a later
    change of the files retries the unit.

    Attributes:
        modules: The names of the modules of the unit that are restored.
        error: The first error that the import of the unit raised.
    """

    modules: list[str]
    error: BaseException


@dataclass(frozen=True, slots=True)
class Skip:
    """A change that cannot apply without a restart. The other changes apply.

    A skipped unit keeps its old modules and its fibers, as an `Abort` does.

    Attributes:
        modules: The name of the changed host or extension module, or the names of
            the modules of the skipped unit.
        reason: Why the change cannot apply.
    """

    modules: list[str]
    reason: SkipReason


@dataclass(frozen=True, slots=True)
class ReloadResult:
    """The outcome of one `Hmr.reconcile` transaction.

    Attributes:
        settled: The fibers that moved to new code and still exist after they settled.
            A fiber whose new component failed to apply is in the list, in the state
            `FAILED`.
        aborted: The units whose new modules failed to import or did not export a
            component.
        skipped: The changes that need a restart.

    A restricted component that reads the result gets `FiberView` objects in `settled`.
    """

    cordis_expose = Exposure()

    settled: list[Fiber] = field(default_factory=list)
    aborted: list[Abort] = field(default_factory=list)
    skipped: list[Skip] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class WatchConfig:
    """The file-watch part of `HmrConfig`.

    With `enabled`, the service watches its scope directories through the `fs`
    service and reloads the changes that each debounce window collects, so the
    host needs no call of `Hmr.reconcile`. The watch needs a provider for the `fs`
    service and one for the `timer` service, and it ends with them and with `Hmr`.

    Examples:
        ```python
        >>> HmrConfig(watch=WatchConfig(enabled=True, debounce=0.5)).watch.files
        ('.', '!**/.*', '!**/__pycache__')
        ```

    Attributes:
        enabled: Whether the service starts the watch. With `False`, the host calls
            `Hmr.reconcile` with the paths it found.
        files: The glob patterns that say which entry below a scope directory the
            watch keeps, as the `filter` of `FsService.watch`. A pattern is
            relative to the watched directory. No watch starts when the tuple is
            empty; with `enabled`, the service then logs a warning.
        debounce: The quiet time in seconds. A change restarts the wait, and the
            changes of one wait reload in one transaction.
    """

    enabled: bool = False
    files: tuple[str, ...] = (".", "!**/.*", "!**/__pycache__")
    debounce: float = 0.1


@dataclass(frozen=True, slots=True)
class HmrConfig:
    """The config of `Hmr`.

    Attributes:
        scope: The directories whose modules can reload. A relative entry is relative
            to the working directory at the start of the service. An empty tuple
            means that working directory. A watch covers these same directories
            (see `WatchConfig`).
        host_modules: The names of modules that never reload, in addition to the
            modules that the `__main__` module imports.
        watch: The `WatchConfig` of the optional file watch. By default the service
            watches nothing, and the host calls `Hmr.reconcile` with the paths it
            found.
    """

    scope: tuple[str, ...] = ()
    host_modules: frozenset[str] = frozenset()
    watch: WatchConfig = WatchConfig()


@dataclass(slots=True, eq=False)
class _Stale:
    """A registered component that a changed module exports, and its import attempt."""

    entry: Exporter
    """The place that the replacement comes from."""
    entries: list[str]
    """The modules that no other module of the component imports, `entry` first."""
    exporters: list[Exporter]
    """Every place that holds the component."""
    modules: set[str]
    """The closure of the component in the old module graph."""
    value: object = None
    """The value that the new entry module holds in the place of the component."""
    replacement: Component | None = None
    """`value`, after the registry accepted it as a component."""
    error: BaseException | None = None
    skip: SkipReason | None = None
    """Why the component cannot be replaced in place, when it cannot."""
    loaded: list[str] = field(default_factory=list)
    """The modules that the attempt loaded for the first time."""

    def roots(self) -> list[str]:
        """Return the modules whose new imports decide the unit of the component."""
        return [
            *dict.fromkeys(exporter.module for exporter in self.exporters),
            *self.entries,
        ]


@dataclass(slots=True, eq=False)
class _Running:
    """The transaction that runs now."""

    inside: bool = False
    """Whether the transaction runs synchronous code now."""
    moved: set[Fiber] = field(default_factory=set)
    """The fibers that stage 2 replaced."""
    applying: Deferred[None] | None = None
    """Completes when `sys.modules` is final; `None` while no `_apply` runs."""

    @contextlib.contextmanager
    def synchronous(self) -> Iterator[None]:
        """Mark the code in the block as a part of the transaction."""
        self.inside = True
        try:
            yield
        finally:
            self.inside = False

    @contextlib.contextmanager
    def changing_modules(self) -> Iterator[None]:
        """Mark the code in the block as the part that can change `sys.modules`."""
        applying = self.applying = Deferred[None]()
        try:
            yield
        finally:
            self.applying = None
            applying.resolve(None)


class _Watch:
    """The file watch of `Hmr`: it collects changes and reloads one batch.

    The batch lives as long as `Hmr`. The connections that fill it, the watches of
    the scope directories and the debounce timer, run in their own fiber, which
    needs the `fs` service and the `timer` service: `connect` runs each time that
    fiber loads, and its effects end when a provider goes. A new connection keeps
    the batch, and restarts the wait when the batch holds a change that the wait of
    the old one did not end.

    A `change` event adds its path to the batch and restarts the debounce wait.
    When a wait ends, one transaction reloads the batch: the paths of the changes
    it collected, and the paths that the batch before it kept. A path stays for a
    later batch while an aborted unit has a module whose file is that path or lies
    below it, because that file still holds the code the transaction did not
    apply; a transaction that rejects keeps its whole batch. The flushes run one
    after another, each behind the handling of the one before it, so each one sees
    what that one kept.
    """

    def __init__(self, hmr: "Hmr") -> None:
        self._hmr = hmr
        self._logger = hmr.ctx.logger("hmr")
        self._stashed: set[str] = set()
        self._retained: set[str] = set()
        # The end of the last queued flush. Each flush waits for the flushes before
        # it, so that it sees the paths that the last one kept. The first flush has
        # nothing to wait for, so this one starts resolved.
        self._flushing = Deferred.resolved(None)

    def connect(self, ctx: "Context") -> None:
        """Watch the scope directories, in the fiber that injects `fs` and `timer`.

        The watches and the debounce timer are effects of that fiber, so they end
        with it, and the batch stays for the next connection.
        """
        config = self._hmr.config.watch
        send = ctx["debounce"](self._flush_later, config.debounce)

        def on_change(path: str) -> None:
            self._logger.debug("change detected at %s", path)
            self._stashed.add(path)
            send()

        for directory in self._hmr._scope:
            self._logger.info("watching %s in %s", list(config.files), directory)
            ctx["fs"].watch(directory, filter=config.files).on("change", on_change)
        if self._stashed:
            send()

    def _flush_later(self) -> None:
        """Add one flush behind the flushes that are already queued."""
        previous, done = self._flushing, Deferred[None]()
        self._flushing = done

        async def run() -> None:
            try:
                await previous
                await self._flush()
            finally:
                done.resolve(None)

        # The debounce callback can run while a transaction runs its synchronous
        # part, and `reconcile` rejects a call there. The task starts one step
        # later, when that part has ended.
        spawn(self._hmr.ctx.scheduler, run(), fiber=self._hmr.ctx._fiber)

    async def _flush(self) -> None:
        """Reload one batch, and keep the paths that a later batch needs again."""
        # Two debounce windows, with the first flush still queued, leave the second
        # flush with no path of its own. It starts no transaction.
        if not self._stashed:
            return
        batch = self._retained | self._stashed
        self._retained.clear()
        self._stashed.clear()
        try:
            result = await self._hmr.reconcile(lambda: batch)
        except Exception as error:  # noqa: BLE001 - the batch is retried, and the reason is reported
            self._logger.warning(error)
            self._retained.update(batch)
            return
        if result.skipped:
            self._logger.warning(
                "skipped changes, which apply after a restart:\n%s",
                "\n".join(
                    f"- {name} ({skip.reason})"
                    for skip in result.skipped
                    for name in skip.modules
                ),
            )
        # A unit that aborted has its old modules back, so the files that concern
        # one of them have to be read again by a later transaction.
        aborted = [name for unit in result.aborted for name in unit.modules]
        self._retained.update(retry_paths(batch, aborted))


class Hmr(Service):
    """The service that reloads changed modules and moves component fibers.

    Without it, a change to the code of a plugin needs a restart of the host, and
    the restart loses the state of the host and of every other plugin.
    `importlib.reload` alone does not help: it runs the module again, but the fibers
    that already run keep the old functions and classes, and other modules keep
    references to the old module. `Hmr` imports every affected module again, and
    moves each live fiber to the new component. The fiber reverts the effects of the
    old code first, so the old code leaves nothing behind.

    A development tool or an interactive host that knows which files changed calls
    `reconcile`. The service finds the loaded modules that the change affects, imports
    them again, and moves the live fibers of the components that they export to the new
    code with `RegistryService.replace`. A fiber keeps its identity, its config, and its
    place in the fiber tree.

    With `HmrConfig.watch` enabled, the service watches its scope directories
    through the `fs` service and reloads the changes of each debounce window as one
    transaction, with the `timer` service for the wait. A batch keeps the paths of
    a unit that aborted, so the next window retries them. Without the watch, the
    host reports the changes it found with `reconcile`.

    A transaction runs in three stages. It imports the new modules and checks each new
    component. Components that share a changed module form one unit, and a unit
    commits, aborts, or is skipped as a whole. If an import of a unit fails, or a new
    value is not a component, the unit is aborted: its old modules come back and
    nothing in it applies. A unit that cannot apply in place is skipped in the same
    way. The other units replace their components, and then the transaction waits for
    the moved fibers. A new component whose `apply` raises leaves its fiber `FAILED`,
    and the next change of its file retries it.

    The service sees the modules that its graph function covers (by default the
    modules below `HmrConfig.scope`, outside the Python installation). A module outside
    the graph never reloads.

    Only one `Hmr` is active in a process, because `sys.modules` belongs to the
    process. A second one fails at start with `CordisError`, and can start after the
    first is disposed. A dispose gives up the place of the service as soon as
    `sys.modules` is final: it waits only while an import job runs on another
    thread, and a transaction whose job runs then rolls back and rejects. A disposed
    service does not reload: `reconcile` rejects, also on a reference that the host
    kept. So a second `Hmr` never changes `sys.modules` while an import of the first
    one runs, and the first never changes it after the second starts.

    The import stage of a transaction runs on the owner thread, and blocks it, unless
    `run_imports` runs it elsewhere (see `ImportRunner`).

    !!! warning "Host limits"

        - An object that the host holds, and a name that a host module imported with
          `from plugin import name`, keep the old code.
        - The module globals of a reloaded module start again from the module source.
          A C extension does not reload.
        - A reload affects the whole process: other root contexts and other libraries
          that imported a reloaded module also see the new module.
        - Python checks a bytecode cache file against the modification time of the
          source in whole seconds, and against its size. A change in the same second
          that keeps the size can load the old bytecode.
        - The old imports of a module that was imported after the last transaction, and
          that changed before the next one, come from its new source.
        - `reconcile` finds a nested call only through a view of the service, which
          `ctx["hmr"]` returns. A component that calls `reconcile` reads it this way,
          so the component, or an ancestor, must inject `hmr`. A call through a
          reference that the host keeps outside a context is not found. If a moved
          fiber waits for such a call, the transaction does not end.

    Call every method on the owner thread.

    The service runs in an unrestricted context. A restricted component can read it when
    its rules admit `hmr`, and then it has the authority of the service over every
    component that a module change reaches. What it reads is filtered: `ReloadResult`
    gives `FiberView` objects. An `Hmr` that is provided in a restricted context is
    not supported.

    Args:
        ctx: The context of the component.
        config: The `HmrConfig`, or `None` for the default.
        graph: The `ModuleGraph` function that gives the imports of a module. The
            default is `source_graph` over `HmrConfig.scope`.
        run_imports: The `ImportRunner` that runs the import stage of a transaction.
            The default runs it at once on the owner thread. A host with a frame loop
            passes a runner that runs it on another thread, so that the frames go on
            during a reload.

    Raises:
        CordisError: At start, if another `Hmr` is active in the process.

    Examples:
        ```python
        >>> fiber = root.use(Hmr)
        >>> result = root.get("hmr").reconcile(lambda: ["/app/plugins/greet.py"])
        >>> result.done()
        True
        ```

    Attributes:
        config: The `HmrConfig`.
        host_modules: The names of the modules that never reload: the modules that the
            `__main__` module imports, found at start, and `HmrConfig.host_modules`.
    """

    provide = "hmr"
    _active: ClassVar["Hmr | None"] = None

    def __init__(
        self,
        ctx: Context,
        config: HmrConfig | None = None,
        *,
        graph: ModuleGraph | None = None,
        run_imports: ImportRunner | None = None,
    ) -> None:
        super().__init__(ctx)
        self.config = config or HmrConfig()
        self._run_imports = run_imports or _run_inline
        self.host_modules: frozenset[str] = self.config.host_modules
        self._scope = tuple(os.path.abspath(entry) for entry in self.config.scope) or (
            os.getcwd(),
        )
        self._edges = EdgeCache(graph or source_graph(self._scope))
        self._tail: Deferred[None] | None = None
        self._running: _Running | None = None
        self._releasing = False
        watch = self.config.watch
        if watch.enabled and not watch.files:
            self._logger.warning(
                "the watch is enabled with empty files: no watch starts"
            )
        elif watch.enabled:
            ctx.inject(["fs", "timer"], _Watch(self).connect)

    @property
    def _logger(self) -> Logger:
        return self.ctx.logger("hmr")

    def cordis_init(self) -> Disposer:
        """Find the host modules, and take the one active place of the process.

        The disposer starts the release of the place: from then on `reconcile`
        rejects. The place stays taken until `sys.modules` is final.
        """
        if Hmr._active is not None:
            raise CordisError("another HMR instance is active in this process")
        edges = self._edges.snapshot()
        main = loaded_module("__main__")
        if main is not None and module_file(main) is not None:
            self.host_modules |= closure(["__main__"], edges)
        Hmr._active = self
        return self._release

    def _release(self) -> Deferred[None] | None:
        """Start the release of the one active place of the process.

        While an import job runs, `sys.modules` can change, so the place stays taken
        until the running `_apply` has rolled back or has finished. The result is the
        `Deferred` that the dispose waits for. A transaction that waits for anything
        else, such as `changes`, a queued transaction, or a moved fiber, does not
        keep the place.
        """
        self._releasing = True
        running = self._running
        applying = None if running is None else running.applying
        if applying is None:
            Hmr._active = None
            return None

        async def wait() -> None:
            await applying
            Hmr._active = None

        return spawn(self.ctx.scheduler, wait(), fiber=self.ctx._fiber)

    def _check_place(self) -> None:
        """Raise `CordisError` unless this instance holds the place and keeps it.

        A call through a view of the service runs with a shadow of the instance as
        `self`, so the check compares the original object.
        """
        if Hmr._active is not get_original(self) or self._releasing:
            raise CordisError("Context has been disposed")

    @owner_thread("ctx.scheduler")
    def reconcile(self, changes: Changes) -> Deferred[ReloadResult]:
        """Reload the modules that the changed paths affect, and move their fibers.

        `changes` runs inside the transaction and returns the changed paths: absolute
        paths of files or directories. A loaded module is changed when its file is a
        path or is below a path. Every module that imports a changed module reloads too,
        also when no component uses it, so that a later import gets the new code.
        A registered component that a reloaded module exports moves to the value of the
        same attribute in the new module. A component that an unchanged module exports
        and a reloaded module imports by name keeps its fibers.

        A host module or a C extension module that changed is skipped, and the other
        changes apply.

        Transactions run one at a time: a call waits for the running transaction.
        After the dispose of the service has started, a call rejects at once, and a
        queued transaction rejects when it starts, with no change to `sys.modules`. A
        transaction whose import job runs when the dispose starts does not commit: it
        rolls back like any other error that ends the transaction, its fibers keep the
        old code, and it rejects.
        A call from inside the running transaction rejects at once: a call that runs
        while the transaction runs synchronous code (`changes`, an import, or the start
        of a moved fiber), and a call from a fiber that the transaction moved, or from
        a fiber below one. A call from a moved fiber after the transaction ended runs
        normally.
        If `changes` raises, or returns a `Deferred` that rejects, the transaction
        rejects with that error and `sys.modules` is as it was. The same holds for any
        other error that ends the transaction after the modules are evicted, such as an
        error of the host `graph` function or a `KeyboardInterrupt` from an import: the
        transaction restores every evicted module, removes the modules that it loaded
        for the first time, and rejects with that error. An `Exception` from the import
        of a component is not such an error: it aborts that component only.

        The modules that the transaction loaded are the modules that it created from a
        spec that the import system found for its imports, on the thread that runs
        them. Only these modules are removed by a rollback, or by an abort when they ran
        against a module that comes back. These modules stay loaded: a module that
        another thread imports while the transaction imports, also when an import of the
        transaction looked the name up first; a module that module code puts into
        `sys.modules` itself, unless its `__spec__` is a spec that the import system
        found for the transaction; a module that existed before the imports and that
        module code reloads; a module that a finder which module code puts first in
        `sys.meta_path` finds; and a module that the host `graph` function imports.

        The import stage runs through the `run_imports` runner of the service. With the
        default runner, an import runs on the owner thread and blocks it until the
        import ends. With a runner that runs the job on another thread, the owner
        thread goes on with its steps, and the transaction continues on the owner
        thread when the job ends. A call of `reconcile` from such a step waits for the
        running transaction.

        !!! warning "Imports on another thread"

            - While the job runs, the accepted modules are not in `sys.modules`. Code
              that the owner thread runs in that time must not import a module of the
              scope: it gets the new module, and waits for the import lock if the job
              imports the same module.
            - Module code that needs the main thread, such as GUI setup or
              `signal.signal`, fails on a worker thread. The unit aborts, and its old
              modules come back. Module code that calls a method of a context, a
              fiber, or a service fails with `WRONG_THREAD` in the same way.
            - A CPU-bound import slows the frames of the owner thread, because of the
              global interpreter lock, but it does not stop them.
            - The host must not run another reloader that changes `sys.modules` while
              the job runs.

        Args:
            changes: A function that returns the changed paths, or a `Deferred` of them.

        Returns:
            A `Deferred` that resolves with the `ReloadResult` after the moved fibers
            settle. An error from an import, from `RegistryService.replace`, or from a
            moved fiber goes to the log and does not reject it. It rejects with
            `CordisError("cannot start a transaction inside another transaction")` for
            a nested call, with `CordisError("Context has been disposed")` when the
            service is disposed or disposing, and with `TypeError` for a path that is
            not absolute.

        Examples:
            ```python
            >>> hmr = root.get("hmr")
            >>> result = hmr.reconcile(lambda: ["/app/plugins/greet.py"]).result()
            >>> [fiber.uid is not None for fiber in result.settled]
            [True]
            ```
        """
        try:
            self._check_place()
            if self._is_nested(self.ctx._fiber):
                raise CordisError(
                    "cannot start a transaction inside another transaction"
                )
        except CordisError as error:
            rejected = Deferred[ReloadResult]()
            rejected.reject(error)
            return rejected
        previous = self._tail
        done = Deferred[None]()
        self._tail = done
        with self.ctx.scheduler.call():
            return start(
                self.ctx.scheduler,
                self._transaction(previous, done, changes),
                fiber=self.ctx._fiber,
            )

    def _is_nested(self, caller: Fiber) -> bool:
        """Tell whether a call from `caller` runs inside the running transaction."""
        running = self._running
        if running is None:
            return False
        if running.inside:
            return True
        fiber = caller
        while fiber not in running.moved:
            parent = fiber.parent._fiber
            if parent is fiber:
                return False
            fiber = parent
        return True

    async def _transaction(
        self, previous: Deferred[None] | None, done: Deferred[None], changes: Changes
    ) -> ReloadResult:
        try:
            if previous is not None:
                await previous
            self._check_place()
            running = self._running = _Running()
            with running.synchronous():
                produced = changes()
            if isinstance(produced, Deferred):
                produced = await produced
            roots = _roots(produced)
            result = ReloadResult()
            fibers = await self._apply(roots, result, running)
            running.moved.update(fibers)
            for fiber in fibers:
                # the fiber has logged its own failure
                with contextlib.suppress(Exception):
                    await fiber.wait()
            result.settled.extend(fiber for fiber in fibers if fiber.uid is not None)
            return result
        finally:
            self._running = None
            done.resolve(None)

    async def _apply(
        self, roots: set[str], result: ReloadResult, running: _Running
    ) -> list[Fiber]:
        """Run stages 1 and 2, record the skips and aborts, and return the moved fibers.

        The method has two owner blocks and one `await` between them. The first block
        finds the stale components, evicts the accepted modules, and gives the import
        job (`_import_stale`) to the runner. When the runner returns a `Deferred`, the
        method awaits it, and other steps run on the owner thread in the meantime. The
        second block checks each new value against the registry, partitions the
        components into units, restores the kept units, and replaces the committed
        components.

        The job touches only `importlib`, `sys.modules`, and the stale items; every
        registry, context, and logger call is in an owner block. An error that ends the
        transaction after the first block, also a rejected runner `Deferred`, rolls
        `sys.modules` back. The runner contract says that the job has ended by then.

        The method keeps the place of the process until `sys.modules` is final: a
        dispose of the service waits for the end of the method, and no later than that.
        An instance whose release has started rejects at the start of the method, and
        after the `await`, where it rolls back instead of committing.
        """
        self._check_place()
        with running.changing_modules():
            backup, recorder, accepted = Backup(), ImportRecorder(), set[str]()
            # an error that ends the transaction puts every module back, so that the
            # transaction commits or leaves `sys.modules` as it was
            try:
                with running.synchronous():
                    old = self._edges.snapshot()
                    changed = self._classify(match_roots(roots, old), result)
                    if not changed:
                        return []
                    accepted = accepted_modules(changed, old, self.host_modules)
                    stale = self._stale_components(accepted, old)
                    owned = set().union(*(item.modules for item in stale))
                    for name in sorted(changed - owned):
                        self._logger.debug("evict %s (no dependent component)", name)
                    backup.evict(accepted)
                    importlib.invalidate_caches()
                    retained = set(sys.modules)
                    pending = self._run_imports(
                        functools.partial(_import_stale, stale, accepted, recorder)
                    )
                if pending is not None:
                    await pending
                with running.synchronous():
                    # a release that started during the job ends the transaction here,
                    # and the rollback below puts the modules back
                    self._check_place()
                    for item in stale:
                        self._check(item)

                    # the new graph is read once, before any module comes back
                    new = self._edges.peek(backup.unloaded())
                    units = partition(
                        stale,
                        [
                            item.modules
                            | closure(item.roots(), new, retained.__contains__)
                            for item in stale
                        ],
                        accepted,
                    )
                    aborted = [
                        u for u in units if any(i.error is not None for i in u.items)
                    ]
                    skipped = [
                        u
                        for u in units
                        if u not in aborted and any(i.skip is not None for i in u.items)
                    ]
                    committed = [
                        u for u in units if u not in aborted and u not in skipped
                    ]
                    kept = [*aborted, *skipped]

                    self._adopt_unowned(units, committed, kept, accepted, old)
                    restored = set().union(*(unit.modules for unit in kept))
                    # a module that stage 1 loaded for the first time stays loaded,
                    # unless it ran against the new version of a module that comes back
                    for name in (name for item in stale for name in item.loaded):
                        if closure([name], new, retained.__contains__) & restored:
                            backup.evict([name])
                    backup.restore(restored)
            except BaseException:
                backup.rollback([n for n in recorder.loaded() if n not in accepted])
                raise

            with running.synchronous():
                for unit in aborted:
                    failure = next(i.error for i in unit.items if i.error is not None)
                    result.aborted.append(Abort(sorted(unit.modules), failure))
                for unit in skipped:
                    reason = next(i.skip for i in unit.items if i.skip is not None)
                    result.skipped.append(Skip(sorted(unit.modules), reason))

                applied = {item for unit in committed for item in unit.items}
                fibers = self._replace([item for item in stale if item in applied])
                self._edges.snapshot()
        return fibers

    def _classify(self, matched: set[str], result: ReloadResult) -> set[str]:
        """Return the changed modules that can reload, and record the skipped ones."""
        changed: set[str] = set()
        for name in sorted(matched):
            if name in self.host_modules:
                result.skipped.append(Skip([name], SkipReason.HOST_MODULE))
            elif _is_extension(name):
                result.skipped.append(Skip([name], SkipReason.EXTENSION_MODULE))
            else:
                changed.add(name)
        return changed

    def _stale_components(
        self, accepted: set[str], old: dict[str, tuple[str, ...]]
    ) -> list[_Stale]:
        """Describe the registered components that the accepted modules export."""
        loaded = [name for name in old if name in accepted]
        return [
            _stale(exporters, old, accepted)
            for exporters in find_components(loaded, self.ctx._registry).values()
        ]

    def _check(self, item: _Stale) -> None:
        """Check the new value of an imported component, and log a failed import."""
        registry = self.ctx._registry
        value = item.value
        if item.error is None:
            if registry.resolve(value) is None:  # type: ignore[arg-type]
                item.error = CordisError(
                    f"invalid component at {item.entry.module}, expect function or "
                    f'object with an "apply" method, received {type(value).__name__}'
                )
            else:
                item.replacement = value  # type: ignore[assignment]
                if _holds_other_value(item, value, registry):  # type: ignore[arg-type]
                    item.skip = SkipReason.AMBIGUOUS_EXPORT
        if item.error is not None:
            self._logger.warning(
                "failed to import %s", item.entry.module, exc_info=item.error
            )

    @staticmethod
    def _adopt_unowned(
        units: list[Unit[_Stale]],
        committed: list[Unit[_Stale]],
        kept: list[Unit[_Stale]],
        accepted: set[str],
        old: dict[str, tuple[str, ...]],
    ) -> None:
        """Add each evicted module that no unit owns to the kept units that it reaches.

        The module comes back with the kept units that it imports in the old graph, so
        that it links against the modules that they restore. When it also reaches a
        committed unit, neither version is consistent, and it stays evicted.
        """
        owned = set().union(*(unit.modules for unit in units))
        for name in sorted(accepted - owned):
            reached = closure([name], old, lambda other: other not in accepted)
            if any(not unit.modules.isdisjoint(reached) for unit in committed):
                continue
            for unit in kept:
                if not unit.modules.isdisjoint(reached):
                    unit.modules.add(name)

    def _replace(self, applied: list[_Stale]) -> list[Fiber]:
        """Replace each component with its new value, and return the moved fibers."""
        registry = self.ctx._registry
        fibers: list[Fiber] = []
        for item in applied:
            old, new = item.entry.value, item.replacement
            # a module that only imports its component by name runs the same function
            if new is None or registry.resolve(new) == registry.resolve(old):
                continue
            try:
                moved = registry.replace(old, new)
            except Exception as error:
                self._logger.warning(
                    "failed to reload component at %s",
                    item.entry.module,
                    exc_info=error,
                )
                continue
            if moved:
                self._logger.info("reload component at %s", item.entry.module)
                fibers.extend(moved)
        return fibers


def _run_inline(job: Callable[[], None]) -> None:
    """Run `job` on the calling thread. This is the default `ImportRunner`."""
    job()


def _is_extension(name: str) -> bool:
    """Tell whether the loaded module `name` is a C extension."""
    file = module_file(sys.modules[name])
    return file is not None and file.endswith(
        tuple(importlib.machinery.EXTENSION_SUFFIXES)
    )


def _import_stale(
    stale: list[_Stale], accepted: set[str], recorder: ImportRecorder
) -> None:
    """Import the new modules of each stale component, and read its new value.

    The job touches only `importlib`, `sys.modules`, and the items. An `Exception`
    from the import of a component is the `error` of its item, and the job goes on
    with the next item; any other error ends the job. Each item's `loaded` gets the
    modules that `recorder` reports as loaded by its import, except the `accepted`
    modules.
    """
    with recorder.recording():
        for item in stale:
            start = len(recorder)
            try:
                for name in item.entries[1:]:
                    importlib.import_module(name)
                module = importlib.import_module(item.entry.module)
                item.value = item.entry.read(module)
            except Exception as error:
                item.error = error
            item.loaded = [
                name for name in recorder.loaded(start) if name not in accepted
            ]


def _holds_other_value(
    item: _Stale, value: Component, registry: RegistryService
) -> bool:
    """Tell whether an entry module holds a component other than `value`.

    A module that has an `apply` function stands for that function, so two places hold
    the same component when the registry resolves them to the same runner.
    """
    expected = registry.resolve(value)
    return any(
        exporter is not item.entry
        and exporter.module in item.entries
        and registry.resolve(exporter.read(sys.modules[exporter.module])) != expected  # type: ignore[arg-type]
        for exporter in item.exporters
    )


def _roots(paths: Iterable[Any]) -> set[str]:
    """Return the normalized absolute paths, or raise `TypeError` for another value."""
    roots: set[str] = set()
    for path in paths:
        text = os.fspath(path) if isinstance(path, os.PathLike) else path
        if not isinstance(text, str) or not os.path.isabs(text):
            shown = json.dumps(text, default=repr)
            raise TypeError(f"invalid root {shown}, expected an absolute path")
        roots.add(os.path.normpath(text))
    return roots


def _stale(
    exporters: list[Exporter],
    old: dict[str, tuple[str, ...]],
    accepted: set[str],
) -> _Stale:
    """Describe the component that `exporters` hold, with its old-graph closure."""
    names = list(dict.fromkeys(exporter.module for exporter in exporters))
    closures = {
        name: closure([name], old, lambda other: other not in accepted)
        for name in names
    }
    # the entries are the modules that no other module of the component imports
    entries = [
        name
        for name in names
        if not any(name in closures[other] for other in names if other != name)
    ] or names[:1]
    entry = next(exporter for exporter in exporters if exporter.module == entries[0])
    modules = set().union(*closures.values())
    return _Stale(entry, entries, exporters, modules)
