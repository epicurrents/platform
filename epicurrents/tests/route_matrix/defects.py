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


_REC = "/recordings/api/v1/<hash>"
_MEDIA_LIST = "/media/api/v1/"
_MEDIA_DETAIL = "/media/api/v1/<content_hash>"
_DS_ACCESS = "/api/v1/library/datasets/<dataset_id>/access/"

# Readers of M who are not its author or a superuser.
_M_READERS = ("rd", "raw", "grp", "dsr", "wr", "shr")


def _hidden_recording_writes() -> list[Defect]:
    """2a-03, 2b-03, 6a-02: PATCH and DELETE on a FAILED recording skip the hiding rule.

    FAILED is a 404 to everyone but the author and superusers. The write routes answer 403 to non-writers, which
    confirms the hash, and 200 to write grantees, with the row in PATCH's body.
    """
    others = ("unr", "stf", "rd", "raw", "grp", "dsr", "rcr", "shr")
    return [
        Defect("2a-03", "PR 5", "failed", "PATCH", _REC, others, "403", "404"),
        Defect("2a-03", "PR 5", "failed", "DELETE", _REC, others, "403", "404"),
        Defect("2a-03", "PR 5", "failed", "PATCH", _REC, ("wr", "wo"), "200 +db,rhash", "404"),
        Defect("2a-03", "PR 5", "failed", "DELETE", _REC, ("wr", "wo"), "200 +db", "404"),
    ]


def _attached_to_hidden_recording() -> list[Defect]:
    """2c-11 (a): the media API names a FAILED or trashed recording's hash in ``attached_to`` to readers of M."""
    out = []
    for state in ("failed", "trashed"):
        out.append(Defect("2c-11", "PR 5", state, "GET", _MEDIA_LIST, _M_READERS, "200 rhash,mhash", "200 mhash"))
        out.append(
            Defect("2c-11", "PR 5", state, "GET", _MEDIA_DETAIL, (*_M_READERS, "tok"), "200 rhash,mhash", "200 mhash")
        )
        out.append(Defect("2c-11", "PR 5", state, "PATCH", _MEDIA_DETAIL, ("wr", "wo"), "200 rhash,mhash", "200 mhash"))
    return out


def _tokens_to_writers() -> list[Defect]:
    """S-H4 (2d-02): the dataset access list serves every share token to write grantees, who may not share."""
    return [
        Defect("2d-02", "PR 4", state, "GET", _DS_ACCESS, ("wr", "wo"), "200 tok_d", "200")
        for state in ("ready", "failed", "trashed", "gated", "media_trashed", "lapsed")
    ]


_COLL_ITEMS = "/api/v1/library/collections/<collection_id>/items/"
_COLL_MOVE = "/api/v1/library/collections/<collection_id>/items/<item_id>/move"
_DS_ITEMS = "/api/v1/library/datasets/<dataset_id>/items/"
_DS_MOVE = "/api/v1/library/datasets/<dataset_id>/items/<item_id>/move"
_DS_BROWSE = "/api/v1/library/datasets/<dataset_id>/browse/"
_TAG_ITEMS = "/api/v1/library/tags/<tag_id>/items/"
_OWNERS = ("auth", "su")


def _hidden_recording_in_library() -> list[Defect]:
    """Found by the matrix's re-review (rm-01 to rm-05): the library and annotation routes apply the hiding rule unevenly.

    A FAILED recording is a 404 to everyone but its author and superusers, and visible to those two; a trashed one is
    out of every listing. The library listings drop a FAILED member for its author and superusers too, and the item
    move then indexes the empty result (``_enrich_collection_items([item], user)[0]``), a 500. Adding a FAILED
    recording to a dataset answers a write grantee 422, which confirms that it exists. A superuser's tag listing keeps
    a trashed member. A grantee's own annotation on a FAILED recording names the recording in ``/mine``, where the
    export drops it (on a trashed one ``/mine`` leaves it out).
    """
    out = [
        Defect("rm-01", "PR 5", "failed", "POST", _DS_ITEMS, ("wr", "wo"), "422", "404"),
        Defect("rm-02", "PR 5", "failed", "GET", _COLL_ITEMS, _OWNERS, "200", "200 rhash,orig"),
        Defect("rm-02", "PR 5", "failed", "GET", _DS_ITEMS, _OWNERS, "200 mhash", "200 rhash,mhash,orig"),
        Defect("rm-02", "PR 5", "failed", "GET", _DS_BROWSE, _OWNERS, "200", "200 rhash,tag"),
        Defect("rm-02", "PR 5", "failed", "GET", _TAG_ITEMS, _OWNERS, "200", "200 rhash"),
        Defect("rm-03", "PR 5", "failed", "POST", _COLL_MOVE, _OWNERS, "EXC:IndexError", "200 rhash,orig"),
        Defect("rm-03", "PR 5", "failed", "POST", _DS_MOVE, _OWNERS, "EXC:IndexError +db", "200 +db,rhash,orig"),
        Defect("rm-03", "PR 5", "failed", "POST", _DS_MOVE, ("wr", "wo"), "EXC:IndexError +db", "404"),
        Defect("rm-03", "PR 5", "trashed", "POST", _COLL_MOVE, _OWNERS, "EXC:IndexError", "404"),
        Defect("rm-03", "PR 5", "trashed", "POST", _DS_MOVE, ("wr", "wo", *_OWNERS), "EXC:IndexError +db", "404"),
        Defect("rm-04", "PR 5", "trashed", "GET", _TAG_ITEMS, ("su",), "200 rhash", "200"),
    ]
    out += [
        Defect("rm-05", "PR 5", state, "GET", "/annotations/api/v1/events/mine", ("wr",), "200 rhash,g_evname", "200")
        for state in ("failed",)
    ]
    return out


KNOWN_DEFECTS: tuple[Defect, ...] = (
    *_hidden_recording_writes(),
    *_attached_to_hidden_recording(),
    *_tokens_to_writers(),
    *_hidden_recording_in_library(),
)
