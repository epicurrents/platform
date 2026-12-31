"""Tests for ``epicurrents.security_log.get_client_ip`` and its
TRUSTED_PROXIES gate.

The function is the single attribution surface for every security-log
event (login failures, lockouts, rate-limit hits, permission denials,
federation auth failures). When TRUSTED_PROXIES is misconfigured —
empty, missing the proxy's range, or carrying invalid CIDR — every
downstream rule still receives an IP; it's just the wrong one. The
asymmetry between "right IP" and "spoofable IP" is exactly what the
setting exists to manage, so each variant gets its own test rather
than being lumped under a single parametrized case.
"""

import logging
import socket

import pytest

from epicurrents import security_log
from epicurrents.security_log import get_client_ip


@pytest.fixture(autouse=True)
def proxy_names(monkeypatch):
    """Host names the resolver knows, by name: the tests look nothing up on the network and share no cached answer."""
    known: dict[str, list[str]] = {}

    def lookup(name, *args, **kwargs):
        if name not in known:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in known[name]]

    monkeypatch.setattr(security_log.socket, "getaddrinfo", lookup)
    monkeypatch.setattr(security_log, "_proxy_name_cache", {})
    return known


@pytest.fixture
def lookups(monkeypatch, proxy_names):
    """The names looked up during the test, one entry for each lookup."""
    seen: list[str] = []
    resolve = security_log.socket.getaddrinfo

    def record(name, *args, **kwargs):
        seen.append(name)
        return resolve(name, *args, **kwargs)

    monkeypatch.setattr(security_log.socket, "getaddrinfo", record)
    return seen


class _FakeRequest:
    def __init__(self, **meta):
        self.META = {k: v for k, v in meta.items() if v is not None}


class TestGetClientIpWithoutTrustedProxies:
    def test_no_xff_returns_remote_addr(self, settings):
        settings.TRUSTED_PROXIES = []
        req = _FakeRequest(REMOTE_ADDR="203.0.113.5")
        assert get_client_ip(req) == "203.0.113.5"

    def test_xff_ignored_when_no_trusted_proxies(self, settings):
        """Empty TRUSTED_PROXIES = the deployment isn't behind a known
        proxy. Even a present X-Forwarded-For must be treated as
        caller-supplied and discarded — that's the spoof surface the
        setting was added to close."""
        settings.TRUSTED_PROXIES = []
        req = _FakeRequest(
            REMOTE_ADDR="203.0.113.5",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "203.0.113.5"

    def test_no_remote_addr_returns_none(self, settings):
        settings.TRUSTED_PROXIES = []
        req = _FakeRequest()
        assert get_client_ip(req) is None


class TestGetClientIpWithTrustedProxies:
    def test_xff_honoured_when_remote_addr_in_trusted_range(self, settings):
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.5.7",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "198.51.100.99"

    def test_xff_ignored_when_remote_addr_outside_trusted_range(self, settings):
        """The proxy IP is what determines trust. An untrusted source can
        still set XFF; we have to ignore it because the source isn't a
        proxy we've vouched for."""
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="8.8.8.8",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "8.8.8.8"

    def test_single_proxy_via_host_route(self, settings):
        settings.TRUSTED_PROXIES = ["127.0.0.1/32"]
        req = _FakeRequest(
            REMOTE_ADDR="127.0.0.1",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "198.51.100.99"

    def test_multi_hop_xff_returns_leftmost(self, settings):
        """XFF accumulates left-to-right as the request traverses proxies;
        the original client sits at index 0."""
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.5.7",
            HTTP_X_FORWARDED_FOR="198.51.100.99, 10.0.5.1, 10.0.5.7",
        )
        assert get_client_ip(req) == "198.51.100.99"

    def test_xff_whitespace_trimmed(self, settings):
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.5.7",
            HTTP_X_FORWARDED_FOR="  198.51.100.99  , 10.0.5.1",
        )
        assert get_client_ip(req) == "198.51.100.99"

    def test_ipv6_trusted_proxy_range(self, settings):
        settings.TRUSTED_PROXIES = ["fd00::/8"]
        req = _FakeRequest(
            REMOTE_ADDR="fd00::5",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "198.51.100.99"

    def test_multiple_trusted_ranges(self, settings):
        settings.TRUSTED_PROXIES = ["127.0.0.1/32", "10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.99.1",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "198.51.100.99"


class TestGetClientIpInvalidConfig:
    def test_invalid_cidr_entry_skipped(self, settings, caplog):
        """An invalid CIDR entry should disable that single hop, not
        crash the request. A warning lands in the security log so the
        operator sees the typo."""
        settings.TRUSTED_PROXIES = ["not-a-cidr", "10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.5.7",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            result = get_client_ip(req)
        assert result == "198.51.100.99"
        assert any("Invalid TRUSTED_PROXIES" in rec.message for rec in caplog.records)

    def test_all_entries_invalid_treats_xff_as_untrusted(self, settings):
        settings.TRUSTED_PROXIES = ["not-a-cidr", "also bad"]
        req = _FakeRequest(
            REMOTE_ADDR="10.0.5.7",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "10.0.5.7"

    def test_malformed_remote_addr_falls_back_to_untrusted(self, settings):
        """If REMOTE_ADDR somehow isn't a parseable IP, treat the request
        as if it came from an untrusted hop and return REMOTE_ADDR as-is."""
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        req = _FakeRequest(
            REMOTE_ADDR="not-an-ip",
            HTTP_X_FORWARDED_FOR="198.51.100.99",
        )
        assert get_client_ip(req) == "not-an-ip"


class TestTheChainIsReadFromTheRight:
    @pytest.mark.parametrize(
        ("remote", "forwarded", "expected"),
        [
            # A proxy that appends: what the client sent stands to the left.
            ("10.0.0.1", "1.2.3.4, 198.51.100.99", "198.51.100.99"),
            # Two listed proxies, the client's own claim in front.
            ("10.0.0.1", "1.2.3.4, 198.51.100.99, 10.0.0.2", "198.51.100.99"),
            # A caller claiming a proxy's address gains nothing by it.
            ("10.0.0.1", "10.0.0.9, 198.51.100.99", "198.51.100.99"),
            # Everybody in the chain is inside a listed range: the far end is the client.
            ("10.0.0.1", "10.0.0.7, 10.0.0.2", "10.0.0.7"),
            # An entry that is no address stops the walk at the hop that passed it on.
            ("10.0.0.1", "198.51.100.99, unknown", "10.0.0.1"),
            ("10.0.0.1", "198.51.100.99, unknown, 10.0.0.2", "10.0.0.2"),
            ("10.0.0.1", " , ,", "10.0.0.1"),
            # Ports, IPv6 and IPv4 in IPv6.
            ("10.0.0.1", "198.51.100.99:51234", "198.51.100.99"),
            ("10.0.0.1", "[2001:db8::1]:443", "2001:db8::1"),
            ("10.0.0.1", "2001:db8::1", "2001:db8::1"),
            ("::ffff:10.0.0.1", "198.51.100.99", "198.51.100.99"),
        ],
    )
    def test_the_first_address_that_is_no_listed_proxy_is_the_client(self, settings, remote, forwarded, expected):
        settings.TRUSTED_PROXIES = ["10.0.0.0/8"]
        assert get_client_ip(_FakeRequest(REMOTE_ADDR=remote, HTTP_X_FORWARDED_FOR=forwarded)) == expected


class TestAProxyNamedByHost:
    def test_the_named_host_is_trusted_and_its_neighbour_is_not(self, settings, proxy_names):
        proxy_names["caddy"] = ["172.18.0.5"]
        settings.TRUSTED_PROXIES = ["caddy"]
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.5", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "8.8.8.8"
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "172.18.0.1"

    def test_a_recreated_proxy_is_found_again_once_the_answer_is_stale(self, settings, proxy_names, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        request = _FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")
        # The proxy starts after the web container, so its first lookup may fail.
        assert get_client_ip(request) == "172.18.0.6"
        proxy_names["caddy"] = ["172.18.0.6"]
        assert get_client_ip(request) == "172.18.0.6"
        clock[0] += security_log._PROXY_NAME_TTL
        assert get_client_ip(request) == "8.8.8.8"

    def test_a_failed_lookup_leaves_the_last_answer_standing_for_a_while(self, settings, proxy_names, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        proxy_names["caddy"] = ["172.18.0.6"]
        request = _FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")
        assert get_client_ip(request) == "8.8.8.8"
        del proxy_names["caddy"]
        while clock[0] + security_log._PROXY_NAME_TTL < 1000 + security_log._PROXY_NAME_KEEP:
            clock[0] += security_log._PROXY_NAME_TTL
            assert get_client_ip(request) == "8.8.8.8"
        clock[0] += security_log._PROXY_NAME_TTL
        assert get_client_ip(request) == "172.18.0.6"

    def test_a_recreated_proxy_is_found_before_the_answer_is_stale(self, settings, proxy_names, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        proxy_names["caddy"] = ["172.18.0.6"]
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "8.8.8.8"
        proxy_names["caddy"] = ["172.18.0.7"]
        clock[0] += security_log._PROXY_NAME_RECHECK
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.7", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "8.8.8.8"
        # The address it had can go to another container, which is no proxy.
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "172.18.0.6"

    def test_a_caller_that_is_no_proxy_has_the_name_looked_up_once_a_second_at_most(
        self, settings, proxy_names, monkeypatch, lookups
    ):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        proxy_names["caddy"] = ["172.18.0.6"]
        stranger = _FakeRequest(REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="8.8.8.8")
        for _ in range(20):
            assert get_client_ip(stranger) == "172.18.0.1"
        assert len(lookups) == 1
        clock[0] += security_log._PROXY_NAME_RECHECK
        for _ in range(20):
            assert get_client_ip(stranger) == "172.18.0.1"
        assert len(lookups) == 2

    def test_the_clients_own_address_never_refreshes_the_answer(self, settings, proxy_names, monkeypatch, lookups):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        proxy_names["caddy"] = ["172.18.0.6"]
        for _ in range(security_log._PROXY_NAME_TTL):
            assert get_client_ip(_FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")) == "8.8.8.8"
            clock[0] += 1
        assert len(lookups) == 1

    def test_a_failed_lookup_is_not_repeated_early(self, settings, proxy_names, monkeypatch, lookups):
        clock = [1000.0]
        monkeypatch.setattr(security_log.time, "monotonic", lambda: clock[0])
        settings.TRUSTED_PROXIES = ["caddy"]
        proxy_names["caddy"] = ["172.18.0.6"]
        proxy = _FakeRequest(REMOTE_ADDR="172.18.0.6", HTTP_X_FORWARDED_FOR="8.8.8.8")
        stranger = _FakeRequest(REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="8.8.8.8")
        assert get_client_ip(proxy) == "8.8.8.8"
        del proxy_names["caddy"]
        for _ in range(10):
            clock[0] += security_log._PROXY_NAME_RECHECK
            assert get_client_ip(stranger) == "172.18.0.1"
        assert len(lookups) == 2
        # The last good answer still stands for the proxy itself.
        assert get_client_ip(proxy) == "8.8.8.8"

    def test_a_request_without_the_header_looks_nothing_up(self, settings, monkeypatch):
        monkeypatch.setattr(security_log.socket, "getaddrinfo", lambda *a, **k: pytest.fail("looked up"))
        settings.TRUSTED_PROXIES = ["caddy"]
        assert get_client_ip(_FakeRequest(REMOTE_ADDR="203.0.113.5")) == "203.0.113.5"
