"""PluginConfig for the *acc* plugin."""

from epicurrents.plugins import PluginConfig


class AccConfig(PluginConfig):
    # Required on every concrete plugin config; without it Django's auto-detection instantiates the bare AppConfig
    # and ready() never runs. See epicurrents/plugins.py.
    default = True
    name = "plugins.acc"
    label = "acc"
    verbose_name = "Accelerometry"
    requires_platform = ">=0.2,<0.3"
    requires: list[str] = ["recordings"]

    def ready(self):
        """Register the axis names, which the de-identification pass then stores in any recording."""
        from plugins.acc.axes import AXIS_NAMES
        from recordings.processors.channel_labels import register_channel_names

        register_channel_names(AXIS_NAMES)
