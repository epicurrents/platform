"""Shared pieces for requests the platform sends out."""

import urllib.request


class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A urllib handler that follows no redirect: the 3xx answer reaches the caller as an ``HTTPError``.

    urllib follows a redirect to any address and copies the ``Authorization``
    header to it, so whoever answers decides where the request and its
    credential go next.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Name no request to follow the redirect with."""
        return
