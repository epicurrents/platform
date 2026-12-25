"""The production web container's gunicorn logger: request paths as the client sent them, without the query string.

gunicorn's own ``%(U)s`` is the decoded path, so a ``%0A`` in a URL ends the log line and whatever follows it reads as a
line of its own. Its ``%(u)s`` is the user name of a Basic ``Authorization`` header, decoded the same way, which nothing
here authenticates. And its error log names a failed request with its query, where a ``?share_token=`` is a credential.
Named by ``--logger-class`` in ``docker-compose.prod.yml``.
"""

from gunicorn.glogging import Logger as GunicornLogger


def logged_path(uri: str) -> str:
    """*uri* up to its query string, still percent-encoded, with anything but printable ASCII escaped."""
    path = uri.partition("?")[0]
    return "".join(char if " " < char <= "~" else f"\\x{ord(char):02x}" for char in path)


class Logger(GunicornLogger):
    """gunicorn's logger, with ``%(U)s`` and the error log's request path taken from :func:`logged_path`, and no user."""

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        atoms["U"] = logged_path(environ.get("RAW_URI", ""))
        atoms["u"] = "-"
        return atoms

    def exception(self, msg, *args, **kwargs):
        """Log *msg* as gunicorn does; its one use with a string argument passes the request's URI."""
        super().exception(msg, *(logged_path(arg) if isinstance(arg, str) else arg for arg in args), **kwargs)
