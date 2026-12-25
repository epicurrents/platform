"""Management command — vendor the self-hosted Pyodide runtime and its wheel closure.

Populates the tree that ``settings.PYODIDE_ASSET_PATH``
points at, served by ``epicurrents.views.vendor_view``. Without it the viewer's Python
interpreter cannot start: the worker dynamic-imports ``<path>/pyodide.mjs`` and every
package resolves from that folder's ``pyodide-lock.json``.

Only what the viewer loads is vendored. The upstream "full" distribution carries 354
packages; the closure of what the analysis tools ask for is 23 of them, so this fetches
the runtime core plus that closure and writes a **pruned lock** describing exactly the
files on disk. A pruned lock is what keeps the tree honest — leaving all 354 entries in
place would let a later ``loadPackage`` name a wheel that was never downloaded and fail
with a 404 instead of a resolution error.

mne is not in the upstream distribution (un-bundled since 0.28), so it is resolved from
PyPI along with any of its dependencies the distribution lacks, and merged into the lock.
Only pure-Python wheels are accepted: anything needing compilation has to come from the
Pyodide distribution, and a dependency that satisfies neither is an error rather than a
silent omission that surfaces as an ImportError in a browser months later.

Nothing is trusted on the strength of the network alone. ``epicurrents/pyodide-pin.json``
commits the SHA-256 of every runtime file, of every wheel and of the written lock, per
Pyodide version, and the command refuses anything the pin does not name. The lock that
upstream serves describes its own wheels, so on its own it proves nothing; the pin is the
repository's statement of what the tree must contain. ``--update-pin`` is the one
deliberate way to change it, and its diff is what a reviewer reads.

Idempotent. A file already on disk with the pinned hash is left alone, so re-running
after a partial download resumes rather than restarts.

Usage
-----
Vendor the version the settings name::

    docker compose run --rm --no-deps web python manage.py vendor_pyodide

Verify an existing tree against the pin without downloading anything::

    ... vendor_pyodide --check

Other versions, packages, or a mirror of the distribution::

    ... vendor_pyodide --update-pin --pyodide-version 314.0.2 --package mne==1.12.1
    ... vendor_pyodide --index-url https://cdn.jsdelivr.net/pyodide/v314.0.2/full/

Changing the pin (a new Pyodide version, a new mne) is a development-machine step, not a
deploy step: run with ``--update-pin``, read the diff of ``epicurrents/pyodide-pin.json``
and commit it.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.request
import zipfile
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

#: Runtime files the module worker needs. ``pyodide.mjs`` is the loader the worker
#: dynamic-imports; it pulls the other three. The UMD build, the type declarations and
#: the source maps are in the distribution too and are deliberately not vendored — the
#: viewer spawns a module worker and never loads them.
CORE_FILES = (
    "pyodide.mjs",
    "pyodide.asm.mjs",
    "pyodide.asm.wasm",
    "python_stdlib.zip",
)

#: Packages the viewer asks ``loadPackage`` for by name: the worker loads numpy and scipy
#: unconditionally, and matplotlib is a configured extra (see the builder's
#: setup/services/pyodide.ts). Everything else in the tree arrives as a dependency —
#: listing more here would duplicate what the lock and the wheel metadata already state.
DEFAULT_DISTRIBUTION_PACKAGES = (
    "numpy",
    "scipy",
    "matplotlib",
)

#: Packages resolved from PyPI because the Pyodide distribution does not carry them.
#: Their own dependencies are resolved transitively and skipped where the distribution
#: already provides them.
DEFAULT_PYPI_PACKAGES = ("mne",)

#: Where the distribution is fetched from when ``--index-url`` is not given.
UPSTREAM_INDEX_TEMPLATE = "https://cdn.jsdelivr.net/pyodide/v{version}/full/"

PYPI_JSON = "https://pypi.org/pypi/{name}/json"

#: The version lives in ``PYODIDE_ASSET_PATH`` and in the two frontend entry points that
#: seed the viewer SETUP. This command reads the settings value rather than carrying a
#: fourth copy, and checks the frontend files agree.
FRONTEND_VERSION_SITES = (
    Path("frontend") / "public" / "boot.js",
    Path("frontend") / "src" / "App.vue",
)

#: The committed digests. One entry per Pyodide version: ``core`` (runtime file -> SHA-256),
#: ``wheels`` (wheel file name -> SHA-256), ``pypi`` (PyPI package -> pinned version) and
#: ``lock_sha256`` (the written ``pyodide-lock.json``). It lives in the Python package so
#: the image and the release archive carry it without a rule of their own.
PIN_FILE = Path(__file__).resolve().parents[2] / "pyodide-pin.json"

_VERSION_IN_PATH = re.compile(r"/vendor/pyodide/(?P<version>[^/]+)/")


def _normalize(name: str) -> str:
    """Canonical PyPI distribution name (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


class Command(BaseCommand):
    help = "Vendor the self-hosted Pyodide runtime and the wheel closure the viewer loads."

    def add_arguments(self, parser):
        parser.add_argument(
            "--pyodide-version",
            default=None,
            help="Pyodide version to vendor (default: parsed from PYODIDE_ASSET_PATH).",
        )
        parser.add_argument(
            "--index-url",
            default=None,
            help="Distribution base URL (default: the upstream CDN for the resolved version).",
        )
        parser.add_argument(
            "--package",
            action="append",
            default=None,
            metavar="NAME[==VERSION]",
            help=(
                "PyPI package to add to the distribution, repeatable "
                f"(default: {' '.join(DEFAULT_PYPI_PACKAGES)}). Pin a version for a reproducible deploy."
            ),
        )
        parser.add_argument(
            "--output-dir",
            default=None,
            help="Destination directory (default: <VENDOR_DIR>/pyodide/<version>).",
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help="Verify the existing tree against the pin and its lock and exit; download nothing.",
        )
        parser.add_argument(
            "--update-pin",
            action="store_true",
            help=(
                "Trust what upstream serves right now and rewrite the pin for this version from it. "
                "Deliberate: review the diff of the pin file before committing it."
            ),
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Re-download every file even when a correct copy is already present.",
        )

    # -- entry point ----------------------------------------------------------------

    #: Memoised wheel payloads, keyed by URL. See ``_fetch``.
    _payloads: dict

    #: PyPI package -> version the pin fixes it to; empty while the pin is being rewritten.
    _pinned_pypi: dict = {}

    def handle(self, *args, **options):
        self._payloads = {}
        version = options["pyodide_version"] or self._configured_version()
        if version is None:
            # A deployment with an empty PYODIDE_ASSET_PATH loads Pyodide from the
            # viewer's default CDN, so there is no tree to vendor or to check.
            # Saying so and exiting cleanly matters more than it looks: update.sh runs
            # this after the services are stopped, so an error here is an update that
            # ends with the stack down.
            self.stdout.write(
                "PYODIDE_ASSET_PATH is empty; the viewer loads Pyodide from its default CDN and there is "
                "nothing to vendor."
            )
            return
        out_dir = (
            Path(options["output_dir"]) if options["output_dir"] else Path(settings.VENDOR_DIR) / "pyodide" / version
        )

        update_pin = options["update_pin"]
        pin = None if update_pin else self._load_pin(version)

        if options["check"]:
            if update_pin:
                raise CommandError("--check and --update-pin cannot be combined.")
            self._check(out_dir, pin)
            return

        index_url = options["index_url"] or UPSTREAM_INDEX_TEMPLATE.format(version=version)
        if not index_url.endswith("/"):
            index_url += "/"
        if options["package"] is not None and not update_pin:
            raise CommandError("--package changes what the tree contains and so needs --update-pin.")
        if pin is not None:
            specs = sorted(pin["pypi"])
        else:
            specs = options["package"] if options["package"] is not None else list(DEFAULT_PYPI_PACKAGES)
        self._pinned_pypi = {} if pin is None else {_normalize(n): v for n, v in pin["pypi"].items()}

        self._warn_on_frontend_drift(version)

        self.stdout.write(f"Vendoring Pyodide {version} from {index_url}")
        out_dir.mkdir(parents=True, exist_ok=True)

        upstream_lock = self._fetch_json(index_url + "pyodide-lock.json")
        available = upstream_lock["packages"]
        python_version = upstream_lock.get("info", {}).get("python", "")

        added = self._resolve_pypi(specs, available, python_version)
        for entry in added:
            self.stdout.write(f"  from PyPI: {entry['name']} {entry['version']}")

        # Seed the closure with the added packages' own dependencies wherever the
        # distribution provides them. Without this a dependency that exists upstream is
        # skipped by the PyPI resolver (correctly — it must come from the distribution)
        # and then never reaches the pruned lock, leaving an entry pointing at a package
        # the tree does not carry.
        seeds = list(DEFAULT_DISTRIBUTION_PACKAGES)
        for entry in added:
            seeds.extend(name for name in entry["depends"] if name in available)
        wanted = self._closure(available, seeds)
        self.stdout.write(f"  distribution closure: {len(wanted)} of {len(available)} packages")

        wheels = {available[name]["file_name"]: available[name]["sha256"] for name in wanted}
        wheels |= {entry["file_name"]: entry["sha256"] for entry in added}
        if pin is not None:
            self._require_pinned_wheels(wheels, pin)

        force = options["force"]
        core_digests = {}
        for name in CORE_FILES:
            expected = None if pin is None else pin["core"].get(name)
            if pin is not None and expected is None:
                raise CommandError(f"The pin for Pyodide {version} names no digest for {name}.")
            core_digests[name] = self._download(index_url + name, out_dir / name, expected, force=force)
        for pkg in sorted(wanted):
            meta = available[pkg]
            self._download(
                index_url + meta["file_name"],
                out_dir / meta["file_name"],
                expected_sha256=meta["sha256"],
                force=force,
            )
        for entry in added:
            self._download(
                entry.pop("_url"),
                out_dir / entry["file_name"],
                expected_sha256=entry["sha256"],
                force=force,
            )

        pruned = {
            "info": upstream_lock["info"],
            "packages": (
                {name: available[name] for name in sorted(wanted)} | {entry["name"]: entry for entry in added}
            ),
        }
        lock_text = json.dumps(pruned, indent=1, sort_keys=True) + "\n"
        lock_digest = hashlib.sha256(lock_text.encode()).hexdigest()
        if pin is None:
            self._write_pin(
                version,
                {
                    "core": core_digests,
                    "lock_sha256": lock_digest,
                    "pypi": {entry["name"]: entry["version"] for entry in added},
                    "wheels": dict(sorted(wheels.items())),
                },
            )
        elif lock_digest != pin["lock_sha256"]:
            raise CommandError(
                f"The lock this run produces hashes to {lock_digest}, the pin records {pin['lock_sha256']}: "
                "upstream's package metadata differs from what was reviewed. The lock was not written."
            )
        (out_dir / "pyodide-lock.json").write_text(lock_text)

        self._check(out_dir, self._load_pin(version))
        total = sum(f.stat().st_size for f in out_dir.iterdir() if f.is_file())
        self.stdout.write(
            self.style.SUCCESS(
                f"Vendored {len(pruned['packages'])} packages + the runtime core "
                f"({total / 1024 / 1024:.0f} MiB) into {out_dir}"
            )
        )

    # -- version resolution ---------------------------------------------------------

    def _configured_version(self) -> str | None:
        """Version named by ``PYODIDE_ASSET_PATH``.

        ``None`` when the setting is empty — that deployment vendors nothing. A path that
        is present but does not carry a version is an error rather than a no-op, because
        it means the setting was written and cannot be acted on.
        """
        path = getattr(settings, "PYODIDE_ASSET_PATH", "") or ""
        if not path:
            return None
        found = _VERSION_IN_PATH.search(path)
        if found:
            return found.group("version")
        raise CommandError(
            "PYODIDE_ASSET_PATH is not of the form /vendor/pyodide/<version>/; pass --pyodide-version explicitly."
        )

    def _warn_on_frontend_drift(self, version: str) -> None:
        """Report frontend entry points naming a different version than the one vendored.

        The three sites are kept in step by hand, and a mismatch is silent at build time:
        the SPA asks for a path this run never populates, and the interpreter fails to load
        with a 404 that looks like the vendoring did not happen at all.
        """
        base = Path(settings.BASE_DIR)
        for relative in FRONTEND_VERSION_SITES:
            site = base / relative
            if not site.is_file():
                continue
            versions = {m.group("version") for m in _VERSION_IN_PATH.finditer(site.read_text())}
            drifted = versions - {version}
            if drifted:
                self.stdout.write(
                    self.style.WARNING(
                        f"  {relative} names Pyodide {', '.join(sorted(drifted))}, not {version}; "
                        "the viewer will request a path this run does not populate."
                    )
                )

    # -- resolution -----------------------------------------------------------------

    def _closure(self, available: dict, seeds) -> set:
        """Transitive dependency closure of ``seeds`` within the distribution lock."""
        seen: set[str] = set()
        queue = list(seeds)
        while queue:
            name = queue.pop()
            if name in seen:
                continue
            meta = available.get(name)
            if meta is None:
                raise CommandError(
                    f"Package '{name}' is not in the Pyodide distribution lock. Either the "
                    "distribution dropped it or the version is wrong."
                )
            seen.add(name)
            queue.extend(meta["depends"])
        return seen

    def _resolve_pypi(self, specs, available: dict, python_version: str) -> list:
        """Resolve ``specs`` and their missing dependencies into lock entries.

        Recurses through each wheel's own metadata, skipping anything the distribution
        already provides. Every resolved package must ship a pure-Python wheel — a
        compiled dependency cannot be installed into Pyodide from PyPI and has to come
        from the distribution instead.
        """
        from packaging.markers import UndefinedEnvironmentName
        from packaging.requirements import Requirement
        from packaging.utils import canonicalize_name

        # Marker environment for the interpreter these wheels are installed into, not the
        # one running this command: resolving against the host would pull in dependencies
        # the browser runtime never sees, and drop ones it needs.
        environment = {
            "implementation_name": "cpython",
            "os_name": "posix",
            "platform_machine": "wasm32",
            "platform_system": "Emscripten",
            "python_full_version": python_version or "3.14.0",
            "python_version": ".".join((python_version or "3.14.0").split(".")[:2]),
            "sys_platform": "emscripten",
        }

        resolved: dict[str, dict] = {}
        queue = [(spec, None) for spec in specs]
        while queue:
            spec, requested_by = queue.pop(0)
            requirement = Requirement(spec)
            name = canonicalize_name(requirement.name)
            if name in resolved or name in available:
                continue
            wheel_url, wheel_version, sha256 = self._pypi_wheel(requirement, requested_by)
            metadata = self._wheel_metadata(wheel_url)
            depends = []
            for raw in metadata.get_all("Requires-Dist") or []:
                dependency = Requirement(raw)
                if dependency.marker is not None:
                    try:
                        if not dependency.marker.evaluate(environment):
                            continue
                    except UndefinedEnvironmentName:
                        # An extras-only marker (``extra == "full"``); not a runtime dep.
                        continue
                dependency_name = canonicalize_name(dependency.name)
                depends.append(dependency_name)
                queue.append((str(dependency), name))
            resolved[name] = {
                "name": name,
                "version": wheel_version,
                "file_name": wheel_url.rsplit("/", 1)[-1],
                "install_dir": "site",
                "package_type": "package",
                "sha256": sha256,
                "imports": self._wheel_imports(wheel_url, name),
                "depends": sorted(set(depends)),
                "unvendored_tests": False,
                "_url": wheel_url,
            }
        return [resolved[name] for name in sorted(resolved)]

    def _pypi_wheel(self, requirement, requested_by):
        """Newest release of ``requirement`` that ships a pure-Python wheel."""
        from packaging.version import InvalidVersion, Version

        name = requirement.name
        pinned = self._pinned_pypi.get(_normalize(name))
        if pinned is not None:
            # A reviewed release is installed whatever has been published since; the
            # requirement still has to accept it, or the pin and the metadata disagree.
            if requirement.specifier and pinned not in requirement.specifier:
                raise CommandError(f"The pin fixes {name} to {pinned}, which '{requirement}' does not allow.")
            from packaging.requirements import Requirement

            requirement = Requirement(f"{name}=={pinned}")
        data = self._fetch_json(PYPI_JSON.format(name=name))
        candidates = []
        for raw_version, files in data.get("releases", {}).items():
            try:
                parsed = Version(raw_version)
            except InvalidVersion:
                continue
            if parsed.is_prerelease:
                continue
            if requirement.specifier and raw_version not in requirement.specifier:
                continue
            for entry in files:
                if entry.get("yanked") or entry.get("packagetype") != "bdist_wheel":
                    continue
                if not entry["filename"].endswith("-none-any.whl"):
                    continue
                candidates.append((parsed, raw_version, entry))
                break
        if not candidates:
            origin = f" (required by {requested_by})" if requested_by else ""
            raise CommandError(
                f"No pure-Python wheel for '{requirement}'{origin}. A compiled dependency must "
                "come from the Pyodide distribution — add it to DEFAULT_DISTRIBUTION_PACKAGES if "
                "the distribution carries it, or the analysis feature needing it cannot be vendored."
            )
        _, version, entry = max(candidates, key=lambda item: item[0])
        return entry["url"], version, entry["digests"]["sha256"]

    def _wheel_metadata(self, url: str):
        """Parse a wheel's ``METADATA`` without unpacking it to disk."""
        payload = self._fetch(url)
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
            return BytesParser().parsebytes(archive.read(name))

    def _wheel_imports(self, url: str, fallback: str) -> list:
        """Top-level import names a wheel provides.

        Read from the archive rather than guessed from the distribution name, which is not
        always the import name (``lazy-loader`` imports as ``lazy_loader``). Pyodide uses
        these to satisfy imports without re-reading the wheel.
        """
        payload = self._fetch(url)
        names = set()
        with zipfile.ZipFile(BytesIO(payload)) as archive:
            for entry in archive.namelist():
                if entry.endswith(".dist-info/") or "/" not in entry.rstrip("/"):
                    if entry.endswith(".py") and "/" not in entry:
                        names.add(entry[: -len(".py")])
                    continue
                top = entry.split("/", 1)[0]
                if top.endswith((".dist-info", ".data")):
                    continue
                names.add(top)
        return sorted(names) or [fallback.replace("-", "_")]

    # -- transfer and verification --------------------------------------------------

    def _fetch(self, url: str) -> bytes:
        """Read a URL into memory, memoising wheels.

        A wheel is read three times in a run — for its metadata, for its import names, and
        to write it out — and mne alone is 7 MiB, so the memo is what keeps resolution from
        re-downloading the largest artifacts on every step.
        """
        if url in self._payloads:
            return self._payloads[url]
        try:
            with urllib.request.urlopen(url, timeout=120) as response:
                payload = response.read()
        except urllib.error.URLError as exc:
            raise CommandError(f"Fetching {url} failed: {exc}") from exc
        if url.endswith(".whl"):
            self._payloads[url] = payload
        return payload

    def _fetch_json(self, url: str):
        return json.loads(self._fetch(url))

    def _download(self, url: str, target: Path, expected_sha256, force: bool) -> str:
        """Fetch ``url`` into ``target`` and return its SHA-256.

        ``expected_sha256`` is ``None`` only while the pin is being rewritten, so a file
        already on disk is then re-fetched: its hash is the thing being established.
        """
        if not force and expected_sha256 is not None and target.is_file() and self._sha256(target) == expected_sha256:
            return expected_sha256
        payload = self._fetch(url)
        digest = hashlib.sha256(payload).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise CommandError(
                f"Checksum mismatch for {target.name}: the pin or lock records {expected_sha256}, "
                f"the download hashes to {digest}. Nothing was written for it."
            )
        target.write_bytes(payload)
        return digest

    def _load_pin(self, version: str) -> dict:
        """The committed digests for ``version``, or an error naming how to create them."""
        try:
            pins = json.loads(PIN_FILE.read_text())
        except FileNotFoundError:
            pins = {}
        except json.JSONDecodeError as exc:
            raise CommandError(f"{PIN_FILE} is not valid JSON: {exc}") from exc
        pin = pins.get(version)
        if not isinstance(pin, dict) or not {"core", "lock_sha256", "pypi", "wheels"} <= pin.keys():
            raise CommandError(
                f"No pin for Pyodide {version} in {PIN_FILE}. A tree is only vendored against committed "
                "digests; on a development machine run `vendor_pyodide --update-pin`, review the diff and "
                "commit it."
            )
        return pin

    def _write_pin(self, version: str, entry: dict) -> None:
        """Rewrite ``version``'s entry in the pin file, keeping every other version."""
        try:
            pins = json.loads(PIN_FILE.read_text())
        except FileNotFoundError:
            pins = {}
        pins[version] = entry
        PIN_FILE.write_text(json.dumps(pins, indent=1, sort_keys=True) + "\n")
        self.stdout.write(self.style.WARNING(f"  rewrote the pin for {version} in {PIN_FILE}; review its diff."))

    def _require_pinned_wheels(self, wheels: dict, pin: dict) -> None:
        """Refuse a wheel set that is not exactly the pinned one.

        A newer release, a new transitive dependency or a swapped file all surface here,
        before anything is downloaded, with the names that differ.
        """
        pinned = pin["wheels"]
        problems = [f"{name} is not in the pin" for name in sorted(wheels.keys() - pinned.keys())]
        problems += [f"{name} is pinned but no longer resolved" for name in sorted(pinned.keys() - wheels.keys())]
        problems += [
            f"{name} is listed with digest {wheels[name]}, the pin records {pinned[name]}"
            for name in sorted(wheels.keys() & pinned.keys())
            if wheels[name] != pinned[name]
        ]
        if problems:
            raise CommandError(
                "The wheel set differs from the pin; nothing was downloaded.\n  "
                + "\n  ".join(problems)
                + "\nIf the change is intended, rerun with --update-pin and review the diff."
            )

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _check(self, out_dir: Path, pin: dict) -> None:
        """Assert the tree matches the pin and its own lock, so a broken vendoring fails here.

        The lock alone proves nothing, because it sits in the tree it describes: a swapped
        wheel with a matching lock entry passes a lock-only check forever. The pin is
        committed, so the runtime files, the lock and the wheel set are held to it.

        The alternative place to discover it is a browser console on a deployment, where a
        missing wheel and an un-vendored tree produce the same 404.
        """
        lock_path = out_dir / "pyodide-lock.json"
        if not lock_path.is_file():
            raise CommandError(f"No pyodide-lock.json in {out_dir}; the tree is not vendored.")
        lock = json.loads(lock_path.read_text())
        problems = []
        for name in CORE_FILES:
            if not (out_dir / name).is_file():
                problems.append(f"missing runtime file {name}")
            elif self._sha256(out_dir / name) != pin["core"].get(name):
                problems.append(f"runtime file {name} does not match the pin")
        if self._sha256(lock_path) != pin["lock_sha256"]:
            problems.append("pyodide-lock.json does not match the pin")
        expected_files = {*CORE_FILES, "pyodide-lock.json", *pin["wheels"]}
        problems += [
            f"unexpected file {entry.name}" for entry in sorted(out_dir.iterdir()) if entry.name not in expected_files
        ]
        locked = {meta["file_name"]: meta["sha256"] for meta in lock["packages"].values()}
        if locked != pin["wheels"]:
            problems.append("the lock's wheel set differs from the pin")
        for name, meta in sorted(lock["packages"].items()):
            wheel = out_dir / meta["file_name"]
            if not wheel.is_file():
                problems.append(f"{name}: missing {meta['file_name']}")
            elif self._sha256(wheel) != meta["sha256"]:
                problems.append(f"{name}: {meta['file_name']} does not match its recorded hash")
        for name, meta in sorted(lock["packages"].items()):
            for dependency in meta["depends"]:
                if dependency not in lock["packages"]:
                    problems.append(f"{name}: depends on {dependency}, which the lock does not carry")
        if problems:
            raise CommandError(f"{out_dir} does not match its lock:\n  " + "\n  ".join(problems))
        self.stdout.write(f"  verified {len(lock['packages'])} packages against the lock")
