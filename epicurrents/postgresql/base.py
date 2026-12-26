"""Django's PostgreSQL backend with one addition: work a transaction leaves for the moment before it commits.

Django runs ``on_commit`` functions after the commit, which is too late for a write that must commit with the rest. The
audit chain needs such a write: each of its rows takes a lock that lasts until the transaction ends, and taken along the
way those locks deadlock two requests that write the same two models in opposite order. activity/README.md
describes it under *Write-path serialisation*. Named by ``DATABASES["default"]["ENGINE"]``.
"""

from collections.abc import Callable

from django.db.backends.postgresql import base


class BeforeCommitMixin:
    """What the backend adds, apart from the database it is added to so that the tests can run it on SQLite."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._before_commit: list[tuple[set, Callable, object]] = []
        self._ran_in_savepoints: list[tuple[set, tuple]] = []

    def before_commit(self, run: Callable[[list], None], item) -> None:
        """Have *run* called with *item* before the open transaction commits, unless its savepoint is rolled back.

        Items given for the same *run* reach it in one list, in the order they were given. An exception from *run*
        rolls the transaction back and is raised from the outermost ``atomic()`` block. An item given while *run* is
        writing is refused in the same way, since nothing would run it: work that follows from such a write belongs in
        ``transaction.on_commit``.
        """
        self._before_commit.append((set(self.savepoint_ids), run, item))

    def run_before_commit(self) -> None:
        """Run what is waiting now. The caller must be inside the transaction it belongs to."""
        waiting, self._before_commit = self._before_commit, []
        if self.savepoint_ids:
            self._ran_in_savepoints += [(set(self.savepoint_ids), entry) for entry in waiting]
        grouped: dict[Callable, list] = {}
        for _savepoints, run, item in waiting:
            grouped.setdefault(run, []).append(item)
        for run, items in grouped.items():
            run(items)

    def connect(self):
        # A connection lost inside a transaction took the transaction with it.
        self._forget()
        super().connect()

    def _commit(self):
        if self.connection is not None:
            try:
                self.run_before_commit()
                if self._before_commit:
                    # A second round would take its locks after the first round's, and could deadlock. See before_commit.
                    raise RuntimeError(
                        "A tracked change was made while the transaction's audit rows were being written, and would have "
                        "no audit row. Make it in transaction.on_commit instead."
                    )
            except BaseException:
                # atomic() rolls back on a DatabaseError only, and would leave the transaction open on anything else.
                self.rollback()
                raise
        self._forget()
        return super()._commit()

    def _rollback(self):
        self._forget()
        return super()._rollback()

    def _forget(self):
        self._before_commit = []
        self._ran_in_savepoints = []

    def _savepoint_rollback(self, sid):
        # What ran inside this savepoint is undone with it, and waits again if it was given before the savepoint.
        undone = [entry for ran_in, entry in self._ran_in_savepoints if sid in ran_in]
        self._ran_in_savepoints = [(ran_in, entry) for ran_in, entry in self._ran_in_savepoints if sid not in ran_in]
        self._before_commit = [entry for entry in undone + self._before_commit if sid not in entry[0]]
        return super()._savepoint_rollback(sid)


class DatabaseWrapper(BeforeCommitMixin, base.DatabaseWrapper):
    """Django's PostgreSQL connection with ``before_commit``."""
