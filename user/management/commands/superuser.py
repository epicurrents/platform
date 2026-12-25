"""Management command: superuser — manage superuser accounts from a shell.

The account API makes or unmakes no superuser and changes no other superuser's
active flag, email or password (review finding 3b-03, ruled 2026-12-19): the
second-superuser rule on maintenance would otherwise be met by minting a second
superuser through a web session, or by taking over another one's account. This
command is where those changes are made, by whoever holds a shell on the host.

Actions::

    manage.py superuser list
    manage.py superuser promote <username>
    manage.py superuser demote <username>
    manage.py superuser deactivate <username>
    manage.py superuser activate <username>
    manage.py superuser set-email <username> <address>
    manage.py superuser set-password <username>
    manage.py superuser reset-2fa <username>

``promote`` takes any active account; every other action but ``list`` takes a
superuser, and an ordinary account is managed through the account API as
before. ``promote`` takes the account without the credentials it had: its
password becomes unusable, its second factor and external logins are removed
and its sessions end, since whoever prepared the account through the API may hold them. It prints
the address resets go to; set the password with ``set-password``. ``demote`` and ``deactivate`` refuse to leave the deployment with no
active superuser. ``set-password`` prompts twice and runs the deployment's
password validators; it refuses an account that signs in through an identity
provider. ``deactivate`` ends the account's sessions. ``reset-2fa`` removes the
second factor, for the recovery case the account API serves for ordinary
accounts. A refusal or a no-op (promoting a superuser, deactivating a
deactivated account, setting the address it has) changes nothing and records
nothing.

Each write runs in an audited scope (``user.superuser.<action>``, interface
``command``) so the account's change row lands on the hash chain, and emits the
``admin.superuser_changed`` security event with ``target_id`` and ``action``.
"""

import getpass

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q

from activity.models import Activity
from activity.system_activity import with_system_activity
from epicurrents.security_log import log_security_event
from user import lockout
from user.identity import is_externally_authenticated, provider_label

ACTIONS = ("list", "promote", "demote", "deactivate", "activate", "set-email", "set-password", "reset-2fa")


class Command(BaseCommand):
    help = "Manage superuser accounts: list, promote, demote, deactivate, activate, set-email, set-password, reset-2fa."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=ACTIONS)
        parser.add_argument("username", nargs="?", help="The account, by username (every action but list).")
        parser.add_argument("address", nargs="?", help="The new email address (set-email).")

    def handle(self, *args, **options):
        action = options["action"]
        if action == "list":
            self._list()
            return
        if not options["username"]:
            raise CommandError(f"{action} needs a username.")
        if action == "set-email" and not options["address"]:
            raise CommandError("set-email needs an address.")
        if action != "set-email" and options["address"]:
            raise CommandError(f"{action} takes a username only.")

        account = self._account(options["username"])
        if action != "promote" and not account.is_superuser:
            raise CommandError(
                f"{account.username!r} is not a superuser; manage an ordinary account through the account API."
            )

        password = self._ask_password(account) if action == "set-password" else None
        address = self._validated_address(options["address"]) if action == "set-email" else None
        self._address = address

        name = action.replace("-", "_")
        with transaction.atomic():
            # Lock every active superuser with the target, in one order, so two runs cannot each see the other
            # account as the remaining superuser and leave none.
            locked = (
                get_user_model()
                .objects.select_for_update()
                .filter(Q(is_superuser=True, is_active=True) | Q(pk=account.pk))
            )
            account = {row.pk: row for row in locked.order_by("pk")}[account.pk]
            # A refusal or a no-op is decided before the audited scope opens, so neither leaves an activity row
            # or a security event naming a change that did not happen.
            unchanged = getattr(self, "_check_" + name)(account)
            if unchanged:
                self.stdout.write(unchanged)
                return
            with with_system_activity("user.superuser." + name, interface=Activity.Interface.COMMAND, target=account):
                message = getattr(self, "_" + name)(account, password=password, address=address)
        log_security_event("admin.superuser_changed", target_id=account.pk, action=action, interface="command")
        self.stdout.write(self.style.SUCCESS(message))

    # ── Reads ────────────────────────────────────────────────────────────────

    def _list(self):
        accounts = get_user_model().objects.filter(is_superuser=True).order_by("username")
        for account in accounts:
            state = "active" if account.is_active else "deactivated"
            self.stdout.write(f"{account.username}\t{state}\t{account.email or '-'}")
        if not accounts:
            self.stdout.write("No superuser accounts.")

    def _account(self, username: str):
        """The account named *username*: an exact match, else the only one matching without regard to case."""
        accounts = get_user_model().objects
        name = username.strip()
        account = accounts.filter(username=name).first()
        if account is not None:
            return account
        matches = list(accounts.filter(username__iexact=name)[:2])
        if not matches:
            raise CommandError(f"No account named {username!r}.")
        if len(matches) > 1:
            raise CommandError(
                f"More than one account is named {username!r} without regard to case. Give its exact name."
            )
        return matches[0]

    def _ask_password(self, account) -> str:
        if is_externally_authenticated(account):
            raise CommandError(
                f"{account.username!r} signs in through {provider_label(account)}. Its password is managed there."
            )
        first = getpass.getpass(f"New password for {account.username}: ")
        if first != getpass.getpass("Again: "):
            raise CommandError("The two passwords differ. Nothing was changed.")
        try:
            validate_password(first, user=account)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        return first

    @staticmethod
    def _validated_address(raw: str) -> str:
        address = raw.strip()
        try:
            validate_email(address)
        except ValidationError as exc:
            raise CommandError("Enter a valid email address.") from exc
        return address

    @staticmethod
    def _guard_last(account) -> None:
        """Refuse to remove the last active superuser; recovery would need ``createadmin`` on an empty roster."""
        others = get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(pk=account.pk)
        if account.is_active and not others.exists():
            raise CommandError(f"{account.username!r} is the last active superuser. Promote another account first.")

    # ── Checks, before the audited scope: a refusal raises, a no-op returns its message ─────────

    def _check_promote(self, account):
        if account.is_superuser:
            return f"{account.username!r} is already a superuser. Nothing was changed."
        if not account.is_active:
            raise CommandError(f"{account.username!r} is deactivated. Activate it as an ordinary account first.")
        return None

    def _check_demote(self, account):
        self._guard_last(account)

    def _check_deactivate(self, account):
        if not account.is_active:
            return f"{account.username!r} is already deactivated. Nothing was changed."
        self._guard_last(account)
        return None

    def _check_activate(self, account):
        if account.is_active:
            return f"{account.username!r} is already active. Nothing was changed."
        return None

    def _check_set_email(self, account):
        if account.email == self._address:
            return f"{account.username!r} already has that address. Nothing was changed."
        return None

    @staticmethod
    def _check_set_password(account):
        return None

    @staticmethod
    def _check_reset_2fa(account):
        if getattr(account, "two_factor", None) is None:
            return f"{account.username!r} has no second factor. Nothing was changed."
        return None

    # ── Writes, inside the audited scope and the transaction ─────────────────

    def _promote(self, account, **_):
        # The account may have been prepared through the API by a superuser who set its password or enrolled its
        # second factor, or linked an external login by pointing the account's address at one they hold; promoted as
        # it is, that superuser would hold a second superuser's credentials.
        account.is_superuser = True
        account.set_unusable_password()
        account.save(update_fields=["is_superuser", "password"])
        credential = getattr(account, "two_factor", None)
        if credential is not None:
            credential.delete()
            lockout.forget_login_2fa(account.pk)
        unlinked = 0
        for identity in account.external_identities.all():
            # One at a time, so each removal goes through the audit signal.
            identity.delete()
            unlinked += 1
        ended = _end_sessions(account)
        return (
            f"{account.username!r} is now a superuser. Its password is unusable, its second factor removed, "
            f"{unlinked} external login(s) unlinked and {ended} session(s) ended. Resets go to "
            f"{account.email or '(no address)'}: check it, or change it with set-email, and set a password with "
            "set-password."
        )

    def _demote(self, account, **_):
        account.is_superuser = False
        account.save(update_fields=["is_superuser"])
        return f"{account.username!r} is no longer a superuser."

    def _deactivate(self, account, **_):
        account.is_active = False
        account.save(update_fields=["is_active"])
        ended = _end_sessions(account)
        return f"{account.username!r} is deactivated; {ended} session(s) ended."

    def _activate(self, account, **_):
        account.is_active = True
        account.save(update_fields=["is_active"])
        return f"{account.username!r} is active again."

    def _set_email(self, account, *, address, **_):
        account.email = address
        # Set by an operator, so a verified-email link may use it, as the account API has it.
        account.email_self_asserted = False
        account.save(update_fields=["email", "email_self_asserted"])
        return f"The email address of {account.username!r} is changed."

    def _reset_2fa(self, account, **_):
        account.two_factor.delete()
        lockout.forget_login_2fa(account.pk)
        return f"The second factor of {account.username!r} is removed; it signs in with its password alone."

    def _set_password(self, account, *, password, **_):
        account.set_password(password)
        account.save(update_fields=["password"])
        return f"The password of {account.username!r} is changed."


def _end_sessions(account) -> int:
    """Delete the database sessions that belong to *account*; returns how many."""
    ended = 0
    for session in Session.objects.iterator():
        if str(session.get_decoded().get("_auth_user_id")) == str(account.pk):
            session.delete()
            ended += 1
    return ended
