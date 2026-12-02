"""Test settings for the acc plugin.

Extends the platform test settings and adds plugins.acc to INSTALLED_APPS. Run the suite with:

    DJANGO_SETTINGS_MODULE=plugins.acc.settings_test pytest plugins/acc/tests/
"""

from epicurrents.settings.test_platform import *

INSTALLED_APPS = INSTALLED_APPS + ["plugins.acc"]
# What the plugin loader merges in from the plugin's settings on a deployment.
RECORDING_CHANNEL_RULES = RECORDING_CHANNEL_RULES + ["plugins/acc/channel_rules.json"]
