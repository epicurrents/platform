"""A delegate's grants lapse with the delegate's own right to share: PR 41 re-review finding 6.

A grant given by an account that may share an object only through rows of its own stands only while those rows still
let it share: revoking the delegate, or whoever delegated to them, ends what they gave at the next request, as a dataset
membership already ends with its adder (finding S-C1). What a standing delegated grant conveys is capped by its giver
now. The rows stay; they convey nothing until the giver may share again. The owner ruled for read-time lapsing on
2026-12-20.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from epicurrents.granting import conferrable_rights, standing_delegations
from epicurrents.models import AccessRight
from epicurrents.permissions import (
    can_annotate_object,
    can_write_object,
    get_direct_read_terms,
    get_federated_access_terms,
    get_federated_read_access_result,
    get_read_access_result,
    get_read_access_results,
    standing_row_effects,
)
from library.models import Dataset, DatasetItem
from library.permissions import lapsed_member_ids
from library.release import is_dataset_manager, managed_dataset_ids
from library.tests.test_release import _grant, _recording

pytestmark = pytest.mark.django_db

RAW = {"granted": True, "apply_middleware": False}
DEIDENTIFIED = {"granted": True, "apply_middleware": True}
DENIED = {"granted": False}
MEMBER = "B" * 32


def _terms(result) -> dict:
    if result is None or not result.granted:
        return DENIED
    return {"granted": True, "apply_middleware": result.apply_middleware}


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _client(user):
    from django.test import Client

    client = Client()
    client.force_login(user)
    return client


def _peer(owner):
    from recordings.tests.test_federation import _make_peer

    return _make_peer(owner)


@pytest.fixture
def chain(make_user):
    """An author's recording; a delegate who reads it raw and may share it; the delegate's raw grant to a reader."""
    author, delegate, reader = make_user(), make_user(), make_user()
    recording = _recording(author, stored_name=f"{MEMBER}.edf")
    delegated = _grant(recording, author, target=delegate, can_share=True, apply_middleware=False)
    given = _grant(recording, delegate, target=reader, apply_middleware=False)
    return {
        "author": author,
        "delegate": delegate,
        "reader": reader,
        "recording": recording,
        "delegated": delegated,
        "given": given,
    }


def _both_resolvers(user, obj, token=None) -> dict:
    """The per-object answer, checked against the batch form and the direct-row batch."""
    single = _terms(get_read_access_result(user, obj, share_token=token))
    batch = get_read_access_results(user, [obj], share_token=token)
    assert _terms(batch.get(str(obj.pk))) == single
    return single


class TestRevokingTheDelegate:
    def test_the_reader_reads_while_the_delegate_may_share(self, chain):
        assert _both_resolvers(chain["reader"], chain["recording"]) == RAW

    def test_revoking_the_delegate_ends_what_they_gave(self, chain):
        chain["delegated"].delete()
        assert _both_resolvers(chain["reader"], chain["recording"]) == DENIED
        assert AccessRight.objects.filter(pk=chain["given"].pk).exists(), "the row stays; it conveys nothing"

    def test_taking_share_from_the_delegate_ends_it_too(self, chain):
        AccessRight.objects.filter(pk=chain["delegated"].pk).update(can_share=False)
        assert _both_resolvers(chain["reader"], chain["recording"]) == DENIED

    def test_the_delegates_expiry_ends_it(self, chain):
        AccessRight.objects.filter(pk=chain["delegated"].pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        assert _both_resolvers(chain["reader"], chain["recording"]) == DENIED

    def test_giving_the_delegate_share_again_brings_it_back(self, chain):
        chain["delegated"].delete()
        _grant(chain["recording"], chain["author"], target=chain["delegate"], can_share=True, apply_middleware=False)
        assert _both_resolvers(chain["reader"], chain["recording"]) == RAW

    def test_the_direct_row_batch_agrees(self, chain):
        recording = chain["recording"]
        assert set(get_direct_read_terms(chain["reader"], _ct(recording), [recording.pk])) == {str(recording.pk)}
        chain["delegated"].delete()
        assert get_direct_read_terms(chain["reader"], _ct(recording), [recording.pk]) == {}

    def test_a_lapsed_row_does_not_shadow_a_standing_one(self, chain, make_user):
        """With their own row lapsed, a reader is read by the group row that still stands, as if the lapsed row were
        not there."""
        group = Group.objects.create(name="readers")
        chain["reader"].groups.add(group)
        _grant(chain["recording"], chain["author"], group=group, apply_middleware=True)
        assert _both_resolvers(chain["reader"], chain["recording"]) == RAW
        chain["delegated"].delete()
        assert _both_resolvers(chain["reader"], chain["recording"]) == DEIDENTIFIED

    def test_a_share_token_the_delegate_made_lapses(self, chain):
        token = "t" * 43
        _grant(chain["recording"], chain["delegate"], token=token, apply_middleware=True)
        assert _both_resolvers(None, chain["recording"], token=token) == DEIDENTIFIED
        chain["delegated"].delete()
        assert _both_resolvers(None, chain["recording"], token=token) == DENIED
        assert not AccessRight.can_read_with_token(token, chain["recording"])


class TestChains:
    def test_a_chain_lapses_from_any_link(self, chain, make_user):
        """The author shares with the delegate, who shares with a second delegate, who gives a third account read:
        revoking the first delegate ends the third's read, though the second's share row is still there."""
        second, third = make_user(), make_user()
        recording = chain["recording"]
        _grant(recording, chain["delegate"], target=second, can_share=True, apply_middleware=False)
        _grant(recording, second, target=third, apply_middleware=False)
        assert _both_resolvers(third, recording) == RAW
        chain["delegated"].delete()
        assert _both_resolvers(second, recording) == DENIED
        assert _both_resolvers(third, recording) == DENIED

    def test_two_delegates_who_granted_each_other_keep_nothing(self, chain, make_user):
        """A cycle does not hold itself up once the rows that reached it from outside are gone."""
        other = make_user()
        recording = chain["recording"]
        _grant(recording, chain["author"], target=other, can_share=True, apply_middleware=False)
        # Each now also holds a group row given by the other, so each keeps share through the other's grant.
        mine, theirs = Group.objects.create(name="mine"), Group.objects.create(name="theirs")
        chain["delegate"].groups.add(mine)
        other.groups.add(theirs)
        _grant(recording, other, group=mine, can_share=True, apply_middleware=False)
        _grant(recording, chain["delegate"], group=theirs, can_share=True, apply_middleware=False)
        AccessRight.objects.filter(content_type=_ct(recording), access_giver=chain["author"]).exclude(
            access_target=chain["author"]
        ).delete()
        assert _both_resolvers(chain["delegate"], recording) == DENIED
        assert _both_resolvers(other, recording) == DENIED
        assert _both_resolvers(chain["reader"], recording) == DENIED

    def test_a_delegate_with_share_through_a_group_loses_it_with_the_group(self, make_user):
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        sharers = Group.objects.create(name="sharers")
        delegate.groups.add(sharers)
        _grant(recording, author, group=sharers, can_share=True, apply_middleware=True)
        _grant(recording, delegate, target=reader, apply_middleware=True)
        assert _both_resolvers(reader, recording) == DEIDENTIFIED
        delegate.groups.remove(sharers)
        assert _both_resolvers(reader, recording) == DENIED

    def test_a_superuser_s_grants_stand_while_they_are_one(self, make_user, make_superuser):
        author, admin, reader = make_user(), make_superuser(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        _grant(recording, admin, target=reader, apply_middleware=False)
        assert _both_resolvers(reader, recording) == RAW
        type(admin).objects.filter(pk=admin.pk).update(is_superuser=False)
        assert _both_resolvers(reader, recording) == DENIED

    def test_the_authors_own_grants_never_lapse(self, chain):
        assert set(standing_row_effects(_ct(chain["recording"]), [chain["recording"].pk])) >= {chain["delegated"].pk}


class TestCappedTerms:
    def test_a_raw_grant_reads_de_identified_once_the_delegate_does(self, chain):
        """The author moves the delegate to de-identified: what the delegate gave raw is held de-identified."""
        AccessRight.objects.filter(pk=chain["delegated"].pk).update(apply_middleware=True)
        assert _both_resolvers(chain["reader"], chain["recording"]) == DEIDENTIFIED

    def test_the_cap_follows_the_chain(self, chain, make_user):
        second, third = make_user(), make_user()
        recording = chain["recording"]
        _grant(recording, chain["delegate"], target=second, can_share=True, apply_middleware=False)
        _grant(recording, second, target=third, apply_middleware=False)
        AccessRight.objects.filter(pk=chain["delegated"].pk).update(apply_middleware=True)
        assert _both_resolvers(third, recording) == DEIDENTIFIED

    def test_a_delegate_reading_de_identified_through_a_group_caps_too(self, make_user):
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        group = Group.objects.create(name="g")
        delegate.groups.add(group)
        _grant(recording, author, group=group, can_share=True, apply_middleware=False)
        given = _grant(recording, delegate, target=reader, apply_middleware=False)
        assert _both_resolvers(reader, recording) == RAW
        _grant(recording, author, group=Group.objects.create(name="h"), apply_middleware=True)
        delegate.groups.add(Group.objects.get(name="h"))
        assert _both_resolvers(reader, recording) == DEIDENTIFIED
        assert AccessRight.objects.get(pk=given.pk).apply_middleware is False, "the cap is applied when read"


class TestWrite:
    def test_write_given_by_a_delegate_lapses_with_the_delegate_s_write(self, make_user):
        author, delegate, writer = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        delegated = _grant(recording, author, target=delegate, can_write=True, can_share=True)
        _grant(recording, delegate, target=writer, can_write=True)
        assert can_write_object(writer, recording)
        AccessRight.objects.filter(pk=delegated.pk).update(can_write=False)
        assert not can_write_object(writer, recording)
        assert get_read_access_result(writer, recording).granted, "read still stands: the delegate may share it"

    def test_write_lapses_with_the_delegate_s_share(self, make_user):
        author, delegate, writer = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        delegated = _grant(recording, author, target=delegate, can_write=True, can_share=True)
        _grant(recording, delegate, target=writer, can_write=True)
        delegated.delete()
        assert not can_write_object(writer, recording)

    def test_a_dataset_manager_by_a_lapsed_grant_manages_nothing(self, make_user):
        author, delegate, curator = make_user(), make_user(), make_user()
        dataset = Dataset.objects.create(author=author, name="shared")
        delegated = _grant(dataset, author, target=delegate, can_write=True, can_share=True)
        _grant(dataset, delegate, target=curator, can_write=True)
        assert is_dataset_manager(curator, dataset)
        assert managed_dataset_ids(curator, [dataset]) == {dataset.pk}
        delegated.delete()
        assert not is_dataset_manager(curator, dataset)
        assert managed_dataset_ids(curator, [dataset]) == set()


class TestSharingOnward:
    def test_a_lapsed_share_row_confers_nothing(self, chain, make_user):
        second = make_user()
        _grant(chain["recording"], chain["delegate"], target=second, can_share=True)
        assert conferrable_rights(second, chain["recording"]).can_share
        chain["delegated"].delete()
        rights = conferrable_rights(second, chain["recording"])
        assert not rights.can_share and not rights.can_read

    def test_the_access_list_refuses_a_lapsed_sharer(self, chain, make_user):
        second = make_user()
        _grant(chain["recording"], chain["delegate"], target=second, can_share=True)
        url = f"/recordings/api/v1/{MEMBER}/access/"
        assert _client(second).get(url).status_code == 200
        chain["delegated"].delete()
        assert _client(second).get(url).status_code in (403, 404)

    def test_a_lapsed_sharer_cannot_revoke(self, chain, make_user):
        second = make_user()
        _grant(chain["recording"], chain["delegate"], target=second, can_share=True)
        chain["delegated"].delete()
        url = f"/recordings/api/v1/{MEMBER}/access/{chain['given'].pk}/"
        response = _client(second).delete(url)
        assert response.status_code in (403, 404)
        assert AccessRight.objects.filter(pk=chain["given"].pk).exists()

    def test_standing_delegations_follow_the_chain(self, chain, make_user):
        second = make_user()
        recording = chain["recording"]
        _grant(recording, chain["delegate"], target=second, can_share=True, apply_middleware=False)
        key = (str(recording.pk), second.pk)
        assert standing_delegations(_ct(recording), [recording.pk], [second.pk]) == {key: False}
        chain["delegated"].delete()
        assert standing_delegations(_ct(recording), [recording.pk], [second.pk]) == {}


class TestDatasets:
    def test_a_membership_whose_adder_holds_a_lapsed_share_lapses(self, chain, make_user):
        """The adder's share came from a delegate. Revoking the delegate ends it, and the membership with it: in the
        resolver and in the database form the listings use."""
        adder, reader = make_user(), make_user()
        recording = chain["recording"]
        _grant(recording, chain["delegate"], target=adder, can_share=True, apply_middleware=True)
        dataset = Dataset.objects.create(author=adder, name="mine")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=adder
        )
        _grant(dataset, adder, target=reader, apply_middleware=True)
        assert _both_resolvers(reader, recording) == DEIDENTIFIED
        assert lapsed_member_ids(dataset, _ct(recording)) == set()
        chain["delegated"].delete()
        assert _both_resolvers(reader, recording) == DENIED
        assert lapsed_member_ids(dataset, _ct(recording)) == {str(recording.pk)}

    def test_a_dataset_grant_from_a_lapsed_delegate_conveys_no_member(self, make_user):
        author, delegate, reader = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        dataset = Dataset.objects.create(author=author, name="shared")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=author
        )
        delegated = _grant(dataset, author, target=delegate, can_share=True, apply_middleware=False)
        _grant(dataset, delegate, target=reader, apply_middleware=False)
        assert _both_resolvers(reader, recording) == RAW
        AccessRight.objects.filter(pk=delegated.pk).update(apply_middleware=True)
        assert _both_resolvers(reader, recording) == DEIDENTIFIED
        delegated.delete()
        assert _both_resolvers(reader, recording) == DENIED


class TestFederation:
    def test_a_peer_grant_from_a_lapsed_delegate_conveys_nothing(self, chain):
        recording = chain["recording"]
        peer = _peer(chain["author"])
        AccessRight.objects.create(
            content_type=_ct(recording),
            object_id=str(recording.pk),
            access_giver=chain["delegate"],
            federated_peer=peer,
            remote_user_id="",
            can_read=True,
            apply_middleware=True,
        )
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == DEIDENTIFIED
        assert set(get_federated_access_terms(peer, "u1", _ct(recording), [recording.pk])) == {str(recording.pk)}
        chain["delegated"].delete()
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == DENIED
        assert get_federated_access_terms(peer, "u1", _ct(recording), [recording.pk]) == {}

    def test_a_lapsed_exact_grant_falls_back_to_the_standing_wildcard(self, chain):
        recording = chain["recording"]
        peer = _peer(chain["author"])
        common = {"content_type": _ct(recording), "object_id": str(recording.pk), "federated_peer": peer}
        AccessRight.objects.create(
            access_giver=chain["delegate"], remote_user_id="u1", apply_middleware=False, **common
        )
        AccessRight.objects.create(access_giver=chain["author"], remote_user_id="", apply_middleware=True, **common)
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == RAW
        chain["delegated"].delete()
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == DEIDENTIFIED
        batch = get_federated_access_terms(peer, "u1", _ct(recording), [recording.pk])
        assert _terms(batch[str(recording.pk)]) == DEIDENTIFIED

    def test_a_peer_dataset_grant_from_a_lapsed_delegate_conveys_no_member(self, make_user):
        author, delegate = make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        dataset = Dataset.objects.create(author=author, name="shared")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=author
        )
        delegated = _grant(dataset, author, target=delegate, can_share=True)
        peer = _peer(author)
        AccessRight.objects.create(
            content_type=_ct(dataset),
            object_id=str(dataset.pk),
            access_giver=delegate,
            federated_peer=peer,
            remote_user_id="",
            can_read=True,
            apply_middleware=True,
        )
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == DEIDENTIFIED
        delegated.delete()
        assert _terms(get_federated_read_access_result(peer, "u1", recording)) == DENIED


class TestExplainAccess:
    def test_a_lapsed_row_is_named_and_passed_over(self, chain):
        from io import StringIO

        from django.core.management import call_command

        chain["delegated"].delete()
        out = StringIO()
        call_command(
            "explain_access", "recordings.recording", str(chain["recording"].pk), chain["reader"].username, stdout=out
        )
        text = out.getvalue()
        assert f"row pk={chain['given'].pk} does not stand" in text
        assert "GRANTED at step 4" not in text

    def test_the_capped_terms_are_reported(self, chain):
        from io import StringIO

        from django.core.management import call_command

        AccessRight.objects.filter(pk=chain["delegated"].pk).update(apply_middleware=True)
        out = StringIO()
        call_command(
            "explain_access", "recordings.recording", str(chain["recording"].pk), chain["reader"].username, stdout=out
        )
        assert "apply_middleware=True) (held de-identified" in out.getvalue()


class TestReports:
    def test_a_token_listed_by_a_lapsed_delegate_leaves_the_public_listing(self, settings, make_user):
        from library.public_listing import listed_datasets, listing_problems

        settings.LIBRARY_PUBLIC_DATASET_LISTING = True
        author, delegate = make_user(), make_user()
        dataset = Dataset.objects.create(author=author, name="published")
        recording = _recording(author, stored_name=f"{MEMBER}.edf", public_source="10.1234/x")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=author
        )
        delegated = _grant(dataset, author, target=delegate, can_share=True)
        token = _grant(dataset, delegate, token="p" * 43, apply_middleware=True)
        Dataset.objects.filter(pk=dataset.pk).update(public_listing=token)
        assert [d.pk for d in listed_datasets()] == [dataset.pk]
        delegated.delete()
        assert listed_datasets() == []
        dataset.refresh_from_db()
        assert {"code": "lapsed", "count": None} in listing_problems(dataset, token)

    def test_a_superuser_adder_whose_rows_lapsed_is_reported_superuser_only(self, chain, make_superuser):
        from library.management.commands.lapsed_dataset_members import superuser_conveyed_memberships

        admin = make_superuser()
        recording = chain["recording"]
        _grant(recording, chain["delegate"], target=admin, can_share=True)
        dataset = Dataset.objects.create(author=admin, name="admin's")
        DatasetItem.objects.create(
            dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=admin
        )
        assert superuser_conveyed_memberships() == []
        chain["delegated"].delete()
        assert [row["dataset"] for row in superuser_conveyed_memberships()] == [dataset.object_hash]


class TestAuthorsMap:
    def test_a_batch_of_objects_without_their_author_loaded_keeps_the_author_s_grants(
        self, chain, django_assert_max_num_queries
    ):
        """Objects loaded without ``author_id`` are not taken for a delegate's: the missing authors are read once."""
        from recordings.models import Recording

        loaded = list(Recording.objects.filter(pk=chain["recording"].pk).only("pk", "status", "deleted_at"))
        result = get_read_access_results(chain["delegate"], loaded)
        assert _terms(result[str(chain["recording"].pk)]) == RAW


class TestRowsAProjectWrites:
    """Rows written through the ORM, as a project writes them, with a giver who only reads the object (review of
    PR 44, correctness 1): they convey nothing, and the changelog tells a project to write them as the author."""

    def test_a_row_from_a_giver_who_only_reads_conveys_nothing(self, make_user):
        author, reader_giver, target = make_user(), make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        _grant(recording, author, target=reader_giver)
        _grant(recording, reader_giver, target=target)
        token = _grant(recording, reader_giver, token="t" * 43)
        assert _terms(get_read_access_result(target, recording)) == DENIED
        assert _terms(get_read_access_result(None, recording, share_token=token.public_share_token)) == DENIED

    def test_the_same_row_written_as_the_author_conveys(self, make_user):
        author, target = make_user(), make_user()
        recording = _recording(author, stored_name=f"{MEMBER}.edf")
        _grant(recording, author, target=target, apply_middleware=True)
        assert _terms(get_read_access_result(target, recording)) == DEIDENTIFIED


class TestAModelWithoutAnAuthor:
    """A model naming no ``author_id`` has no author to tell a delegate from (review of PR 44, correctness 4)."""

    def test_its_rows_convey_their_own_flags(self, make_user):
        from epicurrents.permissions import ROW_FIELDS, settle_rows

        giver, target = make_user(), make_user()
        group = Group.objects.create(name="no author")
        group_ct = ContentType.objects.get_for_model(Group)
        row = AccessRight.objects.create(
            content_type=group_ct,
            object_id=str(group.pk),
            access_giver=giver,
            access_target=target,
            can_read=True,
            apply_middleware=False,
        )
        rows = list(AccessRight.objects.filter(pk=row.pk).values(*ROW_FIELDS))
        assert settle_rows(group_ct, rows)[row.pk].can_read is True
        assert row.pk in standing_row_effects(group_ct, [str(group.pk)])


class TestConveyanceCost:
    """What deciding a dataset's memberships costs (review of PR 44, performance 1 and 2)."""

    def _members(self, author, adder, count, start):
        dataset = Dataset.objects.create(author=author, name=f"{count}")
        for index in range(count):
            recording = _recording(author, stored_name=f"{start + index:032X}.edf")
            if adder != author:
                _grant(recording, author, target=adder, can_share=True)
            DatasetItem.objects.create(
                dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk), added_by=adder
            )
        return DatasetItem.objects.filter(dataset=dataset)

    @pytest.mark.parametrize("by_delegate", [False, True])
    def test_the_queries_do_not_grow_with_the_dataset(self, make_user, by_delegate):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from library.permissions import conveying_memberships

        author, delegate = make_user(), make_user()
        adder = delegate if by_delegate else author
        counts = []
        for count, start in ((2, 100), (40, 200)):
            memberships = self._members(author, adder, count, start)
            # Warm the content type cache, so only the decision's own queries count.
            list(conveying_memberships(memberships).values_list("pk", flat=True))
            with CaptureQueriesContext(connection) as queries:
                conveyed = list(conveying_memberships(memberships).values_list("pk", flat=True))
            assert len(conveyed) == count
            counts.append(len(queries))
        assert counts[0] == counts[1], counts
        if not by_delegate:
            # One query finds no delegated membership to decide, one lists the memberships.
            assert counts[0] == 2

    def test_the_member_is_looked_up_by_its_typed_key(self):
        from django.db import connection

        from library.permissions import delegation_conditions

        sql = str(DatasetItem.objects.filter(delegation_conditions()["author"]).query).lower()
        table = connection.ops.quote_name("recordings_recording")
        assert f"cast({table}.{connection.ops.quote_name('id')}" not in sql


class TestTheRightToAnnotateLapsesWithItsGiver:
    @pytest.fixture
    def annotating(self, chain):
        """The chain, with the right to annotate on both the delegate's row and the one they gave."""
        AccessRight.objects.filter(pk__in=[chain["delegated"].pk, chain["given"].pk]).update(can_annotate=True)
        assert can_annotate_object(chain["reader"], chain["recording"]) is True
        return chain

    def test_it_goes_when_the_delegate_loses_theirs_and_reading_stays(self, annotating):
        AccessRight.objects.filter(pk=annotating["delegated"].pk).update(can_annotate=False)
        assert get_read_access_result(annotating["reader"], annotating["recording"]).granted is True
        assert can_annotate_object(annotating["reader"], annotating["recording"]) is False

    def test_it_goes_when_the_delegate_may_no_longer_share(self, annotating):
        AccessRight.objects.filter(pk=annotating["delegated"].pk).update(can_share=False)
        assert can_annotate_object(annotating["reader"], annotating["recording"]) is False

    def test_two_delegates_cannot_keep_it_alive_between_them(self, annotating, make_user):
        recording, delegate = annotating["recording"], annotating["delegate"]
        second = make_user()
        _grant(recording, annotating["author"], target=second, can_share=True)
        # Each gives the other's group the right; neither holds it from the author once the delegate's own is gone.
        for giver, taker in ((delegate, second), (second, delegate)):
            group = Group.objects.create(name=f"of-{taker.pk}")
            taker.groups.add(group)
            AccessRight.objects.create(
                content_type=_ct(recording),
                object_id=str(recording.pk),
                access_giver=giver,
                access_target_group=group,
                can_read=True,
                can_annotate=True,
            )
        assert can_annotate_object(second, recording) is True
        AccessRight.objects.filter(pk=annotating["delegated"].pk).update(can_annotate=False)
        assert can_annotate_object(second, recording) is False
        assert can_annotate_object(delegate, recording) is False
