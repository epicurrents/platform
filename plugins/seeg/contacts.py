"""The stereo-EEG contact pattern the plugin registers.

A contact is a shaft name followed by the contact's number along the shaft: ``LA1``, ``RHc12``,
``LINM3``. The shaft starts with a capital letter, then up to seven letters of either case, and the
number runs from 1 to 99 with no leading zero. Eight letters and two digits are the most a name can
hold and still fit the 16-byte label field with ``_orig`` appended.

The pattern is read before the shipped vocabulary in a recording declared ``seeg``, so it leaves out
the numbered channels a stereo-EEG file records beside its contacts and the vocabulary names: an
``ECG``, ``EKG``, ``EMG`` or ``EOG`` lead, a ``DC`` or ``AUX`` input and ``SpO2``, in any case.
Without the exclusion ``ECG1`` would be stored as shaft ``ECG`` contact 1.

The pattern does not admit:
- the prime notation for left-hemisphere shafts (``A'1``), since a stored name holds only letters,
  digits and ``_``;
- a zero-padded number (``LA01``);
- a lower-case shaft (``la1``).

Each of these is stored as ``MISC_<n>``, as an unresolved label is in any recording.
"""

CONTACT_PATTERN = r"(?!(?i:E[CKMO]G|DC|AUX|SpO)[0-9])[A-Z][A-Za-z]{0,7}[1-9][0-9]?"
