"""The request parser every Ninja mount uses: a body is read as JSON only when it says it is JSON.

⚠️ LOAD-BEARING — the only server-side defence against login CSRF. Accepting
another content type, or a mount built without this parser, reopens it with no
other test failing. Contract test: epicurrents/tests/test_json_parser.py.

django-ninja's own parser runs ``json.loads`` on whatever arrives. A browser
sends a ``text/plain`` form to another site without asking that site first, so
a page anywhere could post a body that parses as credentials to ``POST /login``
and leave the visitor's browser signed in to the page author's account; the
session-CSRF chokepoint (epicurrents/auth.py) cannot help there, since a login
has no session yet. A browser asks before it sends ``application/json`` across
origins, and the platform never answers that question with a yes.
"""

from ninja.parser import Parser


class JSONParser(Parser):
    """Refuse a request body whose ``Content-Type`` is not ``application/json``.

    Ninja turns any exception raised here into a 400 "Cannot parse request
    body". Multipart uploads do not pass through ``parse_body``, and neither does
    a view that reads ``request.body`` itself.
    """

    def parse_body(self, request):
        """Return the decoded JSON body, or raise when the request does not declare one."""
        if request.content_type != "application/json":
            raise ValueError("the Content-Type of a request body must be application/json")
        return super().parse_body(request)
