"""Telling every superuser when a job reaches a state that needs them.

Push through the notifications app, mail through Django's backend when the
deployment configured one, one message per recipient. Each state notifies once:
the caller decides with :func:`needs_notice`, persists ``last_notified_state``
in the same write as the state itself, and only then :func:`dispatch_notice`
queues the sending for after the commit. A restore that rolls the row back also
rolls the bookkeeping back and the state is announced again, which is the right
direction; a write that fails announces nothing.
"""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model

logger = logging.getLogger(__name__)

# States a superuser should hear about. The transient ones (accepted, running)
# are visible on the page and would only add noise to a phone. ``cancelled`` is
# announced only for a request that had asked every superuser to approve it, by
# the two callers that end one.
ATTENTION_STATES = frozenset(
    {
        "awaiting_approval",
        "awaiting_verification",
        "succeeded",
        "failed",
        "rolling_back",
        "rolled_back",
        "rollback_failed",
    }
)

_CONSOLE_BACKEND = "django.core.mail.backends.console.EmailBackend"


def mail_configured() -> bool:
    """Whether outgoing mail goes somewhere other than the container log."""
    return getattr(settings, "EMAIL_BACKEND", _CONSOLE_BACKEND) != _CONSOLE_BACKEND


def _configure_message(job, state: str) -> tuple[str, str] | None:
    """The notice for a configuration change, whose rollback restores settings and no release."""
    reason = job.reason or "requested"
    match state:
        case "awaiting_verification":
            return (
                "Changed settings need your confirmation",
                (
                    "The platform is running with the changed settings. Confirm them in the Maintenance tab before "
                    "the window closes, or the previous settings are restored."
                ),
            )
        case "rolling_back":
            return "Restoring the previous settings", f"The changed settings are being taken back ({reason})."
        case "rolled_back":
            return "Previous settings restored", "The change was rolled back and the previous settings are in force."
        case "rollback_failed":
            return (
                "Restoring the settings failed",
                "The previous settings could not be restored. The deployment needs an operator with shell access.",
            )
    return None


def _message(job, state: str) -> tuple[str, str]:
    label = job.operation
    version = f" to {job.target_version}" if job.target_version else ""
    if job.operation == "platform.configure":
        message = _configure_message(job, state)
        if message is not None:
            return message
    match state:
        case "awaiting_approval":
            return (
                "A database rollback needs a second superuser",
                (
                    "A superuser asked for the platform to be restored from a snapshot, its database included. "
                    "Everything written since the snapshot would be lost, the audit trail included. Another superuser "
                    "approves or cancels the request in the Maintenance tab; it lapses after 24 hours."
                ),
            )
        case "cancelled":
            ending = (
                "lapsed because no other superuser approved it within 24 hours"
                if job.reason == "approval_expired"
                else "was cancelled before it was approved"
            )
            return "Database rollback not approved", f"The request to restore a snapshot {ending}. Nothing was changed."
        case "awaiting_verification":
            return (
                f"Update{version} needs your confirmation",
                (
                    f"The platform update{version} is running. Confirm it in the Maintenance tab before the window "
                    "closes, or it is rolled back."
                ),
            )
        case "succeeded" if job.reason == "refused_code_only":
            return (
                "Rollback refused",
                (
                    f"The update{version} stays in place: rolling it back would have restored the database, which "
                    "takes a second superuser. Request a roll-back to its snapshot in the Maintenance tab instead."
                ),
            )
        case "succeeded":
            return f"{label} succeeded", f"The maintenance job {label} finished successfully."
        case "failed":
            return f"{label} failed", f"The maintenance job {label} failed ({job.reason or 'no reason given'})."
        case "rolling_back":
            return f"Rolling back{version}", f"The update{version} is being rolled back ({job.reason or 'requested'})."
        case "rolled_back":
            return "Rollback complete", f"The update{version} was rolled back and the previous release is serving."
        case "rollback_failed":
            return (
                "Rollback failed",
                f"The rollback of the update{version} failed. The deployment needs an operator with shell access.",
            )
    return f"{label}: {state}", f"The maintenance job {label} is now {state}."


def needs_notice(job, state: str | None = None) -> bool:
    """Whether entering ``state`` (``job.state`` when omitted) is worth announcing and not yet announced."""
    state = state or job.state
    return state in ATTENTION_STATES and job.last_notified_state != state


def dispatch_notice(job, state: str) -> None:
    """Send the notice for ``state`` from a worker once the current transaction commits.

    The caller has already saved ``last_notified_state = state`` with the state
    itself, so a notice goes out only for a state that was actually recorded:
    a save that fails rolls the transaction back and discards the callback,
    and the next attempt decides afresh. Sending from a task keeps a slow relay
    out of the caller, which for the spool sync holds a five-second lock.
    """
    from django.db import transaction

    job_pk = job.pk

    def _dispatch():
        try:
            from maintenance.tasks import send_job_notice

            send_job_notice.delay(job_pk, state)
        except Exception:
            logger.exception("Notice for maintenance job %s could not be dispatched", job.job_id)

    transaction.on_commit(_dispatch)


def send_notice(job, state: str) -> int:
    """Push and mail every active superuser about ``job`` entering ``state``; returns the recipients reached.

    One message per recipient, never one message addressed to all of them: a
    shared ``To`` line hands every superuser's address to every other, and one
    address the relay refuses fails the send for everyone. Delivery failures are
    logged, never raised: a job's state must not depend on a push service or a
    mail relay.
    """
    title, body = _message(job, state)
    data = {"type": "maintenance", "job_id": str(job.job_id)}
    return _deliver(title, body, data=data, context=f"maintenance.notify[{state}] job {job.job_id}")


def restore_report(result: dict) -> str:
    """What a restore's replay did (``closures.reapply_all``), in words; empty when there is nothing to say.

    Accounts are named by primary key, as in the audit trail: the text goes to a mail relay and a job's log.
    """
    from django.apps import apps

    erased, closed = result["erasures"], result["closures"]
    lines = []
    if erased["erased"]:
        lines.append(f"Accounts erased again: {erased['erased']}.")
    for label, count in sorted(closed["closed"].items()):
        lines.append(f"Revoked, trashed or deleted again, {apps.get_model(label)._meta.verbose_name}: {count}.")
    if closed["files"]:
        lines.append(f"Files of deleted items removed again: {closed['files']}.")
    failed = erased["failed"] + closed["failed"]
    if failed:
        lines.append(f"Could not be applied again: {failed}. See the log, then run manage.py reapply_closures.")
    if closed["credentials"]:
        accounts = ", ".join(str(pk) for pk in closed["credentials"])
        lines.append(
            "These accounts changed their password or second factor after the backup was taken, and the earlier one "
            f"works again: {accounts}. Have them change it once more, or deactivate them until they have."
        )
    if lines and not get_user_model().objects.filter(is_active=True, is_superuser=True).exists():
        lines.append("No active superuser is left. Promote one from a shell with manage.py superuser promote.")
    return "\n".join(lines)


def send_restore_report(result: dict) -> int:
    """Tell every active superuser what a restore undid and the replay put back; nothing when it undid nothing."""
    report = restore_report(result)
    if not report:
        return 0
    title = "The database was restored: check what came back"
    return _deliver(title, report, data={"type": "maintenance"}, context="maintenance.notify[restore]")


def _deliver(title: str, body: str, *, data: dict, context: str) -> int:
    """Push and mail *title* and *body* to every active superuser, one message each; returns the mails sent."""
    recipients = list(get_user_model().objects.filter(is_active=True, is_superuser=True))
    try:
        from notifications.tasks import send_push_to_user

        for user in recipients:
            send_push_to_user.delay(user.pk, title, body, data=data)
    except Exception:
        logger.exception("Push notification could not be dispatched (%s)", context)
    delivered = 0
    if mail_configured():
        from epicurrents.mail import send_mail

        for user in recipients:
            if not user.email:
                continue
            try:
                send_mail(
                    subject=title,
                    message=body,
                    from_email=None,
                    recipient_list=[user.email],
                    context=context,
                )
                delivered += 1
            except Exception:
                # Caught here rather than silenced in the backend: the shared
                # path has already logged what failed, hashed, and a job's state
                # must not depend on a mail relay. Silencing it inside the
                # backend would let an awaiting_verification notice go missing
                # with nothing recorded anywhere — the one message whose absence
                # decides an outcome, since an update nobody confirms is rolled
                # back when the window closes.
                logger.warning("Mail notification was not delivered (%s)", context)
    return delivered
