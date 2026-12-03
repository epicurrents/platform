# acc

Registers accelerometer axis names, so the channels of a worn sensor keep their names through de-identification instead of losing them to `MISC_<n>`. The registration, the `acc` type and the rule that one axis is stored once are core ([recordings/README.md → Registered channel names](../../recordings/README.md#registered-channel-names)); the plugin is the deployment's decision to hold such recordings, and its list of sites.

The plugin has no models, settings, endpoints or frontend half, so it adds nothing to the erasure or subject-export registries. Enable it with `scripts/enable_plugin.sh acc`, which lists it in `VITE_PLUGINS` as well. The upload form offers the Accelerometry modality only in a frontend built with `acc` in `VITE_PLUGINS`, and without the plugin the upload endpoint and `import_recordings --modality acc` refuse it. An axis is stored in any recording it appears in, whatever the modality, so a sleep study with a wrist sensor keeps its axes, and a recording uploaded under the wrong modality is corrected with `PATCH`. A recording ingested before the plugin was enabled has already lost its names and is uploaded again.

## In the viewer

A recording declared `acc` is listed in the viewer under the `acc/edf-file` importer, which the builder's full edition registers along with the accelerometry module. That module groups the stored axes into one sensor per site and side and draws them in m/s². An edition without the module cannot list the recording: the dataset leaves it out and the browser console names the missing importer. The plugin does not depend on the edition, so a deployment can hold accelerometry before its viewer opens it.

## The names

`AXIS_NAMES` in [axes.py](axes.py) is every `<site>_<axis>` over the sites below and the axes `x`, `y` and `z`, stored in lower case: the form the viewer's accelerometry module groups into one sensor. A side is written before a limb site in the platform's laterality letters, `d_` for the right and `s_` for the left.

| Sites | |
|---|---|
| Limb, with a side or alone | `wrist`, `ankle`, `thigh`, `upperarm`, each also as `d_…` and `s_…` |
| Trunk and head | `chest`, `waist`, `head` |

A label is matched in any case and with or without its separators, so `S_Wrist_X` and `swristx` are stored as `s_wrist_x`. The longer spellings an export may carry are read through [channel_rules.json](channel_rules.json), which [settings.py](settings.py) adds to `RECORDING_CHANNEL_RULES`: `left` and `right` before a limb site, and `uparm` for the upper arm, so `leftwrist_x` is stored as `s_wrist_x` and `rightuparm_y` as `d_upperarm_y`. The table is generated from [axes.py](axes.py) and a test holds the two together. Anything else is read by the rest of the vocabulary: a site outside the list (`leftfinger_x`), a fourth axis or a magnitude. A second channel resolving to an axis already stored becomes `MISC_<n>`. The built-in CSV converter carries a file's column names through as labels, so a file exported with these spellings arrives with them.

A site or a spelling is added in [axes.py](axes.py), and the table regenerated from `spelling_rules()`. The names are deployment data sealed in each recording's record, so the list changes without a `DEIDENTIFICATION_VERSION` bump, and `deidentification_report` flags each recording sealed under a different list or table.

## Privacy

The list is closed because a group name is free text and a body site is not: a stored name says where a sensor was worn and nothing about who wore it or where they were recorded. Enabling the plugin is the deployment accepting that these names travel in every stored, served and federated file that carries them. The assessment is in [docs/anonymisation-compliance.md](../../docs/anonymisation-compliance.md); the classification is unchanged, pseudonymised special-category personal data.

## Tests

```
DJANGO_SETTINGS_MODULE=plugins.acc.settings_test pytest plugins/acc/tests/
```
