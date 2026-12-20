"""Annotation text on a study attached to a recording follows the terms the recording is read on.

Review findings 0a-01 and 2c-01: the attachment extension granted a study on bare terms, which read as raw, so the
annotation listings served another author's text on the study to a reader whose grant on the recording withholds it.
The platform's side of the rule is in ``annotations/tests/test_text_redaction.py``.
"""

import pytest
from django.contrib.contenttypes.models import ContentType
from model_bakery import baker

from annotations.models import Event
from epicurrents.models import AccessRight
from epicurrents.permissions import get_read_access_result
from recordings.models import Recording

pytestmark = pytest.mark.django_db

EVENTS_URL = "/annotations/api/v1/events/"


def _ct(obj):
    return ContentType.objects.get_for_model(obj, for_concrete_model=False)


@pytest.fixture
def scene(make_user, make_study):
    owner = make_user()
    grantee = make_user()
    recording = baker.make(Recording, author=owner, status=Recording.Status.READY)
    study = make_study(owner)
    study.attachment_content_type = _ct(recording)
    study.attachment_object_id = str(recording.pk)
    study.save(update_fields=["attachment_content_type", "attachment_object_id"])
    common = {"target_content_type": _ct(study), "target_object_id": str(study.pk)}
    baker.make(Event, author=owner, name="John Doe seizes", timestamp=1.0, **common)
    return {"owner": owner, "grantee": grantee, "recording": recording, "study": study}


def _grant(scene, *, apply_middleware):
    AccessRight.objects.create(
        content_type=_ct(scene["recording"]),
        object_id=str(scene["recording"].pk),
        access_giver=scene["owner"],
        access_target=scene["grantee"],
        can_read=True,
        apply_middleware=apply_middleware,
    )


def _events(client, scene):
    client.force_login(scene["grantee"])
    study = scene["study"]
    return client.get(f"{EVENTS_URL}?target_content_type_id={_ct(study).pk}&target_object_id={study.content_hash}")


@pytest.mark.parametrize("apply_middleware", [True, False])
def test_the_study_is_read_on_the_recordings_terms(scene, apply_middleware):
    _grant(scene, apply_middleware=apply_middleware)
    terms = get_read_access_result(scene["grantee"], scene["study"])
    assert terms.granted is True
    assert terms.apply_middleware is apply_middleware


def test_a_de_identified_reader_of_the_recording_gets_no_text_on_the_study(client, scene):
    _grant(scene, apply_middleware=True)
    resp = _events(client, scene)
    assert resp.status_code == 200
    assert "John Doe" not in resp.content.decode()


def test_a_raw_reader_of_the_recording_gets_the_text(client, scene):
    _grant(scene, apply_middleware=False)
    resp = _events(client, scene)
    assert resp.status_code == 200
    assert "John Doe" in resp.content.decode()
