"""Tests for ``epicurrents.middleware.SecurityHeadersMiddleware``.

The middleware reads its policy from settings at instantiation, so each case
constructs it inside an ``override_settings`` block rather than going through
the test client (whose middleware stack is built once with the test settings).
"""

from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from epicurrents.middleware import SecurityHeadersMiddleware


def _response(**setting_overrides):
    """Run the middleware under the given settings and return the response."""
    with override_settings(**setting_overrides):
        mw = SecurityHeadersMiddleware(lambda request: HttpResponse("ok"))
        return mw(RequestFactory().get("/"))


def test_csp_is_report_only_by_default():
    resp = _response(CONTENT_SECURITY_POLICY="default-src 'self'", CSP_REPORT_ONLY=True)
    assert resp["Content-Security-Policy-Report-Only"] == "default-src 'self'"
    assert "Content-Security-Policy" not in resp


def test_csp_enforced_when_report_only_off():
    resp = _response(CONTENT_SECURITY_POLICY="default-src 'self'", CSP_REPORT_ONLY=False)
    assert resp["Content-Security-Policy"] == "default-src 'self'"
    assert "Content-Security-Policy-Report-Only" not in resp


def test_permissions_policy_emitted():
    resp = _response(PERMISSIONS_POLICY="camera=(), microphone=()")
    assert resp["Permissions-Policy"] == "camera=(), microphone=()"


def test_no_headers_when_policies_empty():
    """Development default: empty policy strings mean the middleware is inert."""
    resp = _response(CONTENT_SECURITY_POLICY="", PERMISSIONS_POLICY="", CSP_REPORT_ONLY=True)
    assert "Content-Security-Policy" not in resp
    assert "Content-Security-Policy-Report-Only" not in resp
    assert "Permissions-Policy" not in resp


def test_does_not_clobber_upstream_header():
    """A policy set upstream (proxy / plugin) is preserved via setdefault."""
    with override_settings(CONTENT_SECURITY_POLICY="default-src 'self'", CSP_REPORT_ONLY=False):

        def get_response(request):
            r = HttpResponse("ok")
            r["Content-Security-Policy"] = "default-src 'none'"
            return r

        mw = SecurityHeadersMiddleware(get_response)
        resp = mw(RequestFactory().get("/"))
    assert resp["Content-Security-Policy"] == "default-src 'none'"


class TestProductionCspBaseline:
    """Pins the directives the shipped SPA actually needs to render.

    The default policy is not decoration: it is enforced in production, and a
    directive that is too narrow fails silently in the browser rather than in
    any test here. That is how `connect-src 'self'` shipped and left a production
    deployment with no icons at all — the page worked, the console did not, and
    nothing server-side was wrong.
    """

    def _directive(self, name):
        from epicurrents.settings import production

        for part in production.CONTENT_SECURITY_POLICY.split(";"):
            part = part.strip()
            if part.startswith(f"{name} "):
                return part
        raise AssertionError(f"{name} is absent from the production CSP baseline")

    def test_connect_src_allows_data_uris_for_icons(self):
        # WebAwesome fetches every <wa-icon> from a data:image/svg+xml URL so it
        # can run its fill mutator, and fetch is governed by connect-src rather
        # than img-src. Drop this and the entire icon set disappears.
        assert "data:" in self._directive("connect-src")

    def test_connect_src_names_no_external_origin(self):
        # The point of the tightening that introduced the bug. data: and 'self'
        # reach no host; anything else here is a third-party connection from a
        # deployment that may hold PHI.
        directive = self._directive("connect-src")
        assert "http://" not in directive
        assert "https://" not in directive

    def test_img_src_still_allows_data_and_blob(self):
        directive = self._directive("img-src")
        assert "data:" in directive
        assert "blob:" in directive

    def test_object_src_is_none_and_frames_are_denied(self):
        assert self._directive("object-src") == "object-src 'none'"
        assert self._directive("frame-ancestors") == "frame-ancestors 'none'"

    def test_no_inline_script_runs(self):
        assert self._directive("script-src") == "script-src 'self' 'wasm-unsafe-eval'"

    def test_the_applications_page_has_no_script_the_policy_would_refuse(self):
        """An inline script or handler added to index.html would work on the dev server and fail in production only."""
        import re
        from pathlib import Path

        from django.conf import settings

        frontend = Path(settings.BASE_DIR) / "frontend"
        html = (frontend / "index.html").read_text()
        tags = re.findall(r"<script\b[^>]*>", html)
        assert tags
        assert all(" src=" in tag for tag in tags)
        assert not re.search(r"\son\w+=", html)
        assert "/boot.js" in html
        assert (frontend / "public" / "boot.js").is_file()


class TestInlineScriptNonce:
    @staticmethod
    def _page(**overrides):
        from epicurrents.csp import with_inline_scripts

        with override_settings(**overrides):
            return with_inline_scripts(lambda nonce: HttpResponse(nonce))

    def test_the_policy_names_the_nonce_the_page_was_given(self):
        policy = "default-src 'self'; script-src 'self'; object-src 'none'"
        first = self._page(CONTENT_SECURITY_POLICY=policy, CSP_REPORT_ONLY=False)
        second = self._page(CONTENT_SECURITY_POLICY=policy, CSP_REPORT_ONLY=False)
        nonce = first.content.decode()
        assert len(nonce) >= 22
        assert nonce != second.content.decode()
        assert first["Content-Security-Policy"] == (
            f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; object-src 'none'"
        )

    def test_report_only_stays_report_only(self):
        response = self._page(CONTENT_SECURITY_POLICY="script-src 'self'", CSP_REPORT_ONLY=True)
        assert "'nonce-" in response["Content-Security-Policy-Report-Only"]
        assert "Content-Security-Policy" not in response

    def test_a_deployment_that_allows_inline_scripts_is_left_as_it_is(self):
        """A nonce would make the browser ignore the allowance."""
        policy = "script-src 'self' 'unsafe-inline'"
        response = self._page(CONTENT_SECURITY_POLICY=policy, CSP_REPORT_ONLY=False)
        assert response["Content-Security-Policy"] == policy

    def test_no_policy_adds_none(self):
        assert "Content-Security-Policy" not in self._page(CONTENT_SECURITY_POLICY="", CSP_REPORT_ONLY=False)
