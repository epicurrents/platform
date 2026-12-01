"""The system check that names a read extension registered without ``candidate_ids``.

One such extension makes ``get_read_candidate_ids`` answer ``None`` for every model, so every narrowed listing goes
back to checking each row in the deployment, and nothing fails while the tables are small. The check reads the
registries after every app's ``ready()``, so it reports the extensions a deployment's project and plugins register.
"""

import pytest

from epicurrents import permissions
from epicurrents.checks import check_read_extension_candidates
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
