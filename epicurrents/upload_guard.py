"""Refusing a large upload from a caller without an account before its body is read.

Django parses a multipart body when something first touches ``request.POST`` or
``request.FILES``, and streams every file part to a temporary file on the way.
Ninja resolves a view's ``File(...)`` parameters before the view runs, so an
upload route wrote the whole body to disk and only then answered 401: up to
2 GiB per request behind the shipped proxy, from anyone (2a-06, 5d-04). Nothing
in Django caps a file part.

:class:`AnonymousUploadMiddleware` holds such a caller to the bound every other
body already has, ``DATA_UPLOAD_MAX_MEMORY_SIZE``. It reads the declared length,
which the WSGI layer never reads past. A smaller body goes on and is answered by
the route, so a project endpoint that takes a small file from a visitor without
an account keeps working. The rule covers every path rather than a list of
upload routes, so a project's or a plugin's is covered the day it is added.
"""

from django.conf import settings
from django.http import JsonResponse

from epicurrents.security_log import get_client_ip, log_security_event

#: The bound where a project turned Django's own off with ``None``: that lifts the cap on form fields, and must not
#: open the disk to a caller without an account.
_FALLBACK_LIMIT = 10 * 1024 * 1024


def _limit() -> int:
    configured = settings.DATA_UPLOAD_MAX_MEMORY_SIZE
    return _FALLBACK_LIMIT if configured is None else configured


class AnonymousUploadMiddleware:
    """Answer 401 to a multipart body over ``DATA_UPLOAD_MAX_MEMORY_SIZE`` from a caller with no session.

    Reads ``request.user``, so it runs after ``AuthenticationMiddleware``. A
    route that authenticates by something else, a token in a header for one,
    counts as anonymous here. It runs after the throttle, which counts the
    refusal against the caller's IP on an API path. It
    runs before anything that may read the body, and before the audit
    middleware, so a flood writes no ``Activity`` rows.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.content_type == "multipart/form-data":
            try:
                declared = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                # Django reads such a body as empty.
                declared = 0
            if declared > _limit() and not request.user.is_authenticated:
                log_security_event("upload.anonymous_refused", ip=get_client_ip(request), declared_bytes=declared)
                return JsonResponse({"detail": "Authentication credentials were not provided"}, status=401)
        return self.get_response(request)
