"""Reading ``.env.example`` the way the settings sync test does, for the platform's file and a project's own.

The comment that belongs to a key is the run of comment lines directly above
the first line that sets it, commented out or not, back to the nearest blank
line, bare ``#`` line or other key line. Its lines are joined with single
spaces, so the file may wrap a description where it likes. A project or plugin
that ships a ``configurable-settings.json`` calls :func:`unsynced_settings`
with its own two files from a test of its own.
"""

import re
from pathlib import Path

from maintenance import configuration

_KEY_LINE = re.compile(r"^(?:# ?)?([A-Z][A-Z0-9_]*)=")


def parse_env_example(text: str) -> dict[str, str]:
    """Every key the file sets or shows commented out, mapped to the comment paragraph above its first line."""
    lines = text.splitlines()
    found: dict[str, str] = {}
    for index, line in enumerate(lines):
        match = _KEY_LINE.match(line)
        if match is None or match.group(1) in found:
            continue
        paragraph: list[str] = []
        for above in reversed(lines[:index]):
            if not above.startswith("#") or above.strip() == "#" or _KEY_LINE.match(above):
                break
            paragraph.append(above[1:].strip())
        found[match.group(1)] = " ".join(reversed(paragraph))
    return found


def unsynced_settings(settings_file: Path, env_example: Path) -> list[str]:
    """What keeps a settings file and an ``.env.example`` from saying the same thing, one sentence per fault."""
    documented = parse_env_example(env_example.read_text(encoding="utf-8"))
    faults = []
    for setting in configuration.load_settings([settings_file]):
        if setting.key not in documented:
            faults.append(f"{setting.key} is configurable but {env_example.name} does not show it")
        elif documented[setting.key] != setting.description:
            faults.append(
                f"{setting.key}: the comment above it in {env_example.name} is not its description.\n"
                f"  file:     {documented[setting.key]}\n  registry: {setting.description}"
            )
    return faults
