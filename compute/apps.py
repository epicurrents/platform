"""Compute app — server-side scientific Python services.

Houses numerical computations that require native compiled extensions
(MNE-C, SciPy LAPACK/BLAS, etc.) and therefore cannot run in the
browser via Pyodide.

Current modules
---------------
``compute.eeg``
    EEG-specific computations.  The first resident is forward-model
    generation: given a standard electrode montage and a spherical head
    model, ``compute_eeg_lead_field`` produces the lead field matrix that
    the browser-side sLORETA / eLORETA / dipole Pyodide script needs for
    the inverse step.

Adding new modules
------------------
Add a sub-package (e.g. ``compute/emg/``) and expose its entry points
through the ``compute/api/v1/ninja.py`` router.  No models are required
for pure computation; add a ``*Cache`` model only when pre-computed
results should be persisted and served to clients.
"""

from django.apps import AppConfig


class ComputeConfig(AppConfig):
    """Django app configuration for server-side scientific computation."""

    default_auto_field = "django.db.models.BigAutoField"
    label = "compute"
    name = "compute"

    def ready(self) -> None:
        # Wire the concrete signal loader into the execution layer's injectable seam
        # (compute.tasks._load_window). Registered here, not at import time, so the
        # loader module — and MNE, which it imports lazily — is not pulled in until
        # the app registry is ready. Tests can override it via set_signal_loader.
        from .signal_loader import load_signal_window
        from .tasks import set_signal_loader

        set_signal_loader(load_signal_window)

        # A run's findings are computed from the signal, not transcribed from it, so
        # they stay readable under a de-identifying grant. Registered rather than
        # imported by ``annotations``, which must not depend on its producers.
        from annotations.redaction import register_exempt_rows

        from .redaction import machine_produced_event_ids

        register_exempt_rows(machine_produced_event_ids)

        # The post-ingest pipeline: reconstruction stages and derive jobs, tracked in this app's ledgers. Registered
        # rather than imported by ``recordings``, which owns the status they drive and must not depend on compute.
        from recordings.lifecycle import register_lifecycle_provider

        from .lifecycle import PROVIDER

        register_lifecycle_provider(PROVIDER)

        # A cache entry owns a file a cascade would orphan; the run audit is an append-only chain of its own, kept out
        # of the change log (activity.signals.EXCLUDED_LABELS).
        from activity.audit import register_rollback_delete_barrier, register_rollback_guard

        register_rollback_delete_barrier("compute.artifactcacheentry")
        register_rollback_guard(
            "compute.pipelinerunaudit", lambda change, existing_obj: "The pipeline run audit is append-only."
        )
