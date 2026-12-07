"""PluginConfig for the *emg* plugin."""

from epicurrents.plugins import PluginConfig


class EmgConfig(PluginConfig):
    # Required on every concrete plugin config; without it Django's auto-detection instantiates the bare AppConfig.
    # See epicurrents/plugins.py.
    default = True
    name = "plugins.emg"
    label = "emg"
    verbose_name = "EMG"
    requires_platform = ">=0.3,<0.4"
    requires: list[str] = ["recordings"]
