"""The project lifecycle commands refuse a project switch under production settings (review finding 5e-01).

A deployment keeps one project: ``deactivate_project`` leaves archived tables whose foreign keys into core tables
block the retention purge and account erasure. ``--allow-production`` is the repair route. A first activation, which
bootstrap runs on every new deployment, passes.
"""

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import override_settings

from epicurrents.management.commands.activate_project import Command as ActivateProject

PRODUCTION = override_settings(SETTINGS_MODULE="epicurrents.settings.production")


@pytest.mark.django_db
class TestDeactivateAndRemove:
    @PRODUCTION
    def test_deactivate_is_refused_in_production(self):
        with pytest.raises(CommandError, match="refuses to run under production settings"):
            call_command("deactivate_project")

    @PRODUCTION
    def test_deactivate_passes_the_guard_with_the_flag(self, monkeypatch):
        monkeypatch.delenv("EPICURRENTS_PROJECT", raising=False)
        with pytest.raises(CommandError, match="EPICURRENTS_PROJECT is not set"):
            call_command("deactivate_project", "--allow-production")

    def test_deactivate_is_not_guarded_in_development(self, monkeypatch):
        monkeypatch.delenv("EPICURRENTS_PROJECT", raising=False)
        with pytest.raises(CommandError, match="EPICURRENTS_PROJECT is not set"):
            call_command("deactivate_project")

    @PRODUCTION
    def test_remove_is_refused_in_production(self):
        with pytest.raises(CommandError, match="refuses to run under production settings"):
            call_command("remove_project_data", "example", "--yes")

    @PRODUCTION
    def test_remove_passes_the_guard_with_the_flag(self, capsys):
        call_command("remove_project_data", "example", "--yes", "--allow-production")
        assert "Nothing to remove" in capsys.readouterr().err


@pytest.mark.django_db
class TestActivateInProduction:
    """The guard runs after the name checks, so it is called directly here, without a project app installed."""

    @staticmethod
    def _guard(**options):
        ActivateProject()._refuse_a_switch_in_production(
            "example", {"allow_production": False, "fresh": False, **options}
        )

    @PRODUCTION
    def test_a_first_activation_passes(self):
        self._guard()

    @PRODUCTION
    def test_fresh_is_refused(self):
        with pytest.raises(CommandError, match="migration history"):
            self._guard(fresh=True)

    @PRODUCTION
    def test_archived_tables_are_a_switch(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "_archived_other_note" (id integer)')
        with pytest.raises(CommandError, match="1 archived project table"):
            self._guard()

    @PRODUCTION
    def test_migration_history_of_an_app_not_installed_is_a_switch(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES ('other', '0001_initial', CURRENT_TIMESTAMP)"
            )
        with pytest.raises(CommandError, match=r"not installed \(other\)"):
            self._guard()

    @PRODUCTION
    def test_the_project_being_activated_is_no_stranger(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES ('example', '0001_initial', CURRENT_TIMESTAMP)"
            )
        self._guard()

    @PRODUCTION
    def test_the_flag_lets_a_switch_through(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "_archived_other_note" (id integer)')
        self._guard(allow_production=True, fresh=True)

    def test_development_is_not_guarded(self):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE "_archived_other_note" (id integer)')
        self._guard(fresh=True)
