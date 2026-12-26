"""Running an external command as a format converter.

The platform ships no vendor-specific conversion code. A converter for a proprietary
format is a separate program, developed and licensed on its own terms, and this module is
how one is driven: a deployment describes the command in settings, and the platform runs
it without knowing what format it reads.

    RECORDING_CONVERTERS = {
        ".zip": {
            "command": ["{python}", "-m", "natus2edf", "--in", "{input}",
                        "--out", "{output}", "--json-sidecar"],
            "requires": "natus2edf",
        },
    }

``command`` is substituted and run; ``{python}`` is the interpreter running the platform,
``{input}`` the source file, ``{output}`` a scratch directory the converter writes into.
``requires`` names an importable module whose absence means the converter is not installed,
which lets file discovery leave those files alone instead of collecting them and failing
each one. ``timeout`` bounds the run in seconds, defaulting to an hour.

**What the program is given.** It runs as the worker's own user, over a file somebody uploaded, so it gets an
environment of its own rather than the worker's, which holds the database password and ``SECRET_KEY``: the variables
in ``_PASSED_VARIABLES``, a scratch ``HOME`` and ``TMPDIR`` removed after the run, and whichever others the spec names
under ``environment``. ``memory_mb`` and ``output_mb`` bound its address space and the size of any file it writes;
neither is set by default, since a long recording may need any amount of both. When it ends, or at the timeout, the
processes it started are killed with it, all but one that opened a session of its own. This keeps secrets from a
program by default and a bad file from taking the worker down. It is no sandbox: a program out to do harm can still
read what the worker's user can, its mounted volumes and ``/proc`` included.

Two more keys describe a program registered for an extension it shares with other formats.
``declined_status`` is the exit status the program gives a file that is not one of its
formats, as opposed to one of them it could not convert: that run raises
:class:`ConverterDeclined`, which a caller holding files of several kinds passes over
instead of reporting. ``modality`` is the modality of what the program writes, which the
upload page checks the declared one against.

The contract the command must meet is small: write exactly one ``.edf`` into the output
directory, and, if it emits events, a ``.json`` sidecar beside it under the same stem.
Anything else is refused rather than guessed at — two EDFs means a multi-segment recording
that has to be split deliberately, not reduced to whichever file sorted first.

A subprocess rather than an import, and the licence is the sharpest reason. A converter for
a proprietary format may be licensed on terms the platform must not take on — one of the
known ones is GPLv3 — and importing it would combine the two, where running it as a separate
program at arm's length does not. Nothing here imports a converter: ``requires`` is checked
with :func:`importlib.util.find_spec`, which locates a module without executing it. The
practical benefits come free with it, since the converter's dependencies cannot collide
with the platform's and a crash in it is an exit status rather than a dead worker.

Nothing raised here names the source file. Converters are given the path and echo it back
in their diagnostics, and an ingest failure is logged with ``exc_info`` into a permanent
stream, so the command's output is scrubbed of the path before it is quoted.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import resource
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# How long a conversion may run before it is killed, when the spec does not say.
DEFAULT_TIMEOUT_SECONDS = 3600

# Bound on the command's own output quoted back in an exception.
_OUTPUT_EXCERPT = 500

# Keys a command spec may carry.
_REQUIRED_KEYS = {"command"}
_OPTIONAL_KEYS = {"declined_status", "environment", "memory_mb", "modality", "output_mb", "requires", "timeout"}

# The worker's variables a converter gets whatever its spec says: what it takes to find programs and libraries and to
# read text and time as the worker does. A variable that could hold a credential does not belong here.
_PASSED_VARIABLES = ("LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LD_LIBRARY_PATH", "PATH", "PYTHONPATH", "TZ")

# How much of the command's output is read back; the rest is dropped with the file it was written to.
_OUTPUT_READ_BYTES = 64 * 1024


class CommandConverterError(Exception):
    """Raised when an external converter fails or produces unexpected output."""


class ConverterDeclined(CommandConverterError):
    """Raised when a converter exits with its ``declined_status``: the file is not one of its formats."""


def is_available(spec: dict) -> bool:
    """Report whether the program *spec* describes is installed.

    A spec without ``requires`` is assumed available: the platform cannot probe an
    arbitrary executable without running it, and running it to find out would defeat the
    purpose. Naming the module is what makes the check cheap enough to ask on every
    discovery pass.
    """
    module = spec.get("requires")
    if not module:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        # A broken or half-installed package resolves to neither present nor importable.
        return False


def build(spec: dict):
    """Return a converter callable for the command *spec*.

    Validates the spec at registration rather than at conversion, so a typo in settings
    surfaces when the registry is first read instead of on the first upload of that format.
    """
    if not isinstance(spec, dict):
        raise CommandConverterError(f"A command converter spec must be a dict, got {type(spec).__name__}.")
    missing = _REQUIRED_KEYS - set(spec)
    if missing:
        raise CommandConverterError(f"Command converter spec is missing {sorted(missing)}.")
    unknown = set(spec) - _REQUIRED_KEYS - _OPTIONAL_KEYS
    if unknown:
        raise CommandConverterError(f"Command converter spec has unknown keys {sorted(unknown)}.")
    command = spec["command"]
    if not isinstance(command, (list, tuple)) or not command or not all(isinstance(p, str) for p in command):
        raise CommandConverterError("A command converter spec needs a non-empty list of string arguments.")
    declined = spec.get("declined_status")
    if declined is not None and (isinstance(declined, bool) or not isinstance(declined, int) or declined == 0):
        raise CommandConverterError("A command converter's declined_status must be a non-zero integer.")
    for key in ("memory_mb", "output_mb"):
        limit = spec.get(key)
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
            raise CommandConverterError(f"A command converter's {key} must be a positive whole number.")
    names = spec.get("environment", ())
    if not isinstance(names, (list, tuple)) or not all(isinstance(name, str) for name in names):
        raise CommandConverterError("A command converter's environment must be a list of variable names.")
    if spec.get("modality") is not None:
        from recordings.modalities import RECORDING_MODALITIES

        if spec["modality"] not in RECORDING_MODALITIES:
            raise CommandConverterError(f"A command converter spec names an unknown modality {spec['modality']!r}.")

    def convert(input_path: Path, output_dir: Path) -> tuple[Path, dict | None]:
        return run_command(spec, Path(input_path), Path(output_dir))

    convert.__doc__ = f"Convert a file by running {command[0]!r}."
    return convert


def run_command(spec: dict, input_path: Path, output_dir: Path) -> tuple[Path, dict | None]:
    """Run the converter described by *spec* and collect what it produced."""
    if not is_available(spec):
        raise CommandConverterError(f"The converter is not installed: no module named {spec.get('requires')!r}.")

    output_dir.mkdir(parents=True, exist_ok=True)
    argv = [_substitute(part, input_path, output_dir) for part in spec["command"]]
    timeout = spec.get("timeout", DEFAULT_TIMEOUT_SECONDS)

    try:
        result = _run_limited(spec, argv, timeout)
    except subprocess.TimeoutExpired as error:
        raise CommandConverterError(f"The converter did not finish within {timeout} seconds.") from error
    except subprocess.SubprocessError as error:
        # What setting the limits raised, which subprocess does not pass on.
        raise CommandConverterError(
            "The converter's limits could not be set; one may exceed the worker's own."
        ) from error
    except OSError as error:
        raise CommandConverterError(f"Could not run the converter: {error.strerror or error}") from error

    if result.returncode == spec.get("declined_status"):
        # A fixed message: a decline needs no diagnosis, and the program's own words would be stored for every
        # file it passes over.
        raise ConverterDeclined("The file is not one of the converter's formats.")
    if result.returncode != 0:
        raise CommandConverterError(f"The converter failed: {_clean_output(result, input_path)}")

    produced = sorted(output_dir.glob("*.edf"))
    if not produced:
        raise CommandConverterError("The converter produced no EDF output.")
    if len(produced) > 1:
        raise CommandConverterError(
            f"The converter produced {len(produced)} EDF files; multi-segment recordings must be split before upload."
        )

    edf_path = produced[0]
    return edf_path, _read_sidecar(edf_path)


def _run_limited(spec: dict, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run *argv* in its own environment, process group and limits, and return its status and the start of its output.

    The whole group is killed when the program ends, and at *timeout*, which raises ``subprocess.TimeoutExpired``. The
    output goes to files rather than pipes: a program that prints without end fills no memory of the worker's, and one
    that leaves a process behind holding its output cannot keep the worker waiting.
    """
    memory, output = spec.get("memory_mb"), spec.get("output_mb")

    def limit():
        # Between fork and exec, so nothing but system calls. A core dump would hold the patient's data.
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if memory:
            resource.setrlimit(resource.RLIMIT_AS, (memory * 2**20, memory * 2**20))
        if output:
            resource.setrlimit(resource.RLIMIT_FSIZE, (output * 2**20, output * 2**20))

    with (
        tempfile.TemporaryDirectory(prefix="converter-", ignore_cleanup_errors=True) as home,
        tempfile.TemporaryFile() as stdout,
        tempfile.TemporaryFile() as stderr,
    ):
        passed = {
            name: os.environ[name] for name in (*_PASSED_VARIABLES, *spec.get("environment", ())) if name in os.environ
        }
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env={**passed, "HOME": home, "TMPDIR": home},
            start_new_session=True,
            preexec_fn=limit,  # noqa: PLW1509 - the celery workers fork processes, and run no other thread here.
        )
        try:
            _wait_unreaped(process, timeout)
        finally:
            # After a normal end too, for what the program left running. It is not reaped yet, so the group is
            # certainly still its own; macOS answers EPERM for a group whose only member has ended.
            with contextlib.suppress(PermissionError, ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            returncode = process.wait()
        texts = []
        for stream in (stdout, stderr):
            stream.seek(0)
            texts.append(stream.read(_OUTPUT_READ_BYTES).decode("utf-8", errors="replace"))
    return subprocess.CompletedProcess(argv, returncode, *texts)


def _wait_unreaped(process: subprocess.Popen, timeout: float) -> None:
    """Wait for *process* to end and leave it unreaped, which keeps its process group's number from being reused."""
    deadline = time.monotonic() + timeout
    delay = 0.001
    while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
        if time.monotonic() >= deadline:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(delay)
        delay = min(delay * 2, 0.05)


def _substitute(part: str, input_path: Path, output_dir: Path) -> str:
    """Fill the placeholders a command spec may use."""
    return (
        part.replace("{python}", sys.executable)
        .replace("{input}", str(input_path))
        .replace("{output}", str(output_dir))
    )


def _read_sidecar(edf_path: Path) -> dict | None:
    """Return the JSON sidecar beside *edf_path*, or ``None``.

    A sidecar that cannot be read costs its events, not the recording: the EDF is already
    written and is the thing being ingested.
    """
    sidecar_path = edf_path.with_suffix(".json")
    if not sidecar_path.exists():
        return None
    try:
        loaded = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("command converter: could not read the sidecar: %s", error)
        return None
    return loaded if isinstance(loaded, dict) else None


def _clean_output(result: subprocess.CompletedProcess, input_path: Path) -> str:
    """Return the command's output with the source path removed and its length bounded.

    The converter is handed the path and echoes it back on failure, so quoting its output
    verbatim would put a patient-derived filename into a permanent log.
    """
    text = (result.stderr or result.stdout or "").strip()
    for form in (str(input_path), str(input_path.resolve()), input_path.name, input_path.stem):
        if form:
            text = text.replace(form, "<source>")
    if len(text) > _OUTPUT_EXCERPT:
        text = text[:_OUTPUT_EXCERPT] + "…"
    return text or f"it exited with status {result.returncode}"
