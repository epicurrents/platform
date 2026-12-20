"""Cells of the route matrix that are wrong today, each with the finding that names it and the answer it should give.

The expected tables hold the correct answer for these cells. While a defect stands, the contract test accepts the
cell's ``today`` value instead and counts it as an expected failure; once the cell gives the ``correct`` answer the test
fails until the entry is removed, so a fix cannot land without retiring its entry, and an entry cannot outlive its fix.

Only cells whose correct answer a review finding establishes, under the owner's rulings from the December 2026 security
review, are listed. A cell that a later fix changes without an entry here shows up as a diff of the expected tables,
which the fix's reviewer reads.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Defect:
    """One known-wrong group of cells: same state, route and values, one or more callers."""

    finding: str
    fixed_by: str
    state: str
    method: str
    route: str
    callers: tuple[str, ...]
    today: str
    correct: str


# Every defect the matrix was written with is fixed: PR 4 retired the token entries (2d-02) and PR 5 the hidden
# recording entries (2a-03, 2c-11, rm-01 to rm-05). A new entry follows the shape of ``Defect``.
KNOWN_DEFECTS: tuple[Defect, ...] = ()
