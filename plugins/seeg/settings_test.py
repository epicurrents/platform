"""Test settings for the seeg plugin.

Extends the platform test settings and adds plugins.seeg to INSTALLED_APPS. Run the suite with:

    DJANGO_SETTINGS_MODULE=plugins.seeg.settings_test pytest plugins/seeg/tests/
"""

from epicurrents.settings.test_platform import *

INSTALLED_APPS = INSTALLED_APPS + ["plugins.seeg"]
