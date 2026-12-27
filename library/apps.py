"""Django app configuration — registers the dataset read-permission extensions, the release gates and the pool groups."""

from django.apps import AppConfig


class LibraryConfig(AppConfig):
    """Django app configuration for the library domain (Collections, Datasets, etc.)."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "library"

    def ready(self):
        from epicurrents.permissions import (
            register_annotate_permission_extension,
            register_federated_read_extension,
            register_read_permission_extension,
            register_read_visibility_gate,
        )
        from library import checks  # noqa: F401  — registers the originals-volume check
        from library.permissions import (
            can_annotate_via_dataset,
            can_read_via_dataset,
            can_read_via_dataset_federated,
            dataset_read_candidate_ids,
            federated_dataset_visible_terms,
            read_via_dataset_batch,
        )
        from library.release import (
            dataset_hidden_from_reader,
            member_hidden_from_reader,
            members_hidden_from_caller,
        )

        # Dataset membership: a can_read AccessRight on a Dataset grants read
        # access to every contained item. This is the platform's only
        # container-share extension — collections are author-private.
        register_read_permission_extension(
            can_read_via_dataset, candidate_ids=dataset_read_candidate_ids, batch=read_via_dataset_batch
        )

        # The right to annotate, along the same route.
        register_annotate_permission_extension(can_annotate_via_dataset)

        # The same rule for a federated peer, which the registry above cannot
        # express: its checkers take a local user, and a peer has none. Both
        # halves are registered together so a listing cannot drift from the
        # per-object answer.
        register_federated_read_extension(
            check=can_read_via_dataset_federated,
            visible_terms=federated_dataset_visible_terms,
        )

        # Release gating. A member of a release-gated dataset is invisible until a
        # release run publishes it and to any request carrying a share token; the
        # gate runs before any grant is read, so every surface that resolves
        # through the permission layer honours it. The dataset itself is hidden
        # from share-token callers so a join link lists no members either.
        # The member gate reads memberships, so it answers for a page through its
        # batch form; the dataset gate reads a field of the row and needs none.
        register_read_visibility_gate(
            "recordings.recording", member_hidden_from_reader, hidden_ids=members_hidden_from_caller
        )
        register_read_visibility_gate("library.dataset", dataset_hidden_from_reader)
        # Media files are members a gated dataset accepts too, under the same
        # rule keyed on the media file's author.
        from django.apps import apps as django_apps

        if django_apps.is_installed("media"):
            register_read_visibility_gate(
                "media.mediafile", member_hidden_from_reader, hidden_ids=members_hidden_from_caller
            )

        # The pool rules are enforced by the endpoints; a rollback of the audit
        # trail restores rows past them, so each pool-related model refuses the
        # rollbacks that would.
        from activity.audit import register_rollback_guard
        from library.rollback_guards import ROLLBACK_GUARD_BATCHES, ROLLBACK_GUARDS

        for model_label, guard in ROLLBACK_GUARDS.items():
            register_rollback_guard(model_label, guard, batch=ROLLBACK_GUARD_BATCHES.get(guard))

        # A member's subject values describe the data subject, and the trail is
        # permanent: it records that they changed, never what they were.
        from activity.audit import register_masked_fields

        register_masked_fields("library.datasetitemsubject", {"values"}, withhold=True)

        # Trash, a dataset's lost members and what closes a dataset stay so across a database restore: membership is a
        # way to a recording.
        from maintenance import closures

        trash = {"deleted_at": closures.CLOSES_WHEN_SET}
        closures.register_closure("library.collection", fields=trash)
        closures.register_closure("library.collectionitem", stamp="added_at", fields=trash)
        closures.register_closure(
            "library.dataset",
            fields=trash
            | {
                "public_listing_id": closures.CLOSES_WHEN_CLEARED,
                "release_gated": closures.CLOSES_WHEN_TRUE,
                "submissions_open": closures.CLOSES_WHEN_FALSE,
            },
        )
        closures.register_closure("library.datasetitem", stamp="added_at")

        # A submission pool's group exists for the pool alone: registering it as
        # dedicated makes the grant, role and group-delete endpoints refuse it.
        from library.pools import POOL_GROUP_KIND, resolve_pool_groups
        from user.dedicated_groups import register_dedicated_group_resolver

        register_dedicated_group_resolver(POOL_GROUP_KIND, resolve_pool_groups)

        from django.conf import settings
        from django.db.models.signals import post_delete, pre_delete

        from library.models import Dataset
        from library.pools import remove_group_with_dataset
        from library.release import clear_erased_assessment_references

        post_delete.connect(remove_group_with_dataset, sender=Dataset, dispatch_uid="library.pool_group_with_dataset")
        # A release run's assessment reference is the runner's free text: it
        # leaves the live row with their account, as it leaves the audit trail.
        pre_delete.connect(
            clear_erased_assessment_references,
            sender=settings.AUTH_USER_MODEL,
            dispatch_uid="library.release_reference_with_author",
        )

        # Art. 15 subject export: snapshots a user authored are their activity
        # record. The manifest itself is deliberately NOT exported — it holds
        # content hashes of other subjects' recordings, and the manifest_hash
        # column already proves what the author sealed without republishing
        # the member list into an export document.
        from user.export import register_export_relation

        register_export_relation(
            "library.datasetsnapshot",
            "author",
            fields=("label", "manifest_hash", "created_at"),
        )
        # A release run a user performed is their activity record. The
        # assessment reference is free text the runner typed, so it is theirs on
        # both subject surfaces: exported under their runs, scrubbed from the
        # permanent trail and cleared on the live row with their account, as
        # AccessRight.assessment_reference is for the giver.
        register_export_relation(
            "library.datasetrelease",
            "author",
            fields=("released_on", "profile_version", "member_count", "assessment_reference", "created_at"),
        )
        # A curator's approval of a member is their activity record: when and
        # that they approved, never which recording, whose hash is another
        # subject's data. The row holds no free text, so nothing to scrub.
        register_export_relation("library.memberapproval", "reviewer", fields=("created_at",))
        # Signing a release run off is the same kind of record: when, and the
        # run's date, never which members it released. No free text, nothing to
        # scrub; the link nulls with the account.
        register_export_relation("library.datasetreleasesignoff", "user", fields=("release", "created_at"))
        # Adding a member to a dataset shares it, so it is the adder's activity record: when, never which object,
        # whose hash may be another subject's data. The link nulls with the account, and the membership then conveys
        # nothing (library.permissions._conveyed_memberships).
        register_export_relation("library.datasetitem", "added_by", fields=("added_at",))
        # A filing's owner repeats the collection's author, whose collections are exported on their own.
        register_export_relation(
            "library.collectionitem",
            "owner",
            omit_reason="Which objects a collection holds; the collections themselves are exported.",
        )
        from activity.erasure import register_subject_pii

        register_subject_pii(
            "library.datasetrelease",
            owner_field="author_id",
            pii_fields={"assessment_reference"},
        )
        # What a user called their collections, datasets, snapshots and tags is free text of theirs and goes from the
        # trail with their account. A folder has no author of its own and goes with its dataset's.
        named = {"name", "description"}
        for label in ("library.collection", "library.dataset", "library.tag"):
            register_subject_pii(label, owner_field="author_id", pii_fields=named)
        register_subject_pii("library.datasetsnapshot", owner_field="author_id", pii_fields={"label"})
        register_subject_pii(
            "library.datasetfolder", owner_field="dataset_id", owner_through="library.dataset", pii_fields={"name"}
        )
