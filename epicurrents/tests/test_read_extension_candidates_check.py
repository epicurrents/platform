"""The system checks that name a read extension registered without ``candidate_ids`` or without a ``batch`` form.

An extension without ``candidate_ids`` makes ``get_read_candidate_ids`` answer ``None`` for every model, so every
narrowed listing goes back to checking each row in the deployment, and nothing fails while the tables are small. One
without a ``batch`` form is asked for each row of a page instead of once for the page. Both checks read the
registries after every app's ``ready()``, so they report the extensions a deployment's project and plugins register.
"""

import pytest

from epicurrents import permissions
from epicurrents.checks import check_read_extension_batch_forms, check_read_extension_candidates
from epicurrents.permissions import register_read_permission_extension


def _grant_nothing(user, obj, share_token=None):
    return False


def _no_candidates(user, content_type):
    return set()


@pytest.fixture
def registered():
    """Register ``_grant_nothing`` through the keyword arguments given, and remove it again afterwards."""

    def register(**kwargs):
        register_read_permission_extension(_grant_nothing, **kwargs)

    yield register
    if _grant_nothing in permissions._READ_PERMISSION_EXTENSIONS:
        permissions._READ_PERMISSION_EXTENSIONS.remove(_grant_nothing)
    permissions._READ_CANDIDATE_SOURCES.pop(_grant_nothing, None)


def test_the_platform_registers_no_extension_without_candidates():
    assert check_read_extension_candidates(None) == []


def test_an_extension_without_candidates_is_named(registered):
    registered()
    issues = check_read_extension_candidates(None)
    assert [issue.id for issue in issues] == ["epicurrents.W040"]
    assert f"{__name__}._grant_nothing" in issues[0].msg
    assert "candidate_ids" in issues[0].hint
    assert not issues[0].is_serious(), "the listings stay correct, so the deployment must still boot"


def test_an_extension_with_candidates_is_silent(registered):
    registered(candidate_ids=_no_candidates)
    assert check_read_extension_candidates(None) == []


def test_candidates_added_by_a_second_registration_clear_the_warning(registered):
    registered()
    registered(candidate_ids=_no_candidates)
    assert check_read_extension_candidates(None) == []


def _batch_of_nothing(caller, objects):
    return {}


@pytest.fixture
def registered_batch(registered):
    """As ``registered``, and forget the batch form afterwards."""
    yield registered
    permissions._READ_EXTENSION_BATCH_FORMS.pop(_grant_nothing, None)


def test_the_platform_registers_no_extension_without_a_batch_form():
    assert check_read_extension_batch_forms(None) == []


def test_an_extension_without_a_batch_form_is_named(registered_batch):
    registered_batch(candidate_ids=_no_candidates)
    issues = check_read_extension_batch_forms(None)
    assert [issue.id for issue in issues] == ["epicurrents.W041"]
    assert f"{__name__}._grant_nothing" in issues[0].msg
    assert "batch=" in issues[0].hint
    assert not issues[0].is_serious(), "the answers are the same either way, so the deployment must still boot"
    assert check_read_extension_candidates(None) == []


def test_an_extension_with_a_batch_form_is_silent(registered_batch):
    registered_batch(batch=_batch_of_nothing)
    assert check_read_extension_batch_forms(None) == []
    assert [issue.id for issue in check_read_extension_candidates(None)] == ["epicurrents.W040"]


def test_a_gate_without_a_batch_form_is_not_reported(monkeypatch):
    """A gate that reads fields of the row needs none, and the check cannot tell which gates those are."""
    monkeypatch.setattr(permissions, "_READ_GATE_BATCH_FORMS", {})
    assert check_read_extension_batch_forms(None) == []
