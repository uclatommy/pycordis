"""The module graph: the imports of a module, the reach of a change, and the cache."""

import importlib
import importlib.machinery
import importlib.util
from types import ModuleType

import pytest
from hmr_fixtures import PluginDir

from pycordis import hmr
from pycordis.hmr import source_graph


# (files, the module to import, its expected edges)
@pytest.mark.parametrize("package", ["", "pkg"])
def test_graph_skips_a_relative_import_above_the_top_package(
    plugins: PluginDir, package: str
) -> None:
    file = plugins.write("m.py", "import json\nfrom ... import a")
    module = ModuleType("m")
    module.__package__ = package
    module.__spec__ = importlib.util.spec_from_file_location("m", file)

    assert source_graph([str(plugins.path)])(module) == ("json",)


def test_the_package_exports_the_graph_helpers() -> None:
    assert {"EdgeCache", "accepted_modules", "closure"} <= set(hmr.__all__)
