#!/usr/bin/env python3
"""
install_serial_disk.py -- install the Serial Disk driver on a Lisa Office
System 3.x boot disk image (a ProFile .image or a .dc42), the way the
Preferences tool's "Install a New Device" would:

  * puts the driver code as the file  SYSTEM.CD_Serial Disk
  * adds (or replaces) its entry in   SYSTEM.CDD, the list of configurable
    drivers: name "Serial Disk", driver id 83, a disk device (diskdev),
    attached to "lisaserial" (the serial ports A and B), with the same disk
    geometry as the ProFile entry of that SYSTEM.CDD

Running it again on the same image (e.g. after rebuilding the driver) is
safe: the driver file is overwritten, and an existing "Serial Disk" entry
is removed and written again at the end of SYSTEM.CDD, so there is always
exactly one (the last line says "replaced" instead of "added"; with the
same driver, SYSTEM.CDD comes out byte for byte the same).  A device
already connected in Preferences stays connected: the parameter memory
names the driver by its id (83), not by its place in SYSTEM.CDD.  The image
must not be open in LisaEm meanwhile.

Then boot that disk, open Preferences, "Device Connections", click the
Serial A (or B) connector, and pick "Serial Disk".  Its disk is then on the
desktop as "disk attached to serial A connector" (with the server started
with --disk-image; see README.md).

  python3 install_serial_disk.py IMAGE [--driver FILE] [--fs-tools DIR]

FILE: the linked driver (default: build/SYSTEM.CD_Serial Disk.OBJ, made by
make.sh).  DIR: the folder of LisaFileSystemToolPerFile.py (default:
$LISA_PASCAL/file-system-tools, else ../../../LisaPascalCrossCompiler/...).

The SYSTEM.CDD format (cddHeader, cddEntry, Ch_info in SOURCE-CD.TEXT and
SOURCE-ICDD.TEXT of the Lisa OS sources): version (2), count (2), then per
driver its name (string[32]: 34 bytes), active (2), Ch_info (32 bytes:
version, driver_id (4), bootable, preload, permanent, devicetype, size_exten
(2), def_cdinfo (3 x 2), removable, ejectable, fs_start_block (4),
start_block (4), numattach (2), numConnectors (2)), then numattach and
numConnectors names (string[32]: 34 bytes each).
"""
import argparse
import os
import struct
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
DRIVER_NAME = "Serial Disk"
DRIVER_ID = 83                    # 'S'; Apple's drivers use 32..42
ATTACH = "lisaserial"             # the serial ports' connector name
NAME_LEN = 34                     # a string[32] field, word aligned
CHINFO_LEN = 32


def pstr(s: str) -> bytes:
    b = s.encode("mac_roman")
    return (bytes([len(b)]) + b).ljust(NAME_LEN, b"\0")


def parse_cdd(data: bytes) -> Tuple[int, List[Dict[str, Any]]]:
    """-> (version, [entry dicts])"""
    version, count = struct.unpack_from(">hh", data, 0)
    pos = 4
    entries = []
    for _ in range(count):
        start = pos
        name = data[pos + 1:pos + 1 + data[pos]].decode("mac_roman")
        pos += NAME_LEN
        (active,) = struct.unpack_from(">h", data, pos)
        pos += 2
        chinfo = data[pos:pos + CHINFO_LEN]
        numattach, numconn = struct.unpack_from(">hh", chinfo, 28)
        pos += CHINFO_LEN + NAME_LEN * (numattach + numconn)
        entries.append(dict(name=name, active=active, chinfo=chinfo,
                            raw=data[start:pos]))
    return version, entries


def make_entry(profile_chinfo: bytes) -> bytes:
    """Our entry: the ProFile's Ch_info (version, sizes, start blocks), our
    driver id, not bootable (a Lisa cannot boot from a serial port), not
    preloaded, not permanent, a diskdev, neither removable nor ejectable
    (the desktop shows it like a ProFile), one attachment: lisaserial."""
    ci = bytearray(profile_chinfo)
    struct.pack_into(">l", ci, 2, DRIVER_ID)
    ci[6] = 0       # bootable
    ci[7] = 0       # preload
    ci[8] = 0       # permanent
    ci[9] = 0       # devicetype: diskdev
    ci[18] = 0      # removable
    ci[19] = 0      # ejectable
    struct.pack_into(">hh", ci, 28, 1, 0)       # numattach, numConnectors
    return pstr(DRIVER_NAME) + struct.pack(">h", 0) + bytes(ci) + pstr(ATTACH)


def run_tool(tool: str, *args: str) -> Tuple[int, str]:
    r = subprocess.run([sys.executable, tool] + list(args),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("image", help="the Lisa Office System boot disk image")
    ap.add_argument("--driver", default=os.path.join(HERE, "build",
                                                     "SYSTEM.CD_Serial Disk.OBJ"))
    ap.add_argument("--fs-tools", default=None)
    args = ap.parse_args()

    fs_tools = args.fs_tools or os.path.join(
        os.environ.get("LISA_PASCAL",
                       os.path.join(HERE, "..", "..", "..", "LisaPascalCrossCompiler")),
        "file-system-tools")
    tool = os.path.join(fs_tools, "LisaFileSystemToolPerFile.py")
    if not os.path.isfile(tool):
        sys.exit("no LisaFileSystemToolPerFile.py in %s (use --fs-tools)" % fs_tools)
    if not os.path.isfile(args.driver):
        sys.exit("no driver %s (run make.sh first)" % args.driver)

    with tempfile.TemporaryDirectory() as tmp:
        cdd_path = os.path.join(tmp, "system.cdd")
        rc, out = run_tool(tool, "get", args.image, "SYSTEM.CDD", cdd_path)
        if rc != 0:
            sys.exit("cannot read SYSTEM.CDD from %s (is it an Office System "
                     "boot disk?):\n%s" % (args.image, out))
        with open(cdd_path, "rb") as f:
            data = f.read()
        version, entries = parse_cdd(data)
        profile = [e for e in entries if e["name"].lower() == "profile"]
        if not profile:
            sys.exit("SYSTEM.CDD of %s has no Profile entry to take the disk "
                     "geometry from" % args.image)
        ours = make_entry(profile[0]["chinfo"])
        kept = [e["raw"] for e in entries if e["name"].lower() != DRIVER_NAME.lower()]
        for e in entries:
            other_id = struct.unpack_from(">l", e["chinfo"], 2)[0]
            if other_id == DRIVER_ID and e["name"].lower() != DRIVER_NAME.lower():
                sys.exit("driver id %d is already taken by %r in SYSTEM.CDD"
                         % (DRIVER_ID, e["name"]))
        replaced = len(kept) != len(entries)
        body = struct.pack(">hh", version, len(kept) + 1) + b"".join(kept) + ours
        size = max(len(data), (len(body) + 511) // 512 * 512)
        new = body.ljust(size, b"\xff")
        new_path = os.path.join(tmp, "system.cdd.new")
        with open(new_path, "wb") as f:
            f.write(new)

        rc, out = run_tool(tool, "put", args.image, args.driver,
                           "SYSTEM.CD_" + DRIVER_NAME)
        if rc != 0:
            sys.exit("cannot put the driver on %s:\n%s" % (args.image, out))
        rc, out = run_tool(tool, "put", args.image, new_path, "SYSTEM.CDD")
        if rc != 0:
            sys.exit("cannot write SYSTEM.CDD on %s:\n%s" % (args.image, out))
    print("installed the Serial Disk driver (id %d) on %s: SYSTEM.CD_%s, and "
          "its SYSTEM.CDD entry (%s)" % (DRIVER_ID, args.image, DRIVER_NAME,
                                         "replaced" if replaced else "added"))


if __name__ == "__main__":
    main()
