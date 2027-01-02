"""Dry-run tests for scripts/bootstrap.sh.

Exercises the major branches via the fakebin pattern documented in
``conftest.py``. Each test focuses on one observable: did the script
invoke (or skip) a specific command for the branch under test.
"""

import shutil

from scripts.tests.conftest import (
    make_env,
    make_env_example,
    run_script,
)

BOOTSTRAP = "bootstrap.sh"


class TestBootstrapShFirstPass:
    """No .env present → install prereqs, write .env, exit before stack-up."""

    def test_writes_env_and_exits(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        # init_env should have been called via docker compose run.
        assert fakebin.has_call("docker compose run")
        assert fakebin.has_call("manage.py init_env")
        # First-pass exits before the borg init / compose up steps.
        assert not fakebin.has_call("borg init")
        assert not fakebin.has_call("compose -f docker-compose.yml")

    def test_the_pause_says_what_to_do_with_the_secrets(self, fakebin, tmp_path):
        """On a terminal init_env's own advice goes to the log, so the pause carries it."""
        make_env_example(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        pause = result.stdout.split("First-run pause", 1)[1]
        assert "ADMIN_PASSWORD in .env" in pause
        assert "outside this host" in pause
        assert "BORG_PASSPHRASE" in pause

    def test_pulls_submodules(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("git submodule update --init --recursive")
        assert fakebin.has_call("git stub-fetch-viewer-packages")

    def test_a_failed_pass_leaves_no_env_behind(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        fakebin.stub("cp", body='exec /bin/cp "$@"')
        fakebin.stub("docker", body='case "$*" in *version*) echo 29.0.0 ;; *init_env*) exit 2 ;; esac')
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert fakebin.has_call("manage.py init_env")
        assert not (tmp_path / ".env").exists()

    def test_an_env_that_was_never_filled_starts_the_first_pass_again(self, fakebin, tmp_path):
        """A pass that was killed cleans nothing up: its copy of the example is still there."""
        example = make_env_example(tmp_path)
        (tmp_path / ".env").write_bytes(example.read_bytes())
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py init_env")
        assert "First-run pause" in result.stdout
        assert not fakebin.has_call("borg init") and not fakebin.has_call("up -d")

    def test_an_edited_env_is_not_taken_for_an_unfilled_one(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        make_env(tmp_path, ALLOWED_HOSTS="eeg.example")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("manage.py init_env")


class TestBootstrapShSecondPass:
    """.env present → frontend build, borg init, stack up."""

    def test_starts_stack_with_prod_overlay(self, fakebin, tmp_path):
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        # Stack-up uses the prod overlay.
        assert fakebin.has_call("docker-compose.prod.yml")
        assert fakebin.has_call("up -d")

    def test_the_frontend_env_is_written_in_place(self, fakebin, tmp_path):
        # A file moved over it from /tmp would bring its mode and its SELinux label along, and the build container
        # could not open it.
        make_env(tmp_path, EPICURRENTS_PROJECT="")
        frontend_env = tmp_path / "frontend" / ".env"
        frontend_env.parent.mkdir(exist_ok=True)
        frontend_env.write_text("VITE_PROJECT=old\nVITE_OTHER=1\n")
        before = frontend_env.stat()
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert frontend_env.read_text() == "VITE_OTHER=1\nVITE_PROJECT=\n"
        after = frontend_env.stat()
        assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)

    def test_the_spool_directories_exist_before_the_stack_comes_up(self, fakebin, tmp_path):
        # The production overlay bind-mounts ./update; a source the runtime
        # creates itself belongs to root, and the web tier could never write
        # a maintenance request into it.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "update" / "packages").is_dir() and (tmp_path / "update" / "jobs").is_dir()

    def test_the_mounted_directories_exist_before_any_container_runs(self, fakebin, tmp_path):
        # Activating a project runs a container of its own before the stack starts, and generating .env runs one on
        # the first pass. Docker makes a missing bind source as root, and the run then stopped on `mkdir update/...`.
        seen = tmp_path / "missing-at-run"
        check = (
            'case " $* " in *"version --format"*) echo 25.0.0 ;; '
            f'*" run "*) [ -d update/jobs ] && [ -d linked ] || echo "$*" >> {seen} ;; esac'
        )
        fakebin.stub("docker", body=check)
        make_env_example(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py init_env")
        make_env(tmp_path, EPICURRENTS_PROJECT="example")
        (tmp_path / "projects" / "example").mkdir(parents=True)
        for name in ("update", "linked"):
            shutil.rmtree(tmp_path / name)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("activate_project")
        assert not seen.exists(), seen.read_text()

    def test_a_spool_left_to_root_is_named_with_the_way_out(self, fakebin, tmp_path):
        make_env(tmp_path)
        fakebin.stub("mkdir", body='case "$*" in *update/packages*) exit 1 ;; esac; /bin/mkdir "$@"')
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode != 0
        assert 'sudo chown -R "$(id -un):$(id -gn)" update' in result.stderr

    def test_vendored_assets_are_produced(self, fakebin, tmp_path):
        # frontend/vendor is gitignored, absent from the image and excluded from the
        # update rsync, so a deployment gets it here or not at all. The interpreter half
        # fails only in a browser console when it is missing, which is why it is a step
        # rather than something an operator is told to remember.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py vendor_pyodide")
        assert fakebin.has_call("manage.py generate_compute_static")

    def test_lead_fields_are_generated_after_the_stack_is_up(self, fakebin, tmp_path):
        # The generator reads and writes LeadFieldCache, so it needs the schema the
        # stack's migrate service applies; running it earlier hits a missing table.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        up = next(i for i, call in enumerate(calls) if "up -d" in call and "db" not in call.split("up -d")[1])
        leadfields = next(i for i, call in enumerate(calls) if "generate_compute_static" in call)
        assert up < leadfields, f"expected the stack up at {up} before generation at {leadfields}"

    def test_no_start_skips_lead_fields_but_still_vendors_the_runtime(self, fakebin, tmp_path):
        # Without a stack there is no database to generate against, but the Pyodide
        # download needs none, so it must not be skipped along with it.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path, args=["--no-start"])
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py vendor_pyodide")
        assert not fakebin.has_call("manage.py generate_compute_static")

    def test_proxy_overlay_added_when_proxy_domain_is_set(self, fakebin, tmp_path):
        make_env(tmp_path, PROXY_DOMAIN="eeg.example.com")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("docker-compose.proxy.yml")

    def test_proxy_overlay_omitted_when_proxy_domain_is_empty(self, fakebin, tmp_path):
        # The default .env carries no PROXY_DOMAIN; a bare `PROXY_DOMAIN=` line
        # must read as "off" too, or a deployment that terminates TLS elsewhere
        # picks up a caddy container it never asked for and cannot get a
        # certificate for.
        make_env(tmp_path, PROXY_DOMAIN="")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("docker-compose.proxy.yml")
        assert fakebin.has_call("docker-compose.prod.yml")

    def test_no_start_flag_skips_compose_up(self, fakebin, tmp_path):
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path, args=["--no-start"])
        assert result.returncode == 0, result.stderr
        # Borg init must still run; the compose up step is the gated one.
        assert fakebin.has_call("borg init") or fakebin.has_call("borg info")
        assert not fakebin.has_call("up -d")

    def test_empty_passphrase_skips_borg_init_rather_than_prompting(self, fakebin, tmp_path):
        # .env documents an empty BORG_PASSPHRASE as the way to turn repokey
        # backups off. `borg init --encryption repokey` then asks for one, and
        # `compose run` hands it a TTY to ask on, so without the guard the
        # documented opt-out stalls the bootstrap at a prompt nobody sees.
        make_env(tmp_path, BORG_PASSPHRASE="")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("borg init")

    def test_borg_init_runs_without_a_tty(self, fakebin, tmp_path):
        # -T is the backstop for the same failure from any other cause: a prompt
        # with no terminal fails the step instead of hanging the run.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path, args=["--no-start"])
        assert result.returncode == 0, result.stderr
        borg_calls = [c for c in fakebin.calls() if "--entrypoint borg" in c]
        assert borg_calls, "no borg call was made at all"
        assert all(" -T " in c for c in borg_calls), borg_calls

    def test_dicom_plugin_fetches_ohif_submodule(self, fakebin, tmp_path):
        make_env(tmp_path, EPICURRENTS_PLUGINS="dicom")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        # The conditional submodule fetch references the dicom plugin's OHIF dir.
        assert fakebin.has_call("git submodule update --init --checkout plugins/dicom/ohif-viewer")

    def test_dicom_plugin_detected_among_multiple(self, fakebin, tmp_path):
        # `dicom` as one entry in a comma-separated EPICURRENTS_PLUGINS list
        # must still trigger the OHIF fetch.
        make_env(tmp_path, EPICURRENTS_PLUGINS="other,dicom")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("git submodule update --init --checkout plugins/dicom/ohif-viewer")

    def test_no_dicom_plugin_does_not_fetch_ohif(self, fakebin, tmp_path):
        # An active project is set deliberately: the point is that a project
        # does not pull a plugin's submodule. It needs a repo alongside it now
        # that step 6b refuses to continue with a named-but-absent project.
        make_env(
            tmp_path,
            EPICURRENTS_PROJECT="thing",
            EPICURRENTS_PROJECT_REPO="thing",
            EPICURRENTS_PLUGINS="",
        )
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert not fakebin.has_call("plugins/dicom/ohif-viewer")


class TestBootstrapProgressOutput:
    """Checklist rendering modes of scripts/lib/progress.sh."""

    def test_plain_mode_prints_plan_with_interactive_tags(self, fakebin, tmp_path):
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        # Non-TTY stdout → plain mode: numbered plan up front, interactive
        # steps tagged, then the usual sequential step blocks.
        assert "Steps for this run:" in result.stdout
        assert "Check git (interactive)" in result.stdout
        assert "==> Build frontend bundles" in result.stdout

    def test_fancy_mode_renders_checklist_frames(self, fakebin, tmp_path):
        make_env(tmp_path)
        result = run_script(
            BOOTSTRAP,
            fakebin,
            cwd=tmp_path,
            extra_env={"BOOTSTRAP_PROGRESS": "fancy"},
        )
        assert result.returncode == 0, result.stderr
        # Frame repaint = erase-line sequences; steps complete as ✓ lines.
        assert "\033[2K" in result.stdout
        assert "✓" in result.stdout
        # Direct steps print passthrough blocks between frames.
        assert "==> Check git" in result.stdout
        # Captured step output lands in the aggregate log, per-step headers.
        log = (tmp_path / "bootstrap.log").read_text()
        assert "── Build frontend bundles ──" in log
        # The same commands ran as in plain mode.
        assert fakebin.has_call("docker-compose.prod.yml")
        assert fakebin.has_call("up -d")

    def test_fancy_mode_failed_step_dumps_log_tail(self, fakebin, tmp_path):
        make_env(tmp_path)
        fakebin.stub(
            "docker",
            body=r"""
case "$1 $2" in
    "version --format") echo "25.0.0" ;;
    "compose build") echo "boom: simulated build failure"; exit 1 ;;
esac
""",
        )
        result = run_script(
            BOOTSTRAP,
            fakebin,
            cwd=tmp_path,
            extra_env={"BOOTSTRAP_PROGRESS": "fancy"},
        )
        assert result.returncode != 0
        assert "Build the Python image failed (exit 1)" in result.stderr
        assert "boom: simulated build failure" in result.stderr
        # The pointer to the persisted full output survives the failure.
        assert "bootstrap.log" in result.stderr
        assert "boom: simulated build failure" in (tmp_path / "bootstrap.log").read_text()


class TestEnvValueGuard:
    """Two characters take the tail off a .env value with nothing reporting it.

    `$` is read as a variable reference by compose — including in the copy it
    hands a container through env_file — and replaced with nothing, so
    `smtp$ecret99` arrives as `smtp`. A `#` preceded by whitespace opens a
    comment, so `hunter2 #old` arrives as `hunter2`.

    init_env generates neither, but an operator pasting an SMTP password or an
    external credential still can, and the failure is silent on both sides. The
    guard runs on the second pass — the first time bootstrap sees .env as the
    operator left it.

    What must *not* be flagged has its own cases below, and they carry the
    weight: a guard that refuses a correct file is one an operator learns to
    work around.
    """

    def test_a_clean_env_is_not_flagged(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD="perfectly-ordinary")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert "unescaped" not in (result.stdout + result.stderr)

    def test_an_unescaped_dollar_stops_the_run_and_names_the_line(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD="smtp$ecret99")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode != 0, "a value compose would truncate must not reach the stack"
        combined = result.stdout + result.stderr
        assert "EMAIL_HOST_PASSWORD" in combined, "the operator has to be told which value"
        assert "$$" in combined, "and how to keep a literal $ if they need one"

    def test_an_escaped_dollar_is_allowed(self, fakebin, tmp_path):
        """$$ is compose's own escape, and the container receives one $. A
        deployment stuck with a credential it does not control needs this."""
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD="smtp$$ecret99")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_dollar_in_a_comment_is_ignored(self, fakebin, tmp_path):
        """Comments are not interpolated into anything, and flagging them would
        train the operator to ignore the warning."""
        make_env_example(tmp_path)
        env = make_env(tmp_path)
        env.write_text(env.read_text() + "# costs $5 per month\n")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_space_before_a_hash_stops_the_run_and_names_the_line(self, fakebin, tmp_path):
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD="hunter2 #old one")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode != 0, "a value the parser would cut must not reach the stack"
        combined = result.stdout + result.stderr
        assert "EMAIL_HOST_PASSWORD" in combined, "the operator has to be told which value"

    def test_a_hash_inside_a_value_is_allowed(self, fakebin, tmp_path):
        """`ab#cd` is passed through whole by compose and by every other reader
        here. Refusing it would reject a perfectly good password, which is a
        worse failure than the legibility it would buy."""
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD="hunter2#old")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_a_quoted_value_may_contain_a_spaced_hash(self, fakebin, tmp_path):
        """Quoting is the format's own way of saying the `#` is part of the
        value, and the parser honours it."""
        make_env_example(tmp_path)
        make_env(tmp_path, EMAIL_HOST_PASSWORD='"hunter2 #old one"')
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr

    def test_an_empty_value_with_a_trailing_comment_is_allowed(self, fakebin, tmp_path):
        """There is no tail to lose, and .env.example is written in this style."""
        make_env_example(tmp_path)
        env = make_env(tmp_path)
        env.write_text(env.read_text() + "BORG_REMOTE_REPO= # set when backing up off-host\n")
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr


class TestBootstrapViewerEdition:
    """The pinned viewer edition is installed, and before the frontend build."""

    def test_the_pinned_edition_is_installed(self, fakebin, tmp_path):
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        assert fakebin.has_call("manage.py vendor_viewer")

    def test_the_edition_lands_before_the_frontend_build(self, fakebin, tmp_path):
        # The frontend build writes the per-project libs into the same directory. The
        # two do not clear each other, but the edition is what the public viewer
        # page loads, so it goes in first and a later step only adds beside it.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        calls = fakebin.calls()
        viewer = next(i for i, call in enumerate(calls) if "vendor_viewer" in call)
        frontend = next(i for i, call in enumerate(calls) if "frontend-build" in call)
        assert viewer < frontend, f"expected the edition at {viewer} before the build at {frontend}"

    def test_the_edition_is_installed_without_the_production_overlay(self, fakebin, tmp_path):
        # Production gives `vendor` a single writable mount for the Pyodide tree and
        # mounts viewer-dist read-only, so the overlay's service cannot write this.
        make_env(tmp_path)
        result = run_script(BOOTSTRAP, fakebin, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
        call = next(c for c in fakebin.calls() if "vendor_viewer" in c)
        assert "docker-compose.prod.yml" not in call, call
