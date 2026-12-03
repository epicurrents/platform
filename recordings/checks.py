"""Django system checks for what ingest reads from settings: event translation, channel rules, registered names
and the converter registry.

A translation table is data a deployment points at from settings, and every way of getting it wrong is quiet at
runtime: a file that is missing or malformed is skipped with a log line, and a rule whose code no vocabulary has
never matches, so its events become placeholders and the log says nothing. Both look exactly like a vendor string
the table does not cover. So the tables are read at ``manage.py check``, which Django runs before ``runserver``
and ``migrate``, and a malformed one or a literal code outside the pinned vocabularies stops the deployment. A
channel rule table is the same hazard: one that cannot be used leaves its channels as ``MISC_<n>``, which reads as
labels nobody wrote a rule for.

The converter registry is checked for the same reason. Two keys that spell one extension leave only the later
converter registered, and a malformed command spec fails the first upload of its format and nothing before it.
"""

from django.core.checks import Error, Tags, register

from recordings.event_translation import EventTranslationError, load_tables
from recordings.processors.channel_labels import (
    ChannelRuleError,
    channel_map_paths,
    get_channel_map,
    load_site_rules,
    site_rule_paths,
)


@register(Tags.compatibility)
def check_event_translation_tables(app_configs, **kwargs):
    """Every configured translation table parses, and every literal code in it names a term."""
    from annotations.core_vocabularies import find_acquisition_term

    try:
        tables = load_tables()
    except EventTranslationError as error:
        return [
            Error(
                f"RECORDING_EVENT_TRANSLATIONS names a table that cannot be used: {error}",
                hint="The format is documented on recordings.event_translation.load_table.",
                id="recordings.E001",
            )
        ]
    issues = []
    for table in tables:
        unknown = sorted({code for code in table.literal_codes if find_acquisition_term(code) is None})
        if unknown:
            issues.append(
                Error(
                    f"Translation table {table.path} names codes no pinned vocabulary has: {unknown}",
                    hint="A code is a term of annotations/vocabulary/*.json in an acquisition-scoped category.",
                    id="recordings.E002",
                )
            )
    return issues


@register(Tags.compatibility)
def check_channel_rule_tables(app_configs, **kwargs):
    """Every configured site channel table parses, and every name in it is one the platform ships."""
    try:
        load_site_rules(site_rule_paths())
    except ChannelRuleError as error:
        return [
            Error(
                f"RECORDING_CHANNEL_RULES names a table that cannot be used: {error}",
                hint="The format is documented on recordings.processors.channel_labels.parse_channel_rules.",
                id="recordings.E003",
            )
        ]
    return []


@register(Tags.compatibility)
def check_channel_maps(app_configs, **kwargs):
    """Every configured channel map parses, and every name in it is one the platform ships."""
    errors = []
    for key in channel_map_paths():
        try:
            get_channel_map(key)
        except ChannelRuleError as error:
            errors.append(
                Error(
                    f"RECORDING_CHANNEL_MAPS names a map that cannot be used: {error}",
                    hint="The format is documented on recordings.processors.channel_labels.parse_channel_map.",
                    id="recordings.E004",
                )
            )
    return errors


@register(Tags.compatibility)
def check_registered_channel_names(app_configs, **kwargs):
    """No site table spells a channel as a registered name it does not map to: the registered name wins first."""
    from recordings.processors.channel_labels import _compact, registered_channel_names

    try:
        rules = load_site_rules(site_rule_paths())
    except ChannelRuleError:
        return []  # recordings.E003 reports the table.
    registered = {_compact(name): name for name in registered_channel_names()}
    errors = []
    for rule in rules:
        shadowed = sorted(
            registered[key] for key in rule.labels & registered.keys() if registered[key] != rule.canonical
        )
        if shadowed:
            errors.append(
                Error(
                    f"A RECORDING_CHANNEL_RULES rule for {rule.canonical!r} lists the registered channel names "
                    f"{shadowed}, which resolve before any site rule is read, so the rule never names them.",
                    hint="Drop the spelling from the rule, or stop registering the name.",
                    id="recordings.E005",
                )
            )
    return errors


@register(Tags.compatibility)
def check_recording_converters(app_configs, **kwargs):
    """No two ``RECORDING_CONVERTERS`` keys name one extension, and every command spec is one the platform can run."""
    from collections import defaultdict

    from django.conf import settings

    from recordings.converters.command import CommandConverterError, build
    from recordings.pipelines import normalise_extension

    configured = getattr(settings, "RECORDING_CONVERTERS", {})
    errors = []
    spellings = defaultdict(list)
    for key in configured:
        spellings[normalise_extension(key)].append(key)
    for extension, keys in sorted(spellings.items()):
        if len(keys) > 1:
            errors.append(
                Error(
                    f"RECORDING_CONVERTERS registers {extension} more than once, as {sorted(keys)}.",
                    hint="Extensions are matched without regard to case or a leading dot; keep one key.",
                    id="recordings.E006",
                )
            )
    specs = [(f"RECORDING_CONVERTERS[{key!r}]", value) for key, value in configured.items()]
    specs.append(("RECORDING_CSV_FALLBACK", getattr(settings, "RECORDING_CSV_FALLBACK", None)))
    for name, value in specs:
        if not isinstance(value, dict):
            continue
        try:
            build(value)
        except CommandConverterError as error:
            errors.append(Error(f"{name} is not a command the platform can run: {error}", id="recordings.E007"))
    return errors
