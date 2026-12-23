"""Tests for notifications.tasks — send_push_to_user."""

import base64
import gzip
import http.server
import json
import socket
import threading
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import override_settings
from pywebpush import WebPushException

from notifications.models import PushSubscription
from notifications.tasks import PushSession, send_push_to_user

# webpush is imported inside send_push_to_user, so we patch at its source module.
_WEBPUSH_PATH = "pywebpush.webpush"


@pytest.mark.django_db
class TestSendPushToUser:
    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="")
    def test_skips_when_no_vapid_key(self, user):
        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/sub/1",
            p256dh="key",
            auth="auth",
        )
        result = send_push_to_user(user_id=user.pk, title="Test", body="body")
        assert result == {"sent": 0, "stale": 0}

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_sends_to_all_user_subscriptions(self, user):
        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/sub/1",
            p256dh="key1",
            auth="auth1",
        )
        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/sub/2",
            p256dh="key2",
            auth="auth2",
        )
        with patch(_WEBPUSH_PATH) as mock_webpush:
            result = send_push_to_user(user_id=user.pk, title="T", body="B")
        assert mock_webpush.call_count == 2
        assert result["sent"] == 2
        assert result["stale"] == 0

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_removes_stale_410_subscriptions(self, user):
        sub = PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/gone",
            p256dh="key",
            auth="auth",
        )
        mock_response = MagicMock()
        mock_response.status_code = 410
        exc = WebPushException("Gone", response=mock_response)

        with patch(_WEBPUSH_PATH, side_effect=exc):
            result = send_push_to_user(user_id=user.pk, title="T", body="B")

        assert result["stale"] == 1
        assert not PushSubscription.objects.filter(pk=sub.pk).exists()

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_removes_stale_404_subscriptions(self, user):
        sub = PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/notfound",
            p256dh="key",
            auth="auth",
        )
        mock_response = MagicMock()
        mock_response.status_code = 404
        exc = WebPushException("Not Found", response=mock_response)

        with patch(_WEBPUSH_PATH, side_effect=exc):
            result = send_push_to_user(user_id=user.pk, title="T", body="B")

        assert result["stale"] == 1
        assert not PushSubscription.objects.filter(pk=sub.pk).exists()

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_non_410_error_does_not_remove_subscription(self, user):
        sub = PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/error",
            p256dh="key",
            auth="auth",
        )
        mock_response = MagicMock()
        mock_response.status_code = 500
        exc = WebPushException("Server Error", response=mock_response)

        with patch(_WEBPUSH_PATH, side_effect=exc):
            result = send_push_to_user(user_id=user.pk, title="T", body="B")

        assert result["stale"] == 0
        assert PushSubscription.objects.filter(pk=sub.pk).exists()

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_no_subscriptions_returns_zero_counts(self, user):
        with patch(_WEBPUSH_PATH) as mock_webpush:
            result = send_push_to_user(user_id=user.pk, title="T", body="B")
        mock_webpush.assert_not_called()
        assert result == {"sent": 0, "stale": 0}

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_payload_includes_title_body_and_data(self, user):
        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/sub",
            p256dh="key",
            auth="auth",
        )
        import json

        with patch(_WEBPUSH_PATH) as mock_webpush:
            send_push_to_user(
                user_id=user.pk,
                title="Recording ready",
                body="Your file is done.",
                data={"type": "recording_ready", "recording_id": 42},
            )
        call_kwargs = mock_webpush.call_args[1]
        payload = json.loads(call_kwargs["data"])
        assert payload["title"] == "Recording ready"
        assert payload["body"] == "Your file is done."
        assert payload["type"] == "recording_ready"
        assert payload["recording_id"] == 42


@pytest.mark.django_db
class TestStaleSubscriptionAudit:
    """Stale-subscription cleanup must produce an audit trail.

    Successful pushes are deliberately not wrapped in `with_system_activity`
    (operational telemetry); only when at least one subscription was found
    stale does the cleanup open an audited scope.
    """

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_stale_cleanup_creates_celery_activity_row(self, user):
        from activity.models import Activity

        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/gone",
            p256dh="key",
            auth="auth",
        )
        mock_response = MagicMock()
        mock_response.status_code = 410
        exc = WebPushException("Gone", response=mock_response)

        with patch(_WEBPUSH_PATH, side_effect=exc):
            send_push_to_user(user_id=user.pk, title="T", body="B")

        activity = (
            Activity.objects.filter(
                verb="notifications.subscription.purge_stale",
                interface=Activity.Interface.CELERY,
            )
            .order_by("-created_at")
            .first()
        )
        assert activity is not None
        # user_id rides on metadata, not as a target — the cleanup task
        # does not load the User instance.
        assert activity.target_object_id == ""
        assert activity.target_content_type is None
        assert activity.metadata == {"user_id": user.pk, "count": 1}

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_stale_subscription_delete_audit_row(self, user):
        from django.contrib.contenttypes.models import ContentType

        from activity.models import Activity, ObjectChangeLog

        sub = PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/gone",
            p256dh="key",
            auth="auth",
        )
        sub_pk = sub.pk
        mock_response = MagicMock()
        mock_response.status_code = 410
        exc = WebPushException("Gone", response=mock_response)

        with patch(_WEBPUSH_PATH, side_effect=exc):
            send_push_to_user(user_id=user.pk, title="T", body="B")

        delete_rows = list(
            ObjectChangeLog.objects.filter(
                content_type=ContentType.objects.get_for_model(PushSubscription),
                object_id=str(sub_pk),
                action=ObjectChangeLog.ACTION_DELETE,
            )
        )
        assert len(delete_rows) == 1
        parent = Activity.objects.filter(verb="notifications.subscription.purge_stale").latest("created_at")
        assert delete_rows[0].activity_id == parent.pk

    @override_settings(WEBPUSH_VAPID_PRIVATE_KEY="fake-private-key")
    def test_successful_push_does_not_open_activity_scope(self, user):
        from activity.models import Activity

        PushSubscription.objects.create(
            user=user,
            endpoint="https://push.example.com/ok",
            p256dh="key",
            auth="auth",
        )
        with patch(_WEBPUSH_PATH):
            send_push_to_user(user_id=user.pk, title="T", body="B")

        assert not Activity.objects.filter(verb="notifications.subscription.purge_stale").exists()


class _Endpoint(http.server.BaseHTTPRequestHandler):
    """A push endpoint that answers by path and records what it was asked."""

    hits: list[tuple[str, str]] = []

    def do_POST(self):
        self.hits.append((self.path, self.headers.get("Authorization", "")))
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/redirect":
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/internal")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/broken-redirect":
            self.send_response(302)
            self.send_header("Location", "/internal")
            self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(gzip.compress(b"x" * 100_000)[:50])
            return
        if self.path == "/large":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"x" * 100_000)
            return
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.django_db
class TestDelivery:
    """What goes over the wire, with ``webpush`` itself unpatched."""

    @pytest.fixture
    def endpoint(self, settings):
        """The URL of a local push service, which the guard is told to admit."""
        settings.FEDERATION_ALLOW_PRIVATE_PEER_URLS = False
        settings.FEDERATION_ALLOWED_PEER_CIDRS = ["127.0.0.0/8"]
        key = ec.generate_private_key(ec.SECP256R1())
        settings.WEBPUSH_VAPID_PRIVATE_KEY = _b64(key.private_numbers().private_value.to_bytes(32, "big"))
        _Endpoint.hits = []
        server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), _Endpoint)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}"
        server.shutdown()
        server.server_close()

    def _subscribe(self, user, url):
        public = ec.generate_private_key(ec.SECP256R1()).public_key()
        point = public.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return PushSubscription.objects.create(user=user, endpoint=url, p256dh=_b64(point), auth=_b64(b"0" * 16))

    def test_a_redirect_is_not_followed(self, user, endpoint):
        self._subscribe(user, f"{endpoint}/redirect")
        assert send_push_to_user(user.pk, "T", "B") == {"sent": 0, "stale": 0}
        assert [path for path, _ in _Endpoint.hits] == ["/redirect"]

    def test_the_body_of_a_redirect_is_not_read_whole(self, user, endpoint):
        self._subscribe(user, f"{endpoint}/a")
        self._subscribe(user, f"{endpoint}/broken-redirect")
        assert send_push_to_user(user.pk, "T", "B")["sent"] == 1

    @pytest.mark.parametrize("p256dh", ["", "bm90IGEga2V5"])
    def test_a_malformed_row_costs_only_its_own_delivery(self, user, endpoint, p256dh):
        self._subscribe(user, f"{endpoint}/a")
        PushSubscription.objects.create(user=user, endpoint=f"{endpoint}/b", p256dh=p256dh, auth="")
        assert send_push_to_user(user.pk, "T", "B")["sent"] == 1

    def test_the_answer_of_an_endpoint_is_not_logged(self, user, endpoint, caplog):
        self._subscribe(user, f"{endpoint}/large")
        send_push_to_user(user.pk, "T", "B")
        assert "status=500" in caplog.text
        assert "xxx" not in caplog.text

    def test_a_long_answer_is_read_up_to_the_limit(self, endpoint):
        response = PushSession().post(f"{endpoint}/large", data=b"", timeout=5)
        assert response.status_code == 500
        assert len(response.content) == 4096

    def test_an_endpoint_the_guard_refuses_at_send_time_is_skipped(self, user, endpoint, settings, caplog):
        self._subscribe(user, f"{endpoint}/a")
        settings.FEDERATION_ALLOWED_PEER_CIDRS = []
        assert send_push_to_user(user.pk, "T", "B")["sent"] == 0
        assert _Endpoint.hits == []
        assert "notifications.endpoint_refused" in caplog.text

    def test_an_unreachable_endpoint_costs_only_its_own_delivery(self, user, endpoint, caplog):
        self._subscribe(user, f"{endpoint}/a")
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            unreachable = f"http://127.0.0.1:{closed.getsockname()[1]}/secret-path"
            self._subscribe(user, unreachable)
            assert send_push_to_user(user.pk, "T", "B")["sent"] == 1
        assert "secret-path" not in caplog.text
        assert PushSubscription.objects.filter(endpoint=unreachable).exists()

    def test_each_endpoint_gets_a_token_made_out_to_it(self, user, endpoint):
        other = endpoint.replace("127.0.0.1", "127.0.0.2")
        self._subscribe(user, f"{endpoint}/a")
        self._subscribe(user, f"{other}/b")
        assert send_push_to_user(user.pk, "T", "B")["sent"] == 2
        audiences = {}
        for path, header in _Endpoint.hits:
            claims = header.split("t=")[1].split(",")[0].split(".")[1]
            audiences[path] = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["aud"]
        assert audiences == {"/a": endpoint, "/b": other}

    def test_the_time_limit_ends_the_sends_and_still_removes_stale_rows(self, user, endpoint):
        self._subscribe(user, f"{endpoint}/oldest")
        self._subscribe(user, f"{endpoint}/slow")
        gone = self._subscribe(user, f"{endpoint}/gone")
        failures = [WebPushException("Gone", response=MagicMock(status_code=410)), SoftTimeLimitExceeded()]
        with patch(_WEBPUSH_PATH, side_effect=failures) as webpush:
            assert send_push_to_user(user.pk, "T", "B") == {"sent": 0, "stale": 1}
        assert webpush.call_count == 2
        assert not PushSubscription.objects.filter(pk=gone.pk).exists()
