"""What a grant is served on once it is found, and the listings and commands that must say the same.

The object's own author reads it raw whatever row grants it; a listing's prefilter leaves out nothing the resolver
grants; and a malformed identifier in a free-text ``object_id`` column fails no page that reads it.
"""

from datetime import timedelta
from io import StringIO

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.utils import timezone
from model_bakery import baker

from epicurrents import permissions
from epicurrents.models import AccessRight
from epicurrents.permissions import (
    get_read_access_result,
    get_read_access_results,
    is_integer_key,
    object_authors,
    register_terms_refusal,
)
from library.models import Dataset, DatasetItem
from library.permissions import conveying_memberships
from library.tests.test_release import _grant, _recording

pytestmark = pytest.mark.django_db

DATASETS = "/api/v1/library/datasets/"


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _upload_row(obj, author):
    """The row an upload writes its author: it states no terms, so it takes the de-identifying default."""
    return AccessRight.objects.create(
        content_type=_ct(obj),
        object_id=str(obj.pk),
        access_giver=author,
        access_target=author,
        can_read=True,
        can_write=True,
    )


def _nest(outer, inner):
    return DatasetItem.objects.create(
        dataset=outer, content_type=_ct(inner), object_id=str(inner.pk), added_by=outer.author
    )


@pytest.fixture
def refusals(monkeypatch):
    monkeypatch.setattr(permissions, "_TERMS_REFUSALS", {})


class TestTheAuthorsOwnRead:
    def test_an_uploads_row_is_served_raw(self, user, make_user):
        recording = _recording(user)
        row = _upload_row(recording, user)
        assert row.apply_middleware is True
        assert get_read_access_result(user, recording).apply_middleware is False
        assert get_read_access_results(user, [recording])[str(recording.pk)].apply_middleware is False

    def test_a_grantee_and_a_token_reader_stay_de_identified(self, user, make_user):
        recording, reader = _recording(user), make_user()
        _grant(recording, user, target=reader, apply_middleware=True)
        assert get_read_access_result(reader, recording).apply_middleware is True

    def test_authorship_alone_grants_nothing(self, user):
        assert not get_read_access_result(user, _recording(user)).granted


class TestExplainAccessAgreesWithTheResolver:
    def _run(self, obj, user):
        out = StringIO()
        call_command("explain_access", "recordings.recording", str(obj.pk), user.get_username(), stdout=out)
        return out.getvalue()

    def test_a_terms_refusal_is_reported_as_a_denial(self, user, make_user, refusals):
        recording, reader = _recording(user), make_user()
        _grant(recording, user, target=reader, apply_middleware=True)
        register_terms_refusal("recordings.recording", lambda obj: True)
        output = self._run(recording, reader)
        assert "DENIED at step 4" in output
        assert "GRANTED" not in output

    def test_the_authors_row_is_reported_as_served_raw(self, user, refusals):
        recording = _recording(user)
        _upload_row(recording, user)
        output = self._run(recording, user)
        assert "GRANTED at step 4" in output
        assert "served raw" in output


class TestADatasetInsideADataset:
    def _names(self, client):
        return [row["name"] for row in client.get(DATASETS).json()]

    @pytest.fixture
    def nested(self, client, user, make_user):
        reader = make_user()
        outer = Dataset.objects.create(author=user, name="outer", object_hash="E" * 32)
        inner = Dataset.objects.create(author=user, name="inner", object_hash="F" * 32)
        _nest(outer, inner)
        _grant(outer, user, target=reader)
        client.force_login(reader)
        return outer, inner

    def test_is_listed_as_its_detail_route_answers(self, client, nested):
        _outer, inner = nested
        assert client.get(f"{DATASETS}{inner.object_hash}/").status_code == 200
        assert self._names(client) == ["inner", "outer"]

    def test_is_not_listed_once_its_adder_may_not_share_it(self, client, nested, make_user):
        _outer, inner = nested
        Dataset.objects.filter(pk=inner.pk).update(author=make_user())
        assert client.get(f"{DATASETS}{inner.object_hash}/").status_code == 403
        assert self._names(client) == ["outer"]

    def test_the_prefilter_holds_every_conveying_membership(self, nested):
        rows = DatasetItem.objects.all()
        exact = set(conveying_memberships(rows).values_list("pk", flat=True))
        assert exact
        assert exact <= set(conveying_memberships(rows, exact=False).values_list("pk", flat=True))


class TestMalformedKeys:
    @pytest.mark.parametrize("value", ["²", "٣", "007", "-1", "", "1 ", "1\n", "9" * 19])
    def test_are_no_integer_key(self, value):
        assert not is_integer_key(value)

    @pytest.mark.parametrize("value", ["0", "7", 42, "9" * 18])
    def test_a_key_is(self, value):
        assert is_integer_key(value)

    @pytest.mark.parametrize("value", ["²", "9" * 40])
    def test_a_malformed_membership_fails_no_page(self, client, user, value):
        dataset = Dataset.objects.create(author=user, name="D", object_hash="F" * 32)
        recording = _recording(user)
        DatasetItem.objects.create(dataset=dataset, content_type=_ct(recording), object_id=value, added_by=user)
        assert object_authors(_ct(recording), [value]) == {}
        _grant(dataset, user, target=user)
        client.force_login(user)
        assert client.get(f"{DATASETS}{dataset.object_hash}/").status_code == 200
        assert client.get(f"{DATASETS}{dataset.object_hash}/items/").status_code == 200
        call_command("lapsed_dataset_members", stdout=StringIO())


class TestRenewal:
    GRANTS = "/api/v1/federation/grants/"

    @pytest.fixture
    def grant(self, client, user):
        from federation.models import FederatedPeer

        peer = baker.make(FederatedPeer, url="https://peer.example.org", is_trusted=True)
        recording = _recording(user)
        client.force_login(user)
        return AccessRight.objects.create(
            content_type=_ct(recording),
            object_id=str(recording.pk),
            access_giver=user,
            federated_peer=peer,
            can_read=True,
            expires_at=timezone.now() + timedelta(days=10),
        )

    def _patch(self, client, grant, **body):
        from conftest import patch_json

        return patch_json(client, f"{self.GRANTS}{grant.pk}/", body)

    @pytest.mark.parametrize("days", [1, 20])
    def test_a_time_without_a_zone_is_the_servers(self, client, grant, days):
        naive = timezone.make_naive(timezone.now() + timedelta(days=days)).replace(microsecond=0)
        assert self._patch(client, grant, expires_at=naive.isoformat()).status_code == 200
        grant.refresh_from_db()
        assert grant.expires_at == timezone.make_aware(naive)

    def test_an_empty_body_changes_nothing(self, client, grant):
        before = grant.expires_at
        assert self._patch(client, grant).status_code == 400
        grant.refresh_from_db()
        assert grant.expires_at == before
        assert self._patch(client, grant, expires_at=None).status_code == 200
        grant.refresh_from_db()
        assert grant.expires_at is None

    def test_a_trashed_objects_grant_is_shortened_and_not_extended(self, client, grant):
        from recordings.models import Recording

        Recording.objects.filter(pk=grant.object_id).update(deleted_at=timezone.now())
        later = (timezone.now() + timedelta(days=20)).isoformat()
        assert self._patch(client, grant, expires_at=later).status_code == 404
        assert self._patch(client, grant, expires_at=None).status_code == 404
        sooner = (timezone.now() + timedelta(days=1)).isoformat()
        assert self._patch(client, grant, expires_at=sooner).status_code == 200
