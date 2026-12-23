"""Django app configuration — runs ``assert_local_keys_consistent`` at startup."""

from django.apps import AppConfig


class FederationConfig(AppConfig):
    """Django app configuration for inter-instance federated data sharing."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "federation"

    def ready(self):
        # Fail fast on a half-completed key rotation (env file edited but
        # service not restarted, or vice versa).  No-op when federation is
        # not configured, so non-federated deployments are unaffected.
        from federation.auth import assert_local_keys_consistent

        assert_local_keys_consistent()

        # The audit log is append-only and kept out of the change log (activity.signals.EXCLUDED_LABELS); a copy
        # written before that is never deleted or restored by rollback (3a-04). A peer's key and trust are set by the
        # key fetch and the superuser's fingerprint check, which a rollback would skip.
        from activity.audit import field_change_guard, register_rollback_guard

        register_rollback_guard("federation.federationauditlog", refuse_audit_log_rollback)
        register_rollback_guard(
            "federation.federatedpeer",
            field_change_guard(
                ("public_key", "public_key_next", "is_trusted"),
                "A rollback cannot change a peer's keys or trust; refresh the key or set trust through the peer API.",
            ),
        )

        # A peer removed or no longer trusted stays so across a database restore.
        from maintenance import closures

        closures.register_closure("federation.federatedpeer", fields={"is_trusted": closures.CLOSES_WHEN_FALSE})


def refuse_audit_log_rollback(change, existing_obj) -> str:
    """The rollback guard for ``federation.federationauditlog``: every rollback is refused."""
    return "The federation audit log is append-only; only its retention prune removes a row."
