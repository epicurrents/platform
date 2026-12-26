"""A project's or plugin's optional module is absent only when the file is (review finding 5e-04).

``settings.py``, ``urls.py`` and ``public_urls.py`` may be left out. The loaders used to read any ``ModuleNotFoundError``
as that, one raised by an import inside the file included, so an image built without a project's requirements booted
without the project's middleware, overrides and API, and logged nothing.
"""

import runpy
import sys

import pytest

import plugins
import projects
from epicurrents import plugin_loader, project_loader
from epicurrents.plugin_loader import apply_plugin_settings
from epicurrents.project_loader import apply_project_settings, import_optional_module

BROKEN = "import a_dependency_nobody_installed\n"
PROJECT = "scratchproject"
PLUGIN = "scratchplugin"


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """Return a function that writes a module into a throwaway project or plugin, both on the import path."""
    for kind, package, name in (("projects", projects, PROJECT), ("plugins", plugins, PLUGIN)):
        directory = tmp_path / kind / name
        directory.mkdir(parents=True)
        (directory / "apps.py").write_text("")
        monkeypatch.setattr(package, "__path__", [*package.__path__, str(tmp_path / kind)])
    monkeypatch.setattr(project_loader, "_BASE_DIR", tmp_path)
    monkeypatch.setattr(plugin_loader, "_BASE_DIR", tmp_path)

    def write(kind: str, module: str, source: str) -> None:
        name = PROJECT if kind == "projects" else PLUGIN
        (tmp_path / kind / name / f"{module}.py").write_text(source)

    yield write
    for module in [name for name in sys.modules if name.startswith((f"projects.{PROJECT}", f"plugins.{PLUGIN}"))]:
        del sys.modules[module]
    for package, name in ((projects, PROJECT), (plugins, PLUGIN)):
        if hasattr(package, name):
            delattr(package, name)


def _merge(kind: str, monkeypatch) -> dict:
    globs = {"INSTALLED_APPS": [], "SESSION_COOKIE_AGE": 1}
    if kind == "projects":
        monkeypatch.setenv("EPICURRENTS_PROJECT", PROJECT)
        apply_project_settings(globs)
    else:
        monkeypatch.setenv("EPICURRENTS_PLUGINS", PLUGIN)
        apply_plugin_settings(globs)
    return globs


@pytest.mark.parametrize("kind", ["projects", "plugins"])
class TestSettings:
    def test_a_missing_dependency_stops_the_boot(self, scratch, monkeypatch, kind):
        scratch(kind, "settings", BROKEN + "SESSION_COOKIE_AGE = 900\n")
        with pytest.raises(ModuleNotFoundError, match="a_dependency_nobody_installed"):
            _merge(kind, monkeypatch)

    def test_no_settings_file_is_valid(self, scratch, monkeypatch, kind):
        globs = _merge(kind, monkeypatch)
        assert globs["SESSION_COOKIE_AGE"] == 1
        assert len(globs["INSTALLED_APPS"]) == 1

    def test_a_settings_file_that_imports_is_merged(self, scratch, monkeypatch, kind):
        scratch(kind, "settings", "SESSION_COOKIE_AGE = 900\n")
        assert _merge(kind, monkeypatch)["SESSION_COOKIE_AGE"] == 900


class TestImportOptionalModule:
    def test_a_missing_sibling_module_propagates(self, scratch):
        scratch("projects", "urls", f"import projects.{PROJECT}.public_urls\n")
        with pytest.raises(ModuleNotFoundError, match="public_urls"):
            import_optional_module(f"projects.{PROJECT}.urls")

    def test_a_missing_parent_package_propagates(self):
        # The caller has checked that the directory is there, so this is a broken checkout, not an optional file.
        with pytest.raises(ModuleNotFoundError, match="nosuchproject"):
            import_optional_module("projects.nosuchproject.urls")


class TestUrls:
    """The root URLconf, executed afresh with a throwaway project active."""

    @staticmethod
    def _routes(monkeypatch) -> list[str]:
        monkeypatch.setenv("EPICURRENTS_PROJECT", PROJECT)
        monkeypatch.setenv("EPICURRENTS_PLUGINS", "")
        return [str(entry.pattern) for entry in runpy.run_module("epicurrents.urls")["urlpatterns"]]

    @pytest.mark.parametrize("module", ["urls", "public_urls"])
    def test_a_missing_dependency_is_not_an_absent_api(self, scratch, monkeypatch, module):
        scratch("projects", module, BROKEN + "urlpatterns = []\n")
        with pytest.raises(ModuleNotFoundError, match="a_dependency_nobody_installed"):
            self._routes(monkeypatch)

    def test_a_project_without_urls_mounts_nothing(self, scratch, monkeypatch):
        assert not [route for route in self._routes(monkeypatch) if route.startswith("project/")]

    def test_both_modules_are_mounted(self, scratch, monkeypatch):
        scratch("projects", "urls", "urlpatterns = []\n")
        scratch("projects", "public_urls", "urlpatterns = []\n")
        mounted = [route for route in self._routes(monkeypatch) if route.startswith("project/")]
        assert mounted == ["project/api/v1/", f"project/{PROJECT}/"]
