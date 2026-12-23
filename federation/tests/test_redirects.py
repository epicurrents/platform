"""Outbound federation requests follow no redirect: the guard has only seen the address the peer registered."""

import urllib.error
import urllib.request

import pytest

from federation.auth import fetch_peer_public_key, open_url

pytestmark = pytest.mark.django_db


@pytest.fixture
def redirecting_peer(httpserver, settings):
    """A peer the guard admits, whose every answer is a redirect to an address the guard refuses."""
    settings.FEDERATION_ALLOW_PRIVATE_PEER_URLS = False
    settings.FEDERATION_ALLOWED_PEER_CIDRS = ["127.0.0.0/8", "::1/128"]
    httpserver.expect_request("/internal").respond_with_data("internal")
    for path in ("/.well-known/epicurrents-federation.json", "/x"):
        httpserver.expect_request(path).respond_with_data(
            "", status=302, headers={"Location": httpserver.url_for("/internal")}
        )
    return httpserver


def _paths(httpserver):
    return [request.path for request, _ in httpserver.log]


def test_the_key_fetch_stops_at_a_redirect(redirecting_peer):
    with pytest.raises(ValueError, match="redirect"):
        fetch_peer_public_key(redirecting_peer.url_for("").rstrip("/"))
    assert _paths(redirecting_peer) == ["/.well-known/epicurrents-federation.json"]


def test_a_request_with_a_token_stops_at_a_redirect(redirecting_peer):
    request = urllib.request.Request(redirecting_peer.url_for("/x"), headers={"Authorization": "FederatedBearer t"})
    with pytest.raises(urllib.error.HTTPError) as refused:
        open_url(request, timeout=5)
    assert refused.value.code == 302
    assert _paths(redirecting_peer) == ["/x"]


def test_no_federation_code_opens_a_url_around_the_helper():
    """Any other client would follow redirects or skip the guard, and reopen the hole with no other test failing."""
    from pathlib import Path

    import federation

    root = Path(federation.__file__).parent
    calls = [
        path.name
        for path in root.rglob("*.py")
        if "tests" not in path.parts
        for name in ("urlopen(", "build_opener(", "http.client", "import requests", "import urllib3")
        for _ in range(path.read_text(encoding="utf-8").count(name))
    ]
    assert calls == ["auth.py"]  # the build_opener call inside open_url
