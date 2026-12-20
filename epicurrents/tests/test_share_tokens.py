"""Regression tests for share tokens (S-H4, S-H5): generated, served to those who could confer them, and throttled.

Each class inverts a proof of concept from the December 2026 security review: 2d-02 and 2b-02 (a token handed to a
caller who may not confer it), 2d-03 (a typed token found through a global existence answer and used against
integer dataset keys), 2d-07 and 2a-11 (unknown grant targets named in the answer), 0a-02 (the throttle keyed on
values the caller picks) and 0a-03 (plugin mounts outside the throttle).
"""

import io
import json
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.backends.db import SessionStore
from django.core.management import call_command
from django.test import Client, RequestFactory, override_settings
from model_bakery import baker

from conftest import post_json
from epicurrents.models import AccessRight
from epicurrents.share_tokens import GENERATED_TOKEN_LENGTH, new_share_token
from library.models import Dataset, DatasetFolder, DatasetItem
from recordings.models import Recording

DS_BASE = "/api/v1/library/datasets/"
REC_HASH = "5A5A5A5A5A5A5A5A5A5A5A5A5A5A5A5A"


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _right(obj, giver, **fields):
    return AccessRight.objects.create(content_type=_ct(obj), object_id=str(obj.pk), access_giver=giver, **fields)


def _recording(author):
    recording = baker.make(
        Recording,
        author=author,
        status=Recording.Status.READY,
        stored_name=f"{REC_HASH}.edf",
        file_extension=".edf",
    )
    _right(recording, author, access_target=author, can_read=True, can_write=True, can_share=True)
    return recording


def _dataset(author):
    dataset = Dataset.objects.create(author=author, name="shared")
    _right(dataset, author, access_target=author, can_read=True, can_write=True, can_share=True)
    return dataset


def _tokens(rows):
    return {row["public_share_token"] for row in rows if row["kind"] == "token"}


@pytest.mark.django_db
class TestTokenValueOnlyToWhoeverCouldConferIt:
    """2d-02 and 2b-02: the access listings served every token's value to callers who may not confer it."""

    def test_write_grantee_sees_the_link_rows_without_their_values(self, client, make_user):
        owner, curator = make_user(), make_user()
        dataset = _dataset(owner)
        _right(dataset, owner, access_target=curator, can_read=True, can_write=True, apply_middleware=True)
        _right(dataset, owner, public_share_token="r" * 43, can_read=True, apply_middleware=False)
        _right(dataset, owner, public_share_token="d" * 43, can_read=True, apply_middleware=True)

        client.force_login(curator)
        rows = client.get(f"{DS_BASE}{dataset.object_hash}/access/").json()
        token_rows = [row for row in rows if row["kind"] == "token"]
        assert len(token_rows) == 2
        assert all(row["public_share_token"] is None for row in token_rows)

        client.force_login(owner)
        assert _tokens(client.get(f"{DS_BASE}{dataset.object_hash}/access/").json()) == {"r" * 43, "d" * 43}

    def test_a_deidentified_sharer_is_not_handed_a_raw_link(self, client, make_user):
        owner, delegate = make_user(), make_user()
        dataset = _dataset(owner)
        _right(dataset, owner, access_target=delegate, can_read=True, can_share=True, apply_middleware=True)
        _right(dataset, owner, public_share_token="r" * 43, can_read=True, apply_middleware=False)
        _right(dataset, owner, public_share_token="d" * 43, can_read=True, apply_middleware=True)

        client.force_login(delegate)
        assert _tokens(client.get(f"{DS_BASE}{dataset.object_hash}/access/").json()) == {None, "d" * 43}

    def test_recording_listing_applies_the_same_rule(self, client, make_user):
        owner, delegate = make_user(), make_user()
        recording = _recording(owner)
        _right(recording, owner, access_target=delegate, can_read=True, can_share=True, apply_middleware=True)
        _right(recording, owner, public_share_token="r" * 43, can_read=True, apply_middleware=False)

        client.force_login(delegate)
        rows = client.get(f"/recordings/api/v1/{REC_HASH}/access/").json()
        assert _tokens(rows) == {None}

        client.force_login(owner)
        rows = client.get(f"/recordings/api/v1/{REC_HASH}/access/").json()
        assert _tokens(rows) == {"r" * 43}

    def test_a_link_outliving_the_sharers_own_right_is_withheld(self, client, make_user):
        from datetime import timedelta

        from django.utils import timezone

        owner, delegate = make_user(), make_user()
        dataset = _dataset(owner)
        soon = timezone.now() + timedelta(days=1)
        _right(dataset, owner, access_target=delegate, can_read=True, can_share=True, expires_at=soon)
        _right(dataset, owner, public_share_token="e" * 43, can_read=True)

        client.force_login(delegate)
        assert _tokens(client.get(f"{DS_BASE}{dataset.object_hash}/access/").json()) == {None}

    def test_every_row_states_its_kind(self, client, make_user):
        from django.contrib.auth.models import Group

        owner, reader = make_user(), make_user()
        dataset = _dataset(owner)
        _right(dataset, owner, access_target=reader, can_read=True)
        _right(dataset, owner, access_target_group=Group.objects.create(name="readers"), can_read=True)
        _right(dataset, owner, public_share_token="k" * 43, can_read=True)

        client.force_login(owner)
        kinds = sorted(row["kind"] for row in client.get(f"{DS_BASE}{dataset.object_hash}/access/").json())
        assert kinds == ["group", "token", "user"]


@pytest.mark.django_db
class TestTokensAreGenerated:
    """2d-03 and 2a-10: tokens were typed, and a global 409 told any signed-in user which values existed."""

    def test_a_share_link_gets_a_generated_token_returned_once_to_its_maker(self, client, make_user):
        owner = make_user()
        dataset = _dataset(owner)
        client.force_login(owner)
        first = post_json(client, f"{DS_BASE}{dataset.object_hash}/access/", {"share_link": True, "can_read": True})
        second = post_json(client, f"{DS_BASE}{dataset.object_hash}/access/", {"share_link": True, "can_read": True})
        assert first.status_code == second.status_code == 201
        tokens = {first.json()["public_share_token"], second.json()["public_share_token"]}
        assert len(tokens) == 2
        assert all(len(token) == GENERATED_TOKEN_LENGTH for token in tokens)
        assert first.json()["kind"] == "token"

    def test_a_typed_token_is_refused_whether_or_not_it_exists(self, client, make_user):
        owner, probe = make_user(), make_user()
        dataset = _dataset(owner)
        _right(dataset, owner, public_share_token="eeg2026", can_read=True)
        mine = _dataset(probe)
        client.force_login(probe)
        answers = {
            guess: post_json(client, f"{DS_BASE}{mine.object_hash}/access/", {"public_share_token": guess}).status_code
            for guess in ("eeg2025", "eeg2026")
        }
        assert answers == {"eeg2025": 400, "eeg2026": 400}
        assert not AccessRight.objects.filter(
            content_type=_ct(mine), object_id=str(mine.pk), public_share_token__isnull=False
        ).exists()

    def test_upload_returns_the_generated_token(self, client, make_user, tmp_path):
        owner = make_user()
        client.force_login(owner)
        staging = tmp_path / "staging"
        staging.mkdir()
        with (
            override_settings(RECORDINGS_STAGING_PATH=str(staging), RECORDINGS_UPLOAD_PATH=str(tmp_path / "up")),
            patch("recordings.tasks.process_recording.delay"),
        ):
            upload = io.BytesIO(b"fake edf data")
            upload.name = "sample.edf"
            resp = client.post(
                f"/recordings/api/v1/upload?{urlencode({'share_link': 'true'})}", {"file": upload}, format="multipart"
            )
        assert resp.status_code == 202, resp.content
        token = resp.json()["share_token"]
        assert len(token) == GENERATED_TOKEN_LENGTH
        assert AccessRight.objects.filter(public_share_token=token, can_read=True, apply_middleware=True).exists()


@pytest.mark.django_db
class TestTokenRoutesResolveDatasetsByHashOnly:
    """2d-03: an anonymous caller walked integer dataset keys with a token until one answered."""

    def test_the_key_finds_nothing_with_a_token_and_the_hash_does(self, make_user):
        owner = make_user()
        dataset = _dataset(owner)
        recording = _recording(owner)
        DatasetItem.objects.create(dataset=dataset, content_type=_ct(recording), object_id=str(recording.pk))
        token = "w" * GENERATED_TOKEN_LENGTH
        _right(dataset, owner, public_share_token=token, can_read=True)

        anonymous = Client()
        for suffix in ("", "items/", "browse/", "folders/", "snapshots/", "subject-schema/"):
            by_key = anonymous.get(f"{DS_BASE}{dataset.pk}/{suffix}", {"share_token": token})
            assert by_key.status_code == 404, suffix
        by_hash = anonymous.get(f"{DS_BASE}{dataset.object_hash}/", {"share_token": token})
        assert by_hash.status_code == 200
        assert by_hash.json()["id"] is None
        items = anonymous.get(f"{DS_BASE}{dataset.object_hash}/items/", {"share_token": token})
        assert [row["object_hash"] for row in items.json()] == [REC_HASH]

    def test_folders_and_snapshots_carry_no_dataset_key_for_a_token_reader(self, client, make_user):
        owner = make_user()
        dataset = _dataset(owner)
        DatasetFolder.objects.create(dataset=dataset, name="session 1")
        client.force_login(owner)
        assert post_json(client, f"{DS_BASE}{dataset.object_hash}/snapshots/", {"label": "v1"}).status_code == 201
        token = "f" * GENERATED_TOKEN_LENGTH
        _right(dataset, owner, public_share_token=token, can_read=True)

        anonymous = Client()
        folders = anonymous.get(f"{DS_BASE}{dataset.object_hash}/folders/", {"share_token": token})
        assert folders.status_code == 200
        assert [row["dataset_id"] for row in folders.json()] == [None]
        snapshots = anonymous.get(f"{DS_BASE}{dataset.object_hash}/snapshots/", {"share_token": token})
        assert snapshots.status_code == 200
        snapshot = snapshots.json()[0]
        assert snapshot["dataset_id"] is None
        detail = anonymous.get(f"{DS_BASE}snapshots/{snapshot['object_hash']}/", {"share_token": token})
        assert detail.status_code == 200
        assert detail.json()["dataset_id"] is None

        assert client.get(f"{DS_BASE}{dataset.object_hash}/folders/").json()[0]["dataset_id"] == dataset.pk

    def test_a_signed_in_caller_keeps_the_key_without_a_token(self, client, make_user):
        owner = make_user()
        dataset = _dataset(owner)
        client.force_login(owner)
        resp = client.get(f"{DS_BASE}{dataset.pk}/")
        assert resp.status_code == 200
        assert resp.json()["id"] == dataset.pk


@pytest.mark.django_db
class TestUnknownTargetsAreNotNamed:
    """2d-07 and 2a-11: a refused grant named the id that does not exist."""

    def test_dataset_grant(self, client, make_user):
        owner = make_user()
        dataset = _dataset(owner)
        client.force_login(owner)
        for payload in ({"access_target_id": 987654}, {"access_target_group_id": 987654}):
            resp = post_json(client, f"{DS_BASE}{dataset.object_hash}/access/", payload)
            assert resp.status_code == 400
            assert resp.json()["detail"] == "Unknown access target"

    def test_upload(self, client, make_user, tmp_path):
        owner = make_user()
        client.force_login(owner)
        staging = tmp_path / "staging"
        staging.mkdir()
        with (
            override_settings(RECORDINGS_STAGING_PATH=str(staging), RECORDINGS_UPLOAD_PATH=str(tmp_path / "up")),
            patch("recordings.tasks.process_recording.delay"),
        ):
            for param in ("user_access", "group_access"):
                upload = io.BytesIO(b"fake edf data")
                upload.name = "sample.edf"
                qs = urlencode({param: "987654:r"})
                resp = client.post(f"/recordings/api/v1/upload?{qs}", {"file": upload}, format="multipart")
                assert resp.status_code == 400
                assert "987654" not in resp.json()["detail"]


@pytest.mark.django_db
class TestThrottleCountsWhatTheCallerCannotChoose:
    """0a-02 and 0a-03: a fresh token or cookie per request was a fresh budget, and plugin mounts were unthrottled."""

    @staticmethod
    def _call(path, *, user=None, cookie=None, method="get"):
        from epicurrents.throttle import check_request_throttle

        request = getattr(RequestFactory(), method)(path)
        request.user = user or AnonymousUser()
        request.session = SessionStore(cookie)
        return check_request_throttle(request)

    @override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_IP_RATE=5, API_THROTTLE_RATES={"default": 1000})
    def test_rotating_tokens_and_made_up_cookies_meet_the_ip_ceiling(self):
        tokens = [self._call(f"/api/v1/user/auth-config?share_token=guess{i}") for i in range(8)]
        assert tokens[:5] == [None] * 5 and all(v is not None for v in tokens[5:])

    @override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_IP_RATE=5, API_THROTTLE_RATES={"default": 1000})
    def test_made_up_cookies_meet_the_ip_ceiling(self):
        cookies = [self._call("/api/v1/user/auth-config", cookie=f"madeupsession{i:04d}") for i in range(8)]
        assert cookies[:5] == [None] * 5 and all(v is not None for v in cookies[5:])

    @override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_IP_RATE=0, API_THROTTLE_RATES={"default": 3})
    def test_one_token_has_its_own_ceiling_beside_the_ip(self):
        verdicts = [self._call("/api/v1/user/auth-config?share_token=same") for _ in range(5)]
        assert verdicts[:3] == [None] * 3 and all(v is not None for v in verdicts[3:])

    @override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_IP_RATE=0, API_THROTTLE_RATES={"default": 3})
    def test_a_real_session_is_counted_and_a_made_up_one_is_not(self):
        session = SessionStore()
        session["seen"] = True
        session.create()
        real = [self._call("/api/v1/user/auth-config", cookie=session.session_key) for _ in range(5)]
        assert real[:3] == [None] * 3 and all(v is not None for v in real[3:])
        made_up = [self._call("/api/v1/user/auth-config", cookie="madeupsession0000") for _ in range(5)]
        assert made_up == [None] * 5

    @override_settings(API_THROTTLE_ENABLED=True, API_THROTTLE_RATES={"default": 2, "upload": 2})
    def test_plugin_mounts_are_throttled(self, make_user):
        user = make_user()
        verdicts = [self._call("/plugin/dicom/api/v1/dicom/upload/", user=user, method="post") for _ in range(4)]
        assert verdicts[:2] == [None, None] and all(v is not None for v in verdicts[2:])


@pytest.mark.django_db
def test_weak_share_tokens_lists_typed_tokens_without_their_values(make_user, capsys):
    owner = make_user()
    dataset = _dataset(owner)
    typed = _right(dataset, owner, public_share_token="eeg2026", can_read=True, apply_middleware=False)
    _right(dataset, owner, public_share_token="g" * GENERATED_TOKEN_LENGTH, can_read=True)

    call_command("weak_share_tokens", "--format", "json")
    rows = json.loads(capsys.readouterr().out)
    assert [row["right"] for row in rows] == [typed.pk]
    assert rows[0]["object"] == dataset.object_hash
    assert rows[0]["raw"] is True

    call_command("weak_share_tokens")
    assert "eeg2026" not in capsys.readouterr().out


@pytest.mark.django_db
def test_weak_share_tokens_goes_by_length_and_marks_a_publicly_listed_token(make_user, capsys):
    owner = make_user()
    dataset = _dataset(owner)
    # A project's random token of its own making, shorter than a generated one, is listed: length is all there is.
    project_made = _right(dataset, owner, public_share_token=new_share_token()[:32], can_read=True)
    listed = _right(dataset, owner, public_share_token="listed01", can_read=True)
    Dataset.objects.filter(pk=dataset.pk).update(public_listing=listed)

    call_command("weak_share_tokens", "--format", "json")
    rows = {row["right"]: row for row in json.loads(capsys.readouterr().out)}
    assert set(rows) == {project_made.pk, listed.pk}
    assert rows[project_made.pk]["token_length"] == 32
    assert rows[project_made.pk]["publicly_listed"] is False
    assert rows[listed.pk]["publicly_listed"] is True

    call_command("weak_share_tokens")
    out = capsys.readouterr().out
    assert "not generated by the platform" in out
    assert "public" in out


@pytest.mark.django_db
class TestTheTrailNeverHoldsATokenValue:
    """Re-review of PR 42: the change log held each new link's value, and from there every backup did."""

    def test_a_new_share_link_is_logged_without_its_value(self, client, make_user):
        from activity.audit import WITHHELD_SENTINEL
        from activity.models import ObjectChangeLog

        owner = make_user()
        dataset = _dataset(owner)
        client.force_login(owner)
        resp = post_json(client, f"{DS_BASE}{dataset.object_hash}/access/", {"share_link": True, "can_read": True})
        assert resp.status_code in (200, 201), resp.content
        token = resp.json()["public_share_token"]
        right = AccessRight.objects.get(public_share_token=token)

        rows = ObjectChangeLog.objects.filter(content_type=_ct(right), object_id=str(right.pk))
        assert rows.exists()
        logged = json.dumps([[row.before_state, row.changes] for row in rows], default=str)
        assert token not in logged
        assert WITHHELD_SENTINEL in logged

    def test_a_rollback_cannot_bring_a_deleted_link_back(self, make_user, make_superuser):
        from activity.audit import RollbackRefused, rollback_change
        from activity.models import Activity, ObjectChangeLog
        from activity.system_activity import with_system_activity

        owner, admin = make_user(), make_superuser()
        dataset = _dataset(owner)
        with with_system_activity("test.share_link", interface=Activity.Interface.COMMAND):
            right = _right(dataset, owner, public_share_token=new_share_token(), can_read=True)
            right_pk = right.pk
            right.delete()
        deletion = ObjectChangeLog.objects.get(
            content_type=ContentType.objects.get_for_model(AccessRight),
            object_id=str(right_pk),
            action=ObjectChangeLog.ACTION_DELETE,
        )
        with pytest.raises(RollbackRefused, match="share link"):
            rollback_change(user=admin, change_id=deletion.pk)
        assert not AccessRight.objects.filter(pk=right_pk).exists()


@pytest.mark.django_db
def test_a_share_link_row_prints_none_of_its_token(make_user):
    owner = make_user()
    right = _right(_dataset(owner), owner, public_share_token="eeg26", can_read=True)
    assert "eeg26" not in str(right) and "eeg" not in str(right)
