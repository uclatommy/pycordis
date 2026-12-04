"""The module table: match files, evict and restore modules, find components."""

import contextlib
import importlib.abc
import os
import sys
import threading
from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from pycordis.hmr._graph import loaded_module, module_file
from pycordis.registry import Component, RegistryService, Runtime


def module_files(names: Iterable[str]) -> dict[str, str]:
    """Return the file of each loaded module of `names` that has one, by name.

    Each path is absolute and normalized, so it compares with the paths that
    `FsService.resolve` gives and with the paths of a `change` event.
    """
    files: dict[str, str] = {}
    for name in names:
        module = loaded_module(name)
        if module is None:
            continue
        file = module_file(module)
        if file is not None:
            files[name] = os.path.abspath(file)
    return files


def containing_root(path: str, roots: set[str]) -> str | None:
    """Return the root of `roots` that `path` is or lies below, or `None`.

    The walk goes one whole path segment at a time, so the root `/a/root` does
    not hold for the file `/a/root-sibling/m.py`.
    """
    while True:
        if path in roots:
            return path
        parent = os.path.dirname(path)
        if parent == path:
            return None
        path = parent


def retry_paths(changes: Iterable[str], modules: Iterable[str]) -> set[str]:
    """Return the changed paths that a retry of `modules` needs again.

    After a unit aborts, its modules are in `sys.modules` with their old code, so
    a later transaction applies the change only when it reads those files again.
    A changed path is needed again when the file of one of the modules is that
    path or lies below it. A module whose file is gone has no new code to read, so
    it needs no retry: a file that comes back is a new change.
    """
    anchors = {os.path.normpath(root) for root in changes}
    return {
        root
        for file in module_files(modules).values()
        if os.path.exists(file) and (root := containing_root(file, anchors)) is not None
    }


def match_roots(roots: set[str], names: Iterable[str]) -> set[str]:
    """Return the names of the loaded modules whose files are a root or lie below one.

    The ancestors of each file are looked up in `roots`, so a root matches whole path
    segments only: `/a/root` does not match `/a/root-sibling/m.py`.
    """
    return {
        name
        for name, file in module_files(names).items()
        if containing_root(file, roots) is not None
    }


@dataclass(frozen=True, slots=True)
class _Saved:
    """A module that eviction removed, with the attribute of its parent package."""

    module: ModuleType
    parent: ModuleType | None
    attribute: Any


class Backup:
    """The modules that `evict` removed, kept so that `restore` can put them back."""

    def __init__(self) -> None:
        self._saved: dict[str, _Saved] = {}

    def evict(self, names: Iterable[str]) -> None:
        """Remove the loaded modules `names` from `sys.modules`, and from their parents.

        `import a.b` sets the attribute `b` on the package `a`. Eviction removes the
        attribute too, so that a later `import a.b` binds the new module.
        """
        # a submodule goes before its package, so that it still finds the package
        for name in sorted(names, key=lambda name: -name.count(".")):
            module = sys.modules.pop(name)
            parent_name, _, child = name.rpartition(".")
            parent = loaded_module(parent_name) if parent_name else None
            attribute = None
            if parent is not None and child in parent.__dict__:
                attribute = parent.__dict__.pop(child)
            self._saved[name] = _Saved(module, parent, attribute)

    def unloaded(self) -> dict[str, ModuleType]:
        """Return the evicted modules that `sys.modules` does not hold now, by name."""
        return {
            name: saved.module
            for name, saved in self._saved.items()
            if name not in sys.modules
        }

    def restore(self, names: Iterable[str]) -> None:
        """Put the evicted modules `names` back, over a module that took the name."""
        for name in names:
            saved = self._saved[name]
            sys.modules[name] = saved.module
            if saved.parent is not None and saved.attribute is not None:
                setattr(saved.parent, name.rpartition(".")[2], saved.attribute)

    def rollback(self, loaded: Collection[str]) -> None:
        """Remove the modules of `loaded`, and restore the other evicted modules.

        `loaded` names the modules that were loaded for the first time after the
        backup began. The method removes each of them that `sys.modules` holds, and a
        removed module leaves no attribute on its parent package. Then it restores
        each evicted module that `loaded` does not name, also over a module that took
        its name. Every other module of `sys.modules` stays as it is.
        """
        for name in sorted(
            (name for name in loaded if name in sys.modules),
            key=lambda n: -n.count("."),
        ):
            module = sys.modules.pop(name)
            parent_name, _, child = name.rpartition(".")
            parent = sys.modules.get(parent_name) if parent_name else None
            if parent is not None and parent.__dict__.get(child) is module:
                del parent.__dict__[child]
        self.restore(name for name in self._saved if name not in loaded)


class ImportRecorder(importlib.abc.MetaPathFinder):
    """A finder that records the modules that the import system looks up on one thread.

    Inside `recording`, the recorder is the first finder of `sys.meta_path`. The
    import system asks the finders only for a module that `sys.modules` does not
    hold, so each recorded name is a module that an import on the recording thread
    loaded, or tried to load. The recorder finds no module itself, and the other
    finders do the import. A lookup on another thread is not recorded, so a module
    that another thread imports at the same time is not in `names`.
    """

    def __init__(self) -> None:
        self.names: list[str] = []
        """The looked-up names, in the order of the lookups."""
        self._thread: int | None = None

    @contextlib.contextmanager
    def recording(self) -> Iterator[None]:
        """Record the lookups of the calling thread for the duration of the block."""
        self._thread = threading.get_ident()
        # A new list, never a change in place: an import on another thread iterates
        # the list that it read, and a removal in place can make it skip a finder.
        sys.meta_path = [self, *sys.meta_path]
        try:
            yield
        finally:
            sys.meta_path = [finder for finder in sys.meta_path if finder is not self]
            self._thread = None

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> None:
        """Record `fullname` for a lookup on the recording thread, and find nothing."""
        if threading.get_ident() == self._thread:
            self.names.append(fullname)
        return None


@dataclass(frozen=True, slots=True)
class Exporter:
    """A place where a module holds a component.

    Attributes:
        module: The module name.
        attribute: The attribute of the module that holds the component, or `None` when
            the module is the component.
        value: The component at the time of the search.
    """

    module: str
    attribute: str | None
    value: Component

    def read(self, module: ModuleType) -> object:
        """Return the value that `module` (the new version) holds in this place."""
        if self.attribute is None:
            return module
        return getattr(module, self.attribute, None)


def find_components(
    names: Iterable[str], registry: RegistryService
) -> dict[Runtime, list[Exporter]]:
    """Group the components that the modules `names` export by their runtime record.

    A component of a module is the module itself, or a value in its namespace, that
    `registry` has a live fiber for. A module that several places export, such as an
    entry module that re-exports an implementation, is one group.
    """
    groups: dict[Runtime, list[Exporter]] = {}
    for name in names:
        module = sys.modules[name]
        places = [(None, module)] + [
            (attribute, value)
            for attribute, value in list(module.__dict__.items())
            if not attribute.startswith("__")
        ]
        for attribute, value in places:
            try:
                runtime = registry.get(value)
            except TypeError:
                continue  # a callable value that cannot be hashed is no component
            if runtime is not None:
                groups.setdefault(runtime, []).append(Exporter(name, attribute, value))
    return groups
