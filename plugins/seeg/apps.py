"""PluginConfig for the *seeg* plugin."""

from epicurrents.plugins import PluginConfig


class SeegConfig(PluginConfig):
    # Required on every concrete plugin config; without it Django's auto-detection instantiates the bare AppConfig
    # and ready() never runs. See epicurrents/plugins.py.
    default = True
    name = "plugins.seeg"
    label = "seeg"
    verbose_name = "Stereo-EEG"
    requires_platform = ">=0.3,<0.4"
    requires: list[str] = ["recordings"]

    def ready(self):
        """Register the contact pattern, read by the de-identification pass in a recording declared ``seeg``."""
        from plugins.seeg.contacts import CONTACT_PATTERN
        from recordings.processors.channel_patterns import register_channel_patterns

        register_channel_patterns({CONTACT_PATTERN: "seeg"})
