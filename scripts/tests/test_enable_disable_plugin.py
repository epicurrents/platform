"""Dry-run tests for scripts/enable_plugin.sh and scripts/disable_plugin.sh.

Exercises the .env list editing (add, remove, idempotency, empty-list and
absent-key edge cases), the dicom submodule checkout in a git checkout and its
absence in a distribution, the migrate invocation with the explicit plugin-list
override, and the abort-before-env-write behaviour on a failed migrate. Neither
script touches frontend/.env or rebuilds the frontend, which loads the plugins
the server enables. The compose command follows the runtime as
``scripts/lib/compose.sh`` settles it: Docker Engine, rootful Podman, Podman
answering as ``docker``, and no runtime at all, which enabling refuses and
disabling, which drives no container, does not. A root path with a space in it
stays one argument. Both scripts run in a checkout, from ``scripts/``, and at
the root of a deployment installed from a package, and drive the compose files
``DJANGO_MODE`` in ``.env`` stands for. ``rebuild-frontend.sh`` restarts the web
container through the same helper. See ``conftest.py`` for the fakebin pattern.
"""

import shutil
import subprocess

import pytest

from scripts.tests.conftest import SCRIPTS_DIR, run_script, system_path, web_container_stub

ENABLE = "enable_plugin.sh"
DISABLE = "disable_plugin.sh"
REBUILD = "rebuild-frontend.sh"

PODMAN_AS_DOCKER = '[ "$1" = "--version" ] && echo "podman version 5.8.2"'
# The call log joins arguments with spaces, so it cannot tell a split path from a
# whole one; this stub does, by refusing a compose file argument that is not a file.
COMPOSE_FILE_MUST_EXIST = 'if [ "$1" = compose ] && [ ! -f "$3" ]; then exit 1; fi'


def _make_repo(tmp_path, *, env="", frontend_env=None, plugin="dicom", dev=True, checkout=True):
    """Lay out the minimal repo skeleton the plugin scripts expect.

    A development stack unless ``dev`` is false, and a git checkout unless ``checkout`` is false, which leaves a
    distribution without one. The rebuild stub leaves a marker, so a test can tell whether a script called it.
    """
    (tmp_path / "plugins" / plugin).mkdir(parents=True)
    if checkout:
        (tmp_path / ".git").mkdir()
    (tmp_path / ".env").write_text(("DJANGO_MODE=development\n" if dev else "") + env)
    if frontend_env is not None:
        (tmp_path / "frontend").mkdir(exist_ok=True)
        (tmp_path / "frontend" / ".env").write_text(frontend_env)
    else:
        (tmp_path / "frontend").mkdir(exist_ok=True)
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    stub = scripts_dir / "rebuild-frontend.sh"
    stub.write_text('#!/bin/sh\ntouch "$(dirname "$0")/rebuilt"\n')
    stub.chmod(0o755)


def _run_packaged(script_name, fakebin, root, args):
    """Run ``script_name`` the way a package lays it out: at the deployment root, with the helper in ``lib/``."""
    (root / "docker-compose.yml").write_text("services: {}\n")
    shutil.copy(SCRIPTS_DIR / script_name, root / script_name)
    (root / "lib").mkdir(exist_ok=True)
    shutil.copy(SCRIPTS_DIR / "lib" / "compose.sh", root / "lib" / "compose.sh")
    return subprocess.run(
        ["bash", str(root / script_name), *args],
        check=False,
        # From somewhere else: an operator runs it by path, and nothing may depend on the directory they are in.
        cwd=root.parent,
        env={"PATH": f"{fakebin.path}:{system_path(fakebin.path, fakebin.removed)}", "LC_ALL": "C"},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(("script", "after"), [(ENABLE, "other,dicom"), (DISABLE, "other")])
def test_env_is_written_in_place(fakebin, tmp_path, script, after):
    """A file moved over it from /tmp would bring its SELinux label along, which no container may read."""
    _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=other" + (",dicom" if script == DISABLE else "") + "\n")
    before = (tmp_path / ".env").stat()
    result = run_script(script, fakebin, cwd=tmp_path, args=["dicom"])
    assert result.returncode == 0, result.stderr
    assert f"EPICURRENTS_PLUGINS={after}\n" in (tmp_path / ".env").read_text()
    written = (tmp_path / ".env").stat()
    assert (written.st_ino, written.st_mode) == (before.st_ino, before.st_mode)


class TestEnablePlugin:
    def test_adds_plugin_to_empty_env(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=dicom" in (tmp_path / ".env").read_text()

    def test_appends_to_existing_list(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=other\n")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=other,dicom" in (tmp_path / ".env").read_text()

    def test_leaves_the_frontend_alone(self, fakebin, tmp_path):
        # The frontend loads the plugins the server enables; there is nothing to write or rebuild.
        _make_repo(tmp_path, frontend_env="VITE_PROJECT=example\nVITE_PLUGINS=other\n")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "frontend" / ".env").read_text() == "VITE_PROJECT=example\nVITE_PLUGINS=other\n"
        assert not (tmp_path / "scripts" / "rebuilt").exists()

    def test_a_distribution_enables_dicom_without_a_submodule(self, fakebin, tmp_path):
        # A package has no .git, and its OHIF build ships prebuilt; a submodule command there would abort the run.
        _make_repo(tmp_path, checkout=False)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("submodule")
        assert "EPICURRENTS_PLUGINS=dicom" in (tmp_path / ".env").read_text()

    def test_idempotent_when_already_enabled(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom,other\n")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert env.count("dicom") == 1
        assert "EPICURRENTS_PLUGINS=dicom,other" in env

    def test_preserves_other_env_lines(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="SECRET_KEY=abc\nEPICURRENTS_PLUGINS=\nDEBUG=1\n")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        env = (tmp_path / ".env").read_text()
        assert "SECRET_KEY=abc" in env
        assert "DEBUG=1" in env
        assert "EPICURRENTS_PLUGINS=dicom" in env

    def test_dicom_checks_out_ohif_submodule(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert fakebin.has_call("submodule update --init --checkout plugins/dicom/ohif-viewer")

    def test_migrate_runs_with_plugin_list_override(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert fakebin.has_call("-e EPICURRENTS_PLUGINS=dicom web python manage.py migrate")

    def test_failed_migrate_leaves_env_untouched(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        fakebin.stub("docker", exit_code=1)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode != 0
        assert "EPICURRENTS_PLUGINS=dicom" not in (tmp_path / ".env").read_text()

    def test_unknown_plugin_dir_fails(self, fakebin, tmp_path):
        _make_repo(tmp_path, plugin="other")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode != 0
        assert "does not exist" in result.stderr

    def test_missing_argument_fails(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        result = run_script(ENABLE, fakebin, cwd=tmp_path)
        assert result.returncode != 0

    def test_docker_engine_runs_compose_through_docker(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        compose = f"docker compose -f {tmp_path}/docker-compose.yml"
        assert fakebin.has_call(f"{compose} up -d db redis")
        assert fakebin.has_call(
            f"{compose} run --rm --no-deps -e EPICURRENTS_PLUGINS=dicom web python manage.py migrate"
        )
        assert not any(call.startswith(("podman", "sudo")) for call in fakebin.calls())
        assert f"    {compose} up -d" in result.stdout

    def test_podman_alone_runs_compose_through_rootful_podman(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        fakebin.remove("docker")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        compose = f"podman compose -f {tmp_path}/docker-compose.yml"
        assert fakebin.has_call(f"sudo -E {compose} up -d db redis")
        assert fakebin.has_call(
            f"sudo -E {compose} run --rm --no-deps -e EPICURRENTS_PLUGINS=dicom web python manage.py migrate"
        )
        assert not any(call.startswith("docker") for call in fakebin.calls())
        assert f"    sudo -E {compose} up -d" in result.stdout
        assert "EPICURRENTS_PLUGINS=dicom" in (tmp_path / ".env").read_text()

    def test_a_docker_that_is_podman_is_not_trusted_by_name(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        fakebin.stub("docker", body=PODMAN_AS_DOCKER)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("sudo -E podman compose -f")
        assert not fakebin.has_call("docker compose")

    def test_a_root_run_drives_podman_without_sudo(self, fakebin, tmp_path):
        _make_repo(tmp_path)
        fakebin.remove("docker")
        fakebin.stub("id", body="echo 0")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"podman compose -f {tmp_path}/docker-compose.yml up -d db redis")
        assert not any(call.startswith("sudo") for call in fakebin.calls())

    def test_no_runtime_is_refused_before_anything_is_fetched_or_edited(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="SECRET_KEY=abc\n")
        fakebin.remove("docker")
        fakebin.remove("podman")
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 1
        assert "No container runtime found" in result.stderr
        assert (tmp_path / ".env").read_text() == "DJANGO_MODE=development\nSECRET_KEY=abc\n"
        assert not (tmp_path / "frontend" / ".env").exists()
        assert not fakebin.has_call("git")

    def test_a_production_stack_is_driven_with_its_overlays(self, fakebin, tmp_path):
        # Migrating through the base file alone would run against the development database settings, and the
        # printed restart would bring a deployment up as a development stack.
        _make_repo(tmp_path, env="PROXY_DOMAIN=eeg.example.org\n", dev=False)
        result = run_script(ENABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        compose = (
            f"docker compose -f {tmp_path}/docker-compose.yml -f {tmp_path}/docker-compose.prod.yml"
            f" -f {tmp_path}/docker-compose.proxy.yml"
        )
        assert fakebin.has_call(
            f"{compose} run --rm --no-deps -v {tmp_path}:/code -e EPICURRENTS_PLUGINS=dicom web python manage.py migrate"
        )
        assert f"    {compose} up -d" in result.stdout

    def test_it_runs_at_the_root_of_a_packaged_deployment(self, fakebin, tmp_path):
        # A package carries the script beside its compose files, not in scripts/; a root taken as the parent of
        # the script's directory would be the directory above the deployment.
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, checkout=False)
        result = _run_packaged(ENABLE, fakebin, root, ["dicom"])
        assert result.returncode == 0, result.stderr
        env = (root / ".env").read_text()
        assert "EPICURRENTS_PLUGINS=dicom" in env and "DICOM_UID_KEY=" in env
        assert fakebin.has_call(
            f"docker compose -f {root}/docker-compose.yml run --rm --no-deps -e EPICURRENTS_PLUGINS=dicom web"
        )
        assert not (tmp_path / ".env").exists()

    def test_a_package_with_no_recorded_mode_is_refused(self, fakebin, tmp_path):
        # Installed by a start.sh from before it wrote DJANGO_MODE: the local stack would be driven through the
        # production overlays, which recreate db and redis with the production definitions.
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, env="DJANGO_MODE=production\n", dev=False, checkout=False)
        fakebin.stub("docker", body=web_container_stub("development"))
        result = _run_packaged(ENABLE, fakebin, root, ["dicom"])
        assert result.returncode != 0 and "./start.sh once" in result.stderr
        assert (root / ".env").read_text() == "DJANGO_MODE=production\n"
        assert not fakebin.has_call(" up ") and not fakebin.has_call(" run ")

    def test_a_production_package_without_a_domain_is_driven_as_one(self, fakebin, tmp_path):
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, env="DJANGO_MODE=production\n", dev=False, checkout=False)
        fakebin.stub("docker", body=web_container_stub("production"))
        result = _run_packaged(ENABLE, fakebin, root, ["dicom"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"docker compose -f {root}/docker-compose.yml -f {root}/docker-compose.prod.yml up -d")

    def test_a_package_with_a_domain_is_a_production_stack(self, fakebin, tmp_path):
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, env="PROXY_DOMAIN=eeg.example.org\n", dev=False, checkout=False)
        result = _run_packaged(ENABLE, fakebin, root, ["dicom"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"-f {root}/docker-compose.prod.yml -f {root}/docker-compose.proxy.yml up -d db redis")

    def test_a_root_path_with_a_space_stays_one_argument(self, fakebin, tmp_path):
        root = tmp_path / "my deployment"
        root.mkdir()
        _make_repo(root)
        (root / "docker-compose.yml").write_text("services: {}\n")
        fakebin.stub("docker", body=COMPOSE_FILE_MUST_EXIST)
        result = run_script(ENABLE, fakebin, cwd=root, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call(f"docker compose -f {root}/docker-compose.yml up -d db redis")
        assert "EPICURRENTS_PLUGINS=dicom" in (root / ".env").read_text()
        # The printed restart command quotes the path, so it can be pasted.
        assert "my\\ deployment/docker-compose.yml up -d" in result.stdout


class TestDisablePlugin:
    def test_removes_plugin_from_list(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom,other\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=other" in (tmp_path / ".env").read_text()

    def test_leaves_the_frontend_alone(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n", frontend_env="VITE_PLUGINS=dicom\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "frontend" / ".env").read_text() == "VITE_PLUGINS=dicom\n"
        assert not (tmp_path / "scripts" / "rebuilt").exists()

    def test_sole_entry_leaves_empty_value(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=\n" in (tmp_path / ".env").read_text()

    def test_empty_value_does_not_crash(self, fakebin, tmp_path):
        """Regression: an empty list tripped `set -u` under bash 3.2."""
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr

    def test_absent_keys_are_a_noop(self, fakebin, tmp_path):
        """Regression: an env file without the key crashed mid-run."""
        _make_repo(tmp_path, env="SECRET_KEY=abc\n", frontend_env="")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert (tmp_path / ".env").read_text() == "DJANGO_MODE=development\nSECRET_KEY=abc\n"

    def test_preserves_other_entries_order(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=a,dicom,b\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=a,b" in (tmp_path / ".env").read_text()

    def test_docker_engine_is_named_in_the_restart_command(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert f"    docker compose -f {tmp_path}/docker-compose.yml up -d" in result.stdout

    def test_podman_alone_is_named_in_the_restart_command(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n")
        fakebin.remove("docker")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert f"    sudo -E podman compose -f {tmp_path}/docker-compose.yml up -d" in result.stdout
        assert "docker compose" not in result.stdout

    def test_a_docker_that_is_podman_is_not_trusted_by_name(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n")
        fakebin.stub("docker", body=PODMAN_AS_DOCKER)
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "    sudo -E podman compose -f" in result.stdout
        assert "docker compose" not in result.stdout

    def test_no_runtime_still_disables_and_names_the_fallback(self, fakebin, tmp_path):
        # Disabling drives no container, so a host without a runtime is not refused,
        # as update.sh does not refuse --check-archive there.
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n")
        fakebin.remove("docker")
        fakebin.remove("podman")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=\n" in (tmp_path / ".env").read_text()
        assert f"    docker compose -f {tmp_path}/docker-compose.yml up -d" in result.stdout

    def test_a_production_stack_is_named_with_its_overlays(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n", frontend_env="VITE_PLUGINS=dicom\n", dev=False)
        fakebin.stub("docker")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        compose = f"docker compose -f {tmp_path}/docker-compose.yml -f {tmp_path}/docker-compose.prod.yml"
        assert f"    {compose} up -d" in result.stdout
        assert "neither purged" in result.stdout

    def test_it_only_asks_compose_which_stack_is_deployed(self, fakebin, tmp_path):
        _make_repo(tmp_path, env="EPICURRENTS_PLUGINS=dicom\n", frontend_env="VITE_PLUGINS=dicom\n")
        result = run_script(DISABLE, fakebin, cwd=tmp_path, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert [call for call in fakebin.calls() if call.startswith("docker compose") and " ps " not in call] == []

    def test_it_runs_at_the_root_of_a_packaged_deployment(self, fakebin, tmp_path):
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, env="EPICURRENTS_PLUGINS=dicom,other\n", checkout=False)
        result = _run_packaged(DISABLE, fakebin, root, ["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=other" in (root / ".env").read_text()
        assert f"    docker compose -f {root}/docker-compose.yml up -d" in result.stdout

    def test_a_package_with_no_recorded_mode_is_refused_before_the_edit(self, fakebin, tmp_path):
        root = tmp_path / "deployment"
        root.mkdir()
        _make_repo(root, env="EPICURRENTS_PLUGINS=dicom\n", dev=False, checkout=False)
        result = _run_packaged(DISABLE, fakebin, root, ["dicom"])
        assert result.returncode != 0 and "start.sh" in result.stderr
        assert (root / ".env").read_text() == "EPICURRENTS_PLUGINS=dicom\n"

    def test_a_root_path_with_a_space_is_quoted_in_the_restart_command(self, fakebin, tmp_path):
        root = tmp_path / "my deployment"
        root.mkdir()
        _make_repo(root, env="EPICURRENTS_PLUGINS=dicom,other\n")
        result = run_script(DISABLE, fakebin, cwd=root, args=["dicom"])
        assert result.returncode == 0, result.stderr
        assert "EPICURRENTS_PLUGINS=other" in (root / ".env").read_text()
        assert "my\\ deployment/docker-compose.yml up -d" in result.stdout


class TestRebuildFrontend:
    """The frontend rebuild restarts the stack through the same helper as the plugin scripts."""

    def _run(self, fakebin, root):
        (root / "frontend").mkdir(exist_ok=True)
        fakebin.stub("npm")
        return run_script(REBUILD, fakebin, cwd=root)

    def test_docker_engine_restarts_web_through_docker_compose(self, fakebin, tmp_path):
        result = self._run(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.calls()[-1] == "docker compose restart web"

    def test_podman_alone_restarts_web_through_rootful_podman(self, fakebin, tmp_path):
        fakebin.remove("docker")
        result = self._run(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("sudo -E podman compose restart web")
        assert not any(call.startswith("docker") for call in fakebin.calls())

    def test_a_docker_that_is_podman_is_not_trusted_by_name(self, fakebin, tmp_path):
        fakebin.stub("docker", body=PODMAN_AS_DOCKER)
        result = self._run(fakebin, tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("sudo -E podman compose restart web")
        assert not fakebin.has_call("docker compose")

    def test_no_runtime_builds_and_then_fails_at_the_restart(self, fakebin, tmp_path):
        # Unchanged from before the helper: the build is not held back by a missing
        # runtime, and the restart fails on the absent `docker`.
        fakebin.remove("docker")
        fakebin.remove("podman")
        result = self._run(fakebin, tmp_path)
        assert result.returncode != 0
        assert fakebin.has_call("npm run build")

    def test_a_root_path_with_a_space_works(self, fakebin, tmp_path):
        root = tmp_path / "my deployment"
        root.mkdir()
        result = self._run(fakebin, root)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("docker compose restart web")
