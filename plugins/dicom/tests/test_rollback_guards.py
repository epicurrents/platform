"""Rollback cannot put back a study's or an instance's de-identification state (5d-02, fix PR 11)."""

import pytest
from django.contrib.contenttypes.models import ContentType
from model_bakery import baker

from activity.audit import RollbackRefused, _is_delete_barrier, rollback_change
from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity


@pytest.mark.django_db
def test_study_aggregate_is_not_rolled_back(superuser):
    from plugins.dicom.models import DicomInstance, DicomStudy

    with with_system_activity("test.rollback", interface=Activity.Interface.COMMAND, actor=superuser):
        study = baker.make(DicomStudy, author=superuser, deidentification_version=1)
        # A raw file joined, and the aggregate went null.
        study.deidentification_version = None
        study.save()
    row = ObjectChangeLog.objects.get(
        content_type=ContentType.objects.get_for_model(DicomStudy), object_id=str(study.pk), action="modify"
    )
    with pytest.raises(RollbackRefused):
        rollback_change(user=superuser, change_id=row.pk)
    study.refresh_from_db()
    assert study.deidentification_version is None
    assert _is_delete_barrier(DicomInstance)
