"""Tests for the periodic access review.

The review is read by someone deciding which accounts to deactivate, so what matters is that it leaves nothing out:
every account is listed, a change of access made on the account surface shows up as one, and the run leaves a
record that names nobody.
"""

import json
from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from activity.models import Activity
from conftest import patch_json, post_json
from user.access_review import FLAG_DORMANT, FLAG_NEVER_SIGNED_IN, access_review, access_review_text
from user.models import Affiliation, TwoFactorCredential
from user.roles import RoleProvider, clear_role_providers, get_role_providers, register_role_provider

pytestmark = pytest.mark.django_db

ACCOUNTS = "/api/v1/user/admin/accounts"
GROUPS = "/api/v1/user/admin/groups"
STEP = {"password": "adminpass123"}


def _since(days=92):
    return timezone.now() - timedelta(days=days)


def _account(report, user):
    (row,) = [account for account in report["accounts"] if account["id"] == user.pk]
    return row


@pytest.fixture
def role_provider():
    """One role, carried by the groups named in the returned dict."""
    saved = get_role_providers()
    carried: dict[int, str] = {}
    clear_role_providers()
    register_role_provider(
        RoleProvider(
            key="test_role",
            label="Test role",
            choices=(("reviewer", "Reviewer"),),
            read_groups=lambda groups: {group.pk: carried[group.pk] for group in groups if group.pk in carried},
            write_group=lambda group, value: None,
        )
    )
    yield carried
    clear_role_providers()
    for provider in saved:
        register_role_provider(provider)


class TestAccounts:
    def test_every_account_is_listed_inactive_ones_included(self, make_user, superuser):
        gone = make_user(is_active=False)
        report = access_review(since=_since())
        assert {account["id"] for account in report["accounts"]} >= {gone.pk, superuser.pk}
        assert _account(report, gone)["active"] is False
        assert _account(report, superuser)["superuser"] is True

    def test_groups_affiliations_and_roles_are_told_apart(self, user, role_provider):
        reviewers = Group.objects.create(name="Reviewers")
        hospital = Group.objects.create(name="Hospital")
        Affiliation.objects.create(group=hospital)
        user.groups.set([reviewers, hospital])
        role_provider[reviewers.pk] = "reviewer"
        row = _account(access_review(since=_since()), user)
        assert row["groups"] == ["Reviewers"]
        assert row["affiliations"] == ["Hospital"]
        assert row["roles"] == {"test_role": ["reviewer"]}

    def test_sign_in_means(self, user, make_user):
        TwoFactorCredential.objects.create(user=user, secret="x", confirmed_at=timezone.now())
        pending = make_user()
        TwoFactorCredential.objects.create(user=pending, secret="x")
        passwordless = make_user()
        passwordless.set_unusable_password()
        passwordless.save()
        report = access_review(since=_since())
        assert _account(report, user)["second_factor"] is True
        # An enrolment nobody confirmed gates no login.
        assert _account(report, pending)["second_factor"] is False
        assert _account(report, passwordless)["password"] is False

    def test_flags(self, make_user):
        never, dormant, recent, inactive = make_user(), make_user(), make_user(), make_user(is_active=False)
        type(dormant).objects.filter(pk=dormant.pk).update(last_login=timezone.now() - timedelta(days=200))
        type(recent).objects.filter(pk=recent.pk).update(last_login=timezone.now() - timedelta(days=2))
        report = access_review(since=_since())
        assert _account(report, never)["flags"] == [FLAG_NEVER_SIGNED_IN]
        assert _account(report, dormant)["flags"] == [FLAG_DORMANT]
        assert _account(report, recent)["flags"] == []
        # A deactivated account is already dealt with.
        assert _account(report, inactive)["flags"] == []


class TestTrail:
    def test_privileged_activity_is_counted_over_the_window(self, superuser, user):
        for method in ("GET", "POST"):
            Activity.objects.create(actor=superuser, verb="x", method=method)
        old = Activity.objects.create(actor=superuser, verb="x", method="POST")
        Activity.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=200))
        Activity.objects.create(actor=user, verb="x", method="POST")
        (row,) = access_review(since=_since())["privileged"]
        assert (row["id"], row["requests"], row["writes"]) == (superuser.pk, 2, 1)

    def test_archived_activity_still_counts(self, superuser):
        Activity.objects.create(actor=superuser, verb="x", method="POST", archived_at=timezone.now())
        (row,) = access_review(since=_since())["privileged"]
        assert row["requests"] == 1

    def test_a_change_of_tier_and_of_membership_shows_as_an_account_change(self, superuser_client, user):
        client, admin = superuser_client
        group = Group.objects.create(name="Reviewers")
        assert patch_json(client, f"{ACCOUNTS}/{user.pk}", {"is_staff": True, **STEP}).status_code == 200
        response = client.put(
            f"{ACCOUNTS}/{user.pk}/groups",
            json.dumps({"group_ids": [group.pk], **STEP}),
            content_type="application/json",
        )
        assert response.status_code == 200
        # An edit that changes nobody's access is not a change of access.
        assert patch_json(client, f"{ACCOUNTS}/{user.pk}", {"first_name": "Ada"}).status_code == 200
        changes = [
            change for change in access_review(since=_since())["account_changes"] if change["account_id"] == user.pk
        ]
        assert [(change["fields"], change["membership"]) for change in changes] == [
            ({"is_staff": True}, False),
            ({}, True),
        ]
        assert {change["by"] for change in changes} == {admin.get_username()}

    def test_a_created_group_shows_as_a_group_change(self, superuser_client):
        client, admin = superuser_client
        assert post_json(client, GROUPS, {"name": "Reviewers"}).status_code in (200, 201)
        (change,) = access_review(since=_since())["group_changes"]
        assert (change["verb"], change["by"]) == ("user.group.create", admin.get_username())

    def test_changes_before_the_window_are_left_out(self, superuser_client, user):
        client, _admin = superuser_client
        assert patch_json(client, f"{ACCOUNTS}/{user.pk}", {"is_staff": True, **STEP}).status_code == 200
        assert access_review(since=timezone.now() + timedelta(minutes=1))["account_changes"] == []


class TestCommand:
    def test_the_text_names_every_account(self, user, superuser):
        out = StringIO()
        call_command("access_review", stdout=out)
        text = out.getvalue()
        assert user.get_username() in text and superuser.get_username() in text
        assert text.splitlines()[4:] == access_review_text(access_review(since=_since())).splitlines()[4:]
        assert f"{superuser.get_username()} (#{superuser.pk}): superuser, active" in text

    def test_json_is_the_report(self, user):
        out = StringIO()
        call_command("access_review", "--format", "json", "--days", "30", stdout=out)
        report = json.loads(out.getvalue())
        assert _account(report, user)["username"] == user.get_username()

    def test_the_run_is_recorded_with_counts_and_no_names(self, user, superuser):
        call_command("access_review", stdout=StringIO())
        entry = Activity.objects.get(verb="user.access_review")
        assert entry.interface == Activity.Interface.COMMAND
        assert entry.metadata["account_count"] >= 2
        assert entry.metadata["superuser_count"] == 1
        blob = json.dumps(entry.metadata)
        assert user.get_username() not in blob and superuser.get_username() not in blob

    def test_writes_to_a_file(self, user, tmp_path):
        target = tmp_path / "review.txt"
        call_command("access_review", "--output", str(target), stdout=StringIO())
        assert user.get_username() in target.read_text(encoding="utf-8")

    @pytest.mark.parametrize("args", [("--since", "yesterday"), ("--days", "0")])
    def test_a_bad_window_is_refused(self, args):
        with pytest.raises(CommandError):
            call_command("access_review", *args, stdout=StringIO())
