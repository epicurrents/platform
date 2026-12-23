"""Notifications Celery tasks — single delivery path for web push.

``send_push_to_user`` is the only entry point.  Other apps import it
and call ``.delay(...)`` from their own Celery tasks or signal
handlers; this app does not decide *when* to notify anyone.
"""

import json
import logging

import requests
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded

logger = logging.getLogger(__name__)

#: Seconds to wait for a push service to connect, and then for each read of its answer.
PUSH_TIMEOUT = 5
#: Seconds one task may spend on all of a user's subscriptions. The workers that ingest recordings run these tasks
#: too, and an endpoint that trickles its answer never reaches ``PUSH_TIMEOUT``.
PUSH_TASK_LIMIT = 30
#: Bytes of an answer that are read; it is only ever logged.
_ANSWER_LIMIT = 4096


class PushSession(requests.Session):
    """The HTTP session pushes go out on: no redirect is followed and an answer is read only up to a limit.

    The address of a subscription is whatever its owner sent, and the guard
    checks that address alone. A followed redirect would carry the request to an
    internal one (1-05).
    """

    def request(self, method, url, **kwargs):
        """Send the request, leaving a 3xx as the answer and the rest of a long body unread."""
        kwargs.update(allow_redirects=False, stream=True)
        response = super().request(method, url, **kwargs)
        try:
            # requests has no public bounded read, and `iter_content` turns a failed read into its own exceptions.
            response._content = next(response.iter_content(_ANSWER_LIMIT), b"")
        finally:
            response.close()
        return response

    def get_redirect_target(self, resp):
        """Name no target: with one, requests reads the whole answer to prepare a next request it will not send."""
        return


@shared_task(soft_time_limit=PUSH_TASK_LIMIT, time_limit=PUSH_TASK_LIMIT + 10)
def send_push_to_user(user_id: int, title: str, body: str, data: dict | None = None):
    """Send a web push notification to all active subscriptions for a user.

    Silently skips if WEBPUSH_VAPID_PRIVATE_KEY is not configured (e.g. during
    development without VAPID keys set up). Stale subscriptions that respond
    with HTTP 410 Gone are automatically deleted.

    Each endpoint is put to the SSRF guard again, since what its name resolves
    to may have changed since it subscribed. An endpoint that is refused, slow
    or unreachable costs only its own delivery.
    """
    from django.conf import settings
    from pywebpush import WebPushException, webpush

    from epicurrents.security_log import log_security_event
    from federation.auth import check_url_is_safe
    from notifications.models import MAX_SUBSCRIPTIONS_PER_USER, PushSubscription

    private_key = getattr(settings, "WEBPUSH_VAPID_PRIVATE_KEY", "")
    if not private_key:
        logger.debug("send_push_to_user: WEBPUSH_VAPID_PRIVATE_KEY not set — skipping")
        return {"sent": 0, "stale": 0}

    vapid_claims = {"sub": getattr(settings, "WEBPUSH_VAPID_SUBJECT", "mailto:admin@localhost")}
    payload = json.dumps({"title": title, "body": body, **(data or {})})

    # Newest first: a browser that is in use answers, and an endpoint that spends the time limit costs older ones.
    subscriptions = list(PushSubscription.objects.filter(user_id=user_id).order_by("-pk")[:MAX_SUBSCRIPTIONS_PER_USER])
    sent = 0
    stale_ids = []

    for sub in subscriptions:
        try:
            try:
                check_url_is_safe(sub.endpoint)
            except ValueError:
                log_security_event("notifications.endpoint_refused", actor_id=user_id, subscription_id=sub.pk)
                continue
            webpush(
                subscription_info={
                    "endpoint": sub.endpoint,
                    "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                },
                data=payload,
                vapid_private_key=private_key,
                # A copy: webpush writes the endpoint's origin into the claims as their audience, and a claim made
                # out to one push service is refused by the next.
                vapid_claims=dict(vapid_claims),
                timeout=PUSH_TIMEOUT,
                requests_session=PushSession(),
            )
            sent += 1
        except SoftTimeLimitExceeded:
            logger.error("send_push_to_user: user=%d ran out of time at subscription %d", user_id, sub.pk)
            break
        except WebPushException as exc:
            response = getattr(exc, "response", None)
            status = response.status_code if response is not None else None
            if status in (404, 410):
                # Subscription has expired or been revoked by the push service.
                stale_ids.append(sub.pk)
            else:
                # The status alone: the message quotes the answer, whose text the endpoint chooses.
                logger.error("send_push_to_user: delivery failed for subscription %d (status=%s)", sub.pk, status)
        except Exception as exc:
            # Whatever a stored row or an endpoint makes the libraries raise, the user's other browsers still get
            # theirs. The type alone: the message can carry the endpoint, which addresses one person's browser.
            logger.error("send_push_to_user: subscription %d not reached (%s)", sub.pk, type(exc).__name__)

    if stale_ids:
        # Audit attribution: only the stale-cleanup branch opens an
        # audited scope. Wrapping the whole task body would inflate the
        # Activity table with one row per push send — those are
        # operational telemetry, not user-data state changes. Each
        # removed PushSubscription fires pre_delete inside the scope and
        # lands as a DELETE ObjectChangeLog entry. user_id rides on
        # metadata rather than as a generic-FK target so the cleanup
        # does not need a separate User SELECT.
        from activity.models import Activity
        from activity.system_activity import with_system_activity

        with with_system_activity(
            "notifications.subscription.purge_stale",
            interface=Activity.Interface.CELERY,
            metadata={"user_id": user_id, "count": len(stale_ids)},
        ):
            PushSubscription.objects.filter(pk__in=stale_ids).delete()
        logger.info("send_push_to_user: removed %d stale subscription(s)", len(stale_ids))

    logger.info(
        "send_push_to_user: user=%d sent=%d stale=%d",
        user_id,
        sent,
        len(stale_ids),
    )
    return {"sent": sent, "stale": len(stale_ids)}
