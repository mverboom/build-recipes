#!/usr/bin/env python3
"""Put the record-row buttons into the one Actions column that exists.

The records table (templates/domain.html) has seven columns:

    Name | Type | Status | TTL | Data | Comment | Actions

custom.js, however, writes the Save/Cancel pair and the Edit/Delete pair into
cells 6 and 7:

    jqTds[6].innerHTML = '<button ... button_save>Save</button>';
    jqTds[7].innerHTML = '<button ... button_cancel>Cancel</button>';
    oTable.cell(nRow, 6).data(button_edit);
    oTable.cell(nRow, 7).data(button_delete);

Cell 7 does not exist, so that assignment is lost without an error: a row that
is being added/edited has no Cancel button and a row that was just saved has no
Delete button. Upstream has the same code, so this is not a regression, but it
breaks the record page in practice.

After this patch both buttons share the Actions cell:

    jqTds[6].innerHTML = '<button ... button_save>Save</button>';
    jqTds[6].innerHTML += " " + '<button ... button_cancel>Cancel</button>';
    oTable.cell(nRow, 6).data(button_edit + " " + button_delete);

The file is left untouched (and the script exits 0) if the patterns are not
found, so a future upstream fix does not break the build.
"""

import re
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    src = original = handle.read()

# Edit + Delete in the single Actions cell of a saved row.
src = re.sub(
    r"oTable\.cell\(nRow,\s*6\)\.data\(button_edit\);",
    'oTable.cell(nRow, 6).data(button_edit + " " + button_delete);',
    src,
)
src = re.sub(r"[ \t]*oTable\.cell\(nRow,\s*7\)\.data\(button_delete\);\s*\n", "", src)

# Save + Cancel in the Actions cell of the row being edited.
src = re.sub(r"jqTds\[7\]\.innerHTML\s*=\s*", 'jqTds[6].innerHTML += " " + ', src)

if src == original:
    print("record table columns: nothing to patch")
    sys.exit(0)

for needle in ("jqTds[7]", "oTable.cell(nRow, 7)"):
    if needle in src:
        sys.exit("ERROR: %s still present after patching" % needle)

with open(path, "w", encoding="utf-8") as handle:
    handle.write(src)
print("record table columns: Save/Cancel and Edit/Delete share the Actions cell")
