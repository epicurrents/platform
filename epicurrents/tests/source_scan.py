"""What a test that reads the repository's own source leaves out."""

from pathlib import Path

CONVERTERS = Path(__file__).resolve().parents[2] / "recordings" / "converters"


def in_converter_checkout(path: Path) -> bool:
    """Whether *path* belongs to a converter cloned under ``recordings/converters/``.

    Such a checkout is another repository's code, which git ignores here. The packager's tests also make and
    remove one while other tests run, so a scan that opens its files fails at random.
    """
    return path.is_relative_to(CONVERTERS) and len(path.relative_to(CONVERTERS).parts) > 1
