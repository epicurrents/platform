"""The second factor's guess budget: remembered for a day, growing with each lockout, mailed to the holder (1-07)."""

import time

import pytest
from django.core import mail

from conftest import post_json
from user import lockout
from user import two_factor as tf
from user.models import TwoFactorCredential

PASSWORD = "testpass123"
LOGIN_URL = "/api/v1/user/login"
LOGIN_2FA_URL = "/api/v1/user/login/2fa"
CONFIRM_URL = "/api/v1/user/me/2fa/confirm"
WRONG = "abcdef"


@pytest.fixture
def clock(monkeypatch):
    """A cache and a wall clock that move together."""
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    return now


@pytest.fixture
def account(make_user):
    user = make_user(password=PASSWORD, email="holder@example.test")
    TwoFactorCredential.objects.create(user=user, secret=tf.generate_secret(), confirmed_at="2026-01-01T00:00:00Z")
    return user


def _fail(user, times=lockout.LOGIN_MAX_ATTEMPTS):
    for _ in range(times):
        lockout.record_code_failure(user)


@pytest.mark.django_db
class TestGrowth:
    def test_each_lockout_doubles_up_to_the_ceiling(self, account, clock):
        lengths = []
        for _ in range(8):
            _fail(account)
            minutes = lockout.login_2fa_wait_minutes(account.pk)
            lengths.append(minutes)
            clock[0] += minutes * 60 - 1
            assert lockout.login_2fa_locked(account.pk)
            clock[0] += 2
            assert not lockout.login_2fa_locked(account.pk)
        assert lengths == [5, 10, 20, 40, 80, 160, 240, 240]

    def test_slow_guesses_add_up(self, account, clock):
        """Nine guesses per five minutes never met the threshold when a failure was forgotten after five."""
        _fail(account, lockout.LOGIN_MAX_ATTEMPTS - 1)
        clock[0] += 6 * 60 * 60
        _fail(account, 1)
        assert lockout.login_2fa_locked(account.pk)

    def test_proving_the_factor_starts_over(self, account, clock):
        _fail(account)
        clock[0] += 301
        lockout.clear_login_2fa(account.pk)
        _fail(account)
        assert lockout.login_2fa_wait_minutes(account.pk) == 5

    def test_a_quiet_day_starts_over(self, account, clock):
        _fail(account)
        clock[0] += lockout.LOCKOUT_SECONDS + lockout.CODE_MEMORY_SECONDS + 1
        _fail(account)
        assert lockout.login_2fa_wait_minutes(account.pk) == 5

    def test_wrong_codes_at_step_up_draw_on_it(self, account):
        for _ in range(lockout.LOGIN_MAX_ATTEMPTS):
            lockout.record_stepup_failure(account, second_factor=True)
        assert lockout.login_2fa_locked(account.pk)

    def test_the_password_lockout_does_not_grow(self, account, clock):
        """Anyone can cause that one, so a growing one would let a stranger keep the holder out."""
        for _ in range(3):
            for _ in range(lockout.LOGIN_MAX_ATTEMPTS):
                lockout.record_login_failure(account.username)
            assert lockout.login_locked(lockout.username_key(account.username))
            clock[0] += lockout.LOCKOUT_SECONDS + 1
            assert not lockout.login_locked(lockout.username_key(account.username))


@pytest.mark.django_db
class TestTheHolderIsTold:
    def test_the_login_prompt_mails_and_logs_once(
        self, account, client, settings, caplog, django_capture_on_commit_callbacks
    ):
        settings.DEBUG = True  # What counts as deliverable without a mail backend.
        post_json(client, LOGIN_URL, {"username": account.username, "password": PASSWORD})
        with django_capture_on_commit_callbacks(execute=True):
            for _ in range(lockout.LOGIN_MAX_ATTEMPTS):
                assert post_json(client, LOGIN_2FA_URL, {"code": WRONG}).status_code == 401
            refused = post_json(client, LOGIN_2FA_URL, {"code": WRONG})
        assert refused.status_code == 429
        assert refused.json()["detail"] == "Too many wrong codes. Try again in 5 minutes."
        assert [m.to for m in mail.outbox] == [["holder@example.test"]]
        assert "next 5 minutes" in mail.outbox[0].body
        events = [r for r in caplog.records if getattr(r, "security_event_type", "") == "auth.2fa_lockout"]
        assert [(e.actor_id, e.lockouts, e.lockout_seconds) for e in events] == [(account.pk, 1, 300)]

    def test_an_account_without_an_address_gets_no_mail(self, make_user, settings):
        from user.tasks import send_code_lockout_email

        settings.DEBUG = True
        send_code_lockout_email(make_user(email="").pk, 5)
        assert mail.outbox == []


@pytest.mark.django_db
class TestConfirmingAnEnrolment:
    @pytest.fixture
    def unfinished(self, auth_client):
        client, user = auth_client
        credential = TwoFactorCredential.objects.create(user=user, secret=tf.generate_secret(), confirmed_at=None)
        return client, user, credential

    def test_guesses_are_limited(self, unfinished):
        client, _user, credential = unfinished
        for _ in range(lockout.LOGIN_MAX_ATTEMPTS):
            assert post_json(client, CONFIRM_URL, {"code": WRONG}).status_code == 400
        right = tf.code_at(credential.secret, int(time.time()))
        assert post_json(client, CONFIRM_URL, {"code": right}).status_code == 429
        credential.refresh_from_db()
        assert credential.confirmed_at is None

    def test_the_right_code_clears_the_count(self, unfinished):
        client, user, credential = unfinished
        post_json(client, CONFIRM_URL, {"code": WRONG})
        right = tf.code_at(credential.secret, int(time.time()))
        assert post_json(client, CONFIRM_URL, {"code": right}).status_code == 200
        assert lockout.cache.get(lockout.login_2fa_keys(user.pk)[0]) is None


@pytest.mark.django_db
def test_an_operators_reset_ends_the_lockout(account, superuser_client):
    client, _superuser = superuser_client
    _fail(account)
    response = client.delete(
        f"/api/v1/user/admin/accounts/{account.pk}/2fa", '{"password": "adminpass123"}', content_type="application/json"
    )
    assert response.status_code == 200
    assert not lockout.login_2fa_locked(account.pk)


@pytest.mark.django_db
def test_the_shell_reset_ends_the_lockout(account):
    from django.core.management import call_command

    account.is_superuser = True
    account.save(update_fields=["is_superuser"])
    _fail(account)
    call_command("superuser", "reset-2fa", account.username)
    assert not lockout.login_2fa_locked(account.pk)


@pytest.mark.django_db(transaction=True)
def test_an_unreachable_broker_does_not_fail_the_request(account, monkeypatch):
    from user.tasks import send_code_lockout_email

    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise OSError("no broker")

    monkeypatch.setattr(send_code_lockout_email, "delay", refuse)
    _fail(account)
    assert calls == [(account.pk, 5)]
    assert lockout.login_2fa_locked(account.pk)
