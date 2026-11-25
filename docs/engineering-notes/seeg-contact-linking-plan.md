# Stereo-EEG contacts linked to the imaging

A plan for showing a stereo-EEG recording beside its post-implant imaging and highlighting the electrode contacts an event involves while the pointer is over that event. Phase 1 is built: the pattern registration, the pass reading it under the declared modality, the ordering rule and the [seeg plugin](../../plugins/seeg/README.md) registering the pattern. Phase 2 is built in the viewer interface: the side pane. No real patient data with localised contacts is at hand: the contacts used so far are simulated, so every phase is developed and tested against simulated studies, and the first real study will be the test of the assumptions below.

## What exists

- **Recording to study.** The attachments registry ([epicurrents/attachments.py](../../epicurrents/attachments.py)) ties a DICOM study to its recording, so the EEG view can find the imaging without a link of its own.
- **Event to channels.** A `BiosignalAnnotationEvent` carries `channels`, and `resolveEventChannelIndices` in the viewer interface ([eventChannels.ts](../../frontend/viewer/interface/src/app/views/biosignal/eventChannels.ts)) resolves them against the active montage. A bipolar derivation names both of its contacts through the montage, so `LA1-LA2` highlights two.
- **Hover.** `hoverAnnotation` and `unhoverAnnotation` in [AnnotationLabels.vue](../../frontend/viewer/interface/src/app/views/biosignal/overlays/AnnotationLabels.vue) run when the pointer is over an event's label. They draw the channel highlight bands but emit nothing outside the component.
- **The frame.** [ohif-app-config.js](../../plugins/dicom/ohif-app-config.js) reaches Cornerstone through `onCornerstoneLoaded` and already posts one same-origin message to the parent, the radiology view's way back. Nothing is posted into the frame yet.
- **Pattern registration.** `register_channel_patterns` in [channel_patterns.py](../../recordings/processors/channel_patterns.py) registers contact names as a regular expression typed `seeg`, read only under that declared modality, and the READY audit row seals the patterns as `project_channel_patterns`. From de-identification version 8 the pass reads them in a recording declared `seeg`, at ingest, for a linked file and in the serving middleware, and from version 9 the stored file orders them by shaft and contact.
- **The declaration.** `seeg` is already a modality a recording can be declared through [modalities.py](../../recordings/modalities.py), on upload, by `PATCH` and with `import_recordings --modality`.
- **Contacts in the imaging.** Segmentations load in both viewers since 84e31f9. A DICOM SEG with one segment per contact, the segment label set to the contact name, is the form electrode localisation tools export, and Cornerstone can highlight a segment, dim the rest and centre a viewport on one.
- **Segment labels survive ingest.** Annex E has no action for Segment Label (0062,0005), and the value-type fallback in [plugins/dicom/deidentify.py](../../plugins/dicom/deidentify.py) keeps a long string, so the names the link matches on are stored. Segment Description (0062,0006) is free text and blanked. Checked against `_action_for` on 2026-11-25; a change to the pass that starts emptying long strings breaks the link silently, so phase 3 adds a test that pins it.

## The blocker: contact names at ingest

The channel de-identification pass knows no intracranial naming, so a stereo-EEG file loses its contact labels to `MISC_<n>` (142 of 145 in the file behind the ROADMAP entry). A stored recording then cannot say which contact is which, and nothing can be linked. Files opened in the viewer directly are not affected.

### As a plugin a deployment enables

Contact names fit the platform's existing stance on registered channel names: deployment data a deployment accepts, not pass code, so no `DEIDENTIFICATION_VERSION` bump, and sealed per recording in the READY audit row as `project_channel_names` is today. A `plugins/seeg/` app registering them from its `ready()` keeps the decision with the deployment that holds such recordings, and a `meg` plugin for MEGIN sensor names takes the same route (ROADMAP, MEG and SEEG channel names at ingest). `register_channel_names` cannot carry it as it stands, for three reasons:

1. **The names are a pattern, not a list.** Contacts are shaft letters plus a number, and the shafts are named per implant (`LA`, `RHc`, `LINM`). Enumerating them is not possible, so the plugin registers a regular expression the whole label must match, with a typed result. Built: the registration refuses a pattern that admits a name the platform writes, and a match is stored only under the registered-name refusals that do not depend on the shipped vocabulary.
2. **The names collide with scalp electrodes.** Shaft `A` contact 1 is `A1`, shaft `C` contact 3 is `C3`, shaft `F` contact 1 is `F1`. The same label is a scalp electrode in one file and a contact in another, so the decision cannot be made per label; it has to be made per recording. The shape that fits is a declared modality, as `psg` is declared for event translation: the upload or import names the recording stereo-EEG, and only then are its labels read as contacts, under a signal type of their own (`seeg`) rather than `eeg`, so nothing downstream positions them on a scalp montage. An undeclared file keeps today's behaviour. Built: the declaration reaches the pass at all three of its call sites (ingest, linked recordings and the federation middleware, which re-reads a stored file on every de-identified download), so a served contact is not renamed on the way out, and `PATCH` refuses a change to or from `seeg` for every recording, since a file cannot regain lost names and one stored with contacts would lose them on the wire.
3. **The canonical order has no place for them.** Registered names are stored after the ranked electrodes. For contacts the natural order is by shaft and then by contact number, a second ordering rule rather than an exception to the first, applied only under the declared modality so that `CHANNEL_ORDER_VERSION` does not move for any existing recording. Built: contacts are stored after the scalp electrodes, shafts alphabetically and contacts by number, through `contact_order_rank` in [channel_labels.py](../../recordings/processors/channel_labels.py). The within-group keys moved out of `compute_channel_order`, which the pass digest covers, so the move is de-identification version 9 with the labels version 8 wrote.

### Privacy

A contact name is more than a device fingerprint. Shaft names encode the implant plan, the targeted structures and their side, and so the clinical hypothesis about the subject's seizure onset. The output is pseudonymised special-category data either way, but this is a new kind of given data in the served file, so enabling the names needs a row in the assessment log of [docs/anonymisation-compliance.md](../anonymisation-compliance.md) and the `anonymisation` agent's review. The same reasoning covers the segment labels in the imaging, which carry the same names.

## The viewer side

1. **A split pane.** Built. The biosignal view shows a child resource in a side pane beside the recording, toggled from the footer, for every biosignal module, so the side-by-side NCS and ultrasound view gets the same pane. The pane frames the study's page in a frame of its own rather than in the detached window, because moving an iframe reloads it and loses its state, and one radiology frame runs at a time between the pane and the radiology view. The pane takes the radiology view's dark theme while the EEG stays light; a module can have it follow the view's theme instead. Mechanics in the interface AGENTS.md (Radiology module, The side pane).
2. **A hover event.** A new interface event carries the hovered event's contacts, resolved to electrode names through the montage. Hovering a label sends it, leaving sends a clear. Hovering over the event on a channel's trace, outside its label, comes through `useBiosignalPointer` as a second step.
3. **The frame message.** The radiology pane forwards the event into the frame as `epicurrents:radiology:highlight` with the contact names, and `epicurrents:radiology:clear`, posted to OHIF's origin only. The config's listener checks the source is the parent window and the origin its own, matches names to the segment labels of the loaded segmentation, and highlights those segments with the others dimmed. Hover only highlights; centring the 2D viewports on a contact happens on click, so moving the pointer across the trace does not move the images.
4. **The reverse direction**, a contact clicked in OHIF highlighting its channel, uses the same message channel from the other side and comes later.

A viewer `seeg-module` package, registered only in editions whose profile includes it, gives the viewer the same opt-in: the montages along each shaft (bipolar neighbours, the shaft's own reference) and the reading of labels as contacts. It is how the viewer learns the declared modality from a stored recording.

## Phases

1. Contact names at ingest: the pattern registration, the declared modality, the `seeg` signal type and the ordering rule in core; the plugin that registers the pattern; the assessment-log row.
2. The split pane in the EEG view, with a theme of its own. Built.
3. The hover event, the frame messages and the OHIF listener, tested against a simulated segmentation whose segment labels match a simulated recording's contacts, plus the test pinning that the DICOM pass keeps segment labels.
4. Contact positions that arrive in another form, a BIDS `electrodes.tsv` converted to a segmentation, which needs the coordinate system mapped to the image's frame of reference (RAS against DICOM's LPS) and is where most of the error would come from.

## Decided limitations

- The prime notation for left-hemisphere shafts (`A'1`) is not admitted, decided 2026-11-25. The stored-name rule allows only letters, digits and `_`, so the plugin's pattern leaves it out and such a contact is stored as `MISC_<n>`, which leaves a recording using that notation unlinkable. Admitting it needs a stored spelling for the prime that cannot collide with another shaft's name (`A'` against a shaft `Ap`), applied in the pass, so a `DEIDENTIFICATION_VERSION` bump, a widened pattern and a new assessment-log row; the segment labels in the imaging would have to be matched under the same spelling.

## Open decisions

- A mixed recording, contacts plus scalp electrodes recorded together, is out of scope for the first version: under the declaration `C3` reads as a contact.
- Whether the viewer module is a public package or private as `psg-module` is.
