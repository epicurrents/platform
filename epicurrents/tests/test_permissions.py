"""Tests for epicurrents.permissions — can_modify_object, can_read_object, can_write_object,
get_read_access_result, ReadAccessTerms."""

import pytest
from django.contrib.contenttypes.models import ContentType

from conftest import recording_hash
from epicurrents.models import AccessRight
from epicurrents.permissions import (
    ReadAccessTerms,
    can_annotate_object,
    can_modify_object,
    can_read_object,
    can_write_object,
    ensure_can_annotate_object,
    get_federated_read_access_result,
    get_read_access_result,
)


def _make_access_right(recording, giver, *, target=None, group=None, token=None, **flags):
    ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct,
        object_id=str(recording.pk),
        access_giver=giver,
        access_target=target,
        access_target_group=group,
        public_share_token=token,
        **flags,
    )


@pytest.mark.django_db
class TestCanModifyObject:
    def test_superuser_always_allowed(self, superuser, make_user):
        other = make_user(username="other")
        # Create a dummy object whose author is `other`
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=other)
        assert can_modify_object(superuser, recording) is True

    def test_author_allowed(self, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_modify_object(user, recording) is True

    def test_non_author_denied(self, user, make_user):
        other = make_user(username="other")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_modify_object(other, recording) is False

    def test_unauthenticated_denied(self):
        from unittest.mock import MagicMock

        anon = MagicMock()
        anon.is_authenticated = False
        # Use a simple object
        assert can_modify_object(None, object()) is False
        assert can_modify_object(anon, object()) is False

    def test_none_user_denied(self):
        assert can_modify_object(None, object()) is False


@pytest.mark.django_db
class TestCanReadObject:
    def test_superuser_always_allowed(self, superuser, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_read_object(superuser, recording) is True

    def test_user_with_read_access_right(self, user, make_user):
        reader = make_user(username="reader")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=reader, can_read=True)
        assert can_read_object(reader, recording) is True

    def test_user_without_access_right_denied(self, user, make_user):
        reader = make_user(username="reader")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_read_object(reader, recording) is False

    def test_expired_access_right_denied(self, user, make_user):
        from django.utils import timezone

        reader = make_user(username="reader")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(
            recording,
            user,
            target=reader,
            can_read=True,
            expires_at=timezone.now() - timezone.timedelta(seconds=1),
        )
        assert can_read_object(reader, recording) is False

    def test_share_token_grants_read(self, user):
        """AccessRight.can_read_with_token is the correct API for token-based checks."""
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, token="mytoken123", can_read=True)
        assert AccessRight.can_read_with_token("mytoken123", recording) is True

    def test_wrong_token_denied(self, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, token="correcttoken", can_read=True)
        assert AccessRight.can_read_with_token("wrongtoken", recording) is False

    def test_group_access_right_grants_read(self, user, make_user):
        from django.contrib.auth.models import Group
        from model_bakery import baker

        reader = make_user(username="reader")
        group = Group.objects.create(name="readers")
        reader.groups.add(group)
        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, group=group, can_read=True)
        assert can_read_object(reader, recording) is True


@pytest.mark.django_db
class TestReadAccessTerms:
    """Unit tests for the ReadAccessTerms dataclass and get_read_access_result."""

    def test_bool_true_when_granted(self):
        assert bool(ReadAccessTerms(granted=True, apply_middleware=False)) is True

    def test_bool_false_when_not_granted(self):
        assert bool(ReadAccessTerms(granted=False)) is False

    def test_a_grant_must_state_its_terms(self):
        # A grant with no stated terms is how an attachment's read came out raw (review finding 0a-01).
        with pytest.raises(TypeError):
            ReadAccessTerms(granted=True)

    def test_a_denial_carries_the_withholding_terms(self):
        assert ReadAccessTerms(granted=False).apply_middleware is True

    def test_superuser_always_granted_without_middleware(self, superuser):
        from model_bakery import baker

        recording = baker.make("recordings.Recording")
        result = get_read_access_result(superuser, recording)
        assert result.granted is True
        assert result.apply_middleware is False

    def test_no_access_right_returns_not_granted(self, user, make_user):
        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        result = get_read_access_result(reader, recording)
        assert result.granted is False

    def test_access_right_without_middleware_flag(self, user, make_user):
        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=reader, can_read=True, apply_middleware=False)
        result = get_read_access_result(reader, recording)
        assert result.granted is True
        assert result.apply_middleware is False

    def test_access_right_with_middleware_flag(self, user, make_user):
        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=reader, can_read=True, apply_middleware=True)
        result = get_read_access_result(reader, recording)
        assert result.granted is True
        assert result.apply_middleware is True

    def test_access_right_created_without_the_flag_de_identifies(self, user, make_user):
        # The model default is True since 2026-09-22: a row created through the
        # ORM with no decision serves de-identified bytes, and raw is the
        # explicit choice. A project fixture or data migration that relied on
        # the old default meaning raw notices here.
        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        row = _make_access_right(recording, user, target=reader, can_read=True)
        assert row.apply_middleware is True
        result = get_read_access_result(reader, recording)
        assert result.granted is True
        assert result.apply_middleware is True

    def test_group_access_right_with_middleware_flag(self, user, make_user):
        from django.contrib.auth.models import Group
        from model_bakery import baker

        reader = make_user()
        group = Group.objects.create(name="mw_readers")
        reader.groups.add(group)
        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, group=group, can_read=True, apply_middleware=True)
        result = get_read_access_result(reader, recording)
        assert result.granted is True
        assert result.apply_middleware is True

    def test_share_token_with_middleware_flag(self, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, token="mwtoken", can_read=True, apply_middleware=True)
        result = get_read_access_result(None, recording, share_token="mwtoken")
        assert result.granted is True
        assert result.apply_middleware is True

    def test_expired_right_not_granted(self, user, make_user):
        from django.utils import timezone

        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(
            recording,
            user,
            target=reader,
            can_read=True,
            apply_middleware=True,
            expires_at=timezone.now() - timezone.timedelta(seconds=1),
        )
        result = get_read_access_result(reader, recording)
        assert result.granted is False

    def test_a_bare_true_from_an_extension_grants_de_identified_read(self, user, make_user):
        """A plain True states no terms, so it grants on the withholding ones (review finding 5e-07)."""
        from epicurrents.permissions import register_read_permission_extension

        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)

        def _always_grant(user, obj, share_token=None):
            return True

        register_read_permission_extension(_always_grant)
        try:
            result = get_read_access_result(reader, recording)
            assert result.granted is True
            assert result.apply_middleware is True
        finally:
            from epicurrents import permissions as _perm_mod

            _perm_mod._READ_PERMISSION_EXTENSIONS.remove(_always_grant)

    def test_extension_can_return_read_result_with_middleware(self, user, make_user):
        """Extensions returning ReadAccessTerms propagate apply_middleware to the caller."""
        from epicurrents.permissions import (
            ReadAccessTerms,
            register_read_permission_extension,
        )

        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)

        def _grant_with_middleware(user, obj, share_token=None):
            return ReadAccessTerms(granted=True, apply_middleware=True)

        register_read_permission_extension(_grant_with_middleware)
        try:
            result = get_read_access_result(reader, recording)
            assert result.granted is True
            assert result.apply_middleware is True
        finally:
            from epicurrents import permissions as _perm_mod

            _perm_mod._READ_PERMISSION_EXTENSIONS.remove(_grant_with_middleware)

    def test_extension_read_result_denied_does_not_grant(self, user, make_user):
        """Extensions returning ReadAccessTerms(granted=False) do not grant access."""
        from epicurrents.permissions import (
            ReadAccessTerms,
            register_read_permission_extension,
        )

        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)

        def _deny(user, obj, share_token=None):
            return ReadAccessTerms(granted=False)

        register_read_permission_extension(_deny)
        try:
            result = get_read_access_result(reader, recording)
            assert result.granted is False
        finally:
            from epicurrents import permissions as _perm_mod

            _perm_mod._READ_PERMISSION_EXTENSIONS.remove(_deny)

    def test_can_read_object_delegates_to_get_read_access_result(self, user, make_user):
        reader = make_user()
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=reader, can_read=True, apply_middleware=True)
        # can_read_object must still return True (bool wrapper)
        assert can_read_object(reader, recording) is True


@pytest.mark.django_db
class TestCanWriteObject:
    def test_author_can_write(self, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_write_object(user, recording) is True

    def test_expired_write_right_denied(self, user, make_user):
        """Expired AccessRight.can_write must not grant access (bug B1 regression guard)."""
        from django.utils import timezone
        from model_bakery import baker

        writer = make_user()
        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(
            recording,
            user,
            target=writer,
            can_read=True,
            can_write=True,
            expires_at=timezone.now() - timezone.timedelta(seconds=1),
        )
        assert can_write_object(writer, recording) is False

    def test_user_with_write_access_right(self, user, make_user):
        writer = make_user(username="writer")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=writer, can_read=True, can_write=True)
        assert can_write_object(writer, recording) is True

    def test_user_with_read_only_cannot_write(self, user, make_user):
        reader = make_user(username="reader")
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        _make_access_right(recording, user, target=reader, can_read=True)
        assert can_write_object(reader, recording) is False

    def test_superuser_can_write(self, superuser, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        assert can_write_object(superuser, recording) is True


@pytest.mark.django_db
class TestFederatedReadExtensions:
    """A peer must be able to reach objects it holds no row of its own on.

    Local read extensions cannot answer for a peer — they take a user, groups and
    a share token, none of which a peer has — so before this registry existed the
    federated resolver saw direct rows only. Sharing a dataset with a peer was
    accepted and conveyed nothing, on the platform's only sharing unit.
    """

    def _make_peer(self, user, url="https://ext-peer.example.com"):
        from federation.models import FederatedPeer

        return FederatedPeer.objects.create(url=url, public_key="B" * 43, is_trusted=True, added_by=user)

    def _register(self, check=None, visible_terms=None):
        """Register a pair, returning an undo that restores what was there before.

        Restores rather than clears: the registry is process-wide and already holds
        library's dataset extension from ``AppConfig.ready()``, so clearing it here
        would quietly disarm dataset sharing for every test that ran afterwards.
        """
        from epicurrents import permissions as _perm_mod
        from epicurrents.permissions import register_federated_read_extension

        previous = list(_perm_mod._FEDERATED_READ_EXTENSIONS)
        register_federated_read_extension(
            check=check or (lambda peer, remote_user_id, obj: None),
            visible_terms=visible_terms or (lambda peer, remote_user_id, content_type: {}),
        )

        def undo():
            _perm_mod._FEDERATED_READ_EXTENSIONS[:] = previous

        return undo

    def test_the_de_identifying_extension_wins_when_two_reach_the_same_object(self, user):
        # Registration order is whatever order AppConfig.ready() ran in, so
        # deciding the tie by it would make what a peer receives depend on
        # INSTALLED_APPS. The listing beside this resolves the same overlap toward
        # de-identification; disagreeing would advertise a de-identified object
        # and then serve the raw bytes.
        from model_bakery import baker

        from epicurrents.permissions import ReadAccessTerms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        undo_raw = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=False))
        undo_clean = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=True))
        try:
            terms = get_federated_read_access_result(peer, "u1", recording)
            assert terms.granted is True
            assert terms.apply_middleware is True
        finally:
            undo_clean()
            undo_raw()

    def test_a_bare_true_reads_as_de_identified_here_too(self, user):
        """One reading of an extension's answer for every resolver: a bare True is never raw."""
        from model_bakery import baker

        from epicurrents.permissions import get_federated_visible_terms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        undo = self._register(
            check=lambda p, r, o: True, visible_terms=lambda p, r, c: {str(recording.pk): True, "999999": False}
        )
        try:
            terms = get_federated_read_access_result(peer, "u1", recording)
            assert (terms.granted, terms.apply_middleware) == (True, True)
            visible = get_federated_visible_terms(peer, "u1", ct)
            assert set(visible) == {str(recording.pk)}
            assert visible[str(recording.pk)].apply_middleware is True
        finally:
            undo()

    def test_extension_grants_when_no_direct_row_exists(self, user):
        from model_bakery import baker

        from epicurrents.permissions import ReadAccessTerms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        undo = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=True))
        try:
            assert get_federated_read_access_result(peer, "u1", recording).granted is True
        finally:
            undo()

    def test_extension_terms_carry_apply_middleware(self, user):
        # The flag decides whether the peer receives de-identified bytes, so an
        # extension that grants without carrying it silently serves raw PHI.
        from model_bakery import baker

        from epicurrents.permissions import ReadAccessTerms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        undo = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=True))
        try:
            assert get_federated_read_access_result(peer, "u1", recording).apply_middleware is True
        finally:
            undo()

    def test_a_direct_row_outranks_an_extension(self, user):
        # The sharer's specific decision about this object wins over anything
        # inherited, matching how the local resolver orders the two.
        from model_bakery import baker

        from epicurrents.permissions import ReadAccessTerms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(recording.pk),
            access_giver=user,
            federated_peer=peer,
            remote_user_id="",
            can_read=True,
            apply_middleware=True,
        )
        undo = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=False))
        try:
            assert get_federated_read_access_result(peer, "u1", recording).apply_middleware is True
        finally:
            undo()

    def test_extension_returning_none_denies(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        undo = self._register(check=lambda p, r, o: None)
        try:
            assert get_federated_read_access_result(peer, "u1", recording).granted is False
        finally:
            undo()

    def test_visibility_gate_precedes_extensions(self, user):
        # A gate hides the object from every caller; an extension must not be able
        # to grant past one, as the direct-row path cannot.
        from model_bakery import baker

        from epicurrents.permissions import ReadAccessTerms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user, status="failed")
        undo = self._register(check=lambda p, r, o: ReadAccessTerms(granted=True, apply_middleware=True))
        try:
            assert get_federated_read_access_result(peer, "u1", recording).granted is False
        finally:
            undo()

    def test_visible_ids_aggregates_registered_extensions(self, user):
        from epicurrents.permissions import get_federated_visible_ids

        peer = self._make_peer(user)
        from epicurrents.permissions import ReadAccessTerms

        undo = self._register(
            visible_terms=lambda p, r, ct: {
                7: ReadAccessTerms(granted=True, apply_middleware=True),
                "8": ReadAccessTerms(granted=True, apply_middleware=True),
            }
        )
        try:
            assert {"7", "8"} <= get_federated_visible_ids(peer, "u1", None)
        finally:
            undo()

    def test_visible_ids_is_empty_without_a_peer(self, user):
        from epicurrents.permissions import ReadAccessTerms, get_federated_visible_ids

        undo = self._register(
            visible_terms=lambda p, r, ct: {"9": ReadAccessTerms(granted=True, apply_middleware=True)}
        )
        try:
            assert get_federated_visible_ids(None, "u1", None) == set()
        finally:
            undo()

    def test_registration_is_idempotent(self, user):
        from epicurrents import permissions as _perm_mod
        from epicurrents.permissions import register_federated_read_extension

        def check(peer, remote_user_id, obj):
            return None

        def visible_terms(peer, remote_user_id, content_type):
            return {}

        previous = list(_perm_mod._FEDERATED_READ_EXTENSIONS)
        try:
            register_federated_read_extension(check=check, visible_terms=visible_terms)
            register_federated_read_extension(check=check, visible_terms=visible_terms)
            assert len(_perm_mod._FEDERATED_READ_EXTENSIONS) == len(previous) + 1
        finally:
            _perm_mod._FEDERATED_READ_EXTENSIONS[:] = previous


class TestGetFederatedReadAccessResult:
    """Tests for get_federated_read_access_result."""

    def _make_peer(self, user):
        from federation.models import FederatedPeer

        return FederatedPeer.objects.create(
            url="https://peer.example.com",
            display_name="Test Peer",
            public_key="A" * 43,
            is_trusted=True,
            added_by=user,
        )

    def _make_federated_right(self, recording, giver, peer, remote_user_id="u1", **flags):
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        return AccessRight.objects.create(
            content_type=ct,
            object_id=str(recording.pk),
            access_giver=giver,
            federated_peer=peer,
            remote_user_id=remote_user_id,
            can_read=True,
            **flags,
        )

    def test_granted_when_right_exists(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._make_federated_right(recording, user, peer)
        result = get_federated_read_access_result(peer, "u1", recording)
        assert result.granted is True

    def test_denied_when_no_right(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        result = get_federated_read_access_result(peer, "u1", recording)
        assert result.granted is False

    def test_apply_middleware_propagated(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._make_federated_right(recording, user, peer, apply_middleware=True)
        result = get_federated_read_access_result(peer, "u1", recording)
        assert result.granted is True
        assert result.apply_middleware is True

    def test_apply_middleware_false_by_default(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._make_federated_right(recording, user, peer, apply_middleware=False)
        result = get_federated_read_access_result(peer, "u1", recording)
        assert result.apply_middleware is False

    def test_wildcard_remote_user_grants_any_sub(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._make_federated_right(recording, user, peer, remote_user_id="")
        result = get_federated_read_access_result(peer, "any_user_at_all", recording)
        assert result.granted is True

    def test_wrong_remote_user_denied(self, user):
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._make_federated_right(recording, user, peer, remote_user_id="alice")
        result = get_federated_read_access_result(peer, "bob", recording)
        assert result.granted is False

    def test_expired_right_denied(self, user):
        from django.utils import timezone
        from model_bakery import baker

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(recording.pk),
            access_giver=user,
            federated_peer=peer,
            remote_user_id="u1",
            can_read=True,
            expires_at=timezone.now() - timezone.timedelta(seconds=1),
        )
        result = get_federated_read_access_result(peer, "u1", recording)
        assert result.granted is False

    def test_none_peer_denied(self, user):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        result = get_federated_read_access_result(None, "u1", recording)
        assert result.granted is False


#: Grant shapes on one recording, as (kind, remote_user_id, apply_middleware), and the terms the
#: per-object check serves remote user "u1" on: None for denied, else apply_middleware.
_FEDERATED_OVERLAPS = {
    "exact raw over wildcard de-identified": ([("direct", "u1", False), ("direct", "", True)], False),
    "exact de-identified over wildcard raw": ([("direct", "u1", True), ("direct", "", False)], True),
    "direct raw over dataset de-identified": ([("direct", "", False), ("dataset", "", True)], False),
    "direct de-identified over dataset raw": ([("direct", "", True), ("dataset", "", False)], True),
    "two datasets, raw and de-identified": ([("dataset", "", False), ("dataset", "", True)], True),
    "dataset exact raw over dataset wildcard": ([("dataset", "u1", False), ("dataset", "", True)], False),
    "expired direct de-identified, dataset raw": ([("expired", "", True), ("dataset", "", False)], False),
    "only another user's grant": ([("direct", "u2", True)], None),
}


class TestGetFederatedAccessTerms:
    """The batch answer has to be the per-object answer, terms included.

    A listing sizes each download by ``apply_middleware`` and the per-object check decides what the
    bytes are. The recording listing used to collect every de-identifying grant, which looked like the
    safe direction and advertised a transformed size for recordings an overriding grant served raw.
    """

    def _make_peer(self, user):
        from federation.models import FederatedPeer

        return FederatedPeer.objects.create(
            url="https://batch-peer.example.com", public_key="C" * 43, is_trusted=True, added_by=user
        )

    def _grant(self, kind, recording, user, peer, remote_user_id, apply_middleware):
        from datetime import timedelta

        from django.utils import timezone

        from library.models import Dataset, DatasetItem

        recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        right = {
            "access_giver": user,
            "federated_peer": peer,
            "remote_user_id": remote_user_id,
            "can_read": True,
            "apply_middleware": apply_middleware,
        }
        if kind == "dataset":
            dataset = Dataset.objects.create(name="Shared", author=user)
            DatasetItem.objects.create(dataset=dataset, content_type=recording_ct, object_id=str(recording.pk))
            dataset_ct = ContentType.objects.get_for_model(Dataset, for_concrete_model=False)
            AccessRight.objects.create(content_type=dataset_ct, object_id=str(dataset.pk), **right)
            return
        if kind == "expired":
            right["expires_at"] = timezone.now() - timedelta(seconds=1)
        AccessRight.objects.create(content_type=recording_ct, object_id=str(recording.pk), **right)

    @pytest.mark.parametrize("creation_order", ["as listed", "reversed"])
    @pytest.mark.parametrize("shape", list(_FEDERATED_OVERLAPS))
    def test_agrees_with_the_per_object_check_on_terms(self, user, shape, creation_order):
        from model_bakery import baker

        from epicurrents.permissions import get_federated_access_terms

        grants, expected = _FEDERATED_OVERLAPS[shape]
        # Both creation orders: a resolver without a tie-break passes one of them on row order alone.
        if creation_order == "reversed":
            grants = grants[::-1]
        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        for kind, remote_user_id, apply_middleware in grants:
            self._grant(kind, recording, user, peer, remote_user_id, apply_middleware)
        recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)

        batch = get_federated_access_terms(peer, "u1", recording_ct, [recording.pk])
        per_object = get_federated_read_access_result(peer, "u1", recording)

        # Pinned to the expected value as well as to each other, so the two cannot agree on a wrong answer.
        if expected is None:
            assert per_object.granted is False
            assert batch == {}
        else:
            assert per_object.granted is True and per_object.apply_middleware is expected
            assert batch[str(recording.pk)].apply_middleware is expected

    def test_only_the_requested_objects_are_answered(self, user):
        from model_bakery import baker

        from epicurrents.permissions import get_federated_access_terms

        peer = self._make_peer(user)
        asked = baker.make("recordings.Recording", author=user)
        other = baker.make("recordings.Recording", author=user)
        for recording in (asked, other):
            self._grant("dataset", recording, user, peer, "", True)
            self._grant("direct", recording, user, peer, "", True)
        recording_ct = ContentType.objects.get_for_model(asked, for_concrete_model=False)

        assert set(get_federated_access_terms(peer, "u1", recording_ct, [asked.pk])) == {str(asked.pk)}

    def test_no_peer_or_no_objects_answers_nothing(self, user):
        from model_bakery import baker

        from epicurrents.permissions import get_federated_access_terms

        peer = self._make_peer(user)
        recording = baker.make("recordings.Recording", author=user)
        self._grant("direct", recording, user, peer, "", True)
        recording_ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)

        assert get_federated_access_terms(None, "u1", recording_ct, [recording.pk]) == {}
        assert get_federated_access_terms(peer, "u1", recording_ct, []) == {}


@pytest.fixture
def gate_registry():
    """Snapshot and restore the module-global visibility-gate registry."""
    from epicurrents import permissions

    saved = {label: list(gates) for label, gates in permissions._READ_VISIBILITY_GATES.items()}
    yield permissions._READ_VISIBILITY_GATES
    permissions._READ_VISIBILITY_GATES.clear()
    permissions._READ_VISIBILITY_GATES.update(saved)


@pytest.mark.django_db
class TestReadVisibilityGates:
    """Registry mechanics of register_read_visibility_gate — tested on Dataset, which has no real gate."""

    def _hide_all(self, user, obj, share_token=None):
        return True

    def _make_dataset_with_grant(self, author, reader):
        from library.models import Dataset

        dataset = Dataset.objects.create(author=author, name="gated")
        ct = ContentType.objects.get_for_model(dataset, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(dataset.pk),
            access_giver=author,
            access_target=reader,
            can_read=True,
        )
        return dataset

    def test_gate_denies_despite_direct_access_right_row(self, user, make_user, gate_registry):
        from epicurrents.permissions import register_read_visibility_gate

        reader = make_user()
        dataset = self._make_dataset_with_grant(user, reader)
        assert can_read_object(reader, dataset) is True
        register_read_visibility_gate("library.dataset", self._hide_all)
        assert can_read_object(reader, dataset) is False

    def test_superuser_fast_path_precedes_gates(self, user, make_superuser, gate_registry):
        from epicurrents.permissions import register_read_visibility_gate
        from library.models import Dataset

        dataset = Dataset.objects.create(author=user, name="gated")
        register_read_visibility_gate("library.dataset", self._hide_all)
        assert can_read_object(make_superuser(), dataset) is True

    def test_gate_for_another_model_is_not_consulted(self, user, make_user, gate_registry):
        from epicurrents.permissions import register_read_visibility_gate

        reader = make_user()
        dataset = self._make_dataset_with_grant(user, reader)
        register_read_visibility_gate("library.collection", self._hide_all)
        assert can_read_object(reader, dataset) is True

    def test_gate_receives_caller_shape(self, user, make_user, gate_registry):
        from epicurrents.permissions import register_read_visibility_gate

        seen = []

        def recorder(user, obj, share_token=None):
            seen.append((user, share_token))
            return False

        reader = make_user()
        dataset = self._make_dataset_with_grant(user, reader)
        register_read_visibility_gate("library.dataset", recorder)
        can_read_object(reader, dataset, share_token="tok")
        assert seen == [(reader, "tok")]

    def test_registration_is_idempotent(self, gate_registry):
        from epicurrents.permissions import _READ_VISIBILITY_GATES, register_read_visibility_gate

        register_read_visibility_gate("library.dataset", self._hide_all)
        register_read_visibility_gate("library.dataset", self._hide_all)
        assert _READ_VISIBILITY_GATES["library.dataset"].count(self._hide_all) == 1


@pytest.mark.django_db
class TestRecordingVisibilityGate:
    """The real gate registered by recordings — FAILED hidden from grantees, trashed hidden from all."""

    def _failed_recording_with_grant(self, author, reader=None, token=None):
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=author, status="failed")
        _make_access_right(recording, author, target=author, can_read=True)
        if reader is not None:
            _make_access_right(recording, author, target=reader, can_read=True)
        if token is not None:
            _make_access_right(recording, author, token=token, can_read=True)
        return recording

    def test_grantee_row_does_not_surface_failed_recording(self, user, make_user):
        reader = make_user()
        recording = self._failed_recording_with_grant(user, reader=reader)
        assert can_read_object(reader, recording) is False

    def test_share_token_does_not_surface_failed_recording(self, user):
        recording = self._failed_recording_with_grant(user, token="tok")
        assert can_read_object(None, recording, share_token="tok") is False

    def test_author_row_still_resolves_failed_recording(self, user):
        recording = self._failed_recording_with_grant(user)
        assert can_read_object(user, recording) is True

    def test_superuser_still_sees_failed_recording(self, user, make_superuser):
        recording = self._failed_recording_with_grant(user)
        assert can_read_object(make_superuser(), recording) is True

    def test_trashed_recording_hidden_from_grantee_and_author(self, user, make_user):
        from django.utils import timezone
        from model_bakery import baker

        reader = make_user()
        recording = baker.make("recordings.Recording", author=user, status="ready", deleted_at=timezone.now())
        _make_access_right(recording, user, target=user, can_read=True)
        _make_access_right(recording, user, target=reader, can_read=True)
        assert can_read_object(reader, recording) is False
        assert can_read_object(user, recording) is False

    def test_ready_recording_unaffected(self, user, make_user):
        from model_bakery import baker

        reader = make_user()
        recording = baker.make("recordings.Recording", author=user, status="ready")
        _make_access_right(recording, user, target=reader, can_read=True)
        assert can_read_object(reader, recording) is True

    def test_federated_resolver_consults_the_gate(self, user):
        from model_bakery import baker

        from federation.models import FederatedPeer

        peer = FederatedPeer.objects.create(
            url="https://peer.example.com",
            display_name="Gate Peer",
            public_key="A" * 43,
            is_trusted=True,
            added_by=user,
        )
        recording = baker.make("recordings.Recording", author=user, status="failed")
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(recording.pk),
            access_giver=user,
            federated_peer=peer,
            remote_user_id="u1",
            can_read=True,
        )
        assert get_federated_read_access_result(peer, "u1", recording).granted is False

    def test_generic_annotations_surface_denies_failed_recording(self, user, make_user, auth_client):
        """The leak the gate closes: the annotations app's list endpoint reads no annotation of a hidden recording.

        The endpoint answers 404 before the permission check, as the recordings API does, since a client names the
        recording by its public hash; the gate's own denial is pinned by the access-result tests above.
        """
        from django.test import Client

        reader = make_user()
        recording = self._failed_recording_with_grant(user, reader=reader)
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        client = Client()
        client.force_login(reader)
        response = client.get(
            "/annotations/api/v1/annotations/",
            {"target_content_type_id": ct.pk, "target_object_id": recording_hash(recording)},
        )
        assert response.status_code == 404


@pytest.fixture
def refusal_registry():
    """Snapshot and restore the module-global terms-refusal registry."""
    from epicurrents import permissions

    saved = {label: list(rules) for label, rules in permissions._TERMS_REFUSALS.items()}
    yield permissions._TERMS_REFUSALS
    permissions._TERMS_REFUSALS.clear()
    permissions._TERMS_REFUSALS.update(saved)


@pytest.mark.django_db
class TestTermsRefusal:
    """A model's terms refusal denies a grant carrying apply_middleware, however the grant is reached.

    Tested on Dataset with a rule refusing every object, so the mechanics are seen apart from any real model.
    """

    @staticmethod
    def _refuse_all(obj):
        return True

    def _dataset(self, author):
        from library.models import Dataset

        return Dataset.objects.create(author=author, name="refused")

    @pytest.mark.parametrize(("apply_middleware", "readable"), [(True, False), (False, True)])
    def test_direct_row_is_refused_only_under_de_identifying_terms(
        self, user, make_user, refusal_registry, apply_middleware, readable
    ):
        from epicurrents.permissions import register_terms_refusal

        reader = make_user()
        dataset = self._dataset(user)
        _make_access_right(dataset, user, target=reader, can_read=True, apply_middleware=apply_middleware)
        register_terms_refusal("library.dataset", self._refuse_all)
        assert can_read_object(reader, dataset) is readable

    def test_extension_grant_is_refused_under_de_identifying_terms(self, user, make_user, refusal_registry):
        from epicurrents import permissions
        from epicurrents.permissions import register_terms_refusal

        reader = make_user()
        dataset = self._dataset(user)

        def grant_with_terms(user, obj, share_token=None):
            return ReadAccessTerms(granted=obj == dataset, apply_middleware=True)

        permissions._READ_PERMISSION_EXTENSIONS.append(grant_with_terms)
        try:
            assert can_read_object(reader, dataset) is True
            register_terms_refusal("library.dataset", self._refuse_all)
            assert can_read_object(reader, dataset) is False
        finally:
            permissions._READ_PERMISSION_EXTENSIONS.remove(grant_with_terms)

    def test_author_and_superuser_are_exempt(self, user, make_superuser, refusal_registry):
        from epicurrents.permissions import register_terms_refusal

        dataset = self._dataset(user)
        # The author's own row, written with apply_middleware at its default, which has no effect for the author.
        _make_access_right(dataset, user, target=user, can_read=True)
        register_terms_refusal("library.dataset", self._refuse_all)
        assert can_read_object(user, dataset) is True
        assert can_read_object(make_superuser(), dataset) is True

    def test_a_proxy_of_a_registered_model_is_refused_as_the_model_is(self, user, make_user, refusal_registry):
        from django.apps import apps

        from epicurrents.permissions import _refused_under_terms, register_terms_refusal
        from library.models import Dataset

        try:
            proxy_model = apps.get_model("library", "TermsRefusalProxy")
        except LookupError:
            proxy_model = type(
                "TermsRefusalProxy",
                (Dataset,),
                {"__module__": Dataset.__module__, "Meta": type("Meta", (), {"proxy": True, "app_label": "library"})},
            )
        try:
            proxy = proxy_model.objects.get(pk=self._dataset(user).pk)
            assert proxy._meta.label_lower != "library.dataset"
            register_terms_refusal("library.dataset", self._refuse_all)
            de_identifying = ReadAccessTerms(granted=True, apply_middleware=True)
            assert _refused_under_terms(make_user(), proxy, de_identifying).granted is False
            # The author's exemption and raw terms hold for the proxy as they do for the model.
            assert _refused_under_terms(user, proxy, de_identifying).granted is True
            assert (
                _refused_under_terms(make_user(), proxy, ReadAccessTerms(granted=True, apply_middleware=False)).granted
                is True
            )
        finally:
            # Left registered, the proxy would be seen by every later test that walks the app's models.
            apps.all_models["library"].pop("termsrefusalproxy", None)
            apps.clear_cache()

    def test_a_rule_answering_false_leaves_the_grant(self, user, make_user, refusal_registry):
        from epicurrents.permissions import register_terms_refusal

        reader = make_user()
        dataset = self._dataset(user)
        _make_access_right(dataset, user, target=reader, can_read=True, apply_middleware=True)
        register_terms_refusal("library.dataset", lambda obj: False)
        terms = get_read_access_result(reader, dataset)
        assert terms.granted is True and terms.apply_middleware is True

    def test_a_rule_for_another_model_is_not_consulted(self, user, make_user, refusal_registry):
        from epicurrents.permissions import register_terms_refusal

        reader = make_user()
        dataset = self._dataset(user)
        _make_access_right(dataset, user, target=reader, can_read=True, apply_middleware=True)
        register_terms_refusal("library.collection", self._refuse_all)
        assert can_read_object(reader, dataset) is True

    def test_registration_is_idempotent(self, refusal_registry):
        from epicurrents.permissions import _TERMS_REFUSALS, register_terms_refusal

        register_terms_refusal("library.dataset", self._refuse_all)
        register_terms_refusal("library.dataset", self._refuse_all)
        assert _TERMS_REFUSALS["library.dataset"].count(self._refuse_all) == 1


@pytest.mark.django_db
class TestGetDirectReadTerms:
    """The batch answer for direct rows ranks them as ``get_read_access_result`` does, object by object."""

    def _recordings(self, author, count):
        from model_bakery import baker

        return [baker.make("recordings.Recording", author=author) for _ in range(count)]

    def _batch(self, reader, recordings, share_token=None):
        from epicurrents.permissions import get_direct_read_terms

        ct = ContentType.objects.get_for_model(recordings[0], for_concrete_model=False)
        return get_direct_read_terms(reader, ct, [recording.pk for recording in recordings], share_token=share_token)

    def test_agrees_with_the_per_object_answer_across_every_ranking_case(self, user, make_user):
        from datetime import timedelta

        from django.contrib.auth.models import Group
        from django.utils import timezone

        reader = make_user()
        raw_group, strict_group = Group.objects.create(name="raw"), Group.objects.create(name="strict")
        reader.groups.add(raw_group, strict_group)
        user_raw, user_strict, user_over_group, groups, expired, token_only, none = self._recordings(user, 7)
        _make_access_right(user_raw, user, target=reader, can_read=True, apply_middleware=False)
        _make_access_right(user_strict, user, target=reader, can_read=True, apply_middleware=True)
        _make_access_right(user_over_group, user, target=reader, can_read=True, apply_middleware=False)
        _make_access_right(user_over_group, user, group=strict_group, can_read=True, apply_middleware=True)
        _make_access_right(groups, user, group=raw_group, can_read=True, apply_middleware=False)
        _make_access_right(groups, user, group=strict_group, can_read=True, apply_middleware=True)
        _make_access_right(
            expired,
            user,
            target=reader,
            can_read=True,
            apply_middleware=False,
            expires_at=timezone.now() - timedelta(days=1),
        )
        _make_access_right(token_only, user, token="tok", can_read=True, apply_middleware=False)
        recordings = [user_raw, user_strict, user_over_group, groups, expired, token_only, none]
        for share_token in (None, "tok"):
            batch = self._batch(reader, recordings, share_token=share_token)
            for recording in recordings:
                single = get_read_access_result(reader, recording, share_token=share_token)
                found = batch.get(str(recording.pk))
                assert (found is not None) is single.granted
                if found is not None:
                    assert found.apply_middleware is single.apply_middleware
        assert set(self._batch(reader, recordings)) == {
            str(recording.pk) for recording in (user_raw, user_strict, user_over_group, groups)
        }

    def test_a_row_without_can_read_is_not_a_read_grant(self, user, make_user):
        reader = make_user()
        (recording,) = self._recordings(user, 1)
        _make_access_right(recording, user, target=reader, can_read=False, can_write=True)
        assert self._batch(reader, [recording]) == {}

    def test_a_caller_with_no_target_matches_nothing(self, user):
        from django.contrib.auth.models import AnonymousUser

        (recording,) = self._recordings(user, 1)
        _make_access_right(recording, user, token="tok", can_read=True)
        assert self._batch(None, [recording]) == {}
        assert self._batch(AnonymousUser(), [recording], share_token="  ") == {}
        assert set(self._batch(None, [recording], share_token="tok")) == {str(recording.pk)}

    def test_one_query_whatever_the_number_of_objects(self, user, make_user, django_assert_num_queries):
        reader = make_user()
        recordings = self._recordings(user, 5)
        for recording in recordings:
            _make_access_right(recording, user, target=reader, can_read=True)
        ContentType.objects.get_for_model(recordings[0], for_concrete_model=False)
        # The reader's groups, the rows, then the recordings' authors, which decide that every row stands: given by
        # the author. A caller holding the objects passes their authors and saves the third.
        with django_assert_num_queries(3):
            assert len(self._batch(reader, recordings)) == 5
        authors = {str(recording.pk): recording.author_id for recording in recordings}
        ct = ContentType.objects.get_for_model(recordings[0], for_concrete_model=False)
        from epicurrents.permissions import get_direct_read_terms

        with django_assert_num_queries(2):
            assert len(get_direct_read_terms(reader, ct, [r.pk for r in recordings], authors=authors)) == 5


@pytest.mark.django_db
class TestCanAnnotateObject:
    """Annotating takes reading and the right to annotate; neither is enough alone."""

    @pytest.fixture
    def recording(self, user):
        from model_bakery import baker

        return baker.make("recordings.Recording", author=user, status="ready")

    def test_author_and_superuser_need_no_row(self, user, superuser, recording):
        assert can_annotate_object(user, recording) is True
        assert can_annotate_object(superuser, recording) is True

    @pytest.mark.parametrize(
        ("flags", "expected"),
        [
            ({"can_read": True}, False),
            ({"can_read": True, "can_share": True}, False),
            ({"can_read": True, "can_annotate": True}, True),
            ({"can_read": True, "can_write": True}, True),
            ({"can_read": False, "can_share": True, "can_annotate": True}, False),
        ],
    )
    @pytest.mark.parametrize("through_group", [False, True])
    def test_a_row_conveys_it_with_reading(self, user, make_user, recording, flags, expected, through_group):
        from django.contrib.auth.models import Group

        other = make_user()
        group = Group.objects.create(name="raters") if through_group else None
        if group:
            other.groups.add(group)
        _make_access_right(recording, user, target=None if group else other, group=group, **flags)
        assert can_annotate_object(other, recording) is expected

    def test_reading_and_the_right_may_come_from_different_rows(self, user, make_user, recording):
        from django.contrib.auth.models import Group

        other = make_user()
        group = Group.objects.create(name="readers")
        other.groups.add(group)
        _make_access_right(recording, user, group=group, can_read=True)
        _make_access_right(recording, user, target=other, can_read=False, can_share=True, can_annotate=True)
        assert can_annotate_object(other, recording) is True

    def test_an_expired_right_conveys_nothing(self, user, make_user, recording):
        from datetime import timedelta

        from django.contrib.auth.models import Group
        from django.utils import timezone

        other = make_user()
        group = Group.objects.create(name="readers")
        other.groups.add(group)
        _make_access_right(recording, user, group=group, can_read=True)
        _make_access_right(
            recording,
            user,
            target=other,
            can_read=True,
            can_annotate=True,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        assert can_read_object(other, recording) is True
        assert can_annotate_object(other, recording) is False

    def test_a_hidden_object_takes_no_annotation_from_a_holder_of_the_right(self, user, make_user, recording):
        other = make_user()
        _make_access_right(recording, user, target=other, can_read=True, can_annotate=True)
        recording.status = "failed"
        recording.save(update_fields=["status"])
        assert can_annotate_object(other, recording) is False

    def test_no_account_never_annotates(self, recording):
        from django.contrib.auth.models import AnonymousUser

        assert can_annotate_object(None, recording) is False
        assert can_annotate_object(AnonymousUser(), recording) is False

    def test_ensure_raises_403(self, user, make_user, recording):
        from ninja.errors import HttpError

        reader = make_user()
        _make_access_right(recording, user, target=reader, can_read=True)
        with pytest.raises(HttpError) as refused:
            ensure_can_annotate_object(reader, recording)
        assert refused.value.status_code == 403

    def test_a_share_token_row_cannot_hold_it(self, user, recording):
        from django.db import IntegrityError, transaction

        with pytest.raises(IntegrityError), transaction.atomic():
            _make_access_right(recording, user, token="annotating-token", can_read=True, can_annotate=True)

    def test_a_peer_row_cannot_hold_it(self, user, recording):
        from django.db import IntegrityError, transaction
        from model_bakery import baker

        peer = baker.make("federation.FederatedPeer")
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        with pytest.raises(IntegrityError), transaction.atomic():
            AccessRight.objects.create(
                content_type=ct,
                object_id=str(recording.pk),
                access_giver=user,
                federated_peer=peer,
                can_read=True,
                can_annotate=True,
            )


@pytest.mark.django_db
class TestAnnotateRightMigration:
    def test_every_reading_user_and_group_row_is_given_it_and_no_other(self, user, make_user):
        from importlib import import_module

        from django.apps import apps
        from django.contrib.auth.models import Group
        from model_bakery import baker

        recording = baker.make("recordings.Recording", author=user)
        reader = _make_access_right(recording, user, target=make_user(), can_read=True)
        group = _make_access_right(recording, user, group=Group.objects.create(name="readers"), can_read=True)
        writer = _make_access_right(recording, user, target=make_user(), can_read=False, can_write=True)
        token = _make_access_right(recording, user, token="kept-as-it-was", can_read=True)

        migration = import_module("epicurrents.migrations.0004_accessright_can_annotate")
        migration.keep_annotating_for_readers(apps, None)

        given = set(AccessRight.objects.filter(can_annotate=True).values_list("pk", flat=True))
        assert given == {reader.pk, group.pk}
        assert not {writer.pk, token.pk} & given
