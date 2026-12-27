"""The system checks over the closure registry: registrations the schema bears out, and none left out by a project."""

from types import SimpleNamespace

import pytest

from maintenance import checks, closures
from recordings.models import Recording


@pytest.fixture
def registry(monkeypatch):
    """Empty registries, for a test to fill."""
    monkeypatch.setattr(closures, "_CLOSURES", {})
    monkeypatch.setattr(closures, "_NOTHING_TO_CLOSE", {})


@pytest.fixture
def project(monkeypatch):
    """Have the coverage check see one project, whose only model is ``Recording``."""

    def _named(name, model=Recording):
        config = SimpleNamespace(name=name, label=name.rsplit(".", 1)[-1], get_models=lambda: [model])
        monkeypatch.setattr(checks, "django_apps", SimpleNamespace(get_app_configs=lambda: [config]))

    return _named


class TestRegistrations:
    def test_the_deployment_in_use_passes(self):
        assert checks.check_closure_registrations(None) == []

    @pytest.mark.parametrize(
        ("label", "options", "problem"),
        [
            ("recordings.nosuch", {}, "a model that does not exist"),
            ("recordings.recording", {"stamp": "made_at"}, "'made_at'"),
            ("recordings.recording", {"fields": {"closed": closures.CLOSES_WHEN_TRUE}}, "'closed'"),
            ("recordings.recording", {"fields": {"status": closures.closes_at("ready", "shut")}}, "'shut'"),
            ("recordings.recording", {"fields": {"display_name": closures.closes_at("x")}}, "'x'"),
            ("recordings.recording", {"fields": {"status": "failed"}}, "neither a CLOSES_* constant"),
            ("user.user", {"stamp": "date_joined", "members": closures.Members("group", "g", str)}, "'group'"),
            ("library.dataset", {"file_root": lambda: "/tmp"}, "no stored_name"),
        ],
    )
    def test_one_the_schema_does_not_bear_out_is_an_error(self, registry, label, options, problem):
        closures.register_closure(label, **options)
        issues = checks.check_closure_registrations(None)
        assert [issue.id for issue in issues] == ["maintenance.E003"]
        assert problem in issues[0].msg

    def test_a_status_among_the_choices_passes(self, registry):
        closures.register_closure("recordings.recording", fields={"status": closures.closes_at("failed")})
        assert checks.check_closure_registrations(None) == []


class TestCoverage:
    @pytest.mark.parametrize("name", ["projects.clinic", "plugins.clinic"])
    def test_a_model_nobody_classified_is_named(self, registry, project, name):
        project(name)
        issues = checks.check_closure_coverage(None)
        assert [issue.id for issue in issues] == ["maintenance.W002"]
        assert "recordings.recording" in issues[0].msg

    def test_either_registration_answers_it(self, registry, project):
        project("projects.clinic")
        closures.register_nothing_to_close("recordings.Recording", reason="Reference data.")
        assert checks.check_closure_coverage(None) == []
        closures._NOTHING_TO_CLOSE.clear()
        closures.register_closure("recordings.recording")
        assert checks.check_closure_coverage(None) == []

    def test_the_platform_s_own_apps_are_not_asked(self, registry, project):
        project("recordings")
        assert checks.check_closure_coverage(None) == []

    def test_a_reason_is_required(self, registry):
        with pytest.raises(ValueError):
            closures.register_nothing_to_close("recordings.recording", reason=" ")
