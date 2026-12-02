"""The module graph: the imports of a module, the reach of a change, and the cache."""

import importlib
import importlib.machinery
import importlib.util
import json
import logging
import sys
import sysconfig
from collections.abc import Callable, Collection
from pathlib import Path
from types import ModuleType

import pytest
from hmr_fixtures import PluginDir

from pycordis import hmr
from pycordis.hmr import EdgeCache, accepted_modules, closure, source_graph

PKG = {"pkg/__init__.py": "x = 1", "pkg/leaf.py": "x = 1"}
SUB = {**PKG, "pkg/sub/__init__.py": "", "pkg/sub/leaf.py": "x = 1"}

# (files, the module to import, its expected edges)
CASES = {
    "import-dotted": ({**PKG, "m.py": "import pkg.leaf"}, "m", {"pkg", "pkg.leaf"}),
    "from-module": ({**PKG, "m.py": "from pkg import leaf"}, "m", {"pkg", "pkg.leaf"}),
    "from-attribute": (
        {**PKG, "m.py": "from pkg import x"},
        "m",
        {"pkg"},
    ),
    "from-dotted": (
        {**SUB, "m.py": "from pkg.sub import leaf"},
        "m",
        {"pkg", "pkg.sub", "pkg.sub.leaf"},
    ),
    "star": ({**PKG, "m.py": "from pkg import *"}, "m", {"pkg"}),
    "function-and-if": (
        {
            "a.py": "",
            "b.py": "",
            "m.py": "if True:\n    import a\n\ndef f():\n    import b\n",
        },
        "m",
        {"a", "b"},
    ),
    "dynamic-import-is-no-edge": (
        {"a.py": "", "m.py": "import importlib\nimportlib.import_module('a')"},
        "m",
        {"importlib"},
    ),
    "relative-sibling": (
        {**PKG, "pkg/m.py": "from . import leaf\nfrom .leaf import x"},
        "pkg.m",
        {"pkg", "pkg.leaf"},
    ),
    "relative-parent": (
        {**SUB, "pkg/sub/m.py": "from .. import leaf\nfrom ..leaf import x"},
        "pkg.sub.m",
        {"pkg", "pkg.leaf", "pkg.sub"},
    ),
    "package-init-and-parent": (
        {"pkg/__init__.py": "from . import leaf", "pkg/leaf.py": ""},
        "pkg",
        {"pkg.leaf"},
    ),
    "submodule-has-parent-edge": ({**PKG, "pkg/sub.py": ""}, "pkg.sub", {"pkg"}),
}


@pytest.mark.parametrize("case", CASES)
def test_graph_lists_the_modules_that_a_file_imports(
    plugins: PluginDir, case: str
) -> None:
    files, name, expected = CASES[case]
    for relative, source in files.items():
        plugins.write(relative, source)
    importlib.invalidate_caches()
    importlib.import_module(name.split(".")[0])
    module = importlib.import_module(name)

    edges = source_graph([str(plugins.path)])(module)

    assert edges is not None
    assert set(edges) == expected
    assert len(edges) == len(set(edges))


@pytest.mark.parametrize("package", ["", "pkg"])
def test_graph_skips_a_relative_import_above_the_top_package(
    plugins: PluginDir, package: str
) -> None:
    file = plugins.write("m.py", "import json\nfrom ... import a")
    module = ModuleType("m")
    module.__package__ = package
    module.__spec__ = importlib.util.spec_from_file_location("m", file)

    assert source_graph([str(plugins.path)])(module) == ("json",)


def test_graph_finds_an_imported_submodule_that_is_not_loaded(
    plugins: PluginDir,
) -> None:
    for relative, source in {**PKG, "m.py": "from pkg import leaf"}.items():
        plugins.write(relative, source)
    module = importlib.import_module("m")
    del sys.modules["pkg.leaf"]

    assert set(source_graph([str(plugins.path)])(module) or ()) == {"pkg", "pkg.leaf"}


def test_graph_raises_syntax_error_for_a_source_that_is_not_python(
    plugins: PluginDir,
) -> None:
    plugins.write("m.py")
    module = importlib.import_module("m")
    plugins.write("m.py", "import (")

    with pytest.raises(SyntaxError):
        source_graph([str(plugins.path)])(module)


def test_graph_reads_the_file_of_a_module_without_an_import_spec(
    plugins: PluginDir,
) -> None:
    script = ModuleType("__main__")
    script.__file__ = str(plugins.write("script.py", "import json"))

    assert script.__spec__ is None
    assert source_graph([str(plugins.path)])(script) == ("json",)


@pytest.mark.parametrize(
    "suffix",
    [importlib.machinery.EXTENSION_SUFFIXES[0], ".pyc"],
    ids=["extension", "bytecode"],
)
def test_graph_has_no_edges_for_a_module_that_is_not_python_source(
    plugins: PluginDir, suffix: str
) -> None:
    file = plugins.write(f"m{suffix}")
    module = ModuleType("m")
    module.__spec__ = importlib.util.spec_from_file_location("m", file)

    assert source_graph([str(plugins.path)])(module) == ()


def test_graph_gives_none_outside_scope_the_installation_and_without_a_file(
    plugins: PluginDir, tmp_path: Path
) -> None:
    plugins.write("m.py")
    module = importlib.import_module("m")
    paths = sysconfig.get_paths()
    # A virtual environment inside the scope: its library directories are excluded.
    scope = [str(Path(paths["purelib"]).parent), str(plugins.path)]

    assert source_graph([str(tmp_path / "other")])(module) is None
    assert source_graph(scope)(module) == ()
    assert source_graph(scope)(pytest) is None  # below `purelib`, inside the scope
    assert source_graph([paths["stdlib"]])(json) is None
    assert source_graph(scope)(sys) is None  # built-in: no file


@pytest.mark.parametrize(
    ("roots", "edges", "stop", "expected"),
    [
        pytest.param(
            ["a"],
            {"a": ("b", "c"), "b": ("d",), "c": (), "d": ()},
            None,
            {"a", "b", "c", "d"},
            id="reach-along-the-edges",
        ),
        pytest.param(
            ["b", "c"],
            {"a": ("b",), "b": ("c",), "c": ()},
            None,
            {"b", "c"},
            id="several-roots",
        ),
        pytest.param(
            ["gone"], {"a": ("b",), "b": ()}, None, set(), id="root-that-is-not-a-key"
        ),
        pytest.param(
            ["a"], {"a": ("gone",)}, None, {"a"}, id="edge-to-a-name-not-a-key"
        ),
        pytest.param(
            ["a"],
            {"a": ("b",), "b": ()},
            lambda name: name == "b",
            {"a"},
            id="stop-excludes-a-module",
        ),
        pytest.param(
            ["a"],
            {"a": ("b",), "b": ("c",), "c": ()},
            lambda name: name == "b",
            {"a"},
            id="stop-blocks-the-traversal-through-a-module",
        ),
        pytest.param(
            ["a"],
            {"a": ("b",), "b": ("a", "c"), "c": ()},
            None,
            {"a", "b", "c"},
            id="cycle",
        ),
        pytest.param(
            ["a"],
            {"a": ("b",)},
            lambda name: True,
            set(),
            id="stop-on-the-root",
        ),
    ],
)
def test_closure_gives_the_modules_that_the_roots_reach(
    roots: list[str],
    edges: dict[str, tuple[str, ...]],
    stop: Callable[[str], bool] | None,
    expected: set[str],
) -> None:
    # `stop=None` calls the function with its default
    def reached() -> set[str]:
        return closure(roots, edges) if stop is None else closure(roots, edges, stop)

    assert reached() == expected

    second = reached()
    second.add("extra")
    assert reached() == expected  # every call returns its own set


@pytest.mark.parametrize(
    ("changed", "edges", "hosts", "expected"),
    [
        pytest.param(
            ["c"],
            {"a": ("b",), "b": ("c",), "c": ()},
            None,
            {"a", "b", "c"},
            id="importers-of-importers",
        ),
        pytest.param(
            ["c"], {"c": ()}, None, {"c"}, id="changed-module-without-importers"
        ),
        pytest.param(
            ["gone"], {"a": ("b",)}, None, {"gone"}, id="changed-name-that-is-not-a-key"
        ),
        pytest.param(
            ["c"],
            {"c": (), "host": ("c",), "app": ("host",)},
            ["host"],
            {"c"},
            id="host-importer-stops-the-traversal",
        ),
        pytest.param(
            ["h"], {"h": (), "p": ("h",)}, ["h"], {"h", "p"}, id="changed-host-module"
        ),
        pytest.param(
            ["b", "c"],
            {"a": ("b",), "b": ("c",), "c": ()},
            None,
            {"a", "b", "c"},
            id="several-changed-modules",
        ),
    ],
)
def test_accepted_modules_gives_the_changed_modules_and_their_importers(
    changed: list[str],
    edges: dict[str, tuple[str, ...]],
    hosts: Collection[str] | None,
    expected: set[str],
) -> None:
    # `hosts=None` calls the function with its default
    result = (
        accepted_modules(changed, edges)
        if hosts is None
        else accepted_modules(changed, edges, hosts)
    )
    assert result == expected

    result.add("extra")
    assert (
        accepted_modules(changed, edges)
        if hosts is None
        else accepted_modules(changed, edges, hosts)
    ) == expected


def test_snapshot_keeps_the_edges_that_a_module_had_when_the_cache_read_it(
    plugins: PluginDir,
) -> None:
    graph = source_graph([str(plugins.path)])
    plugins.write("a.py")
    plugins.write("a2.py")
    plugins.write("m.py", "import a\n")
    importlib.invalidate_caches()
    importlib.import_module("m")
    cache = EdgeCache(graph)

    assert cache.snapshot() == {"a": (), "m": ("a",)}
    old_a = sys.modules["a"]

    plugins.write("m.py", "import a2\n")
    importlib.invalidate_caches()
    importlib.import_module("a2")
    assert cache.snapshot() == {"a": (), "a2": (), "m": ("a",)}

    del sys.modules["a"]
    assert cache.snapshot() == {"a2": (), "m": ()}

    sys.modules["a"] = old_a  # the same object again keeps its edges
    assert cache.snapshot() == {"a": (), "a2": (), "m": ("a",)}

    del sys.modules["m"]
    importlib.invalidate_caches()
    importlib.import_module("m")  # a new module object brings new edges
    assert cache.snapshot() == {"a": (), "a2": (), "m": ("a2",)}


def test_peek_gives_the_new_edges_of_a_module_that_sys_modules_does_not_hold(
    plugins: PluginDir,
) -> None:
    graph = source_graph([str(plugins.path)])
    plugins.write("a.py")
    plugins.write("b.py")
    plugins.write("m.py", "import a\n")
    importlib.invalidate_caches()
    importlib.import_module("m")
    cache = EdgeCache(graph)
    cache.snapshot()
    old_m = sys.modules["m"]

    # a failed import leaves the old module object outside `sys.modules`, and the new
    # source is on disk
    plugins.write("m.py", "import b\n")
    del sys.modules["m"]
    importlib.invalidate_caches()
    importlib.import_module("b")

    assert cache.peek({"m": old_m})["m"] == ("b",)

    # the old edges of `m` are still what the cache holds
    sys.modules["m"] = old_m
    assert cache.snapshot()["m"] == ("a",)


def test_an_unreadable_module_file_gives_no_edges_and_is_read_again(
    plugins: PluginDir,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = source_graph([str(plugins.path)])
    plugins.write("b.py")
    plugins.write("m.py", "import (")
    broken = ModuleType("m")
    broken.__file__ = str(plugins.path / "m.py")
    monkeypatch.setitem(sys.modules, "m", broken)
    cache = EdgeCache(graph)
    importlib.invalidate_caches()
    importlib.import_module("b")

    with caplog.at_level(logging.WARNING):
        assert cache.snapshot() == {"b": (), "m": ()}

    assert "cannot read the imports of m" in caplog.text

    plugins.write("m.py", "import b\n")
    assert cache.snapshot() == {"b": (), "m": ("b",)}  # the file is read again


def test_the_package_exports_the_graph_helpers() -> None:
    assert {"EdgeCache", "accepted_modules", "closure"} <= set(hmr.__all__)
