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


# The look-back over PRs 38 and 39 found the table holding these as correct: the by-hash and code routes asked whether
# the target was in the trash or not at all, where the listings leave out every target hidden from the caller.
_EVENT = "/annotations/api/v1/events/<object_hash> [grantee's]"
_CODE = "/annotations/api/v1/codes/<code_id>"

KNOWN_DEFECTS: tuple[Defect, ...] = (
    Defect("lb-3a", "look-back 3", "failed", "PATCH", _EVENT, ("wr",), "200 +db,rhash", "404"),
    Defect("lb-3a", "look-back 3", "failed", "DELETE", _EVENT, ("wr",), "200 +db", "404"),
    Defect("lb-3b", "look-back 3", "trashed", "PATCH", _CODE, ("auth", "su"), "200 +db", "404"),
    Defect("lb-3b", "look-back 3", "trashed", "DELETE", _CODE, ("auth", "su"), "200 +db", "404"),
)
