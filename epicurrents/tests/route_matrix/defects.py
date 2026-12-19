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
_ON_MEDIA = "/annotations/api/v1/{kind}/ [target M]"

# Readers of M who are not its author or a superuser.
_M_READERS = ("rd", "raw", "grp", "dsr", "wr", "shr")


def _attachment_text() -> list[Defect]:
    """S-H1 (0a-01, 2c-01): a de-identified reader of R reads the text of annotations on M, which hangs off R.

    ``rcr`` holds a de-identifying row on R only and reaches M through the attachment extension, which drops the
    parent's terms. ``rd`` and the others hold a de-identifying row on M as well and see no text, so the two paths
    disagree. In ``media_trashed`` the cells are 2c-04's instead.
    """
    out = []
    for state in ("ready", "ds_trashed"):
        for kind, needle in (("events", "m_evname"), ("labels", "m_lbname"), ("annotations", "m_antext")):
            out.append(
                Defect(
                    finding="0a-01",
                    fixed_by="PR 1",
                    state=state,
                    method="GET",
                    route=_ON_MEDIA.format(kind=kind),
                    callers=("rcr",),
                    today=f"200 mhash,{needle}",
                    correct="200 mhash",
                )
            )
    return out


def _trashed_media_target() -> list[Defect]:
    """2c-04: a trashed media file is 404 on the media API but stays an annotation target for every reader.

    A trashed recording answers 404 on the annotation routes to everyone, its author and superusers included; a
    trashed attachment takes the same answer.
    """
    out = []
    for kind in ("annotations", "events", "labels", "interruptions"):
        route = _ON_MEDIA.format(kind=kind)
        listed = {"events": "m_evname", "labels": "m_lbname", "annotations": "m_antext"}.get(kind)
        get_body = "200" if kind == "interruptions" else "200 mhash"
        raw_get = f"200 mhash,{listed}" if listed else get_body
        out.append(
            Defect("2c-04", "PR 1", "media_trashed", "GET", route, ("rd", "grp", "dsr", "wr", "shr"), get_body, "404")
        )
        out.append(Defect("2c-04", "PR 1", "media_trashed", "GET", route, ("raw", "rcr", "auth", "su"), raw_get, "404"))
        out.append(
            Defect(
                "2c-04", "PR 1", "media_trashed", "POST", route, (*_M_READERS, "rcr", "auth", "su"), "200 mhash", "404"
            )
        )
    return out


def _hidden_recording_writes() -> list[Defect]:
    """2a-03, 2b-03, 6a-02: PATCH and DELETE on a FAILED recording skip the hiding rule.

    FAILED is a 404 to everyone but the author and superusers. The write routes answer 403 to non-writers, which
    confirms the hash, and 200 to write grantees, with the row in PATCH's body.
    """
    others = ("unr", "stf", "rd", "raw", "grp", "dsr", "rcr", "shr")
    return [
        Defect("2a-03", "PR 5", "failed", "PATCH", _REC, others, "403", "404"),
        Defect("2a-03", "PR 5", "failed", "DELETE", _REC, others, "403", "404"),
        Defect("2a-03", "PR 5", "failed", "PATCH", _REC, ("wr", "wo"), "200 rhash", "404"),
        Defect("2a-03", "PR 5", "failed", "DELETE", _REC, ("wr", "wo"), "200", "404"),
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
        Defect("2d-02", "PR 4", state, "GET", _DS_ACCESS, ("wr", "wo"), "200 tok", "200")
        for state in ("ready", "failed", "trashed", "gated", "media_trashed")
    ]


KNOWN_DEFECTS: tuple[Defect, ...] = (
    *_attachment_text(),
    *_trashed_media_target(),
    *_hidden_recording_writes(),
    *_attached_to_hidden_recording(),
    *_tokens_to_writers(),
)
