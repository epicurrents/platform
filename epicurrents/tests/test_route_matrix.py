"""Route authorisation matrix as a contract: every mounted operation × caller class × object state against a table.

:mod:`epicurrents.tests.test_access_matrix` pins five recording surfaces by hand; the recurring defect is the rule
missed on the route nobody listed there. This test walks the URL resolver instead, so a route is in the matrix on the
day it is mounted, and fails until the expected tables under ``route_matrix/expected/`` say what each caller gets from
it. The cells known to be wrong are listed in ``route_matrix/defects.py`` with the finding that names them; a fix flips
the cell, and the test then fails until the entry is removed.

Regenerate the tables after a deliberate change with ``ROUTE_MATRIX_UPDATE=1 pytest -m route_matrix`` and read the diff:
it is the change in what each caller can do. The run takes about a minute per state, so ``pytest.ini`` deselects it by
default (``-m "not route_matrix"``) and a CI job of its own runs it. See ``route_matrix/README.md``.
"""

import os
from collections import defaultdict
from pathlib import Path

import pytest

from epicurrents.tests.route_matrix.defects import KNOWN_DEFECTS, Defect
from epicurrents.tests.route_matrix.harness import UNFILLED, StateResult, parse_table, render_table, run_state
from epicurrents.tests.route_matrix.world import CALLERS, STATES, build_world

EXPECTED_DIR = Path(__file__).parent / "route_matrix" / "expected"
UPDATE = os.environ.get("ROUTE_MATRIX_UPDATE") == "1"


def _defects_by_cell(state: str) -> dict[tuple[str, str, str], Defect]:
    cells: dict[tuple[str, str, str], Defect] = {}
    for defect in KNOWN_DEFECTS:
        if defect.state != state:
            continue
        for caller in defect.callers:
            key = (defect.method, defect.route, caller)
            if key in cells:
                raise AssertionError(f"two defect entries name {state} {key}")
            cells[key] = defect
    return cells


def _compare(state: str, result: StateResult, expected: dict) -> list[str]:
    """Every way the run disagrees with the table and the defect list, as readable lines."""
    problems: list[str] = []
    defects = _defects_by_cell(state)
    used: set[tuple[str, str, str]] = set()

    for key in result.rows.keys() - expected.keys():
        problems.append(f"route not in the table (new route? regenerate and review): {key[0]} {key[1]}")
    for key in expected.keys() - result.rows.keys():
        problems.append(f"table row with no route (removed or renamed? regenerate): {key[0]} {key[1]}")

    for key in result.rows.keys() & expected.keys():
        method, route = key
        for caller in CALLERS:
            actual = result.rows[key][caller].render()
            want = expected[key][caller]
            defect = defects.get((method, route, caller))
            if defect is not None:
                used.add((method, route, caller))
                if want != defect.correct:
                    problems.append(
                        f"{method} {route} as {caller}: the table holds {want!r} but defect {defect.finding} says the "
                        f"correct answer is {defect.correct!r}"
                    )
                    continue
                if actual == defect.today:
                    continue
                if actual == want:
                    problems.append(
                        f"FIXED {defect.finding}: {method} {route} as {caller} now answers {actual!r}; "
                        f"remove the entry from route_matrix/defects.py"
                    )
                    continue
                problems.append(
                    f"{method} {route} as {caller}: got {actual!r}, the known defect {defect.finding} is "
                    f"{defect.today!r} and the correct answer {want!r}"
                )
                continue
            if actual != want:
                problems.append(f"{method} {route} as {caller}: expected {want!r}, got {actual!r}")

    for key, defect in defects.items():
        if key not in used:
            problems.append(f"defect entry {defect.finding} names a cell the run did not produce: {state} {key}")
    return problems


def _write_table(state: str, result: StateResult) -> None:
    """Rewrite the state's table from the run, with the correct answer in each cell a known defect covers."""
    defects = _defects_by_cell(state)
    rows: dict = {}
    for (method, route), cells in result.rows.items():
        rendered = {}
        for caller, cell in cells.items():
            defect = defects.get((method, route, caller))
            # A defect cell holds the correct answer whatever the run gave; the comparison reports the run.
            rendered[caller] = defect.correct if defect is not None else cell.render()
        rows[method, route] = rendered
    EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
    (EXPECTED_DIR / f"{state}.md").write_text(render_table(state, rows))


@pytest.mark.route_matrix
@pytest.mark.django_db
@pytest.mark.parametrize("state", STATES)
def test_route_matrix(state, make_user, make_superuser, tmp_path, settings):
    settings.API_THROTTLE_ENABLED = False
    world = build_world(make_user, make_superuser, tmp_path, state)
    result = run_state(world)

    unfilled = {op.view_key: op for op in result.unfilled}
    problems = [
        f"operation the world cannot address, not named in UNFILLED: {'/'.join(op.methods)} {op.path} -> "
        f"{key[0]}.{key[1]}"
        for key, op in unfilled.items()
        if key not in UNFILLED
    ]
    problems += [f"UNFILLED entry with no unfillable operation: {key}" for key in UNFILLED if key not in unfilled]
    problems += [f"a GET wrote a table other than the audit trail: {line}" for line in result.get_writes]

    if UPDATE:
        _write_table(state, result)
    table_path = EXPECTED_DIR / f"{state}.md"
    if not table_path.exists():
        problems.append(f"no expected table for {state}; run with ROUTE_MATRIX_UPDATE=1 and review it")
    else:
        problems += _compare(state, result, parse_table(table_path.read_text()))

    assert not problems, f"{len(problems)} route matrix disagreements in state {state}:\n" + "\n".join(problems)


def test_defect_entries_are_well_formed():
    """A typo in a defect entry would silently excuse nothing; the run would then report it as unused."""
    seen: defaultdict[tuple, list[str]] = defaultdict(list)
    for defect in KNOWN_DEFECTS:
        assert defect.state in STATES, defect
        assert defect.callers and set(defect.callers) <= set(CALLERS), defect
        assert defect.today != defect.correct, defect
        assert defect.finding and defect.fixed_by, defect
        for caller in defect.callers:
            seen[defect.state, defect.method, defect.route, caller].append(defect.finding)
    duplicated = {key: findings for key, findings in seen.items() if len(findings) > 1}
    assert not duplicated, duplicated


def test_expected_tables_cover_every_state():
    """A table per state and no table for a state the world no longer builds."""
    present = {path.stem for path in EXPECTED_DIR.glob("*.md")}
    assert present == set(STATES)
