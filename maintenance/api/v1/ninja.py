"""Maintenance API v1 — status, the operation registry, and jobs.

Mounted at ``/api/v1/maintenance/``. Every operation but the lock probe calls
``_gate_enabled`` first, which answers 404 while ``REMOTE_MAINTENANCE_ENABLED``
is off so the surface does not exist on a deployment that has not opted in, and
then one of the tier guards. Host-tier writes additionally answer 403 while
``REMOTE_UPDATE_ENABLED`` is off. The lock probe is public and ungated because
``update.sh``'s manual path raises the flag on deployments without the feature,
and the SPA needs to see it come down.

Nothing here executes anything. A request becomes a ``MaintenanceJob`` row and,
on commit, either a Celery dispatch or a request file in the spool; the
executor is elsewhere, and the source scan in ``tests/test_no_host_execution.py``
keeps it that way.

Endpoints
---------
GET  /lock                   the maintenance flag, for the SPA to poll              (public, ungated)
GET  /status                 flags, versions, spool and agent state, step-up method   (staff)
GET  /changes                an opaque token that moves when anything the pages show does (staff, unaudited)
GET  /operations             the registry with a JSON schema per operation           (staff)
GET  /jobs                   recent jobs                                              (staff)
POST /jobs                   request an operation                                     (superuser, step-up)
GET  /jobs/{job_id}          one job                                                  (staff)
GET  /jobs/{job_id}/log      the host agent's log tail, or the command output          (superuser)
POST /jobs/{job_id}/approve  approve another superuser's restore of the database       (superuser, step-up)
POST /jobs/{job_id}/cancel   withdraw a request the executor has not picked up        (superuser)
POST /jobs/{job_id}/verify   confirm an update or a configuration change               (superuser, step-up)
POST /jobs/{job_id}/rollback ask for a rollback                                       (superuser, step-up)
POST /jobs/{job_id}/abandon  fail a job whose executor is gone                         (superuser, step-up)
GET  /packages               uploaded update packages                                 (staff)
POST /packages               upload a package: tarball, manifest, signature           (superuser)
DELETE /packages/{sha256}    remove an uploaded package                               (superuser)
GET  /configuration          the configurable settings and what each holds            (staff)
POST /configuration          request a change of settings                              (superuser, step-up)
"""

import hashlib
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from ninja import NinjaAPI, Schema
from ninja.errors import HttpError
from pydantic import ValidationError

from activity.audit import log_activity
from epicurrents.auth import enforce_session_csrf
from epicurrents.parsers import JSONParser
from epicurrents.security_log import get_client_ip, log_security_event
from epicurrents.version import VERSION_INFO, __version__
from maintenance import configuration, erasures, packaging, spool
from maintenance.lock import PHASE_VERIFYING, current_lock, read_lock
from maintenance.models import MaintenanceJob, MaintenancePackage
from maintenance.operations import HOST, get_operation, registered_operations
from user.stepup import confirm_step_up, step_up_method

api = NinjaAPI(
    title="Maintenance API",
    version="1",
    urls_namespace="maintenance-api-v1",
    docs_url=settings.API_DOCS_URL,
    openapi_url=settings.API_OPENAPI_URL,
    parser=JSONParser(),
)

logger = logging.getLogger(__name__)

JOB_LIST_LIMIT = 50
UPDATE_OPERATION = "platform.update"
RESTORE_OPERATION = "platform.rollback"
CONFIGURE_OPERATION = "platform.configure"
# The operations that hold a verification window, and so the ones the verify
# and rollback endpoints act on.
WINDOW_OPERATIONS = (UPDATE_OPERATION, CONFIGURE_OPERATION)
# Most settings one configuration change may name.
CONFIGURATION_CHANGE_LIMIT = 64
_SETTING_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# The date and time update.sh stamps on a snapshot name, in UTC.
_SNAPSHOT_STAMP_RE = re.compile(r"-([0-9]{8})-([0-9]{6})$")


# ── Schemas ──────────────────────────────────────────────────────────────────


class SnapshotOut(Schema):
    """A snapshot on the host, as the agent's heartbeat lists it. Only the name is ever sent back."""

    name: str
    taken_at: str | None
    version: str | None
    code: bool
    migrations: str | None


class AgentOut(Schema):
    """The host agent as its heartbeat file describes it."""

    installed: bool
    enabled: bool | None
    version: str | None
    runtime: str | None
    last_run: str | None
    stale: bool | None
    capabilities: list[str]
    updater_script: int | None
    self_update: bool | None
    key_id: str | None
    next_key_id: str | None
    secrets_key: str | None
    configurable_keys: str | None
    snapshots: list[SnapshotOut]


class LockOut(Schema):
    """The maintenance flag, when present."""

    phase: str
    since: str | None
    expected_until: str | None
    message: str
    job_id: str | None


class LockProbeOut(Schema):
    """The maintenance flag as the SPA polls it: ``locked`` and, while it is, what the flag says."""

    locked: bool
    phase: str | None
    since: str | None
    expected_until: str | None
    message: str | None


class ConflictOut(Schema):
    """A 409 with a reason the client acts on; ``erasures`` counts the accounts a restore would bring back."""

    detail: str
    reason: str | None = None
    erasures: int | None = None


class StepUpOut(Schema):
    """How the caller confirms a sensitive request, or why they cannot."""

    method: str | None
    available: bool
    reason: str | None


class StatusOut(Schema):
    """What the Maintenance tab needs to render its header."""

    remote_maintenance_enabled: bool
    remote_update_enabled: bool
    installed_version: str
    server_now: str
    spool_writable: bool
    release_key_present: bool
    release_key_ids: list[str]
    agent: AgentOut
    lock: LockOut | None
    in_flight_job: str | None
    step_up: StepUpOut


class OperationOut(Schema):
    """One registered operation, with the JSON schema of its arguments."""

    key: str
    executor: str
    label: str
    description: str
    requires_step_up: bool
    available: bool
    args_schema: dict


class JobOut(Schema):
    """One job. ``output`` is present only for superusers."""

    job_id: str
    operation: str
    operation_label: str
    executor: str
    state: str
    reason: str
    step: str
    in_flight: bool
    requested_by: str | None
    approved_by: str | None
    approved_at: str | None
    approval_deadline: str | None
    package_sha256: str | None
    args: dict
    arg_labels: dict[str, str]
    created_at: str
    started_at: str | None
    finished_at: str | None
    verify_deadline: str | None
    verify_requested_at: str | None
    rollback_requested_at: str | None
    installed_version_before: str
    target_version: str
    running_version: str
    snapshot: str
    post_snapshot: str
    migrations_applied: bool | None
    output: str | None = None


class JobCreateIn(Schema):
    """A request for an operation. ``args`` is validated against the operation's own schema.

    ``operation`` is optional at the schema level so that a malformed body on a
    deployment with the feature off still answers 404 from the gate rather than
    a 422 that reveals the route exists; the view refuses a blank one.
    """

    operation: str = ""
    args: dict = {}
    password: str | None = None
    totp_code: str | None = None
    acknowledge_erasures: bool = False


class ConfirmIn(Schema):
    """Credentials for a step-up confirmation, and for a rollback the acknowledgement of erasures it undoes."""

    password: str | None = None
    totp_code: str | None = None
    acknowledge_erasures: bool = False


class LogOut(Schema):
    """The tail of a job's log, and for a host job the agent's report of why each failed run failed."""

    job_id: str
    log: str
    truncated: bool
    bytes: int
    failure: str | None = None


class ChangesOut(Schema):
    """A token that differs whenever what the maintenance pages show has changed, and means nothing else."""

    token: str


class PackageOut(Schema):
    """One uploaded package. The hash is the identifier; no path is ever returned."""

    sha256: str
    version: str
    project: str
    plugins: list[str]
    platform_compatible: str
    built_at: str | None
    size: int
    key_id: str
    agent_version: int
    uploaded_by: str | None
    uploaded_at: str
    state: str
    applicable: bool
    #: Held from the caller under the second-superuser rule: they uploaded it, or no uploader is recorded.
    needs_other_superuser: bool
    #: No uploader is recorded, so under the second-superuser rule nobody applies it until it is uploaded again.
    uploader_unknown: bool


class SettingOut(Schema):
    """One configurable setting: its declaration, what ``.env`` holds and what the running process was created with.

    ``file_*`` come from the host agent's report and are null without one.
    Neither value of a secret setting is ever served; ``differs`` compares set
    and unset for one. ``on_agent`` is whether the agent's own list carries the
    setting, null while there is no report to tell.
    """

    key: str
    group: str
    label: str
    description: str
    kind: str
    secret: bool
    minimum: int | None
    maximum: int | None
    choices: list[str]
    require: list[str]
    on_agent: bool | None
    file_set: bool | None
    file_value: str | None
    duplicated: bool
    running_set: bool
    running_value: str | None
    differs: bool | None


class ConfigurationOut(Schema):
    """The Configuration section: whether a change can be requested, and every registered setting."""

    available: bool
    unavailable_reason: str | None
    list_version: str | None
    file_readable: bool | None
    reported_at: str | None
    settings: list[SettingOut]


class ConfigurationIn(Schema):
    """A change of settings: values to set, settings to clear, and the step-up confirmation.

    Every field is optional at the schema level for the reason ``JobCreateIn``
    gives; the view refuses a change that names nothing.
    """

    set: dict[str, str] = {}
    clear: list[str] = []
    verify_window_minutes: int | None = None
    password: str | None = None
    totp_code: str | None = None


class RejectionOut(Schema):
    """Why an upload was refused: a message for the reader and a stable token for the client."""

    detail: str
    reason: str


# ── Guards ───────────────────────────────────────────────────────────────────


def _gate_enabled(request) -> None:
    """404 unless the deployment opted in. Named without ``_require_`` so the auth sweep does not mistake it for one."""
    if not getattr(settings, "REMOTE_MAINTENANCE_ENABLED", False):
        raise HttpError(404, "Not found")


def _deny(request, permission: str, user=None) -> None:
    """Record a refused caller in the security log; the guards raise the response."""
    log_security_event(
        "permission.denied",
        permission=permission,
        actor_id=getattr(user, "pk", None),
        ip=get_client_ip(request),
        path=request.path,
        method=request.method,
    )


def _authenticated(request):
    """The authenticated user, or a logged 401. No CSRF check: the callers make it once the role is known."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        _deny(request, "maintenance.authenticated")
        raise HttpError(401, "Not authenticated")
    return user


def _require_auth(request):
    """Return the authenticated user or raise 401.

    Routes the request through the session-CSRF chokepoint; see AGENTS.md →
    *Session-authenticated write CSRF*.
    """
    user = _authenticated(request)
    enforce_session_csrf(request)
    return user


def _require_staff(request):
    """Return an authenticated staff (or superuser) user or raise 403, logging a refusal.

    The role is checked before the CSRF chokepoint, which on a multipart POST
    parses the body: a caller without the role must not get an upload spooled
    to disk by asking.
    """
    user = _authenticated(request)
    if not (user.is_staff or user.is_superuser):
        _deny(request, "maintenance.staff", user)
        raise HttpError(403, "Staff access required.")
    enforce_session_csrf(request)
    return user


def _require_superuser(request):
    """Return an authenticated superuser or raise 403, logging a refusal; CSRF after the role, as above."""
    user = _authenticated(request)
    if not user.is_superuser:
        _deny(request, "maintenance.superuser", user)
        raise HttpError(403, "Superuser access required.")
    enforce_session_csrf(request)
    return user


def _host_tier_enabled() -> bool:
    return bool(getattr(settings, "REMOTE_UPDATE_ENABLED", False))


def _require_host_tier(operation) -> None:
    """403 for a host-tier operation while the host tier is switched off."""
    if operation.executor == HOST and not _host_tier_enabled():
        raise HttpError(403, "Remote updates are disabled on this deployment (REMOTE_UPDATE_ENABLED).")


def _refuse_while_locked() -> None:
    """409 while the maintenance flag is up in any phase, read fresh rather than through the cache.

    Starting a job, uploading or removing a package in the verification window
    changes the deployment under an update nobody has confirmed yet, and a
    superuser is exempt from the lock's own refusal in that phase.
    """
    flag = read_lock()
    if flag is not None:
        raise HttpError(409, f"The platform is under maintenance ({flag.phase}); try again once it is over.")


def _sync_for_read() -> bool:
    """Run the spool sync unless the lock phase is ``updating`` or ``rolling_back``; returns whether it ran.

    In those phases the database is between the pre-update dump and the
    recreate, so a read writes nothing and answers from the spool through
    ``spool.overlay`` instead.
    """
    flag = current_lock()
    if flag is not None and flag.phase != PHASE_VERIFYING:
        return False
    spool.sync()
    return True


def _snapshot_taken_at(name: str | None) -> datetime | None:
    """When a snapshot was taken: from the heartbeat when it lists the snapshot, else from the name's stamp."""
    if not name:
        return None
    for row in spool.agent_summary()["snapshots"]:
        if row["name"] == name and row["taken_at"]:
            taken = spool.parse_timestamp(row["taken_at"])
            if taken is not None:
                return taken
    match = _SNAPSHOT_STAMP_RE.search(name)
    if match is None:
        return None
    try:
        return datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _erasure_conflict(taken_at: datetime | None, *, acknowledged: bool) -> dict | None:
    """The 409 body when restoring a database taken at ``taken_at`` would undo erasures made since, or ``None``.

    An unknown time counts every recorded erasure, which errs towards asking.
    """
    if acknowledged:
        return None
    count = erasures.erasures_since(taken_at)
    if not count:
        return None
    return {
        "detail": (
            f"{count} account(s) were erased after the snapshot was taken. Restoring the database brings them back "
            "until they are erased again once the rollback has settled. Repeat the request with "
            "acknowledge_erasures to go ahead."
        ),
        "reason": "erasures_since_snapshot",
        "erasures": count,
    }


# ── Serialisation ────────────────────────────────────────────────────────────


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _operation_labels(key: str) -> tuple[str, dict[str, str]]:
    """The registered label of an operation and the titles of its arguments, as the request form shows them.

    A job outlives its registration when a project or plugin is removed, and then shows its key and bare names.
    """
    operation = get_operation(key)
    if operation is None:
        return key, {}
    properties = operation.args_schema.model_json_schema().get("properties", {})
    return operation.label, {name: spec["title"] for name, spec in properties.items() if "title" in spec}


def _serialize_job(job, *, for_superuser: bool) -> dict:
    operation_label, arg_labels = _operation_labels(job.operation)
    args = dict(job.args or {})
    if not for_superuser:
        # A digest of a short document can be searched for the document: a
        # change of one port or one weak password is few enough guesses.
        args.pop("delta_sha256", None)
    return {
        "job_id": str(job.job_id),
        "operation": job.operation,
        "operation_label": operation_label,
        "executor": job.executor,
        "state": job.state,
        "reason": job.reason,
        "step": job.step,
        "in_flight": job.in_flight,
        "requested_by": job.requested_by.username if job.requested_by is not None else None,
        "approved_by": job.approved_by.username if job.approved_by is not None else None,
        "approved_at": _iso(job.approved_at),
        "approval_deadline": _iso(job.approval_deadline),
        "package_sha256": job.package.sha256 if job.package is not None else None,
        "args": args,
        "arg_labels": arg_labels,
        "created_at": job.created_at.isoformat(),
        "started_at": _iso(job.started_at),
        "finished_at": _iso(job.finished_at),
        "verify_deadline": _iso(job.verify_deadline),
        "verify_requested_at": _iso(job.verify_requested_at),
        "rollback_requested_at": _iso(job.rollback_requested_at),
        "installed_version_before": job.installed_version_before,
        "target_version": job.target_version,
        "running_version": job.running_version,
        "snapshot": job.snapshot,
        "post_snapshot": job.post_snapshot,
        "migrations_applied": job.migrations_applied,
        "output": job.output if for_superuser else None,
    }


def _get_job(job_id: str):
    try:
        parsed = uuid.UUID(job_id)
    except ValueError:
        raise HttpError(404, "No such job") from None
    job = MaintenanceJob.objects.select_related("requested_by", "approved_by", "package").filter(job_id=parsed).first()
    if job is None:
        raise HttpError(404, "No such job")
    return job


def _serialize_package(package, *, held_from=None) -> dict:
    """*held_from* is the id of the account that may not apply what it uploaded; see ``_held_from``."""
    return {
        "sha256": package.sha256,
        "version": package.version,
        "project": package.project,
        "plugins": list(package.plugins or []),
        "platform_compatible": package.platform_compatible,
        "built_at": _iso(package.built_at),
        "size": package.size,
        "key_id": package.key_id,
        "agent_version": _manifest_agent_version(package.manifest),
        "uploaded_by": _uploader_name(package),
        "uploaded_at": package.uploaded_at.isoformat(),
        "state": package.state,
        "applicable": _package_applicable(package),
        "needs_other_superuser": held_from is not None and _held_package(package, held_from),
        "uploader_unknown": package.uploaded_by_id is None,
    }


def _uploader_name(package) -> str | None:
    """The uploader's username; ``None`` when none is recorded or the account is gone (its key stays on the row)."""
    if package.uploaded_by_id is None:
        return None
    try:
        uploader = package.uploaded_by
    except ObjectDoesNotExist:
        return None
    # A select_related join finds no row for a deleted account and gives None rather than raising.
    return uploader.username if uploader is not None else None


def _held_package(package, held_from: int) -> bool:
    """Whether the account *held_from* may not apply *package*: it uploaded it, or no uploader is recorded (6c-13).

    A package without an uploader, such as one an operator dropped into the spool by hand, cannot show that the
    caller is not the one who supplied it, so under the second-superuser rule nobody applies it until it is uploaded.
    """
    return package.uploaded_by_id is None or package.uploaded_by_id == held_from


def _manifest_agent_version(manifest) -> int:
    value = manifest.get("agent_version") if isinstance(manifest, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


#: The package states a request may name. An applied package stays nameable
#: because a rollback makes it newer than what runs again; while it is the
#: release that runs, the version check refuses it.
_NAMEABLE_STATES = (MaintenancePackage.State.AVAILABLE, MaintenancePackage.State.APPLIED)


def _package_applicable(package) -> bool:
    """Whether a request may name this package now: available or applied, and newer than what runs."""
    if package.state not in _NAMEABLE_STATES:
        return False
    try:
        return packaging.parse_version(package.version) > VERSION_INFO
    except packaging.InvalidVersion:
        return False


def _second_superuser_rule() -> bool:
    return bool(getattr(settings, "REMOTE_UPDATE_SECOND_SUPERUSER", False))


def _other_superuser_exists(user) -> bool:
    """Whether another active superuser exists, so that an operation asking for two people can have them."""
    others = get_user_model().objects.filter(is_active=True, is_superuser=True).exclude(pk=user.pk)
    return others.exists()


def _held_from(user) -> int | None:
    """The id of *user* when the packages they uploaded are held from them, else ``None``.

    With ``REMOTE_UPDATE_SECOND_SUPERUSER`` on, an update takes two superusers: one uploads the package, another
    asks for it to be applied. The rule holds only while another active superuser exists. A deployment may keep a
    single superuser on purpose, every further one being another person who reaches everything, and it must still
    be able to update; such an update is marked ``sole_superuser`` in its audit row and its security event.
    """
    if not _second_superuser_rule() or not user.is_superuser:
        return None
    return user.pk if _other_superuser_exists(user) else None


def _get_package(sha256: str):
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise HttpError(404, "No such package")
    package = MaintenancePackage.objects.select_related("uploaded_by").filter(sha256=sha256).first()
    if package is None:
        raise HttpError(404, "No such package")
    return package


def _step_up_status(user) -> dict:
    method = step_up_method(user)
    if method is None:
        return {
            "method": None,
            "available": False,
            "reason": "This account signs in through an external provider and has no second factor enrolled.",
        }
    return {"method": method, "available": True, "reason": None}


# ── Endpoints ────────────────────────────────────────────────────────────────


@api.get("/lock", response=LockProbeOut)
def get_lock(request):
    """The maintenance flag, for the SPA to detect a phase change and the release.

    Public and not gated by ``REMOTE_MAINTENANCE_ENABLED``: ``update.sh``'s
    manual path raises the flag without the feature. Exempt from the lock
    itself and from the Activity trail (``ACTIVITY_PATH_SKIP_LIST``), since a
    browser polls it. A flag that cannot be read reports ``updating``, which is
    how the middleware treats it.
    """
    flag = current_lock()
    if flag is None:
        return {"locked": False, "phase": None, "since": None, "expected_until": None, "message": None}
    return {
        "locked": True,
        "phase": flag.phase,
        "since": flag.since,
        "expected_until": flag.expected_until,
        "message": flag.message,
    }


@api.get("/status", response=StatusOut)
def get_status(request):
    """The deployment's maintenance state, for the tab header."""
    _gate_enabled(request)
    user = _require_staff(request)
    _sync_for_read()
    lock = current_lock()
    # One per tier at most; the host-tier job is the one the tab's banner is about.
    in_flight = max(
        MaintenanceJob.objects.filter(in_flight=True).only("job_id", "executor"),
        key=lambda job: job.executor == MaintenanceJob.Executor.HOST,
        default=None,
    )
    keys = packaging.load_release_keys()
    log_activity(verb="maintenance.status.read")
    return {
        "remote_maintenance_enabled": True,
        "remote_update_enabled": _host_tier_enabled(),
        "installed_version": __version__,
        "server_now": timezone.now().isoformat(),
        "spool_writable": spool.is_writable(),
        "release_key_present": bool(keys),
        "release_key_ids": [packaging.key_id(key) for key in keys],
        "agent": spool.agent_summary(),
        "lock": {
            "phase": lock.phase,
            "since": lock.since,
            "expected_until": lock.expected_until,
            "message": lock.message,
            "job_id": lock.job_id,
        }
        if lock is not None
        else None,
        "in_flight_job": str(in_flight.job_id) if in_flight is not None else None,
        "step_up": _step_up_status(user),
    }


@api.get("/changes", response=ChangesOut)
def get_changes(request, job: str | None = None):
    """A token over what the tab and a job page show, for them to poll instead of the audited reads.

    The pages read the audited endpoints only when the token moves, so an idle
    tab left open does not write an ``Activity`` row every few seconds. That is
    why this path is on ``ACTIVITY_PATH_SKIP_LIST``; the sync it runs, like any
    other caller's, opens its own audited scope when it writes.

    The token covers the newest jobs as the caller would see them, the
    packages, the maintenance flag, whether the spool is writable, the
    installed version and the agent's heartbeat apart from its time, so the
    keeper that refreshes the heartbeat during a long job does not move it,
    while the agent going stale does.
    ``job`` adds that job, listed or not, and for a superuser the size of its
    log, which only a superuser can read. A hash, so that it carries none of
    what it covers.
    """
    _gate_enabled(request)
    user = _require_staff(request)
    synced = _sync_for_read()
    followed = _get_job(job) if job is not None else None
    jobs = list(MaintenanceJob.objects.select_related("requested_by", "approved_by", "package")[:JOB_LIST_LIMIT])
    if followed is not None:
        jobs = [row for row in jobs if row.pk != followed.pk] + [followed]
    if not synced:
        spool.overlay(jobs)
    agent = spool.agent_summary()
    agent.pop("last_run", None)
    lock = current_lock()
    state = {
        "version": __version__,
        "host_tier": _host_tier_enabled(),
        "spool_writable": spool.is_writable(),
        "lock": [lock.phase, lock.since, lock.expected_until, lock.message, lock.job_id] if lock is not None else None,
        "agent": agent,
        "jobs": [_serialize_job(row, for_superuser=user.is_superuser) for row in jobs],
        "packages": [
            _serialize_package(package)
            for package in MaintenancePackage.objects.select_related("uploaded_by")[:JOB_LIST_LIMIT]
        ],
    }
    if followed is not None and user.is_superuser and followed.executor == MaintenanceJob.Executor.HOST:
        state["log_bytes"] = spool.log_size(followed.job_id)
    document = json.dumps(state, sort_keys=True, default=str).encode("utf-8")
    return {"token": hashlib.sha256(document).hexdigest()[:32]}


@api.get("/operations", response=list[OperationOut])
def list_operations(request):
    """The registry, with each operation's argument schema and whether its tier is switched on."""
    _gate_enabled(request)
    _require_staff(request)
    host_enabled = _host_tier_enabled()
    agent = spool.agent_summary()
    log_activity(verb="maintenance.operation.list")

    def available(operation) -> bool:
        # A host operation needs the tier on and, once an agent reports, an
        # agent that carries it out; before any heartbeat the tier alone
        # decides, since the banner already says the agent is not installed.
        if operation.executor != HOST:
            return True
        if not host_enabled:
            return False
        return not agent["installed"] or operation.key in agent["capabilities"]

    return [
        {
            "key": operation.key,
            "executor": operation.executor,
            "label": operation.label,
            "description": operation.description,
            "requires_step_up": operation.requires_step_up,
            "available": available(operation),
            "args_schema": operation.args_schema.model_json_schema(),
        }
        for operation in registered_operations()
    ]


@api.get("/jobs", response=list[JobOut])
def list_jobs(request):
    """The most recent jobs, newest first."""
    _gate_enabled(request)
    user = _require_staff(request)
    synced = _sync_for_read()
    jobs = list(MaintenanceJob.objects.select_related("requested_by", "approved_by", "package")[:JOB_LIST_LIMIT])
    if not synced:
        spool.overlay(jobs)
    log_activity(verb="maintenance.job.list")
    return [_serialize_job(job, for_superuser=user.is_superuser) for job in jobs]


@api.get("/jobs/{job_id}", response=JobOut)
def get_job(request, job_id: str):
    """One job by its id."""
    _gate_enabled(request)
    user = _require_staff(request)
    synced = _sync_for_read()
    job = _get_job(job_id)
    if not synced:
        spool.overlay([job])
    log_activity(verb="maintenance.job.read", target=job)
    return _serialize_job(job, for_superuser=user.is_superuser)


@api.get("/jobs/{job_id}/log", response=LogOut)
def get_job_log(request, job_id: str):
    """The tail of the host agent's log for the job, or the captured command output for a celery-tier job."""
    _gate_enabled(request)
    _require_superuser(request)
    job = _get_job(job_id)
    failure = None
    if job.executor == MaintenanceJob.Executor.HOST:
        text, truncated, total = spool.read_log_tail(job.job_id, spool.LOG_TAIL_BYTES)
        failure = spool.read_failure(job.job_id)
    else:
        text, truncated, total = job.output, job.output.startswith("…[truncated]…"), len(job.output.encode("utf-8"))
    log_activity(verb="maintenance.job.log", target=job, metadata={"bytes": total})
    return {"job_id": str(job.job_id), "log": text, "truncated": truncated, "bytes": total, "failure": failure}


def _log_state(job) -> None:
    log_security_event(
        "maintenance.job_state",
        job_id=str(job.job_id),
        operation=job.operation,
        state=job.state,
        reason=job.reason or None,
    )


def _engage(job, operation, *, delta: bytes | None = None) -> None:
    """Hand a committed job to its executor; a hand-off that fails marks the job failed and answers 503.

    Runs after the commit rather than in ``on_commit``, so a failure reaches the
    caller instead of a 500 with the row committed in flight: the request file
    for the host tier (``spool_write_failed``), the Celery dispatch for the
    celery tier (``dispatch_failed``). ``delta`` is the values file of a
    configuration change, written before the request that names its digest so
    the agent never claims a request whose values are not there yet.
    """
    if operation.executor == HOST:
        try:
            if delta is not None:
                spool.write_delta(job.job_id, delta)
            spool.write_request(job)
        except OSError as exc:
            logger.warning("Request file of job %s could not be written: %s", job.job_id, exc.strerror or exc)
            spool.remove_delta(job.job_id)
            reason, detail = "spool_write_failed", "The request could not be written into the maintenance spool."
        else:
            return
    else:
        from maintenance.tasks import run_job

        try:
            run_job.apply_async(args=[job.pk], soft_time_limit=operation.soft_time_limit)
        except Exception:
            logger.exception("Job %s could not be dispatched to a worker", job.job_id)
            reason, detail = (
                "dispatch_failed",
                "The job could not be handed to a worker; the task queue is unreachable.",
            )
        else:
            return
    if job.mark_finished(state=MaintenanceJob.State.FAILED, reason=reason, expect=["requested"]):
        _log_state(job)
    raise HttpError(503, f"{detail} The job was marked failed.")


@api.post("/jobs", response={202: JobOut, 409: ConflictOut})
def create_job(request, payload: JobCreateIn):
    """Request an operation.

    The registry decides what the key means; the request supplies only its
    typed arguments and, when the operation asks for it, a step-up
    confirmation. A host-tier request answers 409 while any job is in flight;
    a celery-tier request while another celery-tier job is, or while a
    host-tier job is doing anything but awaiting verification. Any request
    answers 409 while the maintenance flag is up. ``platform.configure`` is
    requested through ``POST /configuration``, which carries the values, and
    answers 400 here. A ``platform.rollback`` that restores the database
    answers 409 with ``reason: erasures_since_snapshot`` while accounts were
    erased after its snapshot, until the body carries ``acknowledge_erasures``,
    and takes a second superuser: while another active one exists the job waits
    in ``awaiting_approval`` for ``POST /jobs/{job_id}/approve``.
    Step-up comes last, after every check that could refuse, so a refused
    request spends no one-time code.

    The row is committed first and the executor engaged afterwards — a Celery
    dispatch for the celery tier, a request file in the spool for the host
    tier — so an executor never sees a job the database does not have, and a
    hand-off that fails marks the row failed rather than leaving it in flight.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    _refuse_while_locked()
    spool.sync()
    operation = get_operation(payload.operation)
    if operation is None:
        raise HttpError(400, "Unknown operation.")
    _require_host_tier(operation)
    if operation.key == CONFIGURE_OPERATION:
        raise HttpError(400, "A configuration change is requested through the configuration endpoint.")
    try:
        args = operation.args_schema(**(payload.args or {}))
    except ValidationError as exc:
        errors = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}" for e in exc.errors())
        raise HttpError(400, f"Invalid arguments: {errors}") from None

    package = None
    sole_superuser = False
    needs_approval = False
    target_version = ""
    request_args = args.model_dump(exclude_none=True)
    conflict = None
    if operation.executor == HOST:
        sha256 = getattr(args, "package_sha256", None)
        if sha256:
            package = MaintenancePackage.objects.filter(sha256=sha256, state__in=_NAMEABLE_STATES).first()
            if package is None:
                raise HttpError(400, "No uploaded package has that hash, or it has not been verified.")
            if not _package_applicable(package):
                raise HttpError(400, f"Package {package.version} is not newer than the installed {__version__}.")
            unattributed = package.uploaded_by_id is None
            if (unattributed or package.uploaded_by_id == user.pk) and _second_superuser_rule():
                if _held_from(user) is not None:
                    _deny(request, "maintenance.second_superuser", user)
                    if unattributed:
                        raise HttpError(
                            403,
                            "No uploader is recorded for this package, and this deployment has a second superuser "
                            "apply what another uploaded. Remove the package and upload it again through the Maintenance tab.",
                        )
                    raise HttpError(
                        403,
                        "You uploaded this package, and this deployment has another superuser apply an update. "
                        "Ask another superuser to apply it.",
                    )
                # Nobody else could have: recorded, so the trail shows which updates one person carried alone.
                sole_superuser = True
            target_version = package.version
        snapshot = getattr(args, "snapshot", None)
        if snapshot:
            # The agent is the authority on what the host holds; its heartbeat
            # is checked here so a mistyped name answers now, not a tick later.
            agent = spool.agent_summary()
            known = {row["name"]: row for row in agent["snapshots"]}
            if agent["installed"] and snapshot not in known:
                raise HttpError(400, "The host agent reports no snapshot by that name.")
            target_version = (known.get(snapshot) or {}).get("version") or ""
            if operation.key == RESTORE_OPERATION and request_args.get("restore_database", True):
                # The database holds the audit trail, so restoring an older one is how a superuser would remove
                # the record of what they did since. Not subject to REMOTE_UPDATE_SECOND_SUPERUSER.
                needs_approval = _other_superuser_exists(user)
                sole_superuser = not needs_approval
                conflict = _erasure_conflict(_snapshot_taken_at(snapshot), acknowledged=payload.acknowledge_erasures)
        # The agent reads the window from the request, and a request that
        # leaves it out means the deployment's default, not the agent's.
        if "verify_window_minutes" in type(args).model_fields and request_args.get("verify_window_minutes") is None:
            request_args["verify_window_minutes"] = int(getattr(settings, "REMOTE_UPDATE_VERIFY_WINDOW_MINUTES", 30))
    _refuse_while_blocked(operation)
    waiting = MaintenanceJob.objects.filter(state=MaintenanceJob.State.AWAITING_APPROVAL)
    if needs_approval and waiting.exists():
        raise HttpError(
            409, "A rollback already waits for a second superuser; it has to be approved or cancelled first."
        )
    if conflict is not None:
        return 409, conflict
    if operation.requires_step_up:
        confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)

    def _hold_package():
        # Held until the commit, so a removal of the same package waits and
        # then sees this job in flight, or wins first and this request sees
        # the package gone.
        if package is not None:
            locked = MaintenancePackage.objects.select_for_update().filter(pk=package.pk).first()
            if locked is None or locked.state not in _NAMEABLE_STATES:
                raise HttpError(409, "The package was removed while the request was being made.")

    job = _commit_job(
        request,
        user,
        operation,
        request_args=request_args,
        package=package,
        target_version=target_version,
        before_save=_hold_package,
        sole_superuser=sole_superuser,
        needs_approval=needs_approval,
    )
    return 202, _serialize_job(job, for_superuser=True)


def _refuse_while_blocked(operation) -> None:
    """409 while a job in flight keeps one of ``operation``'s tier from starting, or the spool cannot take a request."""
    if MaintenanceJob.blocking_job(operation.executor) is not None:
        raise HttpError(409, "Another maintenance job is in flight.")
    if operation.executor == HOST and not spool.is_writable():
        raise HttpError(409, "The maintenance spool is not writable by the platform; an operator needs to fix it.")


def _require_writable_spool() -> None:
    """503 before the caller's one-time code is spent on a marker that cannot be written."""
    if not spool.is_writable():
        raise HttpError(503, "The maintenance spool is not writable by the platform; an operator needs to fix it.")


def _commit_job(
    request,
    user,
    operation,
    *,
    request_args: dict,
    package=None,
    target_version="",
    delta=None,
    before_save=None,
    sole_superuser=False,
    needs_approval=False,
):
    """Commit the job row, record the request and engage the executor; returns the row as the executor left it.

    The one place a job comes into being, for both request endpoints. The
    caller has made every check that can refuse, the step-up last;
    ``before_save`` runs inside the transaction for a check that has to hold
    until the commit. ``sole_superuser`` marks an operation that takes two
    superusers and was carried by one because no other exists, in the audit row
    and the security event. ``needs_approval`` leaves the job waiting for the
    second superuser, with every superuser notified and no executor engaged.
    """
    from maintenance.notify import dispatch_notice

    state = MaintenanceJob.State.AWAITING_APPROVAL if needs_approval else MaintenanceJob.State.REQUESTED
    job = MaintenanceJob(
        operation=operation.key,
        executor=operation.executor,
        requested_by=user,
        package=package,
        args=request_args,
        target_version=target_version,
        state=state,
        in_flight=not needs_approval,
        last_notified_state=state if needs_approval else "",
    )
    try:
        with transaction.atomic():
            if before_save is not None:
                before_save()
            job.save()
            # The row carries the operation, executor and target version; only
            # the cross-model reference is worth repeating.
            metadata = {}
            if package is not None:
                metadata["package_sha256"] = package.sha256
            if sole_superuser:
                metadata["sole_superuser"] = True
            log_activity(verb="maintenance.job.create", target=job, metadata=metadata or None)
            if needs_approval:
                dispatch_notice(job, state)
    except IntegrityError:
        if needs_approval:
            raise HttpError(409, "A rollback already waits for a second superuser.") from None
        raise HttpError(409, "Another maintenance job is in flight.") from None
    log_security_event(
        "maintenance.job_requested",
        ip=get_client_ip(request),
        actor_id=user.pk,
        job_id=str(job.job_id),
        operation=job.operation,
        executor=job.executor,
        **({"sole_superuser": True} if sole_superuser else {}),
        **({"awaiting_approval": True} if needs_approval else {}),
    )
    if needs_approval:
        return job
    _engage(job, operation, delta=delta)
    job.refresh_from_db()
    return job


@api.post("/jobs/{job_id}/approve", response={200: JobOut, 409: ConflictOut})
def approve_job(request, job_id: str, payload: ConfirmIn):
    """Approve another superuser's request, which hands it to the executor.

    Every check of the request is made again, because the approval may come a
    day later: the snapshot is still there, nothing is in flight, and the
    accounts erased since the snapshot are acknowledged by the approver too. An
    update, a restore or a configuration change requested in the meantime makes
    the request stale, since its requester did not know of it. So does a
    requester who is no longer an active superuser.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    _refuse_while_locked()
    spool.sync()
    job = _get_job(job_id)
    waiting = MaintenanceJob.State.AWAITING_APPROVAL
    if job.state != waiting:
        raise HttpError(409, f"A job in state {job.state!r} is not awaiting approval.")
    if job.requested_by_id == user.pk:
        _deny(request, "maintenance.second_superuser", user)
        raise HttpError(403, "You requested this rollback. Ask another superuser to approve it.")
    if timezone.now() >= job.approval_deadline:
        raise HttpError(409, "The request has lapsed; it has to be made again.")
    requester = job.requested_by
    if requester is None or not (requester.is_active and requester.is_superuser):
        raise HttpError(409, "The account that made the request is no longer an active superuser. Cancel the request.")
    operation = get_operation(job.operation)
    if operation is None:
        raise HttpError(409, "The operation is no longer available. Cancel the request.")
    _require_host_tier(operation)
    later = MaintenanceJob.objects.filter(
        # A late rollback of an older update makes no job of its own.
        Q(created_at__gt=job.created_at) | Q(rollback_requested_at__gt=job.created_at),
        operation__in=[UPDATE_OPERATION, RESTORE_OPERATION, CONFIGURE_OPERATION],
    ).exclude(state=MaintenanceJob.State.CANCELLED)
    if later.exists():
        raise HttpError(409, "The deployment has changed since the request was made. Cancel it and request it again.")
    snapshot = job.args.get("snapshot")
    agent = spool.agent_summary()
    if agent["installed"] and snapshot not in {row["name"] for row in agent["snapshots"]}:
        raise HttpError(409, "The host no longer holds the snapshot. Cancel the request.")
    _refuse_while_blocked(operation)
    taken_at = _snapshot_taken_at(snapshot)
    conflict = _erasure_conflict(taken_at, acknowledged=payload.acknowledge_erasures)
    if conflict is not None:
        return 409, conflict
    confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)
    try:
        with transaction.atomic():
            approved = job.transition(
                expect=[waiting],
                actor=user,
                state=MaintenanceJob.State.REQUESTED,
                approved_by=user,
                approved_at=timezone.now(),
            )
            if approved:
                log_activity(
                    verb="maintenance.job.approve",
                    target=job,
                    metadata={"erasures_acknowledged": erasures.erasures_since(taken_at)},
                )
    except IntegrityError:
        raise HttpError(409, "Another maintenance job is in flight.") from None
    if not approved:
        raise HttpError(409, "The job changed state while approving it.")
    # In the security log because the restore replaces the activity row above.
    log_security_event(
        "maintenance.job_approved",
        ip=get_client_ip(request),
        actor_id=user.pk,
        job_id=str(job.job_id),
        operation=job.operation,
        requested_by_id=job.requested_by_id,
    )
    _engage(job, operation)
    job.refresh_from_db()
    return 200, _serialize_job(job, for_superuser=True)


@api.post("/jobs/{job_id}/cancel", response=JobOut)
def cancel_job(request, job_id: str):
    """Withdraw a request the executor has not yet picked up.

    A request that awaits approval may be cancelled by any superuser, which is
    also how the second one declines it; every superuser was asked, so every
    one is told.

    A celery-tier job past ``requested`` is already running and cannot be
    stopped from here. A host-tier request is withdrawn by unlinking its file,
    which the agent claims by renaming: the unlink succeeding is what makes the
    cancel win, and the row turns ``cancelled`` only then. A request the agent
    has claimed answers 409.
    """
    from maintenance.notify import dispatch_notice

    _gate_enabled(request)
    user = _require_superuser(request)
    spool.sync()
    job = _get_job(job_id)
    before = job.state
    if before not in (MaintenanceJob.State.REQUESTED, MaintenanceJob.State.AWAITING_APPROVAL):
        raise HttpError(409, f"A job in state {before!r} cannot be cancelled.")
    handed_over = before == MaintenanceJob.State.REQUESTED
    if handed_over and job.executor == MaintenanceJob.Executor.HOST and not spool.remove_request(job):
        raise HttpError(409, "The host agent has already picked this request up.")
    # The agent never saw the request, so it will not remove the values either.
    spool.remove_delta(job.job_id)
    cancelled = MaintenanceJob.State.CANCELLED
    notified = {} if handed_over else {"last_notified_state": cancelled}
    if not job.mark_finished(state=cancelled, actor=user, expect=[before], **notified):
        raise HttpError(409, "The job changed state while cancelling.")
    log_activity(verb="maintenance.job.cancel", target=job)
    if not handed_over:
        _log_state(job)
        dispatch_notice(job, cancelled)
    return _serialize_job(job, for_superuser=True)


def _withdraw_stamp(job, user, field: str) -> None:
    """Undo a verify or rollback stamp whose marker could not be written, so the request can be repeated."""
    job.transition(expect=[job.state], actor=user, **{field: None})


@api.post("/jobs/{job_id}/verify", response=JobOut)
def verify_job(request, job_id: str, payload: ConfirmIn):
    """Confirm an update or a configuration change: the agent marks it succeeded, and lifts the lock of an update.

    Once per job, before the window closes, and not after a rollback was asked
    for: the stamp is set only while both it and the rollback stamp are null.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    spool.sync()
    job = _get_job(job_id)
    if job.operation not in WINDOW_OPERATIONS:
        raise HttpError(409, "Only an update or a configuration change has a verification window.")
    noun = _window_noun(job)
    if job.state != MaintenanceJob.State.AWAITING_VERIFICATION:
        raise HttpError(409, f"A job in state {job.state!r} is not awaiting verification.")
    if job.verify_deadline is not None and timezone.now() >= job.verify_deadline:
        raise HttpError(409, f"The verification window has closed; the {noun} is being rolled back.")
    if job.verify_requested_at is not None:
        raise HttpError(409, f"This {noun} has already been confirmed.")
    if job.rollback_requested_at is not None:
        raise HttpError(409, f"A rollback of this {noun} has already been asked for.")
    _require_writable_spool()
    confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)
    now = timezone.now()
    if not job.transition(
        expect=["awaiting_verification"],
        actor=user,
        unset=("verify_requested_at", "rollback_requested_at"),
        verify_requested_at=now,
    ):
        raise HttpError(409, "The job changed while confirming.")
    try:
        spool.write_marker(job, spool.MARKER_VERIFY, by_user_id=user.pk)
    except OSError:
        _withdraw_stamp(job, user, "verify_requested_at")
        raise HttpError(503, "The confirmation could not be written into the maintenance spool.") from None
    log_activity(verb="maintenance.job.verify", target=job)
    return _serialize_job(job, for_superuser=True)


def _window_noun(job) -> str:
    """What a job with a verification window is called in a message."""
    return "update" if job.operation == UPDATE_OPERATION else "change"


def _rollback_restores_database(job) -> bool:
    """Whether rolling ``job`` back restores the database.

    An update's does unless it applied no migration, which lets the agent keep
    it. A configuration change's never does: its rollback restores ``.env``.
    """
    return job.operation == UPDATE_OPERATION and job.migrations_applied is not False


@api.post("/jobs/{job_id}/rollback", response={200: JobOut, 409: ConflictOut})
def rollback_job(request, job_id: str, payload: ConfirmIn):
    """Ask the agent to roll an update or a configuration change back.

    Allowed while the job awaits verification, and for an update after it
    succeeded for as long as its pre-update snapshot exists, nothing is in
    flight and no later update, restore or configuration change has succeeded:
    rolling back an older update would put its snapshot over everything since.
    The agent makes the same checks. After the update was confirmed, a rollback
    that restores the database is a restore like any other and takes two
    superusers, so while another active one exists it answers 409 and names the
    snapshot to request. Once per job, and not after the job was
    confirmed while it awaited verification. A confirmed configuration change
    has no rollback; the settings are changed back with another change.

    Everything written since the update's snapshot is lost from the database,
    which the UI says before the click and the notification repeats; accounts
    erased since then come back until the re-erasure that follows the rollback,
    so while there are any the request answers 409 with ``reason:
    erasures_since_snapshot`` until the body carries ``acknowledge_erasures``.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    spool.sync()
    job = _get_job(job_id)
    if job.operation not in WINDOW_OPERATIONS:
        raise HttpError(
            409,
            "Only an update or a configuration change can be rolled back here; a snapshot is restored with the "
            "roll-back operation.",
        )
    noun = _window_noun(job)
    allowed = [MaintenanceJob.State.AWAITING_VERIFICATION]
    if job.operation == UPDATE_OPERATION:
        allowed.append(MaintenanceJob.State.SUCCEEDED)
    if job.state not in allowed:
        raise HttpError(409, f"A job in state {job.state!r} cannot be rolled back.")
    if job.rollback_requested_at is not None:
        raise HttpError(409, f"A rollback of this {noun} has already been asked for.")
    unset = ["rollback_requested_at"]
    if job.state == MaintenanceJob.State.AWAITING_VERIFICATION:
        if job.verify_requested_at is not None:
            raise HttpError(409, f"This {noun} has already been confirmed.")
        unset.append("verify_requested_at")
    else:
        if not job.snapshot:
            raise HttpError(409, "This job left no snapshot to roll back to.")
        if MaintenanceJob.objects.filter(in_flight=True).exists():
            raise HttpError(409, "Another maintenance job is in flight.")
        later = MaintenanceJob.objects.filter(
            operation__in=[UPDATE_OPERATION, RESTORE_OPERATION, CONFIGURE_OPERATION],
            state=MaintenanceJob.State.SUCCEEDED,
            created_at__gt=job.created_at,
        )
        if later.exists():
            raise HttpError(
                409,
                "A later update, restore or configuration change has succeeded; only the newest update can be "
                "rolled back.",
            )
    restores_database = _rollback_restores_database(job)
    late = job.state != MaintenanceJob.State.AWAITING_VERIFICATION
    if late and restores_database and _other_superuser_exists(user):
        raise HttpError(
            409,
            "The update was confirmed, so restoring the database from before it takes a second superuser. Request "
            f"the roll-back to snapshot {job.snapshot} on the Maintenance page, for another superuser to approve.",
        )
    sole_superuser = late and restores_database
    erasures_undone = 0
    if restores_database:
        taken_at = _snapshot_taken_at(job.snapshot) or job.started_at or job.created_at
        conflict = _erasure_conflict(taken_at, acknowledged=payload.acknowledge_erasures)
        if conflict is not None:
            return 409, conflict
        erasures_undone = erasures.erasures_since(taken_at)
    _require_writable_spool()
    confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)
    now = timezone.now()
    if not job.transition(expect=[job.state], actor=user, unset=unset, rollback_requested_at=now):
        raise HttpError(409, "The job changed while requesting the rollback.")
    try:
        spool.write_marker(job, spool.MARKER_ROLLBACK, by_user_id=user.pk)
    except OSError:
        _withdraw_stamp(job, user, "rollback_requested_at")
        raise HttpError(503, "The rollback request could not be written into the maintenance spool.") from None
    # Whether the database goes back, and how many erasures the superuser
    # acknowledged it would undo until the re-erasure: neither is recoverable
    # from the row once the rollback has settled.
    log_activity(
        verb="maintenance.job.rollback",
        target=job,
        metadata={
            "restores_database": restores_database,
            "erasures_acknowledged": erasures_undone,
            **({"sole_superuser": True} if sole_superuser else {}),
        },
    )
    log_security_event(
        "maintenance.rollback_requested",
        ip=get_client_ip(request),
        actor_id=user.pk,
        job_id=str(job.job_id),
        reason=job.state,
        **({"sole_superuser": True} if sole_superuser else {}),
    )
    return 200, _serialize_job(job, for_superuser=True)


@api.post("/jobs/{job_id}/abandon", response=JobOut)
def abandon_job(request, job_id: str, payload: ConfirmIn):
    """Fail a job in flight whose executor is gone, as ``abandoned``, to free the one-in-flight slot.

    A celery-tier job may be abandoned at any time: the worker that ran it may
    have died without a trace, and the reaper otherwise waits out the time
    limit. A host-tier job only while the agent's heartbeat is stale or absent —
    a running agent reports its own outcome, and abandoning under it would let
    a second job start beside one that is still changing the host. An
    unclaimed request file is withdrawn; a status the agent publishes later
    may still record the outcome, but never puts the job back in flight.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    spool.sync()
    job = _get_job(job_id)
    if not job.in_flight:
        raise HttpError(409, f"A job in state {job.state!r} is not in flight.")
    if job.executor == MaintenanceJob.Executor.HOST:
        agent = spool.agent_summary()
        if agent["installed"] and not agent["stale"]:
            raise HttpError(409, "The host agent is running and will report this job's outcome itself.")
    confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)
    before = job.state
    from maintenance.notify import dispatch_notice, needs_notice

    announce = needs_notice(job, MaintenanceJob.State.FAILED)
    if not job.mark_finished(
        state=MaintenanceJob.State.FAILED,
        reason="abandoned",
        actor=user,
        expect=[before],
        last_notified_state=MaintenanceJob.State.FAILED if announce else job.last_notified_state,
    ):
        raise HttpError(409, "The job changed state while abandoning it.")
    if job.executor == MaintenanceJob.Executor.HOST:
        spool.remove_request(job)
        spool.remove_delta(job.job_id)
    if announce:
        dispatch_notice(job, MaintenanceJob.State.FAILED)
    log_activity(verb="maintenance.job.abandon", target=job)
    log_security_event(
        "maintenance.job_abandoned",
        ip=get_client_ip(request),
        actor_id=user.pk,
        job_id=str(job.job_id),
        operation=job.operation,
        executor=job.executor,
        state_before=before,
    )
    return _serialize_job(job, for_superuser=True)


# ── Packages ─────────────────────────────────────────────────────────────────


@api.get("/packages", response=list[PackageOut])
def list_packages(request):
    """The uploaded packages, newest first, pruned ones included so the history reads whole."""
    _gate_enabled(request)
    user = _require_staff(request)
    _sync_for_read()
    packages = MaintenancePackage.objects.select_related("uploaded_by")[:JOB_LIST_LIMIT]
    log_activity(verb="maintenance.package.list")
    held_from = _held_from(user)
    return [_serialize_package(package, held_from=held_from) for package in packages]


def _reject_package(request, user, exc: packaging.PackageRejected, *, declared_version: str = ""):
    log_security_event(
        "maintenance.package_rejected",
        ip=get_client_ip(request),
        actor_id=user.pk,
        reason=exc.reason,
        version=declared_version or None,
    )
    return exc.status, {"detail": exc.message, "reason": exc.reason}


@api.post("/packages", response={201: PackageOut, 400: RejectionOut, 409: RejectionOut, 413: RejectionOut})
def upload_package(request):
    """Upload a release: the tarball, its manifest and the signature over the manifest, as three parts.

    The parts are read from ``request.FILES`` only after the gate, the role,
    the host-tier flag and the lock have been checked: a ``File`` parameter
    would have the multipart body parsed, and spooled to disk, before any of
    them ran. The signature is checked against
    ``REMOTE_UPDATE_RELEASE_KEY_PATH``, or the successor key a release announced
    beside it, and the manifest against what this deployment is — newer than
    the installed version, the same project, carrying every enabled plugin, within every
    installed pin — before the tarball is copied into the spool and hashed
    against the manifest. A refusal names its reason, leaves nothing in the
    packages directory and is written to the security log. The host agent
    repeats the checks on its own copy before anything runs; this is the
    immediate answer, not the boundary.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    if not _host_tier_enabled():
        raise HttpError(403, "Remote updates are disabled on this deployment (REMOTE_UPDATE_ENABLED).")
    _refuse_while_locked()
    parts = {name: request.FILES.get(name) for name in ("package", "manifest", "signature")}
    missing = sorted(name for name, part in parts.items() if part is None)
    if missing:
        raise HttpError(422, f"Missing multipart part(s): {', '.join(missing)}.")
    package, manifest, signature = parts["package"], parts["manifest"], parts["signature"]
    spool.sync()
    declared = ""
    try:
        if manifest.size > packaging.MANIFEST_LIMIT or signature.size > packaging.SIGNATURE_LIMIT:
            raise packaging.PackageRejected(
                "manifest", "The manifest or the signature is far larger than either can be."
            )
        manifest_bytes = manifest.read()
        signature_bytes = signature.read()
        keys = packaging.load_release_keys()
        if not keys:
            raise packaging.PackageRejected(
                "key_missing",
                "This deployment has no release key to verify packages against (REMOTE_UPDATE_RELEASE_KEY_PATH).",
                status=409,
            )
        key = packaging.verify_signature(manifest_bytes, signature_bytes, keys)
        parsed = packaging.read_manifest(manifest_bytes)
        declared = parsed.version
        packaging.check_manifest(parsed)
        with transaction.atomic():
            row = packaging.store(
                package, manifest_bytes, signature_bytes, parsed, uploaded_by=user, key_id=packaging.key_id(key)
            )
            # The target row carries the hash and the version; nothing to repeat.
            log_activity(verb="maintenance.package.create", target=row)
            pruned = packaging.prune()
    except packaging.PackageRejected as exc:
        return _reject_package(request, user, exc, declared_version=declared)
    log_security_event(
        "maintenance.package_uploaded",
        ip=get_client_ip(request),
        actor_id=user.pk,
        sha256=row.sha256,
        version=row.version,
        pruned=len(pruned),
    )
    return 201, _serialize_package(row, held_from=_held_from(user))


@api.delete("/packages/{sha256}", response=PackageOut)
def delete_package(request, sha256: str):
    """Remove an uploaded package's files. The row stays as ``pruned``, since jobs refer to it.

    The row is locked for the check and the removal, the same lock a job
    request naming the package takes, so a removal cannot slip between that
    request's check and its commit.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    _refuse_while_locked()
    spool.sync()
    package = _get_package(sha256)
    with transaction.atomic():
        package = MaintenancePackage.objects.select_for_update().get(pk=package.pk)
        if MaintenanceJob.objects.filter(in_flight=True, package=package).exists():
            raise HttpError(409, "A job in flight refers to this package.")
        if package.state == MaintenancePackage.State.PRUNED:
            raise HttpError(409, "This package has already been removed.")
        try:
            packaging.remove_files(package.sha256)
        except OSError as exc:
            raise HttpError(409, f"The package files could not be removed: {exc.strerror or exc}") from None
        package.state = MaintenancePackage.State.PRUNED
        package.save(update_fields=["state"])
        log_activity(verb="maintenance.package.delete", target=package)
    log_security_event(
        "maintenance.package_removed",
        ip=get_client_ip(request),
        actor_id=user.pk,
        sha256=package.sha256,
        version=package.version,
    )
    return _serialize_package(package, held_from=_held_from(user))


# ── Configuration ────────────────────────────────────────────────────────────


def _configuration_unavailable(agent: dict) -> str | None:
    """Why a configuration change cannot be requested now, as a token the tab words, or ``None``."""
    if not _host_tier_enabled():
        return "host_tier_off"
    if not agent["installed"]:
        return "agent_missing"
    if CONFIGURE_OPERATION not in agent["capabilities"]:
        return "agent_unable"
    return None


def _serialize_setting(setting, report: dict) -> dict:
    """One setting with the agent's report of the file and this process's own environment beside it."""
    row = report["keys"].get(setting.key)
    running = os.environ.get(setting.key)
    known = report["present"] and report["readable"] is not False
    if not known:
        # A report that could not read the file says "unset" of every setting.
        row = None
    file_set = row["set"] if row is not None else None
    file_value = row["value"] if row is not None and row["set"] and not setting.secret else None
    if row is None:
        differs = None
    elif setting.secret or row["secret"]:
        differs = row["set"] != (running is not None)
    else:
        differs = (row["value"] if row["set"] else None) != running
    return {
        "key": setting.key,
        "group": setting.group,
        "label": setting.label,
        "description": setting.description,
        "kind": setting.kind,
        "secret": setting.secret,
        "minimum": setting.minimum,
        "maximum": setting.maximum,
        "choices": list(setting.choices),
        "require": list(setting.require),
        "on_agent": (setting.key in report["keys"]) if report["present"] else None,
        "file_set": file_set,
        "file_value": file_value,
        "duplicated": bool(row and row["duplicated"]),
        "running_set": running is not None,
        "running_value": None if setting.secret else running,
        "differs": differs,
    }


@api.get("/configuration", response=ConfigurationOut)
def get_configuration(request):
    """The registered settings, with what ``.env`` holds for each and what this process was started with.

    The file's side is the host agent's report, since no container can read
    ``.env``; the running side is this process's environment. The two differ
    after an edit from a shell that was not followed by a restart, which the
    tab shows. No value of a secret setting is served, from either side.
    """
    _gate_enabled(request)
    _require_staff(request)
    agent = spool.agent_summary()
    report = spool.configuration_report()
    reason = _configuration_unavailable(agent)
    log_activity(verb="maintenance.configuration.read")
    return {
        "available": reason is None,
        "unavailable_reason": reason,
        "list_version": report["list_version"],
        "file_readable": report["readable"],
        "reported_at": report["updated_at"],
        "settings": [_serialize_setting(setting, report) for setting in configuration.registered_settings()],
    }


def _checked_change(payload: ConfigurationIn) -> tuple[dict[str, str], list[str]]:
    """The values to set and the settings to clear, or a 400 that names the setting and never the value."""
    to_set = dict(payload.set or {})
    to_clear = list(dict.fromkeys(payload.clear or []))
    names = list(to_set) + to_clear
    if not names:
        raise HttpError(400, "The change names no setting.")
    if len(names) > CONFIGURATION_CHANGE_LIMIT:
        raise HttpError(400, f"A change names at most {CONFIGURATION_CHANGE_LIMIT} settings.")
    for name in names:
        if not _SETTING_NAME_RE.match(name):
            raise HttpError(400, "The change names something that is not a setting.")
        if configuration.get_setting(name) is None:
            raise HttpError(400, f"{name} is not a setting that can be changed here.")
    both = sorted(set(to_set) & set(to_clear))
    if both:
        raise HttpError(400, f"{both[0]} is both set and cleared.")
    for name, value in to_set.items():
        problem = configuration.value_problem(configuration.get_setting(name), value)
        if problem:
            raise HttpError(400, f"{name}: {problem}.")
    return to_set, to_clear


def _refuse_what_the_agent_would(names: list[str]) -> None:
    """400 for a setting the agent's report says it would refuse, so the answer arrives now and not a tick later.

    The agent decides on its own list whatever is checked here; without a
    report there is nothing to check against and the request goes through.
    """
    report = spool.configuration_report()
    if not report["present"]:
        return
    for name in names:
        row = report["keys"].get(name)
        if row is None:
            raise HttpError(
                400, f"The host agent's list does not carry {name} yet; it arrives with the next update of the agent."
            )
        if row["duplicated"]:
            raise HttpError(
                400, f"{name} stands in .env more than once; the extra lines have to be removed from a shell first."
            )


@api.post("/configuration", response={202: JobOut})
def request_configuration(request, payload: ConfigurationIn):
    """Request a change of settings: a ``platform.configure`` job with a verification window.

    ``set`` maps a setting to its new value and ``clear`` names settings whose
    line is removed. Every setting must be registered, every value must pass
    its kind, and neither may be something the host agent's report says it
    would refuse; a refusal answers 400 naming the setting and never the value.
    The values are written to a file beside the request in the spool, which the
    agent removes when the job ends, and the job's ``args`` carry the setting
    names and that file's digest: no value reaches the row, the Activity trail,
    the security log or a response. 409 while a job is in flight, while the
    maintenance flag is up and while the spool is not writable; 403 while the
    host tier is off. The step-up is checked last.
    """
    _gate_enabled(request)
    user = _require_superuser(request)
    _refuse_while_locked()
    spool.sync()
    operation = get_operation(CONFIGURE_OPERATION)
    _require_host_tier(operation)
    to_set, to_clear = _checked_change(payload)
    names = sorted([*to_set, *to_clear])
    _refuse_what_the_agent_would(names)
    window = payload.verify_window_minutes
    if window is None:
        window = int(getattr(settings, "REMOTE_UPDATE_VERIFY_WINDOW_MINUTES", 30))
    document = configuration.delta_document(to_set, to_clear)
    try:
        args = operation.args_schema(
            keys=names, delta_sha256=configuration.delta_digest(document), verify_window_minutes=window
        )
    except ValidationError as exc:
        errors = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}" for e in exc.errors())
        raise HttpError(400, f"Invalid arguments: {errors}") from None
    _refuse_while_blocked(operation)
    confirm_step_up(request, user, password=payload.password, totp_code=payload.totp_code)
    job = _commit_job(request, user, operation, request_args=args.model_dump(), delta=document)
    return 202, _serialize_job(job, for_superuser=True)
