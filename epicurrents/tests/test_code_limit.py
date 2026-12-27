"""Tests for the limit on wrong codes (epicurrents.code_limit)."""

import logging

import pytest
from django.core.cache import cache
from django.test import RequestFactory
from ninja.errors import HttpError

from epicurrents.code_limit import FailedCodeLimit


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def limit():
    return FailedCodeLimit("tests.join", failures=3, window=60)


def _from(ip, **extra):
    return RequestFactory().post("/project/api/v1/join", REMOTE_ADDR=ip, **extra)


def _refused(limit, request):
    try:
        limit.check(request)
    except HttpError as exc:
        assert exc.status_code == 429
        return True
    return False


def _fail(limit, request, times):
    for _ in range(times):
        limit.record_failure(request)


def test_an_address_is_refused_once_its_wrong_codes_are_used_up(limit):
    request = _from("192.0.2.1")
    _fail(limit, request, 2)
    assert not _refused(limit, request)
    _fail(limit, request, 1)
    assert _refused(limit, request)


def test_checking_counts_nothing(limit):
    """A class sharing one address joins with the right code, and only checks."""
    request = _from("192.0.2.1")
    assert not any(_refused(limit, request) for _ in range(50))


def test_another_address_and_another_scope_have_their_own_count(limit):
    _fail(limit, _from("192.0.2.1"), 3)
    assert not _refused(limit, _from("192.0.2.2"))
    assert not _refused(FailedCodeLimit("tests.other", failures=3, window=60), _from("192.0.2.1"))


def test_an_ipv6_client_is_counted_by_its_64(limit):
    for host in range(1, 4):
        limit.record_failure(_from(f"2001:db8::{host}"))
    assert _refused(limit, _from("2001:db8::ffff"))
    assert not _refused(limit, _from("2001:db8:0:1::1"))


def test_a_made_up_forwarded_address_or_session_is_no_fresh_count(limit):
    for n in range(3):
        limit.record_failure(_from("192.0.2.1", HTTP_X_FORWARDED_FOR=f"198.51.100.{n}", HTTP_COOKIE=f"sessionid=s{n}"))
    assert _refused(limit, _from("192.0.2.1", HTTP_X_FORWARDED_FOR="198.51.100.9", HTTP_COOKIE="sessionid=s9"))


def test_clients_behind_a_trusted_proxy_are_counted_apart(limit, settings):
    settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
    _fail(limit, _from("10.0.0.1", HTTP_X_FORWARDED_FOR="198.51.100.1"), 3)
    assert _refused(limit, _from("10.0.0.1", HTTP_X_FORWARDED_FOR="198.51.100.1"))
    assert not _refused(limit, _from("10.0.0.1", HTTP_X_FORWARDED_FOR="198.51.100.2"))


def test_the_count_ends_with_the_window_and_later_failures_do_not_extend_it(limit, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("django.core.cache.backends.locmem.time.time", lambda: now[0])
    monkeypatch.setattr("django.core.cache.backends.base.time.time", lambda: now[0])
    request = _from("192.0.2.1")
    _fail(limit, request, 1)
    now[0] += 40
    _fail(limit, request, 2)
    assert _refused(limit, request)
    now[0] += 21
    assert not _refused(limit, request)
    _fail(limit, request, 2)
    assert not _refused(limit, request)


def test_reaching_the_limit_is_logged_once_without_a_code(limit, caplog):
    with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
        _fail(limit, _from("192.0.2.1"), 5)
    (record,) = [r for r in caplog.records if getattr(r, "security_event_type", None) == "auth.code_lockout"]
    assert (record.ip, record.scope, record.failures, record.window_seconds) == ("192.0.2.1", "tests.join", 3, 60)


@pytest.mark.parametrize(("call", "method"), [("check", "get"), ("record_failure", "add"), ("record_failure", "incr")])
def test_a_cache_error_is_not_taken_for_a_clean_record(limit, monkeypatch, call, method):
    def broken(*args, **kwargs):
        raise ConnectionError

    monkeypatch.setattr(cache, method, broken)
    with pytest.raises(ConnectionError):
        getattr(limit, call)(_from("192.0.2.1"))


def test_a_counter_made_anew_without_an_expiry_gets_one(limit, monkeypatch):
    """Redis does this when the key expires between its existence check and its increment."""

    def incr_on_a_vanished_key(key, *args, **kwargs):
        cache.set(key, 1, timeout=None)
        return 1

    monkeypatch.setattr(cache, "incr", incr_on_a_vanished_key)
    request = _from("192.0.2.1")
    limit.record_failure(request)
    (expiry,) = cache._expire_info.values()
    assert expiry is not None


@pytest.mark.parametrize("terms", [{"failures": 0}, {"window": 0}])
def test_a_limit_that_would_limit_nothing_is_refused(terms):
    with pytest.raises(ValueError, match="at least one"):
        FailedCodeLimit("tests.join", **terms)
