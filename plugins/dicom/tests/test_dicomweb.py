"""Tests for the dicom plugin's DICOMweb surface: QIDO-RS search and WADO-RS metadata for OHIF.

Covers the listing scope and the one-row-per-UID collapse, which copy a UID resolves to, the QIDO matching rules,
the DICOM JSON encoding, 404s for what the caller cannot reach, and the audit verbs.
"""

import json

import pytest
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from model_bakery import baker

from activity.models import Activity
from epicurrents.models import AccessRight
from plugins.dicom.models import DicomInstance, DicomSeries, DicomStudy
from recordings.models import Recording

ROOT = "/plugin/dicom/api/v1/dicomweb"
UID = "1.2.826.0.1.7777001"

# DICOM tags as DICOM JSON keys them.
STUDY_UID, STUDY_DESCRIPTION, PATIENT_NAME = "0020000D", "00081030", "00100010"
SERIES_UID, SOP_UID, RESCALE_INTERCEPT, WINDOW_WIDTH = "0020000E", "00080018", "00281052", "00281051"


def _grant_read(obj, giver, target):
    AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(obj, for_concrete_model=False),
        object_id=str(obj.pk),
        access_giver=giver,
        access_target=target,
        can_read=True,
    )


# Each copy's series gets a UID of its own, numbered by label so it stays a valid UI value.
_LABELS = {"mine": 11, "theirs": 12, "inherited": 13, "granted": 14}


def _series_uid(label):
    return f"{UID}.{_LABELS[label]}"


def _copy(make_study, author, label, **fields):
    """A study with UID ``UID`` for *author*, told apart from other copies by *label*."""
    study = make_study(author, study_uid=UID)
    DicomStudy.objects.filter(pk=study.pk).update(study_description=label, **fields)
    DicomSeries.objects.filter(study=study).update(series_instance_uid=_series_uid(label))
    study.refresh_from_db()
    return study


def _get(client, path, **params):
    response = client.get(f"{ROOT}{path}", params)
    body = json.loads(response.content, parse_constant=lambda c: pytest.fail(f"non-JSON constant {c}"))
    return response, body


def _value(obj, tag):
    return obj[tag]["Value"][0]


@pytest.mark.django_db
class TestStudySearch:
    def test_lists_own_and_granted_studies_only(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        own = make_study(user)
        granted = make_study(other)
        _grant_read(granted, other, user)
        make_study(other)
        make_study(user, deleted_at=timezone.now())
        response, body = _get(client, "/studies")
        assert response.status_code == 200
        assert response["Content-Type"] == "application/dicom+json"
        assert {_value(s, STUDY_UID) for s in body} == {own.study_instance_uid, granted.study_instance_uid}

    @pytest.mark.parametrize(
        ("version", "apply_middleware", "listed"),
        [(1, False, True), (1, True, True), (None, False, True), (None, True, False)],
    )
    def test_a_de_identifying_grant_lists_no_study_stored_as_uploaded(
        self, auth_client, make_study, make_user, version, apply_middleware, listed
    ):
        """Contract: every surface that lists or resolves from direct rows applies the plugin's terms refusal.

        No endpoint writes ``apply_middleware`` on a study grant, so the row is made through the ORM.
        """
        from epicurrents.permissions import can_read_object
        from plugins.dicom.tests.conftest import STUDIES_URL

        client, user = auth_client
        other = make_user()
        study = make_study(other, study_uid=UID, deidentification_version=version)
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(study, for_concrete_model=False),
            object_id=str(study.pk),
            access_giver=other,
            access_target=user,
            can_read=True,
            apply_middleware=apply_middleware,
        )
        # The listing agrees with the per-object answer, whichever way the row reads.
        assert can_read_object(user, study) is listed
        status = 200 if listed else 404
        _, found = _get(client, "/studies")
        assert bool(found) is listed
        assert [s["hash"] for s in client.get(STUDIES_URL).json()] == ([study.content_hash] if listed else [])
        assert client.get(f"{ROOT}/studies/{UID}/series").status_code == status
        assert client.get(f"{ROOT}/studies/{UID}/metadata").status_code == status
        assert client.get(f"{ROOT}/studies/{UID}/series/{UID}.1/metadata").status_code == status
        assert client.get(f"{STUDIES_URL}{study.content_hash}/").status_code == status

    @pytest.mark.parametrize(
        ("version", "group_deidentifies", "own_row", "listed"),
        [
            (1, False, None, True),
            (1, True, None, True),
            (None, False, None, True),
            (None, True, None, False),
            # The caller's own row decides over a group's, in either direction.
            (None, True, False, True),
            (None, False, True, False),
        ],
    )
    def test_a_group_grant_lists_a_study_as_the_per_object_check_reads_it(
        self, auth_client, make_study, make_user, version, group_deidentifies, own_row, listed
    ):
        from django.contrib.auth.models import Group

        from epicurrents.permissions import can_read_object
        from plugins.dicom.tests.conftest import STUDIES_URL

        client, user = auth_client
        other = make_user()
        group = Group.objects.create(name="study-readers")
        user.groups.add(group)
        study = make_study(other, study_uid=UID, deidentification_version=version)
        row = {
            "content_type": ContentType.objects.get_for_model(study, for_concrete_model=False),
            "object_id": str(study.pk),
            "access_giver": other,
            "can_read": True,
        }
        AccessRight.objects.create(**row, access_target_group=group, apply_middleware=group_deidentifies)
        if own_row is not None:
            AccessRight.objects.create(**row, access_target=user, apply_middleware=own_row)
        assert can_read_object(user, study) is listed
        assert bool(_get(client, "/studies")[1]) is listed
        assert [s["hash"] for s in client.get(STUDIES_URL).json()] == ([study.content_hash] if listed else [])
        assert client.get(f"{ROOT}/studies/{UID}/series").status_code == (200 if listed else 404)

    def test_an_expired_grant_lists_nothing(self, auth_client, make_study, make_user):
        from datetime import timedelta

        client, user = auth_client
        other = make_user()
        study = make_study(other)
        _grant_read(study, other, user)
        AccessRight.objects.filter(object_id=str(study.pk)).update(expires_at=timezone.now() - timedelta(days=1))
        assert _get(client, "/studies")[1] == []

    def test_the_author_lists_a_raw_study_whatever_rows_exist(self, auth_client, make_study):
        client, user = auth_client
        study = make_study(user, deidentification_version=None)
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(study, for_concrete_model=False),
            object_id=str(study.pk),
            access_giver=user,
            access_target=user,
            can_read=True,
            apply_middleware=True,
        )
        _, found = _get(client, "/studies")
        assert [_value(s, STUDY_UID) for s in found] == [study.study_instance_uid]

    def test_search_and_metadata_cost_the_same_queries_whatever_the_size(self, auth_client, make_study):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        client, user = auth_client

        def cost(path):
            with CaptureQueriesContext(connection) as queries:
                assert client.get(f"{ROOT}{path}").status_code == 200
            return len(queries)

        study = make_study(user, study_uid=UID)
        cost("/studies")  # the first request also fills the content-type cache
        search, series, metadata = cost("/studies"), cost(f"/studies/{UID}/series"), cost(f"/studies/{UID}/metadata")
        for number in range(2, 5):
            make_study(user)
            extra = DicomSeries.objects.create(study=study, series_instance_uid=f"{UID}.{number}", modality="CT")
            DicomInstance.objects.create(
                series=extra,
                sop_instance_uid=f"{UID}.{number}.1",
                stored_name=f"extra-{number}.dcm",
                file_size=8,
                status=DicomInstance.Status.READY,
            )
        _, body = _get(client, f"/studies/{UID}/metadata")
        assert len(body) == 4
        _, listed = _get(client, f"/studies/{UID}/series")
        assert [s["00201209"]["Value"] for s in listed] == [[1]] * 4
        _, found = _get(client, "/studies")
        assert {s["00201206"]["Value"][0] for s in found} == {1, 4}
        assert (cost("/studies"), cost(f"/studies/{UID}/series"), cost(f"/studies/{UID}/metadata")) == (
            search,
            series,
            metadata,
        )

    def test_copies_of_one_study_collapse_to_the_callers_own(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        theirs = _copy(make_study, other, "theirs")
        _grant_read(theirs, other, user)
        _copy(make_study, user, "mine")
        _, body = _get(client, "/studies")
        assert [_value(s, STUDY_DESCRIPTION) for s in body] == ["mine"]

    def test_study_level_encoding(self, auth_client, make_study):
        client, user = auth_client
        make_study(user)
        _, body = _get(client, "/studies")
        assert body[0][PATIENT_NAME] == {"vr": "PN", "Value": [{"Alphabetic": "Doe^John"}]}
        assert body[0]["00080061"] == {"vr": "CS", "Value": ["CT"]}
        assert body[0]["00201208"] == {"vr": "IS", "Value": [1]}
        # The fixture study has no date: an empty attribute is left out, not sent empty.
        assert "00080020" not in body[0]

    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({"PatientName": "*doe*"}, {"a"}),
            ({"PatientName": "ROE"}, {"b"}),
            ({"PatientName": "*"}, {"a", "b"}),
            ({"StudyDate": "20200101-20201231"}, {"a"}),
            ({"StudyDate": "20210101-"}, {"b"}),
            ({"StudyDate": "20220202"}, {"b"}),
            ({"ModalitiesInStudy": "MR"}, {"b"}),
            ({"ModalitiesInStudy": "CT\\MR"}, {"a", "b"}),
            ({"AccessionNumber": "*ACC1*"}, {"a"}),
        ],
    )
    def test_filters(self, auth_client, make_study, params, expected):
        client, user = auth_client
        for label, name, date, modalities, accession in [
            ("a", "Doe^John", "20200615", "CT", "ACC1"),
            ("b", "Roe^Jane", "20220202", "CT,MR", "ACC2"),
        ]:
            study = make_study(user)
            DicomStudy.objects.filter(pk=study.pk).update(
                study_description=label,
                patient_name=name,
                study_date=date,
                modalities=modalities,
                accession_number=accession,
            )
        _, body = _get(client, "/studies", **params)
        assert {_value(s, STUDY_DESCRIPTION) for s in body} == expected

    def test_study_uid_filter_takes_a_list(self, auth_client, make_study):
        client, user = auth_client
        a, b, _ = make_study(user), make_study(user), make_study(user)
        _, body = _get(client, "/studies", StudyInstanceUID=f"{a.study_instance_uid},{b.study_instance_uid}")
        assert {_value(s, STUDY_UID) for s in body} == {a.study_instance_uid, b.study_instance_uid}

    def test_paging(self, auth_client, make_study):
        client, user = auth_client
        for _ in range(5):
            make_study(user)
        assert len(_get(client, "/studies", limit=2)[1]) == 2
        assert len(_get(client, "/studies", limit=2, offset=4)[1]) == 1
        assert len(_get(client, "/studies", limit="many")[1]) == 5

    def test_unauthenticated_is_refused(self, client):
        assert client.get(f"{ROOT}/studies").status_code == 401

    def test_audit_names_the_filters_but_not_their_values(self, auth_client, make_study):
        client, user = auth_client
        make_study(user)
        _get(client, "/studies", PatientName="*doe*", limit=10)
        activity = Activity.objects.order_by("-pk").first()
        assert activity.verb == "dicom.study.list.qido"
        assert activity.metadata == {"count": 1, "filters": ["PatientName"]}
        assert "doe" not in json.dumps(activity.metadata).lower()


@pytest.mark.django_db
class TestResolution:
    def test_own_copy_wins_over_an_earlier_granted_one(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        _grant_read(_copy(make_study, other, "theirs"), other, user)
        _copy(make_study, user, "mine")
        _, body = _get(client, f"/studies/{UID}/series")
        assert [_value(s, SERIES_UID) for s in body] == [_series_uid("mine")]

    def test_listed_copy_wins_over_an_attachment_inherited_one(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        inherited = _copy(make_study, other, "inherited")
        recording = baker.make(Recording, author=other, status=Recording.Status.READY, content_hash="R" * 64)
        _grant_read(recording, other, user)
        DicomStudy.objects.filter(pk=inherited.pk).update(
            attachment_content_type=ContentType.objects.get_for_model(Recording),
            attachment_object_id=str(recording.pk),
        )
        third = make_user()
        _grant_read(_copy(make_study, third, "granted"), third, user)
        _, body = _get(client, f"/studies/{UID}/series")
        assert [_value(s, SERIES_UID) for s in body] == [_series_uid("granted")]

    def test_a_superuser_opens_the_copy_the_search_lists(self, superuser_client, make_study, make_user):
        client, superuser = superuser_client
        first, second = make_user(), make_user()
        _copy(make_study, first, "theirs")
        _grant_read(_copy(make_study, second, "granted"), second, superuser)
        _, body = _get(client, f"/studies/{UID}/series")
        assert [_value(s, SERIES_UID) for s in body] == [_series_uid("theirs")]

    def test_a_row_under_another_spelling_of_the_key_lists_no_attached_study(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        study = _copy(make_study, other, "inherited")
        recording = baker.make(Recording, author=other, status=Recording.Status.READY, content_hash="R" * 64)
        _grant_read(recording, other, user)
        DicomStudy.objects.filter(pk=study.pk).update(
            attachment_content_type=ContentType.objects.get_for_model(Recording),
            attachment_object_id=str(recording.pk),
        )
        AccessRight.objects.create(
            content_type=ContentType.objects.get_for_model(study, for_concrete_model=False),
            object_id=f"0{study.pk}",
            access_giver=other,
            access_target=user,
            can_read=True,
        )
        assert _get(client, "/studies")[1] == []
        assert client.get(f"{ROOT}/studies/{UID}/series").status_code == 200

    def test_attachment_inherited_copy_is_reachable_but_not_listed(self, auth_client, make_study, make_user):
        client, user = auth_client
        other = make_user()
        study = _copy(make_study, other, "inherited")
        recording = baker.make(Recording, author=other, status=Recording.Status.READY, content_hash="R" * 64)
        _grant_read(recording, other, user)
        DicomStudy.objects.filter(pk=study.pk).update(
            attachment_content_type=ContentType.objects.get_for_model(Recording),
            attachment_object_id=str(recording.pk),
        )
        assert _get(client, "/studies")[1] == []
        assert client.get(f"{ROOT}/studies/{UID}/series").status_code == 200

    @pytest.mark.parametrize("trashed", [False, True])
    def test_unreadable_or_trashed_study_is_a_404(self, auth_client, make_study, make_user, trashed):
        client, user = auth_client
        owner = user if trashed else make_user()
        make_study(owner, study_uid=UID, deleted_at=timezone.now() if trashed else None)
        for path in ["/series", "/metadata", f"/series/{UID}.1/metadata"]:
            assert client.get(f"{ROOT}/studies/{UID}{path}").status_code == 404


@pytest.mark.django_db
class TestNamedCopy:
    """A page opened on one study by hash is served that study, whoever else holds one under its UID (5d-06)."""

    @pytest.fixture
    def copies(self, auth_client, make_study, make_user):
        """The caller's client, a study they read through its recording, and a stranger's under the same UID."""
        client, user = auth_client
        author, stranger = make_user(), make_user()
        recording = baker.make(Recording, author=author)
        _grant_read(recording, author, user)
        genuine = _copy(make_study, author, "inherited")
        DicomStudy.objects.filter(pk=genuine.pk).update(
            attachment_content_type=ContentType.objects.get_for_model(Recording), attachment_object_id=str(recording.pk)
        )
        planted = _copy(make_study, stranger, "granted", contact_positions=[{"name": "X1", "position": [0, 0, 0]}])
        _grant_read(planted, stranger, user)
        return client, genuine, planted

    @staticmethod
    def _series(client, study):
        response = client.get(f"{ROOT}/copies/{study.content_hash}/studies/{UID}/series")
        return [_value(s, SERIES_UID) for s in json.loads(response.content)]

    def test_the_named_copy_is_served_and_not_the_one_shared_directly(self, copies):
        client, genuine, planted = copies
        assert self._series(client, genuine) == [_series_uid("inherited")]
        assert self._series(client, planted) == [_series_uid("granted")]
        for path in (f"/studies/{UID}/metadata", f"/studies/{UID}/series/{_series_uid('inherited')}/metadata"):
            response, body = _get(client, f"/copies/{genuine.content_hash}{path}")
            assert response.status_code == 200
            assert {_value(i, SERIES_UID) for i in body} == {_series_uid("inherited")}
        planted_series = f"/copies/{genuine.content_hash}/studies/{UID}/series/{_series_uid('granted')}/metadata"
        assert client.get(f"{ROOT}{planted_series}").status_code == 404

    def test_the_named_copy_wins_over_the_callers_own(self, copies, make_study, auth_client):
        client, genuine, _ = copies
        _copy(make_study, auth_client[1], "mine")
        assert self._series(client, genuine) == [_series_uid("inherited")]

    def test_a_search_for_its_uid_finds_the_named_copy(self, copies):
        client, genuine, _ = copies
        _, body = _get(client, f"/copies/{genuine.content_hash}/studies", StudyInstanceUID=UID)
        assert [_value(s, STUDY_DESCRIPTION) for s in body] == ["inherited"]
        # A search that names no study lists what the study list does, without the copy it would be mistaken for.
        _, body = _get(client, f"/copies/{genuine.content_hash}/studies")
        assert body == []

    def test_another_uid_resolves_as_it_does_without_a_copy(self, copies, make_study, auth_client):
        client, genuine, _ = copies
        other = make_study(auth_client[1], study_uid=f"{UID}.99")
        path = f"/copies/{genuine.content_hash}/studies/{other.study_instance_uid}/series"
        assert client.get(f"{ROOT}{path}").status_code == 200

    def test_the_contacts_are_those_of_the_named_copy(self, copies):
        client, genuine, planted = copies
        url = "/plugin/dicom/api/v1/dicom/contacts/"
        assert client.get(url, {"studyUID": UID, "copy_hash": genuine.content_hash}).json() == {"contacts": []}
        named = client.get(url, {"studyUID": UID, "copy_hash": planted.content_hash}).json()["contacts"]
        assert [c["name"] for c in named] == ["X1"]

    @pytest.mark.parametrize("with_study_uid", [True, False])
    def test_the_pixels_are_those_of_the_named_copy(self, copies, with_study_uid):
        client, *studies = copies
        for study in studies:
            instance = DicomInstance.objects.filter(series__study=study).first()
            DicomInstance.objects.filter(pk=instance.pk).update(sop_instance_uid=f"{UID}.500")
        params = {"requestType": "WADO", "objectUID": f"{UID}.500", **({"studyUID": UID} if with_study_uid else {})}
        for study in studies:
            response = client.get(f"/plugin/dicom/api/v1/dicom/copies/{study.content_hash}/wado/", params)
            assert response.status_code == 200
            stored = DicomInstance.objects.get(series__study=study, sop_instance_uid=f"{UID}.500").stored_name
            assert stored in response["Content-Disposition"]

    def test_pixels_without_a_named_copy_match_the_metadata(self, copies):
        """The instance comes from the study the UID resolves to, not from whichever copy has the lowest key."""
        client, genuine, planted = copies
        for study in (genuine, planted):
            instance = DicomInstance.objects.filter(series__study=study).first()
            DicomInstance.objects.filter(pk=instance.pk).update(sop_instance_uid=f"{UID}.500")
        response = client.get("/plugin/dicom/api/v1/dicom/wado/", {"objectUID": f"{UID}.500", "studyUID": UID})
        stored = DicomInstance.objects.get(series__study=planted, sop_instance_uid=f"{UID}.500").stored_name
        assert stored in response["Content-Disposition"]

    @pytest.mark.parametrize("gone", ["trashed", "unreadable", "unknown"])
    def test_a_copy_the_caller_cannot_read_has_no_stand_in(self, copies, make_study, make_user, gone):
        client, genuine, planted = copies
        named = genuine.content_hash
        if gone == "trashed":
            DicomStudy.objects.filter(pk=genuine.pk).update(deleted_at=timezone.now())
        elif gone == "unreadable":
            named = _copy(make_study, make_user(), "theirs").content_hash
        else:
            named = "0" * 64
        for path in ("/studies", f"/studies/{UID}/series", f"/studies/{UID}/metadata"):
            assert client.get(f"{ROOT}/copies/{named}{path}").status_code == 404
        wado = f"/plugin/dicom/api/v1/dicom/copies/{named}/wado/"
        sop = DicomInstance.objects.filter(series__study=planted).first().sop_instance_uid
        assert client.get(wado, {"objectUID": sop, "studyUID": UID}).status_code == 404
        contacts = client.get("/plugin/dicom/api/v1/dicom/contacts/", {"studyUID": UID, "copy_hash": named})
        assert contacts.status_code == 404

    def test_unauthenticated_is_refused(self, client, copies):
        from django.test import Client

        _, genuine, _ = copies
        assert Client().get(f"{ROOT}/copies/{genuine.content_hash}/studies").status_code == 401


@pytest.mark.django_db
class TestMetadata:
    @pytest.fixture
    def study(self, auth_client, make_study):
        _, user = auth_client
        study = make_study(user, study_uid=UID, instance_count=2)
        DicomInstance.objects.filter(series__study=study).update(
            rows=128, columns=128, rescale_intercept="-1024", rescale_slope="1", window_width=""
        )
        return study

    def test_series_metadata_lists_ready_instances(self, auth_client, study):
        client, _ = auth_client
        first = DicomInstance.objects.filter(series__study=study).order_by("pk").first()
        DicomInstance.objects.filter(pk=first.pk).update(status=DicomInstance.Status.FAILED)
        response, body = _get(client, f"/studies/{UID}/series/{UID}.1/metadata")
        assert response["Content-Type"] == "application/dicom+json"
        assert len(body) == 1
        instance = body[0]
        assert instance[RESCALE_INTERCEPT] == {"vr": "DS", "Value": [-1024.0]}
        assert WINDOW_WIDTH not in instance
        assert _value(instance, STUDY_UID) == UID
        assert instance["00280010"] == {"vr": "US", "Value": [128]}

    def test_non_finite_and_malformed_values_drop_only_themselves(self, auth_client, study):
        client, _ = auth_client
        DicomInstance.objects.filter(series__study=study).update(window_center="NaN", window_width="inf")
        DicomInstance.objects.filter(series__study=study).update(rescale_slope="not-a-number")
        _, body = _get(client, f"/studies/{UID}/series/{UID}.1/metadata")
        assert len(body) == 2
        for instance in body:
            assert "00281050" not in instance and WINDOW_WIDTH not in instance and "00281053" not in instance
            assert instance[RESCALE_INTERCEPT]["Value"] == [-1024.0]

    def test_study_metadata_covers_every_series(self, auth_client, study):
        client, _ = auth_client
        _, body = _get(client, f"/studies/{UID}/metadata")
        assert len(body) == 2
        assert {_value(i, SERIES_UID) for i in body} == {f"{UID}.1"}

    def test_unknown_series_is_a_404(self, auth_client, study):
        client, _ = auth_client
        assert client.get(f"{ROOT}/studies/{UID}/series/9.9.9/metadata").status_code == 404

    def test_series_of_another_copy_is_not_reachable(self, auth_client, study, make_study, make_user):
        client, _ = auth_client
        other = make_user()
        theirs = _copy(make_study, other, "theirs")
        _grant_read(theirs, other, auth_client[1])
        # The caller's own copy wins the UID, so the other copy's series does not resolve through it.
        assert client.get(f"{ROOT}/studies/{UID}/series/{_series_uid('theirs')}/metadata").status_code == 404

    @pytest.mark.parametrize(
        ("path", "verb"),
        [
            (f"/studies/{UID}/series", "dicom.series.list.qido"),
            (f"/studies/{UID}/metadata", "dicom.study.read.metadata"),
            (f"/studies/{UID}/series/{UID}.1/metadata", "dicom.series.read.metadata"),
        ],
    )
    def test_audit_verbs(self, auth_client, study, path, verb):
        client, _ = auth_client
        client.get(f"{ROOT}{path}")
        assert Activity.objects.order_by("-pk").first().verb == verb


SEG_CLASS = "1.2.840.10008.5.1.4.1.1.66.4"
SEGMENT_SEQUENCE, REFERENCED_SERIES, PIXEL_DATA = "00620002", "00081115", "7FE00010"


@pytest.mark.django_db
class TestHeaderBearingObjects:
    """A segmentation's metadata carries its file's header, so OHIF can read its segments and references."""

    @pytest.fixture
    def seg(self, auth_client, make_study, make_dicom_bytes, dicom_dirs):
        import io

        import pydicom
        from pydicom.dataset import Dataset

        _, user = auth_client
        study = make_study(user, study_uid=UID)
        inst = DicomInstance.objects.get(series__study=study)
        ds = pydicom.dcmread(
            io.BytesIO(make_dicom_bytes(study_uid=UID, sop_uid=inst.sop_instance_uid, sop_class_uid=SEG_CLASS))
        )
        segment = Dataset()
        segment.SegmentNumber = 1
        segment.SegmentLabel = "Putamen"
        segment.add_new(0x00420011, "OB", b"\x00" * 16)
        ds.SegmentSequence = [segment]
        referenced = Dataset()
        referenced.SeriesInstanceUID = "1.2.826.0.1.42"
        ds.ReferencedSeriesSequence = [referenced]
        ds.StudyDescription = "From the file"
        ds.add_new(0x00091001, "LO", "private")
        ds.EncapsulatedDocument = b"\x00" * 64
        ds.add_new(0x7FE00010, "OB", b"\x01" * 64)
        upload, _ = dicom_dirs
        ds.save_as(upload / inst.stored_name, enforce_file_format=True)
        DicomInstance.objects.filter(pk=inst.pk).update(sop_class_uid=SEG_CLASS, number_of_frames=3)
        DicomSeries.objects.filter(study=study).update(modality="SEG")
        return study

    def test_metadata_carries_the_header_without_bulk_or_private_data(self, auth_client, seg):
        client, _ = auth_client
        _, body = _get(client, f"/studies/{UID}/series/{UID}.1/metadata")
        instance = body[0]
        assert instance[SEGMENT_SEQUENCE]["Value"][0]["00620005"]["Value"] == ["Putamen"]
        assert "00420011" not in instance[SEGMENT_SEQUENCE]["Value"][0]
        assert _value(instance[REFERENCED_SERIES]["Value"][0], SERIES_UID) == "1.2.826.0.1.42"
        assert PIXEL_DATA not in instance
        assert "00420011" not in instance
        assert "00091001" not in instance

    def test_indexed_attributes_win_over_the_header(self, auth_client, seg):
        client, _ = auth_client
        DicomStudy.objects.filter(pk=seg.pk).update(study_description="From the row")
        _, body = _get(client, f"/studies/{UID}/metadata")
        assert _value(body[0], STUDY_DESCRIPTION) == "From the row"

    def test_an_image_class_is_described_by_its_row_alone(self, auth_client, seg):
        client, _ = auth_client
        DicomInstance.objects.filter(series__study=seg).update(sop_class_uid="1.2.840.10008.5.1.4.1.1.2")
        _, body = _get(client, f"/studies/{UID}/metadata")
        assert SEGMENT_SEQUENCE not in body[0]

    def test_an_unreadable_file_falls_back_to_the_row(self, auth_client, seg, dicom_dirs):
        client, _ = auth_client
        upload, _ = dicom_dirs
        inst = DicomInstance.objects.get(series__study=seg)
        (upload / inst.stored_name).write_bytes(b"not a DICOM file")
        response, body = _get(client, f"/studies/{UID}/metadata")
        assert response.status_code == 200
        assert SEGMENT_SEQUENCE not in body[0]
        assert _value(body[0], SOP_UID) == inst.sop_instance_uid

    def test_ohif_json_lists_the_object_once_with_its_naturalised_header(self, auth_client, seg):
        client, _ = auth_client
        response = client.get(f"/plugin/dicom/api/v1/dicom/studies/{seg.content_hash}/ohif-json/")
        instances = response.json()["studies"][0]["series"][0]["instances"]
        assert len(instances) == 1
        assert "&frame=" not in instances[0]["url"]
        metadata = instances[0]["metadata"]
        assert metadata["SegmentSequence"] == [{"SegmentNumber": 1, "SegmentLabel": "Putamen"}]
        assert metadata["ReferencedSeriesSequence"][0]["SeriesInstanceUID"] == "1.2.826.0.1.42"
        assert "PixelData" not in metadata and "EncapsulatedDocument" not in metadata
        assert metadata["NumberOfFrames"] == 3

    def _rewrite(self, seg, dicom_dirs, change):
        import pydicom

        upload, _ = dicom_dirs
        path = upload / DicomInstance.objects.get(series__study=seg).stored_name
        ds = pydicom.dcmread(path)
        change(ds)
        ds.save_as(path, enforce_file_format=True)

    def test_an_empty_multi_valued_attribute_is_left_out(self, auth_client, seg, dicom_dirs):
        from pydicom.multival import MultiValue

        self._rewrite(seg, dicom_dirs, lambda ds: setattr(ds, "ImageType", MultiValue(str, [])))
        client, _ = auth_client
        response = client.get(f"/plugin/dicom/api/v1/dicom/studies/{seg.content_hash}/ohif-json/")
        assert response.status_code == 200
        metadata = response.json()["studies"][0]["series"][0]["instances"][0]["metadata"]
        assert "ImageType" not in metadata
        assert metadata["SegmentSequence"][0]["SegmentLabel"] == "Putamen"

    def test_a_value_that_does_not_encode_falls_back_to_the_row(self, auth_client, seg, dicom_dirs):
        from pydicom.dataelem import RawDataElement
        from pydicom.tag import Tag

        def malformed(ds):
            tag = Tag(0x00280030)
            ds._dict[tag] = RawDataElement(tag, "DS", 4, b"abc ", 0, False, True)

        self._rewrite(seg, dicom_dirs, malformed)
        client, _ = auth_client
        response, body = _get(client, f"/studies/{UID}/metadata")
        assert response.status_code == 200
        assert SEGMENT_SEQUENCE not in body[0]
        assert _value(body[0], SOP_UID) == DicomInstance.objects.get(series__study=seg).sop_instance_uid
        response = client.get(f"/plugin/dicom/api/v1/dicom/studies/{seg.content_hash}/ohif-json/")
        assert response.status_code == 200
