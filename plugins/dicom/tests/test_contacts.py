"""Tests for a study's electrode contact positions: the markups reader and the three contact endpoints."""

import json

import pytest
from django.contrib.contenttypes.models import ContentType

from activity.models import Activity
from epicurrents.models import AccessRight
from plugins.dicom.contacts import ContactFileRefused, contact_options, read_slicer_markups
from plugins.dicom.tests.conftest import STUDIES_URL

CONTACTS_URL = "/plugin/dicom/api/v1/dicom/contacts/"
#: The optional fields of a contact as served when the file gave none.
UNSET = {"orientation": None, "radius": None, "type": None}


def markups(*points, system="LPS", units="mm", kind="Fiducial"):
    """A 3D Slicer markups document with one point list of *points*, each a ``(label, position)`` pair."""
    markup = {
        "type": kind,
        "coordinateSystem": system,
        "coordinateUnits": units,
        "controlPoints": [
            {
                "id": str(i),
                "label": label,
                "description": "free text that is not kept",
                "position": position,
                "orientation": [-1.0, -0.0, -0.0, -0.0, -1.0, -0.0, 0.0, 0.0, 1.0],
                "positionStatus": "defined",
            }
            for i, (label, position) in enumerate(points, start=1)
        ],
        "display": {"color": [0.4, 1.0, 1.0]},
    }
    return {"@schema": "markups-schema-v1.0.3.json#", "markups": [markup]}


def contacts_path(study) -> str:
    return f"{STUDIES_URL}{study.content_hash}/contacts/"


def put_markups(client, study, document, query=""):
    body = document if isinstance(document, (bytes, str)) else json.dumps(document)
    return client.put(contacts_path(study) + query, body, content_type="application/json")


def grant(study, user, **rights):
    ct = ContentType.objects.get_for_model(study, for_concrete_model=False)
    return AccessRight.objects.create(
        content_type=ct, object_id=str(study.pk), access_giver=study.author, access_target=user, **rights
    )


class TestReadSlicerMarkups:
    def test_keeps_only_names_and_positions(self):
        contacts = read_slicer_markups(markups(("LA1", [1.5, -2.25, 30.0]), ("LA2", [2, -3, 31])))
        assert contacts == [
            {"name": "LA1", "position": [1.5, -2.25, 30.0]},
            {"name": "LA2", "position": [2.0, -3.0, 31.0]},
        ]

    def test_does_not_read_the_orientation_slicer_gives_every_point(self):
        assert "orientation" not in read_slicer_markups(markups(("LA1", [1, 2, 3])))[0]

    def test_gives_every_contact_the_options(self):
        options = contact_options("eeg", 5)
        contacts = read_slicer_markups(markups(("Fp1", [1, 2, 3]), ("Fp2", [4, 5, 6])), **options)
        assert [(c["type"], c["radius"]) for c in contacts] == [("eeg", 5.0), ("eeg", 5.0)]

    @pytest.mark.parametrize("name", ["MEG 0111", "EEG 001", "E101", "T7", "A'1", "LA1-Ref", "AF.z"])
    def test_accepts_channel_labels(self, name):
        assert read_slicer_markups(markups((name, [1, 2, 3])))[0]["name"] == name

    @pytest.mark.parametrize("options", [{"type_": "scalp"}, {"radius": 0}, {"radius": -1}, {"radius": 1000}])
    def test_refuses_options(self, options):
        with pytest.raises(ContactFileRefused):
            contact_options(**options)

    def test_reads_ras_into_lps(self):
        contacts = read_slicer_markups(markups(("RHc3", [10.0, -20.0, 5.0]), system="RAS"))
        assert contacts == [{"name": "RHc3", "position": [-10.0, 20.0, 5.0]}]

    def test_a_zero_coordinate_read_from_ras_is_not_negative(self):
        position = read_slicer_markups(markups(("LA1", [0.0, 0.0, 0.0]), system="RAS"))[0]["position"]
        assert [str(c) for c in position] == ["0.0", "0.0", "0.0"]

    def test_skips_a_point_not_placed(self):
        document = markups(("LA1", [1, 2, 3]), ("LA2", [0, 0, 0]))
        document["markups"][0]["controlPoints"][1]["positionStatus"] = "undefined"
        assert [c["name"] for c in read_slicer_markups(document)] == ["LA1"]

    def test_reads_every_point_list_of_the_file(self):
        document = markups(("LA1", [1, 2, 3]))
        document["markups"] += markups(("RA1", [-1, 2, 3]), system="RAS")["markups"]
        assert read_slicer_markups(document) == [
            {"name": "LA1", "position": [1.0, 2.0, 3.0]},
            {"name": "RA1", "position": [1.0, -2.0, 3.0]},
        ]

    @pytest.mark.parametrize(
        "document",
        [
            [],
            {"markups": "LA1"},
            markups(("LA1", [1, 2, 3]), system=None),
            markups(("LA1", [1, 2, 3]), system="IJK"),
            markups(("LA1", [1, 2, 3]), units="um"),
            markups(("LA1", [1, 2, 3]), kind="Line"),
            markups(("John Smith", [1, 2, 3])),
            markups(("MEG 0111 0112", [1, 2, 3])),
            markups(("", [1, 2, 3])),
            markups(("1A", [1, 2, 3])),
            markups(("LA1", [1, 2])),
            markups(("LA1", [1, 2, "3"])),
            markups(("LA1", [1, 2, True])),
            markups(("LA1", [1, 2, 1e6])),
            markups(("LA1", [1, 2, 3]), ("la1", [4, 5, 6])),
            markups(),
        ],
        ids=[
            "not-an-object",
            "no-markups-list",
            "no-system",
            "unknown-system",
            "not-millimetres",
            "not-a-point-list",
            "free-text-name",
            "two-spaces",
            "empty-name",
            "name-not-starting-with-a-letter",
            "two-coordinates",
            "text-coordinate",
            "boolean-coordinate",
            "coordinate-out-of-range",
            "duplicate-name-case-aside",
            "no-points",
        ],
    )
    def test_refuses(self, document):
        with pytest.raises(ContactFileRefused):
            read_slicer_markups(document)

    def test_one_bad_point_refuses_the_whole_file(self):
        with pytest.raises(ContactFileRefused) as refused:
            read_slicer_markups(markups(("LA1", [1, 2, 3]), ("not a contact", [4, 5, 6])))
        assert refused.value.problems == ["Point 2 of markup 1 is not named like a channel."]

    def test_refuses_more_points_than_the_limit(self, monkeypatch):
        monkeypatch.setattr("plugins.dicom.contacts.MAX_CONTACTS", 2)
        with pytest.raises(ContactFileRefused):
            read_slicer_markups(markups(("A1", [1, 2, 3]), ("A2", [1, 2, 3]), ("A3", [1, 2, 3])))


class TestSetContacts:
    def test_author_places_contacts(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        response = put_markups(client, study, markups(("LA1", [1, 2, 3])))
        assert response.status_code == 200
        assert response.json() == {"contacts": [{"name": "LA1", "position": [1.0, 2.0, 3.0], **UNSET}]}
        study.refresh_from_db()
        assert study.contact_positions == [{"name": "LA1", "position": [1.0, 2.0, 3.0]}]
        assert client.get(f"{STUDIES_URL}{study.content_hash}/").json()["contact_count"] == 1

    def test_the_file_options_are_stored_with_every_contact(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        response = put_markups(client, study, markups(("MEG 0111", [1, 2, 90])), "?type=meg&radius=4")
        assert response.json()["contacts"][0] == {
            "name": "MEG 0111",
            "position": [1.0, 2.0, 90.0],
            "orientation": None,
            "radius": 4.0,
            "type": "meg",
        }

    def test_a_refused_option_changes_nothing(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        assert put_markups(client, study, markups(("LA1", [1, 2, 3])), "?type=scalp").status_code == 400
        study.refresh_from_db()
        assert study.contact_positions == []

    def test_a_new_file_replaces_the_contacts(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        put_markups(client, study, markups(("LA1", [1, 2, 3]), ("LA2", [1, 2, 4])))
        put_markups(client, study, markups(("RA1", [5, 6, 7])))
        study.refresh_from_db()
        assert [c["name"] for c in study.contact_positions] == ["RA1"]

    def test_a_refused_file_changes_nothing(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        put_markups(client, study, markups(("LA1", [1, 2, 3])))
        response = put_markups(client, study, markups(("LA1", [1, 2, 3]), system=None))
        assert response.status_code == 400
        assert "coordinate system" in response.json()["detail"]
        study.refresh_from_db()
        assert [c["name"] for c in study.contact_positions] == ["LA1"]

    def test_a_body_that_is_not_json_is_refused(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        assert put_markups(client, study, b"\xff not json").status_code == 400

    def test_an_oversized_body_is_refused(self, auth_client, make_study, monkeypatch):
        monkeypatch.setattr("plugins.dicom.urls.CONTACT_FILE_LIMIT", 10)
        client, user = auth_client
        study = make_study(user)
        assert put_markups(client, study, markups(("LA1", [1, 2, 3]))).status_code == 413

    def test_a_reader_cannot_place_contacts(self, auth_client, make_user, make_study):
        client, user = auth_client
        study = make_study(make_user())
        grant(study, user, can_read=True)
        assert put_markups(client, study, markups(("LA1", [1, 2, 3]))).status_code == 403
        study.refresh_from_db()
        assert study.contact_positions == []

    def test_a_study_the_caller_cannot_read_is_not_found(self, auth_client, make_user, make_study):
        client, _ = auth_client
        study = make_study(make_user())
        assert put_markups(client, study, markups(("LA1", [1, 2, 3]))).status_code == 404

    def test_the_audit_row_carries_a_count_only(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        put_markups(client, study, markups(("LA1", [1, 2, 3]), ("LA2", [1, 2, 4])))
        activity = Activity.objects.filter(verb="dicom.study.contacts.update").get()
        assert activity.metadata == {"count": 2}

    def test_requires_auth(self, client, user, make_study):
        study = make_study(user)
        assert put_markups(client, study, markups(("LA1", [1, 2, 3]))).status_code == 401


class TestClearContacts:
    def test_author_removes_contacts(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        put_markups(client, study, markups(("LA1", [1, 2, 3])))
        assert client.delete(contacts_path(study)).status_code == 204
        study.refresh_from_db()
        assert study.contact_positions == []
        assert Activity.objects.filter(verb="dicom.study.contacts.delete").exists()

    def test_a_reader_cannot_remove_contacts(self, auth_client, make_user, make_study):
        client, user = auth_client
        study = make_study(make_user(), study_uid="1.2.826.0.1.7")
        study.contact_positions = [{"name": "LA1", "position": [1.0, 2.0, 3.0]}]
        study.save()
        grant(study, user, can_read=True)
        assert client.delete(contacts_path(study)).status_code == 403
        study.refresh_from_db()
        assert len(study.contact_positions) == 1


class TestGetContacts:
    def test_serves_the_contacts_of_the_copy_a_uid_opens(self, auth_client, make_user, make_study):
        client, user = auth_client
        theirs = make_study(make_user(), study_uid="1.2.826.0.1.9")
        theirs.contact_positions = [{"name": "LA1", "position": [1.0, 2.0, 3.0]}]
        theirs.save()
        grant(theirs, user, can_read=True)
        assert client.get(CONTACTS_URL, {"studyUID": "1.2.826.0.1.9"}).json() == {
            "contacts": [{"name": "LA1", "position": [1.0, 2.0, 3.0], **UNSET}]
        }
        mine = make_study(user, study_uid="1.2.826.0.1.9")
        assert mine.contact_positions == []
        assert client.get(CONTACTS_URL, {"studyUID": "1.2.826.0.1.9"}).json() == {"contacts": []}

    def test_a_study_the_caller_cannot_read_is_not_found(self, auth_client, make_user, make_study):
        client, _ = auth_client
        study = make_study(make_user())
        assert client.get(CONTACTS_URL, {"studyUID": study.study_instance_uid}).status_code == 404

    def test_a_study_stored_as_uploaded_is_refused_to_a_deidentifying_reader(self, auth_client, make_user, make_study):
        client, user = auth_client
        study = make_study(make_user(), deidentification_version=None)
        grant(study, user, can_read=True, apply_middleware=True)
        assert client.get(CONTACTS_URL, {"studyUID": study.study_instance_uid}).status_code == 404

    def test_is_audited(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user)
        client.get(CONTACTS_URL, {"studyUID": study.study_instance_uid})
        activity = Activity.objects.filter(verb="dicom.study.contacts.read").get()
        assert activity.metadata == {"count": 0}
