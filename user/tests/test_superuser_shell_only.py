"""Superusers are managed from a shell, never through the account API (review finding 3b-03, ruled 2026-12-19).

The maintenance tab's second-superuser rule counts superusers, so a superuser who could mint another, or take over
another's account through its address or password, could vote twice. The API answers 403 to each of those and logs
``permission.denied``; ``manage.py superuser`` makes the change, audited and with ``admin.superuser_changed``.
"""

import json
import logging
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from activity.models import Activity, ObjectChangeLog
from conftest import patch_json, post_json
from user.models import ExternalIdentity, TwoFactorCredential

ACCOUNTS = "/api/v1/user/admin/accounts"
SU_PASSWORD = "adminpass123"
STEP = {"password": SU_PASSWORD}


@pytest.fixture
def events(caplog):
    caplog.set_level(logging.WARNING, logger="epicurrents.security")
    return caplog


def _events(caplog, event_type):
    return [r for r in caplog.records if getattr(r, "security_event_type", "") == event_type]


@pytest.fixture
def other(make_superuser):
    return make_superuser(username="other_root")


@pytest.mark.django_db
class TestTheApiLeavesSuperusersAlone:
    def test_no_superuser_is_created(self, superuser_client, events):
        client, actor = superuser_client
        body = {"username": "minted", "email": "m@example.com", "is_superuser": True, "current_password": SU_PASSWORD}
        with mock.patch("user.tasks.send_welcome_email.delay"):
            assert post_json(client, ACCOUNTS, body).status_code == 403
        assert not get_user_model().objects.filter(username="minted").exists()
        (event,) = _events(events, "permission.denied")
        assert (event.actor_id, event.permission, event.reason) == (
            actor.pk,
            "superuser_management",
            "create_superuser",
        )

    def test_no_account_is_promoted(self, superuser_client, user):
        client, _ = superuser_client
        assert patch_json(client, f"{ACCOUNTS}/{user.pk}", {"is_superuser": True, **STEP}).status_code == 403
        user.refresh_from_db()
        assert user.is_superuser is False

    def test_no_superuser_is_demoted_not_even_oneself(self, superuser_client, other):
        client, actor = superuser_client
        for account in (other, actor):
            assert patch_json(client, f"{ACCOUNTS}/{account.pk}", {"is_superuser": False, **STEP}).status_code == 403
            account.refresh_from_db()
            assert account.is_superuser is True

    @pytest.mark.parametrize(
        ("body", "field"),
        [({"is_active": False}, "is_active"), ({"email": "taken@example.com"}, "email")],
    )
    def test_another_superuser_is_neither_deactivated_nor_readdressed(self, superuser_client, other, body, field):
        client, _ = superuser_client
        before = getattr(other, field)
        assert patch_json(client, f"{ACCOUNTS}/{other.pk}", {**body, **STEP}).status_code == 403
        other.refresh_from_db()
        assert getattr(other, field) == before

    def test_another_superuser_is_not_reactivated(self, superuser_client, other):
        client, _ = superuser_client
        other.is_active = False
        other.save(update_fields=["is_active"])
        assert patch_json(client, f"{ACCOUNTS}/{other.pk}", {"is_active": True, **STEP}).status_code == 403

    def test_another_superusers_password_is_not_set(self, superuser_client, other):
        client, _ = superuser_client
        body = {"new_password": "An0ther-Str0ng-Pass", **STEP}
        assert post_json(client, f"{ACCOUNTS}/{other.pk}/password", body).status_code == 403
        other.refresh_from_db()
        assert not other.check_password("An0ther-Str0ng-Pass")

    def test_another_superuser_is_not_reinvited(self, superuser_client, other):
        client, _ = superuser_client
        other.set_unusable_password()
        other.save(update_fields=["password"])
        with mock.patch("user.tasks.send_welcome_email.delay") as send:
            assert post_json(client, f"{ACCOUNTS}/{other.pk}/invite", {}).status_code == 403
        send.assert_not_called()

    def test_another_superusers_second_factor_is_not_reset(self, superuser_client, other, events):
        client, _ = superuser_client
        TwoFactorCredential.objects.create(user=other, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
        response = client.delete(f"{ACCOUNTS}/{other.pk}/2fa", json.dumps(STEP), content_type="application/json")
        assert response.status_code == 403
        assert TwoFactorCredential.objects.filter(user=other).exists()
        assert _events(events, "permission.denied")[0].reason == "reset_2fa"

    def test_unchanged_values_and_names_pass(self, superuser_client, other):
        client, _ = superuser_client
        body = {"is_superuser": True, "is_active": True, "email": other.email, "first_name": "Renamed"}
        assert patch_json(client, f"{ACCOUNTS}/{other.pk}", body).status_code == 200
        other.refresh_from_db()
        assert other.first_name == "Renamed"

    def test_a_superuser_still_edits_their_own_address(self, superuser_client):
        client, actor = superuser_client
        assert patch_json(client, f"{ACCOUNTS}/{actor.pk}", {"email": "me@example.com", **STEP}).status_code == 200

    def test_ordinary_accounts_are_managed_as_before(self, superuser_client, user):
        client, _ = superuser_client
        body = {"is_active": False, "email": "ord@example.com", **STEP}
        assert patch_json(client, f"{ACCOUNTS}/{user.pk}", body).status_code == 200


@pytest.mark.django_db
class TestTheShellCommand:
    def _run(self, *args):
        call_command("superuser", *args)

    def test_promote_is_audited_and_logged(self, user, events):
        self._run("promote", user.username)
        user.refresh_from_db()
        assert user.is_superuser is True
        activity = Activity.objects.get(verb="user.superuser.promote")
        assert activity.interface == Activity.Interface.COMMAND
        change = ObjectChangeLog.objects.get(activity=activity, object_id=str(user.pk))
        assert "is_superuser" in (change.changes or {})
        (event,) = _events(events, "admin.superuser_changed")
        assert (event.target_id, event.action) == (user.pk, "promote")

    def test_promote_takes_the_account_without_its_credentials(self, superuser_client, user, client):
        # A superuser prepares an ordinary account through the API, which may set its password and its factor.
        api, _ = superuser_client
        body = {"new_password": "Prepar3d-Passw0rd!", **STEP}
        assert post_json(api, f"{ACCOUNTS}/{user.pk}/password", body).status_code == 200
        TwoFactorCredential.objects.create(user=user, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
        ExternalIdentity.objects.create(user=user, provider="entra", issuer="https://login.example", subject="prepared")
        client.force_login(user)
        session_key = client.session.session_key
        self._run("promote", user.username)
        user.refresh_from_db()
        assert user.is_superuser is True
        assert not user.has_usable_password()
        assert not TwoFactorCredential.objects.filter(user=user).exists()
        assert not ExternalIdentity.objects.filter(user=user).exists()
        assert not Session.objects.filter(session_key=session_key).exists()

    def test_set_email_to_the_address_it_has_records_nothing(self, other, events):
        get_user_model().objects.filter(pk=other.pk).update(email="root@example.com")
        self._run("set-email", other.username, "root@example.com")
        assert not Activity.objects.filter(verb="user.superuser.set_email").exists()
        assert not _events(events, "admin.superuser_changed")

    def test_reset_2fa(self, other, events):
        self._run("reset-2fa", other.username)
        assert not Activity.objects.filter(verb="user.superuser.reset_2fa").exists()
        TwoFactorCredential.objects.create(user=other, secret="JBSWY3DPEHPK3PXP", confirmed_at=timezone.now())
        self._run("reset-2fa", other.username)
        assert not TwoFactorCredential.objects.filter(user=other).exists()
        assert Activity.objects.filter(verb="user.superuser.reset_2fa").exists()
        (event,) = _events(events, "admin.superuser_changed")
        assert event.action == "reset-2fa"

    def test_demote_and_deactivate_keep_one_active_superuser(self, superuser):
        for action in ("demote", "deactivate"):
            with pytest.raises(CommandError, match="last active superuser"):
                self._run(action, superuser.username)
        superuser.refresh_from_db()
        assert superuser.is_superuser and superuser.is_active

    def test_a_refusal_or_a_no_op_records_nothing(self, superuser, events):
        with pytest.raises(CommandError):
            self._run("demote", superuser.username)
        self._run("promote", superuser.username)
        assert not Activity.objects.filter(verb__startswith="user.superuser.").exists()
        assert not _events(events, "admin.superuser_changed")

    def test_an_exact_name_wins_over_a_case_match(self, make_user):
        make_user(username="Alice")
        exact = make_user(username="alice")
        self._run("promote", "alice")
        exact.refresh_from_db()
        assert exact.is_superuser

    def test_an_ambiguous_case_match_is_refused(self, make_user):
        make_user(username="Alice")
        make_user(username="ALICE")
        with pytest.raises(CommandError, match="exact name"):
            self._run("promote", "alice")

    def test_demote_with_another_superuser(self, superuser, other):
        self._run("demote", other.username)
        other.refresh_from_db()
        assert other.is_superuser is False

    def test_deactivate_and_activate(self, superuser, other):
        self._run("deactivate", other.username)
        other.refresh_from_db()
        assert other.is_active is False
        self._run("activate", other.username)
        other.refresh_from_db()
        assert other.is_active is True

    def test_set_email(self, other):
        self._run("set-email", other.username, "new-root@example.com")
        other.refresh_from_db()
        assert other.email == "new-root@example.com"
        with pytest.raises(CommandError, match="valid email"):
            self._run("set-email", other.username, "not-an-address")

    def test_set_password_prompts_twice_and_validates(self, other):
        with mock.patch("getpass.getpass", side_effect=["An0ther-Str0ng-Pass", "An0ther-Str0ng-Pass"]):
            self._run("set-password", other.username)
        other.refresh_from_db()
        assert other.check_password("An0ther-Str0ng-Pass")
        with mock.patch("getpass.getpass", side_effect=["An0ther-Str0ng-Pass", "different"]):
            with pytest.raises(CommandError, match="differ"):
                self._run("set-password", other.username)
        with mock.patch("getpass.getpass", side_effect=["1", "1"]):
            with pytest.raises(CommandError):
                self._run("set-password", other.username)

    def test_an_ordinary_account_is_left_to_the_api(self, user):
        with pytest.raises(CommandError, match="not a superuser"):
            self._run("deactivate", user.username)

    def test_a_deactivated_account_is_not_promoted(self, user):
        user.is_active = False
        user.save(update_fields=["is_active"])
        with pytest.raises(CommandError, match="deactivated"):
            self._run("promote", user.username)

    def test_list_names_no_one_else(self, superuser, user, capsys):
        self._run("list")
        out = capsys.readouterr().out
        assert superuser.username in out
        assert user.username not in out
