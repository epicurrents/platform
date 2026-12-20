"""Contract tests for the delegation cap on federated grants (``federation.services`` over ``epicurrents.granting``).

The federated counterpart of ``library/tests/test_grant_capping.py``: a peer grant is capped by what its giver holds,
renewal asks the cap again, the object's author controls every grant on it, media travels only where the giver said
so, and the terms refusals reach peers. Peer requests here are real ones: the test signs an Ed25519 token as the peer
and the request goes through ``parse_federation_auth`` unpatched.

Review reproductions: 3a-01 (S-H6), 3a-04/3a-07, 3a-16, and the V2 media lead (S-H7).
"""

import json
from datetime import timedelta

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from epicurrents.models import AccessRight
from federation.auth import create_jwt, generate_keypair, load_private_key
from federation.models import FederatedPeer
from recordings.models import Recording, RecordingMeta

pytestmark = pytest.mark.django_db

LOCAL_URL = "https://owner.example.org"
PEER_URL = "https://peer.example.com"
HASH = "3A3A3A3A3A3A3A3A3A3A3A3A3A3A3A3A"
PHI = "X 01-JAN-1970 John_Doe_PHI"
GRANTS = "/api/v1/federation/grants/"


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


def _post(client, url, data):
    return client.post(url, json.dumps(data), content_type="application/json")


def _patch(client, url, data):
    return client.patch(url, json.dumps(data), content_type="application/json")


@pytest.fixture
def federation(settings):
    """Configure this instance for federation and register one trusted peer whose key the test holds."""
    pub, priv = generate_keypair()
    settings.FEDERATION_INSTANCE_URL = LOCAL_URL
    settings.FEDERATION_PUBLIC_KEY = pub
    settings.FEDERATION_PRIVATE_KEY = priv
    peer_pub, peer_priv = generate_keypair()
    peer = FederatedPeer.objects.create(url=PEER_URL, public_key=peer_pub, is_trusted=True)
    return peer, load_private_key(peer_priv)


def _peer_get(client, key, path, *, query="", range_header=""):
    """One GET as the peer, with a freshly minted token bound to this request."""
    token = create_jwt(
        key, issuer=PEER_URL, audience=LOCAL_URL, subject="42", method="GET", path=path, range_header=range_header
    )
    headers = {"HTTP_AUTHORIZATION": f"FederatedBearer {token}"}
    if range_header:
        headers["HTTP_RANGE"] = range_header
    return client.get(path + query, **headers)


def _body(resp):
    if hasattr(resp, "streaming_content"):
        return b"".join(resp.streaming_content)
    return resp.content


def _edf_recording(owner, tmp_path):
    """A READY recording whose stored header carries a patient field, with one text-bearing event."""
    from annotations.models import Event
    from recordings.tests.test_edf_processor import _make_edf_data, _make_edf_header

    signals = [{"label": "EEG Ch0", "sample_count": 16}]
    content = _make_edf_header(signals=signals, patient=PHI) + _make_edf_data(signals, n_records=1)
    path = tmp_path / "capped.edf"
    path.write_bytes(content)
    rec = Recording.objects.create(
        author=owner,
        original_name="capped.edf",
        stored_name=f"{HASH}.edf",
        file_extension=".edf",
        file_size=len(content),
        file_path=str(path),
        file_hash="a" * 64,
        content_hash="b" * 64,
        status=Recording.Status.READY,
    )
    RecordingMeta.objects.create(
        content_type=_ct(rec),
        object_id=str(rec.pk),
        format="EDF",
        duration=1.0,
        data_record_count=1,
        data_record_duration=1.0,
        signal_count=1,
        discontinuous=False,
    )
    AccessRight.objects.create(
        content_type=_ct(rec), object_id=str(rec.pk), access_giver=owner, access_target=owner, can_read=True
    )
    Event.objects.create(
        author=owner,
        target_content_type=_ct(rec),
        target_object_id=str(rec.pk),
        object_hash=f"evt{rec.pk:029d}",
        name="John Doe seizes",
        value={"note": "left temporal"},
        timestamp=0.5,
    )
    return rec, content


def _delegate_row(rec, owner, delegate, **flags):
    fields = {"can_read": True, "can_share": True, "apply_middleware": True}
    fields.update(flags)
    return AccessRight.objects.create(
        content_type=_ct(rec), object_id=str(rec.pk), access_giver=owner, access_target=delegate, **fields
    )


def _grant(rec, peer, **extra):
    return {"federated_peer_id": peer.pk, "content_type_id": _ct(rec).pk, "object_id": str(rec.pk), **extra}


def _peer_reads(client, key):
    """What the peer gets: (download status, body, the event names in the time-slice metadata)."""
    resp = _peer_get(client, key, f"/recordings/api/v1/{HASH}/file")
    body = _body(resp) if resp.status_code == 200 else b""
    meta = _peer_get(client, key, f"/recordings/api/v1/{HASH}/slice", query="?t_start=0&t_end=1")
    names = [e["name"] for e in meta.json()["events"]] if meta.status_code == 200 else None
    return resp.status_code, body, names


class TestAFederatedGrantIsCapped:
    """Review finding 3a-01 (S-H6): the federated grant endpoint applied no delegation cap."""

    def test_deidentified_delegate_cannot_give_a_peer_raw_bytes(self, client, make_user, tmp_path, federation):
        peer, key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _delegate_row(rec, owner, delegate)
        client.force_login(delegate)
        resp = _post(client, GRANTS, _grant(rec, peer, apply_middleware=False))
        assert resp.status_code == 403
        assert not AccessRight.objects.filter(federated_peer=peer).exists()
        client.logout()
        assert _peer_reads(client, key)[0] == 403

    @pytest.mark.parametrize("flag", ["can_write", "can_share"])
    def test_write_and_share_are_refused_for_everyone(self, client, make_user, tmp_path, federation, flag):
        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        client.force_login(owner)
        resp = _post(client, GRANTS, _grant(rec, peer, **{flag: True}))
        assert resp.status_code == 400
        assert not AccessRight.objects.filter(federated_peer=peer).exists()

    def test_a_peer_grant_cannot_outlive_the_delegates_share(self, client, make_user, tmp_path, federation):
        peer, key = federation
        owner, delegate = make_user(), make_user()
        rec, content = _edf_recording(owner, tmp_path)
        share_until = timezone.now() + timedelta(days=1)
        _delegate_row(rec, owner, delegate, expires_at=share_until)
        client.force_login(delegate)
        assert _post(client, GRANTS, _grant(rec, peer)).status_code == 403
        later = (share_until + timedelta(hours=1)).isoformat()
        assert _post(client, GRANTS, _grant(rec, peer, expires_at=later)).status_code == 403

        resp = _post(client, GRANTS, _grant(rec, peer, expires_at=share_until.isoformat()))
        assert resp.status_code == 200, resp.content
        assert resp.json()["apply_middleware"] is True
        client.logout()
        # The peer reads on the delegate's terms: no header field, no annotation text.
        status, body, names = _peer_reads(client, key)
        assert status == 200 and PHI.encode() not in body and body != content
        assert "John Doe seizes" not in (names or [])

    def test_a_raw_delegate_may_give_raw(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _delegate_row(rec, owner, delegate, apply_middleware=False)
        client.force_login(delegate)
        resp = _post(client, GRANTS, _grant(rec, peer, apply_middleware=False))
        assert resp.status_code == 200, resp.content
        assert resp.json()["apply_middleware"] is False

    def test_a_share_row_without_read_confers_no_read(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _delegate_row(rec, owner, delegate, can_read=False)
        client.force_login(delegate)
        assert _post(client, GRANTS, _grant(rec, peer)).status_code == 403

    def test_a_refusal_is_security_logged(self, client, make_user, tmp_path, federation, caplog):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _delegate_row(rec, owner, delegate)
        client.force_login(delegate)
        with caplog.at_level("WARNING"):
            _post(client, GRANTS, _grant(rec, peer, apply_middleware=False))
        events = [
            r
            for r in caplog.records
            if getattr(r, "security_event_type", "") == "permission.grant_amplification_refused"
        ]
        assert [(e.reason, e.actor_id) for e in events] == [("apply_middleware", delegate.pk)]

    def test_a_share_guard_refuses_a_peer_grant(self, client, make_user, tmp_path, federation, monkeypatch):
        from epicurrents import granting

        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        monkeypatch.setitem(granting._SHARE_GUARDS, "recordings.recording", [lambda obj: "Held for review."])
        client.force_login(owner)
        resp = _post(client, GRANTS, _grant(rec, peer))
        assert resp.status_code == 409
        assert resp.json()["detail"] == "Held for review."

    def test_the_command_is_capped_too(self, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _delegate_row(rec, owner, delegate)
        with pytest.raises(CommandError, match="beyond those you hold"):
            call_command(
                "federation_grant",
                peer=str(peer.pk),
                giver=delegate.username,
                recording=HASH,
                apply_middleware=False,
                stdout=None,
            )
        assert not AccessRight.objects.filter(federated_peer=peer).exists()


class TestNoExistenceOracle:
    """Review finding 3a-07: the grant endpoint told a missing object from a refused one, and answered 500 to a bad key."""

    def test_refused_and_missing_objects_answer_alike(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, stranger = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        client.force_login(stranger)
        refused = _post(client, GRANTS, _grant(rec, peer))
        missing = _post(client, GRANTS, {**_grant(rec, peer), "object_id": "999999"})
        assert (refused.status_code, refused.json()) == (missing.status_code, missing.json())
        assert refused.status_code == 404

    def test_a_key_of_the_wrong_shape_is_a_missing_object(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        client.force_login(owner)
        resp = _post(client, GRANTS, {**_grant(rec, peer), "object_id": "not-a-key"})
        assert resp.status_code == 404

    def test_a_trashed_object_is_a_missing_one(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        Recording.objects.filter(pk=rec.pk).update(deleted_at=timezone.now())
        client.force_login(owner)
        assert _post(client, GRANTS, _grant(rec, peer)).status_code == 404

    def test_an_untrusted_peer_gets_no_grant(self, client, make_user, tmp_path, federation):
        peer, key = federation
        FederatedPeer.objects.filter(pk=peer.pk).update(is_trusted=False)
        peer.refresh_from_db()
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        client.force_login(owner)
        assert _post(client, GRANTS, _grant(rec, peer)).status_code == 409
        assert not AccessRight.objects.filter(federated_peer=peer).exists()
        # Trusting the peer later releases nothing that was waiting.
        FederatedPeer.objects.filter(pk=peer.pk).update(is_trusted=True)
        client.logout()
        assert _peer_get(client, key, f"/recordings/api/v1/{HASH}").status_code == 403


class TestRenewalAndControl:
    """Review finding 3a-01: renewal outlived the giver's own right, and the owner could not revoke."""

    def _delegated_grant(self, client, owner, delegate, rec, peer, share_until):
        row = _delegate_row(rec, owner, delegate, expires_at=share_until)
        client.force_login(delegate)
        resp = _post(client, GRANTS, _grant(rec, peer, expires_at=share_until.isoformat()))
        assert resp.status_code == 200, resp.content
        client.logout()
        return row, resp.json()["id"]

    def test_renewal_is_refused_once_the_delegate_lost_share(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        row, grant_id = self._delegated_grant(client, owner, delegate, rec, peer, timezone.now() + timedelta(days=1))
        row.delete()
        client.force_login(delegate)
        resp = _patch(client, f"{GRANTS}{grant_id}/", {"expires_at": None})
        assert resp.status_code == 403
        assert AccessRight.objects.get(pk=grant_id).expires_at is not None

    def test_renewal_is_capped_like_a_new_grant(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        share_until = timezone.now() + timedelta(days=1)
        _row, grant_id = self._delegated_grant(client, owner, delegate, rec, peer, share_until)
        client.force_login(delegate)
        assert _patch(client, f"{GRANTS}{grant_id}/", {"expires_at": None}).status_code == 403
        earlier = (share_until - timedelta(hours=1)).isoformat()
        assert _patch(client, f"{GRANTS}{grant_id}/", {"expires_at": earlier}).status_code == 200

    def test_the_author_lists_renews_and_revokes_a_delegates_grant(self, client, make_user, tmp_path, federation):
        peer, key = federation
        owner, delegate, stranger = make_user(), make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        _row, grant_id = self._delegated_grant(client, owner, delegate, rec, peer, timezone.now() + timedelta(days=1))

        client.force_login(stranger)
        assert client.get(GRANTS).json() == []
        assert client.delete(f"{GRANTS}{grant_id}/").status_code == 403
        client.force_login(owner)
        assert [g["id"] for g in client.get(GRANTS).json()] == [grant_id]
        assert _patch(client, f"{GRANTS}{grant_id}/", {"expires_at": None}).status_code == 200
        assert client.delete(f"{GRANTS}{grant_id}/").status_code == 200
        client.logout()
        assert _peer_reads(client, key)[0] == 403


def _media(owner, tmp_path):
    from media.models import MediaFile

    path = tmp_path / "report.pdf"
    path.write_bytes(b"%PDF-1.7 patient John Doe report body")
    media = MediaFile.objects.create(
        author=owner,
        media_type=MediaFile.MediaType.DOCUMENT,
        original_name="John Doe referral.pdf",
        stored_name=("M" * 32) + ".pdf",
        file_extension=".pdf",
        file_size=path.stat().st_size,
        file_path=str(path),
        file_hash="x" * 64,
        content_hash="C" * 32,
    )
    AccessRight.objects.create(
        content_type=_ct(media),
        object_id=str(media.pk),
        access_giver=owner,
        access_target=owner,
        can_read=True,
        can_write=True,
        can_share=True,
    )
    return media, path.read_bytes()


class TestMediaReachesAPeerOnlyWhenSaid:
    """V2 lead (S-H7): a dataset granted to a peer with the defaults sent every media member unchanged."""

    def _dataset_with(self, client, owner, media, rec=None):
        from library.models import Dataset

        client.force_login(owner)
        body = {"name": "shared set"}
        if rec is not None:
            body["recording_hashes"] = [HASH]
        resp = _post(client, "/api/v1/library/datasets/", body)
        assert resp.status_code == 201, resp.content
        added = _post(
            client,
            f"/api/v1/library/datasets/{resp.json()['object_hash']}/items/",
            {"content_type_id": _ct(media).pk, "object_id": media.content_hash},
        )
        assert added.status_code in (200, 201), added.content
        return Dataset.objects.get(author=owner)

    def test_a_default_dataset_grant_carries_signals_and_no_media(
        self, client, make_user, tmp_path, federation, settings
    ):
        settings.MEDIA_ALLOWED_UPLOAD_EXTENSIONS = [".pdf"]
        peer, key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        media, _stored = _media(owner, tmp_path)
        dataset = self._dataset_with(client, owner, media, rec)
        resp = _post(client, GRANTS, _grant(dataset, peer))
        assert resp.status_code == 200 and resp.json()["include_media"] is False
        client.logout()

        url = f"/media/api/v1/{media.content_hash}"
        assert _peer_get(client, key, url).status_code == 403
        assert _peer_get(client, key, url + "/file").status_code == 403
        assert _peer_reads(client, key)[0] == 200

    def test_a_dataset_grant_with_include_media_carries_media(self, client, make_user, tmp_path, federation, settings):
        settings.MEDIA_ALLOWED_UPLOAD_EXTENSIONS = [".pdf"]
        peer, key = federation
        owner = make_user()
        media, stored = _media(owner, tmp_path)
        dataset = self._dataset_with(client, owner, media)
        assert _post(client, GRANTS, _grant(dataset, peer, include_media=True)).status_code == 200
        client.logout()
        served = _peer_get(client, key, f"/media/api/v1/{media.content_hash}/file")
        assert served.status_code == 200 and _body(served) == stored

    def test_a_direct_media_grant_needs_the_acknowledgement(self, client, make_user, tmp_path, federation, settings):
        settings.MEDIA_ALLOWED_UPLOAD_EXTENSIONS = [".pdf"]
        peer, key = federation
        owner = make_user()
        media, stored = _media(owner, tmp_path)
        client.force_login(owner)
        assert _post(client, GRANTS, _grant(media, peer)).status_code == 400
        assert not AccessRight.objects.filter(federated_peer=peer).exists()
        resp = _post(client, GRANTS, _grant(media, peer, include_media=True))
        assert resp.status_code == 200 and resp.json()["include_media"] is True
        client.logout()
        served = _peer_get(client, key, f"/media/api/v1/{media.content_hash}/file")
        assert served.status_code == 200 and _body(served) == stored


class TestTermsRefusalsReachPeers:
    """Review finding 3a-16: the federated resolver skipped terms refusals."""

    def test_a_refused_object_is_not_served_to_a_deidentified_peer(self, make_user, tmp_path, federation, monkeypatch):
        from epicurrents import permissions
        from epicurrents.permissions import get_federated_read_access_result

        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        AccessRight.objects.create(
            content_type=_ct(rec), object_id=str(rec.pk), access_giver=owner, federated_peer=peer, can_read=True
        )
        assert get_federated_read_access_result(peer, "42", rec).granted
        monkeypatch.setitem(permissions._TERMS_REFUSALS, "recordings.recording", [lambda obj: True])
        assert not get_federated_read_access_result(peer, "42", rec).granted

    def test_a_raw_peer_grant_is_not_refused(self, make_user, tmp_path, federation, monkeypatch):
        from epicurrents import permissions
        from epicurrents.permissions import get_federated_read_access_result

        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        AccessRight.objects.create(
            content_type=_ct(rec),
            object_id=str(rec.pk),
            access_giver=owner,
            federated_peer=peer,
            can_read=True,
            apply_middleware=False,
        )
        monkeypatch.setitem(permissions._TERMS_REFUSALS, "recordings.recording", [lambda obj: True])
        assert get_federated_read_access_result(peer, "42", rec).granted


class TestReReviewOfTheCap:
    """The owner's re-review of PR 41: renewal held to creation, shortening an over-cap grant, the media flag through
    subclasses and the exact-user grant, the migration and the report of what the cap would refuse today."""

    def _raw_grant_by_deidentified_delegate(self, rec, owner, delegate, peer, **fields):
        """The S-H6 shape as a row from before the cap: a de-identified delegate's raw grant to a peer."""
        _delegate_row(rec, owner, delegate)
        return AccessRight.objects.create(
            content_type=_ct(rec),
            object_id=str(rec.pk),
            access_giver=delegate,
            federated_peer=peer,
            can_read=True,
            apply_middleware=False,
            **fields,
        )

    def test_extending_a_grant_to_an_untrusted_peer_is_refused(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        expired = timezone.now() - timedelta(days=1)
        grant = AccessRight.objects.create(
            content_type=_ct(rec),
            object_id=str(rec.pk),
            access_giver=owner,
            federated_peer=peer,
            can_read=True,
            expires_at=expired,
        )
        FederatedPeer.objects.filter(pk=peer.pk).update(is_trusted=False)
        client.force_login(owner)
        assert _patch(client, f"{GRANTS}{grant.pk}/", {"expires_at": None}).status_code == 409
        grant.refresh_from_db()
        assert grant.expires_at == expired

    def test_extending_a_grant_on_a_held_object_is_refused(self, client, make_user, tmp_path, federation, monkeypatch):
        from epicurrents import granting

        peer, _key = federation
        owner = make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        client.force_login(owner)
        grant_id = _post(client, GRANTS, _grant(rec, peer, expires_at=timezone.now().isoformat())).json()["id"]
        monkeypatch.setitem(granting._SHARE_GUARDS, "recordings.recording", [lambda obj: "Held for review."])
        assert _patch(client, f"{GRANTS}{grant_id}/", {"expires_at": None}).status_code == 409

    def test_a_delegate_may_shorten_an_over_cap_grant(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        grant = self._raw_grant_by_deidentified_delegate(rec, owner, delegate, peer)
        client.force_login(delegate)
        soon = (timezone.now() + timedelta(hours=1)).isoformat()
        assert _patch(client, f"{GRANTS}{grant.pk}/", {"expires_at": soon}).status_code == 200
        later = (timezone.now() + timedelta(days=2)).isoformat()
        assert _patch(client, f"{GRANTS}{grant.pk}/", {"expires_at": later}).status_code == 403

    def test_the_author_may_renew_a_delegates_raw_grant(self, client, make_user, tmp_path, federation):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        grant = self._raw_grant_by_deidentified_delegate(rec, owner, delegate, peer, expires_at=timezone.now())
        client.force_login(owner)
        assert _patch(client, f"{GRANTS}{grant.pk}/", {"expires_at": None}).status_code == 200

    def test_a_proxy_of_the_media_model_needs_the_flag(self):
        from types import SimpleNamespace

        from epicurrents.permissions import is_federated_media
        from media.models import MediaFile

        class _Proxy:
            _meta = SimpleNamespace(concrete_model=MediaFile, get_parent_list=list)

        proxy_ct = SimpleNamespace(app_label="plugin", model="mediaproxy", model_class=lambda: _Proxy)
        parent_ct = SimpleNamespace(
            app_label="plugin",
            model="mediachild",
            model_class=lambda: SimpleNamespace(
                _meta=SimpleNamespace(concrete_model=Recording, get_parent_list=lambda: [MediaFile])
            ),
        )
        assert is_federated_media(proxy_ct) and is_federated_media(parent_ct)
        other = SimpleNamespace(app_label="recordings", model="recording", model_class=lambda: Recording)
        assert not is_federated_media(other)

    def test_a_named_users_grant_without_media_beats_a_wildcard_with_it(self, make_user, tmp_path, federation):
        from library.models import Dataset, DatasetItem
        from library.permissions import _federated_dataset_terms

        peer, _key = federation
        owner = make_user()
        media, _stored = _media(owner, tmp_path)
        named, wildcard = (Dataset.objects.create(author=owner, name=name) for name in ("named", "wildcard"))
        for dataset in (named, wildcard):
            DatasetItem.objects.create(dataset=dataset, content_type=_ct(media), object_id=str(media.pk))
        for dataset, remote_user, include_media in ((named, "alice", False), (wildcard, "", True)):
            AccessRight.objects.create(
                content_type=_ct(dataset),
                object_id=str(dataset.pk),
                access_giver=owner,
                federated_peer=peer,
                remote_user_id=remote_user,
                can_read=True,
                include_media=include_media,
            )
        assert _federated_dataset_terms(peer, "alice", _ct(media)) == {}
        assert set(_federated_dataset_terms(peer, "bob", _ct(media))) == {str(media.pk)}

    def test_the_migration_acknowledges_existing_direct_media_grants_only(self, make_user, tmp_path, federation):
        from importlib import import_module

        from django.apps import apps

        from library.models import Dataset

        peer, _key = federation
        owner = make_user()
        media, _stored = _media(owner, tmp_path)
        dataset = Dataset.objects.create(author=owner, name="set")
        direct, on_dataset = (
            AccessRight.objects.create(
                content_type=_ct(obj), object_id=str(obj.pk), access_giver=owner, federated_peer=peer, can_read=True
            )
            for obj in (media, dataset)
        )
        local = AccessRight.objects.get(object_id=str(media.pk), access_target=owner)
        import_module("epicurrents.migrations.0003_accessright_include_media").acknowledge_direct_media_grants(
            apps, None
        )
        flags = dict(
            AccessRight.objects.filter(pk__in=[direct.pk, on_dataset.pk, local.pk]).values_list("pk", "include_media")
        )
        assert flags == {direct.pk: True, on_dataset.pk: False, local.pk: False}

    def test_the_report_lists_what_the_cap_would_refuse_today(self, make_user, tmp_path, federation, capsys):
        peer, _key = federation
        owner, delegate = make_user(), make_user()
        rec, _content = _edf_recording(owner, tmp_path)
        over = self._raw_grant_by_deidentified_delegate(rec, owner, delegate, peer)
        writes = AccessRight.objects.create(
            content_type=_ct(rec),
            object_id=str(rec.pk),
            access_giver=owner,
            federated_peer=peer,
            remote_user_id="alice",
            can_read=True,
            can_write=True,
        )
        fine = AccessRight.objects.create(
            content_type=_ct(rec),
            object_id=str(rec.pk),
            access_giver=owner,
            federated_peer=peer,
            remote_user_id="bob",
            can_read=True,
        )
        call_command("overcap_grants", "--format", "json")
        rows = {row["right"]: row["reasons"] for row in json.loads(capsys.readouterr().out)}
        assert rows[over.pk] == ["beyond_giver:apply_middleware"]
        assert rows[writes.pk] == ["federated_write_or_share"]
        assert fine.pk not in rows
        AccessRight.objects.filter(access_target=delegate).delete()
        call_command("overcap_grants", "--format", "json")
        rows = {row["right"]: row["reasons"] for row in json.loads(capsys.readouterr().out)}
        assert rows[over.pk][0] == "giver_may_not_share"
