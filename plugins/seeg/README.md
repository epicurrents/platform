# seeg

Registers the stereo-EEG contact pattern, so a recording declared `seeg` keeps its contact names through de-identification instead of losing them to `MISC_<n>`. The pass, the declaration and the order by shaft and contact are core ([recordings/README.md → Registered channel names](../../recordings/README.md#registered-channel-names)); the plugin is the deployment's decision to use them. It is phase 1 of linking a recording's contacts to the segmentation in its attached imaging ([seeg-contact-linking-plan.md](../../docs/engineering-notes/seeg-contact-linking-plan.md)).

The plugin has no models, settings, endpoints or frontend half, so it adds nothing to the erasure or subject-export registries. Enable it with `scripts/enable_plugin.sh seeg`, which lists it in `VITE_PLUGINS` as well, and declare each stereo-EEG recording `seeg` on upload or with `import_recordings --modality seeg`. The upload form offers the modality only in a frontend built with `seeg` in `VITE_PLUGINS`, and without the plugin the upload endpoint and the import refuse it. A recording cannot be declared afterwards, and one ingested without the plugin has already lost its names. A stored recording opens in the viewer only in an edition carrying the private `seeg-module`, since the platform names the importer after the declared modality (`seeg/edf-file`); the public full edition carries none.

## The pattern

`CONTACT_PATTERN` in [contacts.py](contacts.py) admits a shaft name and a contact number: a capital letter, up to seven more letters of either case, then 1 to 99 with no leading zero (`LA1`, `RHc12`, `LINM3`). Ten characters are the most it admits, which leaves room for `_orig` in the 16-byte label field. A derivation of two contacts (`LA1-LA2`) and a contact against a reference (`EEG LA1-Ref`, stored as `LA1`) are read by core.

In a declared recording the pattern decides before the shipped vocabulary does, so it leaves out the numbered channels a stereo-EEG file records beside its contacts: `ECG`, `EKG`, `EMG` and `EOG` leads, `DC` and `AUX` inputs and `SpO2`, in any case. An auxiliary channel named otherwise with a number after its letters (`Chin1`, `Pleth2`) is read as a contact. A recording with scalp electrodes as well as contacts is out of scope: under the declaration `C3` is shaft `C` contact 3.

Not admitted, and stored as `MISC_<n>`:

| Form | Example | Why |
|---|---|---|
| Prime notation for a left-hemisphere shaft | `A'1` | A stored name holds letters, digits and `_` only. Kept out by decision; admitting it needs a stored spelling for the prime, a pass change ([plan → Decided limitations](../../docs/engineering-notes/seeg-contact-linking-plan.md#decided-limitations)) |
| Zero-padded number | `LA01` | One spelling per contact |
| Lower-case first letter | `la1` | The pattern decides the case a name is stored in |
| Shaft of nine letters or more | `ABCDEFGHI1` | Too long for the label field with `_orig` at two-digit contacts |
| Contact 100 or more | `LA100` | No shaft carries that many contacts, so the number is not a contact's |

## Privacy

A contact name encodes the implant plan: the targeted structures, their side and so the clinical hypothesis about the subject's seizure onset. Enabling the plugin is the deployment accepting that those names travel in every stored, served and federated file of a declared recording. The READY audit row seals the pattern as `project_channel_patterns`, and `deidentification_report` flags a declared recording sealed under another, since a pattern changed after ingest renames its contacts on every later read. The assessment is in [docs/anonymisation-compliance.md](../../docs/anonymisation-compliance.md); the classification is unchanged, pseudonymised special-category personal data.

## Tests

```
DJANGO_SETTINGS_MODULE=plugins.seeg.settings_test pytest plugins/seeg/tests/
```
