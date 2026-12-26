# emg

The deployment's decision to hold EMG recordings. It registers the `emg2edf` program for the extensions single-channel EMG exports arrive under, and the upload form offers the EMG modality where it is enabled. The converter contract, the `declined_status` and `modality` keys and the CSV fallback are core ([recordings/README.md → External converters](../../recordings/README.md#format-converters)); the plugin is the registration.

The plugin has no models, endpoints or frontend half, so it adds nothing to the erasure or subject-export registries. Enable it with `scripts/enable_plugin.sh emg`, which lists it in `VITE_PLUGINS` as well. The upload form offers the modality only in a frontend built with `emg` in `VITE_PLUGINS`. The upload endpoint and `import_recordings --modality emg` take the modality on any deployment, since an EMG recording in EDF needs nothing the plugin registers.

## The converter

[settings.py](settings.py) registers the spec in [converter.py](converter.py) under `RECORDING_CONVERTERS` for `.txt` and `.wav`, and as `RECORDING_CSV_FALLBACK`:

| Format | Extension | Reaches the program |
|---|---|---|
| 16-bit PCM WAV | `.wav` | Directly |
| Synergy text export, KeyPoint curve | `.txt` | Directly |
| Sierra CSV | `.csv` | Through the CSV converter, which hands on a file no built-in format reads |

The program is `converter-emg2edf`, installed separately by one of the routes in [recordings/README.md → External converters](../../recordings/README.md#format-converters); the platform never imports it. Enabled without the program, the plugin still offers the modality for EDF uploads, and the three formats are neither listed by `GET /recordings/api/v1/upload-extensions` nor collected by a bulk import, until the program is installed.

A WAV states no calibration and a KeyPoint curve no rate; the program reads them at ±50,000 µV full scale and 24 kHz. A deployment whose exports differ assigns `RECORDING_CONVERTERS` entries of its own in its project settings, with `--full-scale-uv` or `--rate` in the command.

**What a file can make it do.** Any signed-in account that may upload reaches the program with a file of its own making. It runs without the worker's environment, for at most five minutes, with 2 GiB of address space and no file over 1 GiB (the [spec](converter.py)), but as the worker's user, with the volumes the worker mounts. Install only a program you would run there.

## Narrowing the list

Plugin and project settings merge into `RECORDING_CONVERTERS` key by key, so the registration stands beside any other plugin's. A project that wants the plugin without one of its formats maps the extension to `None`, spelled as the plugin spells it since `manage.py check` refuses two spellings of one extension, and clears the fallback the same way:

```python
RECORDING_CONVERTERS = {".wav": None}
RECORDING_CSV_FALLBACK = None
```

## Tests

```
DJANGO_SETTINGS_MODULE=plugins.emg.settings_test pytest plugins/emg/tests/
```

[tests/test_converter.py](tests/test_converter.py) runs the program against the ingest pipeline and is skipped where `emg2edf` is not installed.
