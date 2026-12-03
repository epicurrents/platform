"""Electrode contact and sensor positions of a study, read from a 3D Slicer markups file.

A study's ``contact_positions`` place the contacts or sensors a recording names in the study's patient coordinates,
so the framed viewer can mark a contact, not only the shaft a segmentation draws. Each is a mapping:

- ``name``: the channel's name.
- ``position``: ``[x, y, z]`` in millimetres in the DICOM patient coordinate system (LPS), which is the one Cornerstone
  works in. It is where the contact or sensor is: in tissue for a depth contact, on the scalp for a scalp electrode,
  above it for a MEG coil.
- ``orientation`` (optional): a unit vector in the same coordinates, pointing away from the head, the outward normal
  of a surface contact or a MEG coil.
- ``radius`` (optional): the radius its marker is drawn with, in millimetres.
- ``type`` (optional): one of ``TYPES``.

A position in another frame, a digitiser's head coordinates or a MEG device's, is brought into the study's by whoever
prepares the file; nothing here can tell one frame from another.

The positions are read from a markups file (``.mrk.json``) 3D Slicer saves for a point list placed on the study's
images, one point per contact named as the recording names its channel. The reader places positions only: Slicer gives
every point an orientation whether or not anyone set one, so a file's orientations say nothing and are not read, and a
type and radius for the whole file are given beside it. Such a file declares the coordinate system it was written in,
and a point written in RAS has its first two coordinates negated; a file that declares none is refused,
because the same numbers read in the other system place every contact on the mirrored side with nothing to show for
it. Nothing else of the file is kept: descriptions, orientations, measurements and display settings are dropped, and a
point's label must look like a channel label rather than free text. Every problem refuses the whole file; a file is
never repaired into a partial set.
"""

import math
import re

#: The most points one file may place.
MAX_CONTACTS = 2000
#: A coordinate further from the origin than this, in millimetres, is not a position in a head.
MAX_COORDINATE_MM = 10_000
#: A contact name: a letter, then up to fifteen letters, digits, primes, dots, hyphens or underscores, and optionally a
#: space and a number (``MEG 0111``), so that a name is a channel label and not a phrase.
CONTACT_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9'._-]{0,15}( [0-9]{1,6})?$")
#: The kinds of contact or sensor a position may be given as.
TYPES = ("seeg", "ecog", "eeg", "meg")
#: The largest marker radius, in millimetres.
MAX_RADIUS_MM = 50
#: The coordinate systems a markups file declares, and the factor each axis is read with to give LPS.
COORDINATE_SYSTEMS = {"LPS": (1, 1, 1), "RAS": (-1, -1, 1)}
#: The most problems a refusal reports.
MAX_PROBLEMS = 10


class ContactFileRefused(ValueError):
    """A markups file that cannot be read as contact positions; ``problems`` says why."""

    def __init__(self, problems: list[str]):
        self.problems = problems[:MAX_PROBLEMS]
        super().__init__("; ".join(self.problems))


def _position(value, factors) -> list[float] | None:
    """Return *value* as an LPS position in millimetres, or None when it is not three finite numbers in range."""
    if not isinstance(value, list) or len(value) != 3:
        return None
    position = []
    for coordinate, factor in zip(value, factors):
        if isinstance(coordinate, bool) or not isinstance(coordinate, (int, float)):
            return None
        if not math.isfinite(coordinate) or abs(coordinate) > MAX_COORDINATE_MM:
            return None
        position.append(round(factor * float(coordinate), 3) + 0.0)
    return position


def contact_options(type_: str | None = None, radius: float | None = None) -> dict:
    """Return the optional fields every contact of a file is given, or raise ``ContactFileRefused`` for a bad one."""
    problems, options = [], {}
    if type_:
        if type_ in TYPES:
            options["type"] = type_
        else:
            problems.append(f"The type must be one of {', '.join(TYPES)}.")
    if radius is not None:
        if math.isfinite(radius) and 0 < radius <= MAX_RADIUS_MM:
            options["radius"] = round(float(radius), 3)
        else:
            problems.append(f"The radius must be more than 0 and at most {MAX_RADIUS_MM} mm.")
    if problems:
        raise ContactFileRefused(problems)
    return options


def read_slicer_markups(document, **options) -> list[dict]:
    """Return the contact positions a 3D Slicer markups document places, or raise ``ContactFileRefused``.

    *document* is the parsed JSON of the file; *options* are ``type`` and ``radius`` for every contact, as
    ``contact_options`` returns them. Every markup in it must be a point list (``Fiducial``) in millimetres
    with a declared coordinate system; a point not placed (``positionStatus`` other than ``defined``) is skipped, and
    a file placing none is refused. Names are compared case aside, as the viewer matches them, so two points whose
    names differ only in case are a duplicate.
    """
    if not isinstance(document, dict) or not isinstance(document.get("markups"), list):
        raise ContactFileRefused(["The file is not a 3D Slicer markups file: it has no markups list."])
    problems: list[str] = []
    contacts: list[dict] = []
    seen: set[str] = set()
    for number, markup in enumerate(document["markups"], start=1):
        if not isinstance(markup, dict):
            problems.append(f"Markup {number} is not an object.")
            continue
        if markup.get("type") != "Fiducial":
            problems.append(f"Markup {number} is not a point list.")
            continue
        system = markup.get("coordinateSystem")
        if system not in COORDINATE_SYSTEMS:
            problems.append(f"Markup {number} declares no coordinate system (LPS or RAS).")
            continue
        if markup.get("coordinateUnits", "mm") != "mm":
            problems.append(f"Markup {number} is not in millimetres.")
            continue
        points = markup.get("controlPoints") or []
        if not isinstance(points, list):
            problems.append(f"Markup {number} has no list of points.")
            continue
        for index, point in enumerate(points, start=1):
            if not isinstance(point, dict):
                problems.append(f"Point {index} of markup {number} is not an object.")
                continue
            if point.get("positionStatus", "defined") != "defined":
                continue
            name = point.get("label")
            name = name.strip() if isinstance(name, str) else ""
            if not CONTACT_NAME.match(name):
                problems.append(f"Point {index} of markup {number} is not named like a channel.")
                continue
            position = _position(point.get("position"), COORDINATE_SYSTEMS[system])
            if position is None:
                problems.append(f"Point {name} has no position of three coordinates in millimetres.")
                continue
            if name.lower() in seen:
                problems.append(f"Point {name} is placed more than once.")
                continue
            seen.add(name.lower())
            contacts.append({"name": name, "position": position, **options})
    if not problems and not contacts:
        problems.append("The file places no points.")
    if len(contacts) > MAX_CONTACTS:
        problems.append(f"The file places more than {MAX_CONTACTS} points.")
    if problems:
        raise ContactFileRefused(problems)
    return contacts
