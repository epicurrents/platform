"""The accelerometer axis names the plugin registers, and the spellings it reads them from.

An axis is stored as ``<site>_<axis>`` (``wrist_x``), with a side before a limb site in the platform's laterality
letters: ``d_`` for the right (dexter) and ``s_`` for the left (sinister), as in ``s_wrist_x``. The viewer's
accelerometry module groups the axes of one site into a sensor by these names. The sites are a closed list of places
a sensor is worn, so a stored name says where the sensor was and nothing about who wore it or where they were
recorded, which a free-form group name could. A limb site stands with a side or alone, since a single device is
usually exported without one.

Core matches a registered name in any case and with or without its separators. Other spellings a file may carry,
``leftwrist_x`` or ``upperarm_y``, are read through the table in ``channel_rules.json``, which this module
generates the content of (:func:`spelling_rules`) and a test holds the file to.
"""

#: Limb sites, each stored alone and with a side, and the longer spellings read as each.
LIMB_SITES: dict[str, tuple[str, ...]] = {
    "ankle": (),
    "thigh": (),
    "uparm": ("upperarm",),
    "wrist": (),
}

#: Sites on the midline, stored without a side.
MIDLINE_SITES: tuple[str, ...] = ("chest", "head", "waist")

#: The stored side prefixes, and the words a file may spell each with.
SIDES: dict[str, tuple[str, ...]] = {"d_": ("right",), "s_": ("left",)}

AXES: tuple[str, ...] = ("x", "y", "z")

#: Every stored site, sided ones included.
SITES: tuple[str, ...] = tuple(
    sorted([*MIDLINE_SITES, *LIMB_SITES, *(f"{side}{site}" for side in SIDES for site in LIMB_SITES)])
)

#: Every stored axis name, each typed ``acc``.
AXIS_NAMES: dict[str, str] = {f"{site}_{axis}": "acc" for site in SITES for axis in AXES}


def spelling_rules() -> list[dict]:
    """The rules of the plugin's channel table: each stored name with the other spellings read as it."""
    rules = []
    for site, spellings in LIMB_SITES.items():
        for side, words in (("", ("",)), *SIDES.items()):
            labels = [f"{word}{spelling}" for word in words for spelling in ((site, *spellings) if word else spellings)]
            rules.extend(
                {"canonical": f"{side}{site}_{axis}", "label": [f"{label}_{axis}" for label in labels]}
                for axis in AXES
                if labels
            )
    return rules
