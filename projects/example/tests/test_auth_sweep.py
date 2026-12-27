"""Authentication sweep over the project's own API operations, for a project to copy.

The platform's sweep leaves a project's routes to the project, since only the project can say why an endpoint is public
and which of its helpers authenticate. An entry of the allowlist is the reason as a sentence, or a ``Credential`` where
the route takes a code or token of the project's own.
"""

import pytest

from epicurrents.tests.auth_sweep import (
    annotation_text_questions,
    credentials_unstated,
    delegates_that_do_not_authenticate,
    iter_operations,
    logins_open_to_forms,
    stale_allowlist_entries,
    unauthenticated,
    unchecked_share_token_reads,
)

# (module, view function name) → why this endpoint is deliberately anonymous.
ANONYMOUS_ALLOWLIST = {}

# module → helper names that carry authentication for views that delegate to them.
AUTHENTICATING_DELEGATES = {}

# (module, view function name) → why the view needs no read terms, or what else protects the login.
ANSWERED_TEXT = {}
PROTECTED_LOGINS = {}


def _operations():
    return [op for op in iter_operations() if op[2].__module__.startswith("projects.example.")]


@pytest.mark.django_db
class TestAuthSweep:
    def test_operations_are_discovered(self):
        # A sweep over nothing passes, so the walker must see the mount.
        assert len(_operations()) >= 2

    def test_every_operation_authenticates_or_is_allowlisted(self):
        assert unauthenticated(_operations(), ANONYMOUS_ALLOWLIST, AUTHENTICATING_DELEGATES) == []
        assert unchecked_share_token_reads(_operations(), ANONYMOUS_ALLOWLIST, AUTHENTICATING_DELEGATES) == []
        assert delegates_that_do_not_authenticate(AUTHENTICATING_DELEGATES) == []

    def test_credentials_logins_and_annotation_text_are_accounted_for(self):
        assert credentials_unstated(_operations(), ANONYMOUS_ALLOWLIST) == []
        assert logins_open_to_forms(_operations(), PROTECTED_LOGINS) == []
        assert annotation_text_questions(_operations(), ANSWERED_TEXT) == []

    def test_no_entry_is_stale(self):
        for entries in (ANONYMOUS_ALLOWLIST, ANSWERED_TEXT, PROTECTED_LOGINS):
            assert stale_allowlist_entries(_operations(), entries) == []
