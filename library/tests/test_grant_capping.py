"""Contract tests for the grant-delegation cap (``epicurrents.granting``).

Pins the no-amplification rule on the library grant endpoints — the only
grant-creation surface on existing objects — and the author-row protection on
the revoke endpoints. Extraction-plan §3.8 is the design record.
"""

import json
from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from model_bakery import baker

from epicurrents.models import AccessRight
from library.models import Dataset

pytestmark = pytest.mark.django_db


def _post_json(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json")


def _grant_url(dataset):
    return f"/api/v1/library/datasets/{dataset.pk}/access/"


def _revoke_url(dataset, right_id):
    return f"/api/v1/library/datasets/{dataset.pk}/access/{right_id}/"


def _make_dataset(author):
    return baker.make(Dataset, author=author)


def _make_right(obj, target, **flags):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    defaults = {"can_read": True, "can_write": False, "can_share": False, "apply_middleware": True}
    defaults.update(flags)
    return AccessRight.objects.create(
        content_type=ct,
        object_id=str(obj.pk),
        access_giver=obj.author,
        access_target=target,
        **defaults,
    )


class TestGrantAmplificationCap:
    def test_share_only_holder_cannot_confer_write(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_write": True})
        assert resp.status_code == 403
        assert not AccessRight.objects.filter(access_target=third).exists()

    def test_share_holder_cannot_confer_raw_bytes_to_self(self, client, make_user):
        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": sharer.pk, "apply_middleware": False})
        assert resp.status_code == 403
        assert AccessRight.objects.filter(access_target=sharer).count() == 1

    def test_share_holder_with_raw_read_may_confer_raw(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True, apply_middleware=False)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "apply_middleware": False})
        assert resp.status_code == 201

    def test_share_and_write_holder_may_confer_write(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True, can_write=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_write": True})
        assert resp.status_code == 201

    def test_share_holder_may_confer_deidentified_read(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert resp.status_code == 201

    def test_author_is_unrestricted(self, client, make_user):
        author, third = make_user(), make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        resp = _post_json(
            client,
            _grant_url(dataset),
            {"access_target_id": third.pk, "can_write": True, "can_share": True, "apply_middleware": False},
        )
        assert resp.status_code == 201

    def test_superuser_is_unrestricted(self, client, make_user, make_superuser):
        author, third = make_user(), make_user()
        dataset = _make_dataset(author)
        client.force_login(make_superuser())
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_write": True})
        assert resp.status_code == 201

    def test_group_share_rights_count_as_held(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        group = baker.make(Group)
        sharer.groups.add(group)
        dataset = _make_dataset(author)
        ct = ContentType.objects.get_for_model(dataset, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(dataset.pk),
            access_giver=author,
            access_target_group=group,
            can_read=True,
            can_share=True,
            can_write=True,
        )
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_write": True})
        assert resp.status_code == 201

    def test_expired_share_grant_does_not_qualify(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = baker.make(Dataset, author=author, object_hash="F" * 32)
        _make_right(dataset, sharer, can_share=True, expires_at=timezone.now() - timedelta(days=1))
        client.force_login(sharer)
        by_hash = f"/api/v1/library/datasets/{dataset.object_hash}/access/"
        assert _post_json(client, by_hash, {"access_target_id": third.pk}).status_code == 403
        # By key it answers as a missing dataset to someone whose every right on it has expired.
        assert _post_json(client, _grant_url(dataset), {"access_target_id": third.pk}).status_code == 404

    def test_conferred_expiry_capped_at_grantor_share_expiry(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        bound = timezone.now() + timedelta(days=7)
        _make_right(dataset, sharer, can_share=True, expires_at=bound)
        client.force_login(sharer)

        over = _post_json(
            client,
            _grant_url(dataset),
            {"access_target_id": third.pk, "expires_at": (bound + timedelta(days=1)).isoformat()},
        )
        assert over.status_code == 403

        unbounded = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert unbounded.status_code == 403

        within = _post_json(
            client,
            _grant_url(dataset),
            {"access_target_id": third.pk, "expires_at": (bound - timedelta(days=1)).isoformat()},
        )
        assert within.status_code == 201

    def test_unbounded_share_grant_may_confer_unbounded(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert resp.status_code == 201

    def test_share_token_grant_refuses_write_and_share(self, client, make_user):
        author = make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        resp = _post_json(
            client,
            _grant_url(dataset),
            {"public_share_token": "cap-test-token", "can_write": True},
        )
        assert resp.status_code == 400
        assert not AccessRight.objects.filter(public_share_token="cap-test-token").exists()

    def test_refusal_emits_security_event(self, client, make_user, caplog):
        import logging

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        client.force_login(sharer)
        with caplog.at_level(logging.WARNING, logger="epicurrents.security"):
            _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_write": True})
        events = [
            r
            for r in caplog.records
            if getattr(r, "security_event_type", "") == "permission.grant_amplification_refused"
        ]
        assert len(events) == 1
        assert events[0].reason == "can_write"
        assert events[0].actor_id == sharer.pk


class TestAuthorRowRevokeProtection:
    def test_share_holder_cannot_revoke_author_row(self, client, make_user):
        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        author_row = _make_right(dataset, author, can_write=True, can_share=True)
        _make_right(dataset, sharer, can_share=True)
        client.force_login(sharer)
        resp = client.delete(_revoke_url(dataset, author_row.pk))
        assert resp.status_code == 403
        assert AccessRight.objects.filter(pk=author_row.pk).exists()

    def test_share_holder_may_revoke_third_party_row(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        third_row = _make_right(dataset, third)
        client.force_login(sharer)
        resp = client.delete(_revoke_url(dataset, third_row.pk))
        assert resp.status_code == 200
        assert not AccessRight.objects.filter(pk=third_row.pk).exists()

    def test_author_may_revoke_own_row(self, client, make_user):
        author = make_user()
        dataset = _make_dataset(author)
        author_row = _make_right(dataset, author, can_write=True, can_share=True)
        client.force_login(author)
        resp = client.delete(_revoke_url(dataset, author_row.pk))
        assert resp.status_code == 200

    def test_superuser_may_revoke_author_row(self, client, make_user, make_superuser):
        author = make_user()
        dataset = _make_dataset(author)
        author_row = _make_right(dataset, author, can_write=True, can_share=True)
        client.force_login(make_superuser())
        resp = client.delete(_revoke_url(dataset, author_row.pk))
        assert resp.status_code == 200


class TestCleanSlateFindings:
    def test_sharer_without_read_cannot_confer_read(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_read=False, can_share=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert resp.status_code == 403

    def test_naive_expiry_input_is_handled_not_crashed(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        bound = timezone.now() + timedelta(days=7)
        _make_right(dataset, sharer, can_share=True, expires_at=bound)
        client.force_login(sharer)
        naive_within = (bound - timedelta(days=1)).replace(tzinfo=None).isoformat()
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "expires_at": naive_within})
        assert resp.status_code == 201

    def test_expired_share_grant_does_not_qualify_on_recordings_manager(self, client, make_user):
        from recordings.models import Recording

        author, sharer = make_user(), make_user()
        recording = baker.make(Recording, author=author, status=Recording.Status.READY, stored_name="C" * 32 + ".edf")
        ct = ContentType.objects.get_for_model(recording, for_concrete_model=False)
        AccessRight.objects.create(
            content_type=ct,
            object_id=str(recording.pk),
            access_giver=author,
            access_target=sharer,
            can_read=True,
            can_share=True,
            expires_at=timezone.now() - timedelta(days=1),
        )
        client.force_login(sharer)
        resp = client.get(f"/recordings/api/v1/{'C' * 32}/access/")
        assert resp.status_code == 403


def _group_right(obj, group, **flags):
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    defaults = {"can_read": True, "can_write": False, "can_share": False, "apply_middleware": True}
    defaults.update(flags)
    return AccessRight.objects.create(
        content_type=ct, object_id=str(obj.pk), access_giver=obj.author, access_target_group=group, **defaults
    )


class TestCapFollowsTheServedTerms:
    """Review finding 0a-05: the cap is what the grantor is served, not a fold over every row that reaches them."""

    def test_own_deidentified_row_outranks_a_raw_group_row(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="raw readers")
        sharer.groups.add(group)
        _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        _group_right(dataset, group, apply_middleware=False)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "apply_middleware": False})
        assert resp.status_code == 403
        assert not AccessRight.objects.filter(access_target=third).exists()

    def test_a_deidentifying_group_row_outranks_a_raw_one(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        raw, deidentified = Group.objects.create(name="raw"), Group.objects.create(name="de-identified")
        sharer.groups.add(raw, deidentified)
        _group_right(dataset, raw, apply_middleware=False, can_share=True)
        _group_right(dataset, deidentified, apply_middleware=True)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "apply_middleware": False})
        assert resp.status_code == 403

    def test_a_raw_grant_cannot_outlive_the_raw_row(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        raw, sharers = Group.objects.create(name="raw for a day"), Group.objects.create(name="sharers")
        sharer.groups.add(raw, sharers)
        raw_until = timezone.now() + timedelta(days=1)
        _group_right(dataset, raw, apply_middleware=False, expires_at=raw_until)
        # Share authority without expiry, from a row that reads nothing: only the raw row bounds the grant.
        _group_right(dataset, sharers, can_read=False, can_share=True)
        client.force_login(sharer)
        unbounded = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "apply_middleware": False})
        assert unbounded.status_code == 403
        deidentified = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert deidentified.status_code == 403  # the read row bounds a read grant as well
        within = _post_json(
            client,
            _grant_url(dataset),
            {"access_target_id": third.pk, "apply_middleware": False, "expires_at": raw_until.isoformat()},
        )
        assert within.status_code == 201

    def test_a_write_grant_cannot_outlive_the_write_row(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        writers = Group.objects.create(name="writers for a day")
        sharer.groups.add(writers)
        write_until = timezone.now() + timedelta(days=1)
        _make_right(dataset, sharer, can_share=True)
        _group_right(dataset, writers, can_read=False, can_write=True, expires_at=write_until)
        client.force_login(sharer)
        later = (write_until + timedelta(days=1)).isoformat()
        payload = {"access_target_id": third.pk, "can_write": True, "expires_at": later}
        assert _post_json(client, _grant_url(dataset), payload).status_code == 403
        payload["expires_at"] = write_until.isoformat()
        assert _post_json(client, _grant_url(dataset), payload).status_code == 201

    def test_conferrable_rights_reads_like_the_resolver(self, make_user):
        from django.contrib.auth.models import Group

        from epicurrents.granting import conferrable_rights
        from epicurrents.permissions import get_read_access_result

        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="raw")
        sharer.groups.add(group)
        _group_right(dataset, group, apply_middleware=False)
        own = _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        assert conferrable_rights(sharer, dataset).raw_access is False
        assert get_read_access_result(sharer, dataset).apply_middleware is True
        own.delete()
        _make_right(dataset, sharer, can_share=True, can_read=False)
        assert conferrable_rights(sharer, dataset).raw_access is True
        assert get_read_access_result(sharer, dataset).apply_middleware is False


class TestDelegateCannotWidenOwnTerms:
    """Review finding 0a-05: deleting the restricting row a delegate reads by would let them fall through to raw."""

    def test_delegate_cannot_revoke_own_deidentifying_row(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="raw")
        sharer.groups.add(group)
        _group_right(dataset, group, apply_middleware=False)
        own = _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        client.force_login(sharer)
        resp = client.delete(_revoke_url(dataset, own.pk))
        assert resp.status_code == 403
        assert AccessRight.objects.filter(pk=own.pk).exists()

    def test_delegate_cannot_revoke_a_deidentifying_group_row_of_theirs(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="de-identified")
        sharer.groups.add(group)
        row = _group_right(dataset, group, apply_middleware=True)
        _make_right(dataset, sharer, can_read=False, can_share=True)
        client.force_login(sharer)
        assert client.delete(_revoke_url(dataset, row.pk)).status_code == 403

    def test_delegate_cannot_revoke_own_deidentifying_row_on_a_recording(self, client, make_user):
        from recordings.models import Recording

        author, sharer = make_user(), make_user()
        recording = baker.make(Recording, author=author, status=Recording.Status.READY, stored_name="D" * 32 + ".edf")
        own = _make_right(recording, sharer, can_share=True, apply_middleware=True)
        client.force_login(sharer)
        assert client.delete(f"/recordings/api/v1/{'D' * 32}/access/{own.pk}/").status_code == 403
        assert AccessRight.objects.filter(pk=own.pk).exists()

    def test_delegate_may_revoke_own_raw_row(self, client, make_user):
        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        own = _make_right(dataset, sharer, can_share=True, apply_middleware=False)
        client.force_login(sharer)
        assert client.delete(_revoke_url(dataset, own.pk)).status_code == 200

    def test_author_may_revoke_the_delegates_row(self, client, make_user):
        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        own = _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        client.force_login(author)
        assert client.delete(_revoke_url(dataset, own.pk)).status_code == 200


class TestWriteImpliesRead:
    """Review finding 6a-03, ruled: write implies read, so a write grant is stored with read."""

    def test_a_write_only_dataset_grant_is_stored_with_read(self, client, make_user):
        author, third = make_user(), make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        resp = _post_json(
            client, _grant_url(dataset), {"access_target_id": third.pk, "can_read": False, "can_write": True}
        )
        assert resp.status_code == 201
        assert resp.json()["can_read"] is True
        row = AccessRight.objects.get(access_target=third)
        assert (row.can_read, row.can_write) == (True, True)

    def test_a_delegate_without_read_cannot_confer_write(self, client, make_user):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_read=False, can_write=True, can_share=True)
        client.force_login(sharer)
        resp = _post_json(
            client, _grant_url(dataset), {"access_target_id": third.pk, "can_read": False, "can_write": True}
        )
        assert resp.status_code == 403


class TestOwnRowRevocationIsExact:
    """PR 41 re-review: the own-row rule refuses only a removal that could widen the delegate's terms."""

    def test_delegate_may_revoke_a_group_row_their_own_row_overrides(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="de-identified")
        sharer.groups.add(group)
        row = _group_right(dataset, group, apply_middleware=True)
        _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        client.force_login(sharer)
        assert client.delete(_revoke_url(dataset, row.pk)).status_code == 200

    def test_delegate_may_revoke_own_row_with_a_deidentifying_group_row_behind_it(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        group = Group.objects.create(name="de-identified")
        sharer.groups.add(group)
        _group_right(dataset, group, apply_middleware=True, can_share=True)
        own = _make_right(dataset, sharer, apply_middleware=True)
        client.force_login(sharer)
        assert client.delete(_revoke_url(dataset, own.pk)).status_code == 200

    def test_delegate_cannot_revoke_the_only_read_row_they_hold(self, client, make_user):
        """With no read row left their terms would come from whatever else reaches them, which the rows do not say."""
        author, sharer = make_user(), make_user()
        dataset = _make_dataset(author)
        own = _make_right(dataset, sharer, can_share=True, apply_middleware=True)
        client.force_login(sharer)
        assert client.delete(_revoke_url(dataset, own.pk)).status_code == 403


class TestConferringTheRightToAnnotate:
    @pytest.mark.parametrize(
        ("held", "expected"),
        [
            ({}, 403),
            # Write access to a dataset reaches none of its members, where the right to annotate reaches them all.
            ({"can_write": True}, 403),
            ({"can_annotate": True}, 201),
        ],
    )
    def test_a_sharer_confers_it_only_when_their_own_row_holds_it(self, client, make_user, held, expected):
        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True, **held)
        client.force_login(sharer)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk, "can_annotate": True})
        assert resp.status_code == expected
        assert AccessRight.objects.filter(access_target=third, can_annotate=True).exists() is (expected == 201)

    def test_a_grant_that_does_not_name_it_is_without_it(self, client, make_user):
        author, third = make_user(), make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        resp = _post_json(client, _grant_url(dataset), {"access_target_id": third.pk})
        assert resp.status_code == 201
        assert resp.json()["can_annotate"] is False

    def test_a_share_token_is_refused_it_whoever_asks(self, client, make_user):
        author = make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        resp = _post_json(client, _grant_url(dataset), {"share_link": True, "can_annotate": True})
        assert resp.status_code == 400
        assert not AccessRight.objects.filter(public_share_token__isnull=False).exists()

    def test_the_author_of_a_new_dataset_holds_every_right_on_it(self, client, make_user):
        author = make_user()
        client.force_login(author)
        resp = _post_json(client, "/api/v1/library/datasets/", {"name": "mine"})
        assert resp.status_code in (200, 201)
        assert AccessRight.objects.get(access_target=author).can_annotate is True

    def test_it_implies_reading(self, client, make_user):
        author, third = make_user(), make_user()
        dataset = _make_dataset(author)
        client.force_login(author)
        payload = {"access_target_id": third.pk, "can_read": False, "can_annotate": True}
        resp = _post_json(client, _grant_url(dataset), payload)
        assert resp.status_code == 201
        assert resp.json()["can_read"] is True

    def test_it_may_not_outlive_the_row_it_rests_on(self, client, make_user):
        from django.contrib.auth.models import Group

        author, sharer, third = make_user(), make_user(), make_user()
        dataset = _make_dataset(author)
        _make_right(dataset, sharer, can_share=True)
        group = Group.objects.create(name="raters")
        sharer.groups.add(group)
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(dataset, for_concrete_model=False),
            object_id=str(dataset.pk),
            access_giver=author,
            access_target_group=group,
            can_read=True,
            can_annotate=True,
            expires_at=timezone.now() + timedelta(days=1),
        )
        client.force_login(sharer)
        payload = {"access_target_id": third.pk, "can_annotate": True}
        assert _post_json(client, _grant_url(dataset), payload).status_code == 403
        payload["expires_at"] = (timezone.now() + timedelta(hours=1)).isoformat()
        assert _post_json(client, _grant_url(dataset), payload).status_code == 201
