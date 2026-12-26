"""When the audit chain's rows are written: together, just before the commit, with their locks taken in one order.

The behaviour belongs to the platform's PostgreSQL backend. The tests of the waiting itself put the backend's mixin on
the SQLite connection, so that they run in the ordinary suite; the deadlock needs a real server
(``--ds=epicurrents.settings.test_postgres``).
"""

import threading

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connection, connections, transaction
from django.db.models.signals import post_save
from django.test import Client
from model_bakery import baker

from activity import audit
from activity.erasure import erase_subject
from activity.models import ObjectChangeLog
from activity.system_activity import with_system_activity
from conftest import post_json
from epicurrents.models import AccessRight
from epicurrents.postgresql.base import BeforeCommitMixin
from library.models import Collection, CollectionItem, Dataset, DatasetFolder, DatasetItem


@pytest.fixture
def waiting(monkeypatch):
    """A default connection that lets change-log rows wait for the commit, whatever the test database."""
    wrapper = connections["default"]
    if not isinstance(wrapper, BeforeCommitMixin):
        monkeypatch.setattr(wrapper, "__class__", type("Waiting", (BeforeCommitMixin, type(wrapper)), {}))
        monkeypatch.setattr(wrapper, "_before_commit", [], raising=False)
        monkeypatch.setattr(wrapper, "_ran_in_savepoints", [], raising=False)
    return wrapper


@pytest.fixture
def scope():
    with with_system_activity("tests.chain_locks", interface="command"):
        yield


def _assert_chains_hold():
    for pk in ObjectChangeLog.objects.values_list("content_type_id", flat=True).distinct():
        result = audit.verify_chain(ContentType.objects.get(pk=pk))
        assert result.ok, result


@pytest.mark.django_db(transaction=True)
class TestRowsWaitForTheCommit:
    def test_written_in_order_with_the_locks_sorted(self, waiting, scope, make_user, monkeypatch):
        locks = []
        monkeypatch.setattr(audit, "acquire_chain_lock", locks.append)
        user = make_user()
        ObjectChangeLog.objects.all().delete()
        locks.clear()
        with transaction.atomic():
            dataset = Dataset.objects.create(author=user, name="first")
            Collection.objects.create(author=user, name="second")
            dataset.name = "third"
            dataset.save()
            assert not locks
            assert not ObjectChangeLog.objects.exists()
        assert locks == sorted(set(locks))
        assert len(locks) == 2
        written = list(ObjectChangeLog.objects.order_by("pk").values_list("content_type__model", "action"))
        assert written == [("dataset", "create"), ("collection", "create"), ("dataset", "modify")]
        _assert_chains_hold()

    def test_a_row_holds_the_state_of_its_own_moment(self, waiting, scope, make_user):
        user = make_user()
        with transaction.atomic():
            dataset = Dataset.objects.create(author=user, name="before")
            dataset.name = "after"
            dataset.save()
        rows = ObjectChangeLog.objects.filter(content_type__model="dataset").order_by("pk")
        assert [row.before_state["name"] for row in rows] == ["before", "before"]
        assert rows[1].changes["name"]["to"] == "after"

    def test_a_rolled_back_savepoint_takes_its_rows_with_it(self, waiting, scope, make_user):
        user = make_user()
        with transaction.atomic():
            Dataset.objects.create(author=user, name="kept")
            with pytest.raises(ValueError), transaction.atomic():
                Dataset.objects.create(author=user, name="undone")
                raise ValueError
        rows = ObjectChangeLog.objects.filter(content_type__model="dataset")
        assert [row.before_state["name"] for row in rows] == ["kept"]
        _assert_chains_hold()

    def test_rows_written_early_in_a_rolled_back_savepoint_are_written_again(self, waiting, scope, make_user):
        user = make_user()
        with transaction.atomic():
            Dataset.objects.create(author=user, name="kept")
            with pytest.raises(ValueError), transaction.atomic():
                Dataset.objects.create(author=user, name="undone")
                audit.write_waiting_changes()
                assert ObjectChangeLog.objects.filter(content_type__model="dataset").count() == 2
                raise ValueError
        rows = ObjectChangeLog.objects.filter(content_type__model="dataset")
        assert [row.before_state["name"] for row in rows] == ["kept"]
        _assert_chains_hold()

    def test_a_rolled_back_transaction_leaves_nothing_for_the_next(self, waiting, scope, make_user):
        user = make_user()
        with pytest.raises(ValueError), transaction.atomic():
            Dataset.objects.create(author=user, name="undone")
            raise ValueError
        Dataset.objects.create(author=user, name="kept")
        rows = ObjectChangeLog.objects.filter(content_type__model="dataset")
        assert [row.before_state["name"] for row in rows] == ["kept"]

    def test_a_change_whose_row_cannot_be_written_is_not_kept(self, waiting, scope, make_user, monkeypatch):
        """The change and its row commit together, whatever kind of error the row meets."""
        user = make_user()

        def fail(*args, **kwargs):
            raise RuntimeError("no key")

        with monkeypatch.context() as patch:
            patch.setattr(audit, "compute_audit_hash", fail)
            with pytest.raises(RuntimeError), transaction.atomic():
                Dataset.objects.create(author=user, name="unrecorded")
        assert not Dataset.objects.filter(name="unrecorded").exists()
        Dataset.objects.create(author=user, name="recorded")
        assert Dataset.objects.filter(name="recorded").exists()

    def test_a_change_made_while_the_rows_are_written_is_refused(self, waiting, scope, make_user):
        """It would come too late for a row of its own, so it may not commit without one."""
        user = make_user()

        def react(instance, **kwargs):
            if instance.content_type.model == "dataset":
                Collection.objects.create(author=user, name="late")

        post_save.connect(react, sender=ObjectChangeLog)
        try:
            with pytest.raises(RuntimeError, match="on_commit"), transaction.atomic():
                Dataset.objects.create(author=user, name="first")
        finally:
            post_save.disconnect(react, sender=ObjectChangeLog)
        assert not Dataset.objects.exists()
        assert not Collection.objects.exists()
        Dataset.objects.create(author=user, name="next")
        assert ObjectChangeLog.objects.filter(content_type__model="dataset").count() == 1
        _assert_chains_hold()

    def test_an_erasure_reaches_rows_of_its_own_transaction(self, waiting, scope, make_user):
        """An account's deletion records its state, which the erasure in the same transaction has to scrub."""
        user = make_user(username="erased-subject")
        user_id = user.pk
        with transaction.atomic():
            user.delete()
            erase_subject(user_id)
        rows = ObjectChangeLog.objects.filter(content_type__model="user", object_id=str(user_id))
        assert rows.filter(action="delete").exists()
        assert not any("erased-subject" in str((row.before_state, row.changes)) for row in rows)
        assert not get_user_model().objects.filter(pk=user_id).exists()
        _assert_chains_hold()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="SQLite takes no chain locks")
@pytest.mark.django_db(transaction=True)
def test_opposite_write_orders_do_not_deadlock(make_user, monkeypatch):
    """0b NV-2: exporting a collection writes folders then items, deleting a folder writes items then the folder."""
    from recordings.models import Recording

    recording_ct = ContentType.objects.get_for_model(Recording, for_concrete_model=False)
    exporter, deleter = make_user(username="exporter"), make_user(username="deleter")
    root = Collection.objects.create(author=exporter, name="Study")
    sub = Collection.objects.create(author=exporter, name="Visit", parent=root)
    first = baker.make(Recording, author=exporter, status="ready", deleted_at=None, content_hash="a" * 64)
    CollectionItem.objects.create(collection=sub, content_type=recording_ct, object_id=str(first.pk))
    dataset = Dataset.objects.create(author=deleter, name="other")
    AccessRight.objects.create(
        content_type=ContentType.objects.get_for_model(Dataset),
        object_id=str(dataset.pk),
        access_giver=deleter,
        access_target=deleter,
        can_read=True,
        can_write=True,
    )
    folder = DatasetFolder.objects.create(dataset=dataset, name="Top")
    second = baker.make(Recording, author=deleter, status="ready", deleted_at=None, content_hash="b" * 64)
    DatasetItem.objects.create(dataset=dataset, content_type=recording_ct, object_id=str(second.pk), folder=folder)

    # Each request stops where the other has to be for the cycle to close, and goes on after a moment if it never gets
    # there, which is what happens when both take their locks in one order.
    folder_lock, item_lock = (ContentType.objects.get_for_model(model).pk for model in (DatasetFolder, DatasetItem))
    held = {("export", folder_lock): threading.Event(), ("delete", item_lock): threading.Event()}
    awaited = {"export": held["delete", item_lock], "delete": held["export", folder_lock]}
    acquire = audit.acquire_chain_lock

    def staged(content_type_id):
        name = threading.current_thread().name
        if name in awaited and content_type_id == item_lock:
            awaited[name].wait(2)
        acquire(content_type_id)
        if (name, content_type_id) in held:
            held[name, content_type_id].set()

    monkeypatch.setattr(audit, "acquire_chain_lock", staged)
    results = {}

    def run(user, call):
        client = Client(raise_request_exception=False)
        client.force_login(user)
        try:
            results[threading.current_thread().name] = call(client).status_code
        finally:
            connection.close()

    export = f"/api/v1/library/collections/{root.pk}/export/"
    delete = f"/api/v1/library/datasets/{dataset.pk}/folders/{folder.pk}/"
    threads = [
        threading.Thread(target=run, name="export", args=(exporter, lambda client: post_json(client, export, {}))),
        threading.Thread(target=run, name="delete", args=(deleter, lambda client: client.delete(delete))),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert results == {"export": 201, "delete": 200}
    _assert_chains_hold()
