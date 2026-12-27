"""``give_access`` writes a grant only where it conveys what it says, and says why where it does not."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.db import IntegrityError
from django.utils import timezone

from activity.models import Activity, ObjectChangeLog
from activity.system_activity import with_system_activity
from epicurrents import granting
from epicurrents.granting import GrantRefused, conferrable_rights, give_access
from epicurrents.models import AccessRight, AccessRightQuerySet
from epicurrents.permissions import can_annotate_object, can_write_object, get_read_access_result
from library.tests.test_release import _grant, _recording
from recordings.models import Recording

pytestmark = pytest.mark.django_db


@pytest.fixture
def people(make_user):
    return make_user(), make_user(), make_user()


def _refused(*args, **kwargs) -> str:
    before = list(AccessRight.objects.order_by("pk").values())
    with pytest.raises(GrantRefused) as refusal:
        give_access(*args, **{"apply_middleware": True, "expires_at": None, **kwargs})
    assert list(AccessRight.objects.order_by("pk").values()) == before
    return refusal.value.reason


def test_author_gives_what_is_stated(people):
    author, _, reader = people
    recording = _recording(author)

    right = give_access(author, recording, target=reader, apply_middleware=False, expires_at=None, can_annotate=True)

    result = get_read_access_result(user=reader, obj=recording)
    assert (result.granted, result.apply_middleware) == (True, False)
    assert can_annotate_object(reader, recording)
    assert not can_write_object(reader, recording)
    assert (right.access_giver, right.can_share, right.expires_at) == (author, False, None)


def test_group_grant_reaches_its_members(people):
    author, _, reader = people
    recording = _recording(author)
    group = Group.objects.create(name="class")
    reader.groups.add(group)

    give_access(author, recording, group=group, apply_middleware=True, expires_at=None)

    result = get_read_access_result(user=reader, obj=recording)
    assert (result.granted, result.apply_middleware) == (True, True)


def test_terms_must_be_stated(people):
    author, _, reader = people
    recording = _recording(author)
    with pytest.raises(TypeError):
        give_access(author, recording, target=reader, expires_at=None)
    with pytest.raises(TypeError):
        give_access(author, recording, target=reader, apply_middleware=True)
    with pytest.raises(ValueError):
        give_access(author, recording, apply_middleware=True, expires_at=None)
    group = Group.objects.create(name="class")
    with pytest.raises(ValueError):
        give_access(author, recording, target=reader, group=group, apply_middleware=True, expires_at=None)


def test_unsaved_object_is_refused(people):
    author, _, reader = people
    with pytest.raises(ValueError):
        give_access(author, Recording(author=author), target=reader, apply_middleware=True, expires_at=None)


def test_every_right_can_be_given(people):
    author, _, reader = people
    recording = _recording(author)
    give_access(
        author, recording, target=reader, apply_middleware=True, expires_at=None, can_write=True, can_share=True
    )
    assert can_write_object(reader, recording)
    assert conferrable_rights(reader, recording).can_share


def test_expiry_without_a_zone_is_read_in_the_servers(people):
    author, _, reader = people
    naive = timezone.make_naive(timezone.now() + timedelta(days=1))
    right = give_access(author, _recording(author), target=reader, apply_middleware=True, expires_at=naive)
    assert right.expires_at == timezone.make_aware(naive)


def test_giver_who_may_not_share_is_refused(people):
    author, giver, reader = people
    recording = _recording(author)
    assert _refused(giver, recording, target=reader) == "giver_may_not_share"
    _grant(recording, author, target=giver, can_write=True)
    assert _refused(giver, recording, target=reader) == "giver_may_not_share"


def test_giver_whose_own_grant_lapsed_is_refused(people, make_user):
    author, giver, reader = people
    between = make_user()
    recording = _recording(author)
    first = _grant(recording, author, target=between, can_share=True)
    _grant(recording, between, target=giver, can_share=True)
    first.delete()
    assert _refused(giver, recording, target=reader) == "giver_may_not_share"


@pytest.mark.parametrize(
    ("terms", "reason"),
    [
        ({"can_write": True}, "can_write"),
        ({"can_annotate": True}, "can_annotate"),
        ({"apply_middleware": False}, "apply_middleware"),
        ({"expires_at": None}, "expires_at"),
    ],
)
def test_delegate_gives_no_more_than_they_hold(people, terms, reason):
    author, giver, reader = people
    recording = _recording(author)
    until = timezone.now() + timedelta(days=2)
    _grant(recording, author, target=giver, can_share=True, expires_at=until)

    assert _refused(giver, recording, target=reader, **{"expires_at": until, **terms}) == reason

    give_access(giver, recording, target=reader, apply_middleware=True, expires_at=until)
    assert get_read_access_result(user=reader, obj=recording).granted


def test_past_expiry_is_refused(people):
    author, _, reader = people
    past = timezone.now() - timedelta(minutes=1)
    assert _refused(author, _recording(author), target=reader, expires_at=past) == "expired"


def test_trashed_object_is_refused(people):
    author, _, reader = people
    recording = _recording(author, deleted_at=timezone.now())
    assert _refused(author, recording, target=reader) == "trashed"


def test_share_guard_refuses_all_but_its_holder(people, monkeypatch):
    author, _, reader = people
    recording = _recording(author)
    monkeypatch.setattr(granting, "_SHARE_GUARDS", {"recordings.recording": [lambda obj: "Out for review"]})

    assert _refused(author, recording, target=reader) == "held"
    give_access(author, recording, target=reader, apply_middleware=True, expires_at=None, held_by_caller=True)
    assert get_read_access_result(user=reader, obj=recording).granted


def test_dedicated_group_is_refused(people):
    author, _, _ = people
    group = Group.objects.create(name="owned")
    with mock.patch("user.dedicated_groups.dedicated_group", return_value=object()):
        assert _refused(author, _recording(author), group=group) == "dedicated_group"


def test_target_that_holds_a_row_is_refused(people, superuser):
    author, _, reader = people
    recording = _recording(author)
    _grant(recording, superuser, target=reader)
    assert _refused(author, recording, target=reader, apply_middleware=False) == "already_granted"


def test_grant_that_loses_a_race_is_refused(people):
    author, _, reader = people
    recording = _recording(author)
    _grant(recording, author, target=reader)
    # The other grant lands between the check and the write.
    with mock.patch.object(AccessRightQuerySet, "exists", side_effect=[False, True]):
        assert _refused(author, recording, target=reader) == "already_granted"


def test_a_refusal_by_the_database_is_not_called_a_duplicate(people):
    author, _, reader = people
    with pytest.raises(IntegrityError):
        give_access(author, _recording(author), target=reader, apply_middleware=None, expires_at=None)


def test_replacing_rewrites_every_term_of_the_row(people, superuser):
    author, _, reader = people
    recording = _recording(author)
    until = timezone.now() + timedelta(days=2)
    earlier = _grant(recording, author, target=reader, can_write=True, can_annotate=True, apply_middleware=False)

    right = give_access(superuser, recording, target=reader, apply_middleware=True, expires_at=until, replacing=earlier)

    assert AccessRight.objects.get(access_target=reader) == right == earlier
    right.refresh_from_db()
    assert (right.access_giver, right.apply_middleware, right.expires_at) == (superuser, True, until)
    assert (right.can_write, right.can_share, right.can_annotate) == (False, False, False)


@pytest.mark.parametrize(
    ("same_giver", "apply_middleware", "stays"), [(True, True, True), (False, True, False), (True, False, False)]
)
def test_an_assessment_stays_with_its_giver_and_terms(people, superuser, same_giver, apply_middleware, stays):
    author, _, reader = people
    recording = _recording(author)
    day = timezone.now().date()
    earlier = _grant(recording, author, target=reader, assessment_reference="A-1", assessment_date=day)
    give_access(
        author if same_giver else superuser,
        recording,
        target=reader,
        apply_middleware=apply_middleware,
        expires_at=None,
        replacing=earlier,
    )
    earlier.refresh_from_db()
    assert (earlier.assessment_reference, earlier.assessment_date) == (("A-1", day) if stays else ("", None))


def test_the_authors_own_row_takes_no_end(people, superuser):
    author, _, _ = people
    recording = _recording(author)
    own = _grant(recording, author, target=author)
    soon = timezone.now() + timedelta(days=1)
    for giver in (author, superuser):
        assert _refused(giver, recording, target=author, expires_at=soon, replacing=own) == "authors_row"
    give_access(author, recording, target=author, apply_middleware=True, expires_at=None, replacing=own)


def test_a_grant_a_workflow_holds_is_replaced_by_it_alone(people, monkeypatch):
    author, _, reader = people
    recording = _recording(author)
    row = _grant(recording, author, target=reader)
    monkeypatch.setattr(granting, "_HELD_GRANT_SOURCES", [lambda rights: {right.pk for right in rights}])
    assert _refused(author, recording, target=reader, replacing=row) == "held"
    give_access(
        author, recording, target=reader, apply_middleware=True, expires_at=None, replacing=row, held_by_caller=True
    )


@pytest.mark.parametrize(
    ("terms", "reason"),
    [
        ({"can_write": True}, "can_write"),
        ({"can_annotate": True}, "can_annotate"),
        ({"apply_middleware": False}, "apply_middleware"),
        ({"expires_at": None}, "expires_at"),
        ({"expires_at": timezone.now() - timedelta(days=1)}, "expired"),
    ],
)
def test_replacing_is_capped_like_a_new_grant(people, terms, reason):
    author, giver, reader = people
    recording = _recording(author)
    until = timezone.now() + timedelta(days=2)
    held = _grant(recording, author, target=giver, can_share=True, expires_at=until)
    earlier = give_access(giver, recording, target=reader, apply_middleware=True, expires_at=until)

    assert _refused(giver, recording, target=reader, replacing=earlier, **{"expires_at": until, **terms}) == reason

    held.delete()
    assert _refused(giver, recording, target=reader, replacing=earlier, expires_at=until) == "giver_may_not_share"


def test_delegate_cannot_cut_short_a_row_that_keeps_a_reader_deidentified(people):
    author, giver, reader = people
    recording = _recording(author)
    group = Group.objects.create(name="class")
    reader.groups.add(group)
    _grant(recording, author, group=group, apply_middleware=False)
    _grant(recording, author, target=giver, can_share=True)
    kept = give_access(giver, recording, target=reader, apply_middleware=True, expires_at=None)
    assert get_read_access_result(user=reader, obj=recording).apply_middleware

    soon = timezone.now() + timedelta(seconds=30)
    assert _refused(giver, recording, target=reader, expires_at=soon, replacing=kept) == "would_widen"
    # The author may.
    give_access(author, recording, target=reader, apply_middleware=True, expires_at=soon, replacing=kept)


def test_delegate_cannot_turn_raw_a_row_they_could_not_revoke(people):
    author, giver, reader = people
    recording = _recording(author)
    group = Group.objects.create(name="class")
    reader.groups.add(group)
    _grant(recording, author, group=group, apply_middleware=False)
    _grant(recording, author, target=giver, can_share=True, apply_middleware=False)
    kept = give_access(giver, recording, target=reader, apply_middleware=True, expires_at=None)
    assert _refused(giver, recording, target=reader, apply_middleware=False, replacing=kept) == "would_widen"
    assert get_read_access_result(user=reader, obj=recording).apply_middleware


def test_delegate_cannot_take_the_right_to_share_where_that_widens(people, make_user):
    author, giver, reader = people
    between = make_user()
    recording = _recording(author)
    group = Group.objects.create(name="class")
    reader.groups.add(group)
    _grant(recording, author, group=group, apply_middleware=False)
    _grant(recording, author, target=giver, can_share=True)
    theirs = give_access(giver, recording, target=between, apply_middleware=True, expires_at=None, can_share=True)
    give_access(between, recording, target=reader, apply_middleware=True, expires_at=None)
    assert get_read_access_result(user=reader, obj=recording).apply_middleware

    assert _refused(giver, recording, target=between, replacing=theirs) == "would_widen"


def test_delegate_may_cut_short_an_ordinary_row(people):
    author, giver, reader = people
    recording = _recording(author)
    _grant(recording, author, target=giver, can_share=True)
    theirs = give_access(giver, recording, target=reader, apply_middleware=True, expires_at=None)
    soon = timezone.now() + timedelta(hours=1)
    give_access(giver, recording, target=reader, apply_middleware=True, expires_at=soon, replacing=theirs)
    theirs.refresh_from_db()
    assert theirs.expires_at == soon


def test_replacing_a_group_row_takes_the_same_group(people):
    author, _, _ = people
    recording = _recording(author)
    one, two = Group.objects.create(name="one"), Group.objects.create(name="two")
    earlier = _grant(recording, author, group=one)
    assert _refused(author, recording, group=two, replacing=earlier) == "not_found"


def test_delegate_replaces_only_a_row_they_gave(people):
    author, giver, reader = people
    recording = _recording(author)
    _grant(recording, author, target=giver, can_share=True, apply_middleware=False)
    withheld = _grant(recording, author, target=reader)
    raw = {"target": reader, "apply_middleware": False, "expires_at": None}

    assert _refused(giver, recording, **raw, replacing=withheld) == "given_by_another"
    assert get_read_access_result(user=reader, obj=recording).apply_middleware

    withheld.delete()
    theirs = give_access(giver, recording, target=reader, apply_middleware=True, expires_at=None)
    give_access(giver, recording, **raw, replacing=theirs)
    assert not get_read_access_result(user=reader, obj=recording).apply_middleware


def test_replacing_a_revoked_row_does_not_bring_it_back(people):
    author, _, reader = people
    recording = _recording(author)
    earlier = _grant(recording, author, target=reader)
    AccessRight.objects.filter(pk=earlier.pk).delete()
    assert _refused(author, recording, target=reader, replacing=earlier) == "not_found"


def test_replacing_takes_only_a_row_of_the_same_object_and_target(people):
    author, other, reader = people
    recording, second = _recording(author), _recording(author, index=1)
    earlier = _grant(recording, author, target=reader)
    assert _refused(author, second, target=reader, replacing=earlier) == "not_found"
    assert _refused(author, recording, target=other, replacing=earlier) == "not_found"


def test_both_writes_are_in_the_change_log(people):
    author, _, reader = people
    recording = _recording(author)
    with with_system_activity("test.give", interface=Activity.Interface.COMMAND) as activity:
        right = give_access(author, recording, target=reader, apply_middleware=True, expires_at=None)
        give_access(author, recording, target=reader, apply_middleware=False, expires_at=None, replacing=right)
    actions = ObjectChangeLog.objects.filter(activity=activity, object_id=str(right.pk)).order_by("pk")
    assert [change.action for change in actions] == [ObjectChangeLog.ACTION_CREATE, ObjectChangeLog.ACTION_MODIFY]
