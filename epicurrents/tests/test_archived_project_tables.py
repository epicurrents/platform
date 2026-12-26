"""The lifecycle commands act on their own project's archived tables only (review finding 5e-06).

``_archived_clinic_`` is also a prefix of every archived table of a project called ``clinic_demo``, so removing or
restoring ``clinic`` dropped or revived that project's data. Runs on PostgreSQL too, under
``epicurrents.settings.test_postgres``.
"""

import json
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection

from epicurrents import project_loader
from epicurrents.management.commands import activate_project
from epicurrents.project_loader import archived_project_tables, get_project_state, set_project_state

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def state_file(tmp_path, monkeypatch):
    path = tmp_path / ".state.json"
    monkeypatch.setattr(project_loader, "STATE_FILE", path)
    return path


def _create(*tables):
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(f"CREATE TABLE {connection.ops.quote_name(table)} (id integer PRIMARY KEY)")


def _migrated(*labels):
    with connection.cursor() as cursor:
        for label in labels:
            cursor.execute(
                "INSERT INTO django_migrations (app, name, applied) VALUES (%s, '0001_initial', CURRENT_TIMESTAMP)",
                [label],
            )


def _tables() -> set[str]:
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Return a function that makes *name* the active project, with models over the tables it is given."""

    def activate(name, *tables):
        (tmp_path / "projects" / name).mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(activate_project, "_BASE_DIR", tmp_path)
        monkeypatch.setattr(activate_project, "call_command", lambda *args, **kwargs: None)
        monkeypatch.setenv("EPICURRENTS_PROJECT", name)
        models = [SimpleNamespace(_meta=SimpleNamespace(db_table=table, get_fields=list)) for table in tables]
        monkeypatch.setattr(apps, "get_app_config", lambda label: SimpleNamespace(get_models=lambda: models))

    return activate


class TestWithTheRecord:
    def test_remove_leaves_the_longer_named_project(self, project):
        _create("clinic_note", "clinic_demo_note")
        project("clinic", "clinic_note")
        call_command("deactivate_project")
        project("clinic_demo", "clinic_demo_note")
        call_command("deactivate_project")

        call_command("remove_project_data", "clinic", "--yes")

        assert "_archived_clinic_note" not in _tables()
        assert "_archived_clinic_demo_note" in _tables()
        assert list(get_project_state()) == ["clinic_demo"]

    def test_restore_leaves_the_longer_named_project(self, project):
        _create("clinic_note", "clinic_demo_note")
        project("clinic_demo", "clinic_demo_note")
        call_command("deactivate_project")
        project("clinic", "clinic_note")
        call_command("deactivate_project")

        call_command("activate_project", "clinic")

        assert {"clinic_note", "_archived_clinic_demo_note"} <= _tables()
        assert "clinic_demo_note" not in _tables()
        assert "tables" not in get_project_state()["clinic"]

    def test_a_custom_table_name_is_restored(self, project):
        _create("legacy_notes")
        project("clinic", "legacy_notes")
        call_command("deactivate_project")
        assert "_archived_legacy_notes" in _tables()
        call_command("activate_project", "clinic")
        assert "legacy_notes" in _tables()

    def test_a_name_too_long_for_postgresql_survives_the_round_trip(self, project):
        table = "clinic_" + "n" * 55
        _create(table)
        project("clinic", table)
        call_command("deactivate_project")
        assert table not in _tables()
        call_command("activate_project", "clinic")
        assert table in _tables()

    def test_a_fresh_start_keeps_the_record(self, project):
        _create("clinic_note")
        project("clinic", "clinic_note")
        call_command("deactivate_project")
        call_command("activate_project", "clinic", "--fresh")
        assert get_project_state()["clinic"]["status"] == "active"
        assert archived_project_tables("clinic") == ({"_archived_clinic_note": "clinic_note"}, [])

    def test_a_second_run_keeps_what_the_first_archived(self, project):
        _create("clinic_note", "clinic_tag")
        project("clinic", "clinic_note")
        call_command("deactivate_project")
        project("clinic", "clinic_note", "clinic_tag")
        call_command("deactivate_project")
        assert set(get_project_state()["clinic"]["tables"]) == {"_archived_clinic_note", "_archived_clinic_tag"}

    def test_an_unwritable_record_leaves_the_tables_live(self, project, monkeypatch, tmp_path):
        _create("clinic_note")
        project("clinic", "clinic_note")
        monkeypatch.setattr(project_loader, "STATE_FILE", tmp_path / "nowhere" / ".state.json")
        with pytest.raises(FileNotFoundError):
            call_command("deactivate_project")
        assert "clinic_note" in _tables()


class TestWithoutTheRecord:
    """An archive made before the record existed, or whose state file was lost."""

    def test_a_label_in_the_migration_history_claims_its_tables(self, capsys):
        _create("_archived_clinic_note", "_archived_clinic_demo_note")
        _migrated("clinic", "clinic_demo")
        call_command("remove_project_data", "clinic", "--yes")
        assert "_archived_clinic_note" not in _tables()
        assert "_archived_clinic_demo_note" in _tables()
        assert "_archived_clinic_demo_note" in capsys.readouterr().err

    def test_a_label_in_the_state_file_claims_its_tables(self, state_file):
        _create("_archived_clinic_note", "_archived_clinic_demo_note")
        state_file.write_text(json.dumps({"clinic_demo": {"status": "archived", "archived_at": None}}))
        tables, left_out = archived_project_tables("clinic")
        assert tables == {"_archived_clinic_note": "clinic_note"}
        assert left_out == ["_archived_clinic_demo_note"]

    def test_another_projects_record_claims_a_table(self):
        # The table's name says clinic, but the record says who archived it.
        _create("_archived_clinic_note")
        set_project_state({"other": {"status": "archived", "tables": {"_archived_clinic_note": "clinic_note"}}})
        assert archived_project_tables("clinic") == ({}, ["_archived_clinic_note"])

    def test_a_table_whose_model_name_has_an_underscore_is_still_the_projects(self):
        # An automatic many-to-many table. No project called clinic_note is known.
        _create("_archived_clinic_note_tags")
        _migrated("clinic")
        assert archived_project_tables("clinic") == ({"_archived_clinic_note_tags": "clinic_note_tags"}, [])

    def test_a_shorter_named_project_is_not_a_claim(self):
        _create("_archived_clinic_demo_note")
        _migrated("clinic", "clinic_demo")
        assert archived_project_tables("clinic_demo") == ({"_archived_clinic_demo_note": "clinic_demo_note"}, [])

    def test_a_shorter_named_projects_many_to_many_table_is_left_alone(self, capsys):
        # clinic's model Demo, and the table of its field tags. Only the reference tells it from clinic_demo's own.
        _create("_archived_clinic_demo", "_archived_clinic_demo_note")
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE _archived_clinic_demo_tags"
                " (id integer, demo_id integer REFERENCES _archived_clinic_demo (id))"
            )
        _migrated("clinic", "clinic_demo")
        call_command("remove_project_data", "clinic_demo", "--yes")
        assert "_archived_clinic_demo_note" not in _tables()
        assert {"_archived_clinic_demo", "_archived_clinic_demo_tags"} <= _tables()
        assert "_archived_clinic_demo_tags" in capsys.readouterr().err


def test_tables_that_reference_each_other_are_dropped():
    """PostgreSQL refuses to drop a referenced table on its own."""
    _create("_archived_clinic_a_study")
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE TABLE _archived_clinic_b_note (id integer, study integer REFERENCES _archived_clinic_a_study (id))"
        )
    call_command("remove_project_data", "clinic", "--yes")
    assert not [table for table in _tables() if table.startswith("_archived_")]
