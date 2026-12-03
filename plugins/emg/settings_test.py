"""Test settings for the emg plugin.

Extends the platform test settings and adds plugins.emg to INSTALLED_APPS. Run the suite with:

    DJANGO_SETTINGS_MODULE=plugins.emg.settings_test pytest plugins/emg/tests/
"""

from epicurrents.settings.test_platform import *
from plugins.emg.converter import EMG2EDF

INSTALLED_APPS = INSTALLED_APPS + ["plugins.emg"]
# What the plugin loader merges in from the plugin's settings on a deployment.
RECORDING_CONVERTERS = {".txt": EMG2EDF, ".wav": EMG2EDF}
RECORDING_CSV_FALLBACK = EMG2EDF
