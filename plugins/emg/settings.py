"""Settings for the *emg* plugin: ``emg2edf`` registered for the extensions EMG exports arrive under."""

# Underscored so the loader, which merges every public name, takes the two settings and not the spec.
from plugins.emg.converter import EMG2EDF as _EMG2EDF

RECORDING_CONVERTERS = {".txt": _EMG2EDF, ".wav": _EMG2EDF}
# A CSV no built-in format reads, which is where a Sierra export lands.
RECORDING_CSV_FALLBACK = _EMG2EDF
