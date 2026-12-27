"""AppConfig for the *example* project.

Every project must define an AppConfig in ``apps.py``.  Key conventions:

- ``name`` must be ``"projects.<project_name>"``.
- ``label`` must be ``"<project_name>"`` (the last dotted segment).  Django
  derives this automatically, but being explicit prevents surprises if the
  default ever changes.  The label is also used as the database table prefix
  (e.g. ``example_recordingnote``).
- ``label`` must not collide with any existing Django app label (``admin``,
  ``auth``, ``recordings``, ``library``, etc.).
- ``ready()`` is the correct place to register EDF middleware classes and
  read-permission extensions.  Always do these imports *inside* ``ready()``
  to avoid circular-import issues at startup.
"""

from django.apps import AppConfig


class ExampleConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "projects.example"
    label = "example"
    requires_platform = ">=0.4,<0.5"

    def ready(self):
        # ── EDF middleware registration ────────────────────────────────────────
        # Import and register any EDF middleware this project contributes.
        # The middleware will be injected into the MiddlewarePipeline used by
        # both the HTTP download API and the FUSE virtual filesystem.
        #
        # NOTE: A register_edf_middleware() extension registry does not exist
        # yet in the core — this is a placeholder showing where you would call
        # it once that registry is added.  For now, projects that need custom
        # EDF middleware should override the RECORDING_PIPELINES setting in
        # their settings.py to point to a custom MiddlewarePipeline factory.
        #
        # from federation.middleware import register_edf_middleware
        # from projects.example.middleware import InstitutionWatermarkMiddleware
        # register_edf_middleware(InstitutionWatermarkMiddleware())

        # ── Read-permission extensions ─────────────────────────────────────────
        # Register a custom read-permission extension if this project needs
        # access-control logic beyond the built-in AccessRight / Dataset checks.
        # The callable receives (user, obj, share_token) and returns
        # ReadAccessTerms(granted=..., apply_middleware=...), stating whether the
        # grant de-identifies; a bare True grants de-identified read, never raw.
        # It is asked about objects of every model, so test isinstance first.
        # It is only consulted when no direct AccessRight row matches. Pass
        # candidate_ids, (user, content_type) -> set of ids or None, so listings
        # can narrow their rows; without it they check every object one by one.
        # Pass batch, (caller, objects) -> {object id: ReadAccessTerms}, so a
        # listing asks the rule once for a page instead of once for each row, and
        # hold it to the callable with assert_batch_read_parity from
        # epicurrents/tests/read_parity.py. manage.py check names a registration
        # missing either (epicurrents.W040, epicurrents.W041).
        #
        # from epicurrents.permissions import register_read_permission_extension
        # from projects.example.permissions import (
        #     can_read_via_project_rule,
        #     project_rule_batch,
        #     project_rule_candidate_ids,
        # )
        # register_read_permission_extension(
        #     can_read_via_project_rule, candidate_ids=project_rule_candidate_ids, batch=project_rule_batch
        # )

        # ── GDPR audit-payload handling ────────────────────────────────────────
        # Every project model is audited automatically, so fields that carry
        # personal data need one of two registrations (see AGENTS.md →
        # "Personal data in audited models must be registered for erasure"):
        #
        # - register_subject_pii: fields identifying a platform *user*, keyed
        #   by a user FK — scrubbed from audit payloads on account erasure.
        # - register_masked_fields: credentials (masked, a keyed digest that
        #   still shows a change) and data-subject identifiers with no user FK
        #   (patient names, clinical free text), which are withheld: a digest
        #   of a guessable value is a confirmation oracle.
        #
        # RecordingNote demonstrates the second case: clinical notes and the
        # site identifier concern the recording's subject, not a platform
        # account, so withholding is the only lever that keeps them out of the
        # permanent audit trail.
        from activity.audit import register_masked_fields

        register_masked_fields("example.recordingnote", {"notes", "site_id"}, withhold=True)

        # Subject-access export. `notes` and `site_id` are registered as masked
        # fields above, so the export drops them even if named here — the review
        # timestamps are what belongs to the reviewer.
        from user.export import register_export_relation

        register_export_relation(
            "example.recordingnote",
            "reviewed_by",
            fields=("reviewed_at", "created_at", "modified_at"),
        )

        # ── Closures ───────────────────────────────────────────────────────────
        # A database restore brings back what was deleted, revoked or closed since
        # the backup. Every model of yours takes one of these, or `manage.py check`
        # warns (maintenance.W002; see AGENTS.md → "What was closed stays closed
        # across a restore"):
        #
        # - register_closure: rows whose deletion must stand, or whose fields
        #   close something, e.g. fields={"status": closures.closes_at("closed")}.
        # - register_nothing_to_close: rows a restore may bring back as they were.
        #
        # A deleted note is clinical text somebody removed, so it is deleted again.
        from maintenance import closures

        closures.register_closure("example.recordingnote")
