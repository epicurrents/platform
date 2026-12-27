"""The command spec the plugin registers ``emg2edf`` with.

The program is installed separately and the platform never imports it. Where it is absent the registration stands
and its extensions are not offered, since ``requires`` names the module whose presence means it is installed.
"""

#: One program serves every extension, recognising each format from the file's contents.
EMG2EDF = {
    "command": ["{python}", "-m", "emg2edf", "--in", "{input}", "--out", "{output}"],
    "requires": "emg2edf",
    # What the program exits with on a file that is none of its formats.
    "declined_status": 3,
    "modality": "emg",
    # A single-channel export is small, and any signed-in uploader reaches the program with a file of their making.
    "timeout": 300,
    "memory_mb": 2048,
    "output_mb": 1024,
}
