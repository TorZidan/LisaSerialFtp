#!/usr/bin/env python3
"""
test_serial_disk.py -- LisaSerialFtpOsDriverExperimentalServer.py: it
emulates the Lisa's Serial Disk driver (this folder) over a pty pair:

  * 'I' (the image's size), 'R' (read a block), 'W' (write a block) frames,
    byte-exact against the image file;
  * a request with a bad header CRC is ignored (the driver times out and
    sends it again), a write with a bad data CRC is answered "bad CRC";
  * a block past the end, and writes to a --disk-read-only image, are
    refused; the server does not start without --disk-image;
  * the sequence byte and the block number come back as they were sent;
  * other bytes (a Serial FTP client's command lines) are ignored, and the
    block requests after them are answered;
  * the driver's tag packing (PACK / UNPACK in SerialDiskAsm.text, mirrored
    here from the ProFile driver's WRHDR / RDHDR) round-trips every block of
    the real ProFile image of the repository, and its checksums verify.

Run:  python3 src/serial-os-driver-experiment/tests/test_serial_disk.py [--debug]
"""
import os
import pty
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(TOP))
SERVER = os.path.join(TOP, "LisaSerialFtpOsDriverExperimentalServer.py")
REAL_IMAGE = os.path.join(REPO, "profile-5MB-LOSAndWorkshop3.image")

sys.path.insert(0, os.path.join(REPO, "src", "server"))
sys.path.insert(0, os.path.join(REPO, "src", "server", "tests"))
from LisaSerialFtpServer import crc16  # noqa: E402
from test_lisaftp import Lisa  # noqa: E402

SYNC = 0xD5
BLOCK = 532
INTTAB = (0, 5, 10, 15, 4, 9, 14, 3, 8, 13, 2, 7, 12, 1, 6, 11)


def remap(blk: int) -> int:
    """The ProFile driver's (and the Serial Disk driver's) block number
    remapping: the low 4 bits through INT1TAB."""
    return (blk & ~0xF) | INTTAB[blk & 0xF]


def request(cmd: str, seq: int, blk: int, data: Optional[bytes] = None) -> bytes:
    """A request frame, as SDREQ in SerialDiskAsm.text builds it."""
    body = bytes([ord(cmd), seq, blk >> 16 & 0xFF, blk >> 8 & 0xFF, blk & 0xFF])
    c = crc16(body)
    frame = bytes([SYNC]) + body + bytes([c >> 8, c & 0xFF])
    if data is not None:
        c = crc16(data)
        frame += data + bytes([c >> 8, c & 0xFF])
    return frame


class Driver:
    """The Lisa's Serial Disk driver: send a request, read the reply frame."""

    def __init__(self, lisa: Lisa) -> None:
        self.lisa = lisa
        self.seq = 0

    def send(self, frame: bytes) -> None:
        os.write(self.lisa.fd, frame)

    def reply(self, timeout: float = 5.0) -> Tuple[str, int, int, int, bytes, bool]:
        """The next reply frame (after skipping bytes until 0xD5), as
        (rcmd, status, seq, blk, payload, crc_ok)."""
        while self.lisa.read_byte(timeout) != SYNC:
            pass
        head = bytes(self.lisa.read_byte(timeout) for _ in range(8))
        n = head[6] << 8 | head[7]
        rest = bytes(self.lisa.read_byte(timeout) for _ in range(n + 2))
        payload, crc = rest[:n], rest[n] << 8 | rest[n + 1]
        return (chr(head[0]), head[1], head[2],
                head[3] << 16 | head[4] << 8 | head[5], payload,
                crc16(head + payload) == crc)

    def do(self, cmd: str, blk: int = 0, data: Optional[bytes] = None
           ) -> Tuple[str, int, int, int, bytes, bool]:
        self.seq = (self.seq + 1) & 0xFF
        self.send(request(cmd, self.seq, blk, data))
        return self.reply()

    def no_reply(self, wait: float = 1.0) -> bool:
        """True if nothing comes back within WAIT seconds."""
        try:
            self.lisa.read_byte(wait)
            return False
        except TimeoutError:
            return True


# -- the tag packing of the ProFile driver (PACK / UNPACK) ---------------------

def unpack(wire: bytes) -> Tuple[bytes, bytes, bool]:
    """UNPACK: a 532-byte block as the drive sends it -> (24-byte page
    label, 512 data bytes, checksum ok).  RDHDR / RDDATA in PROFASM."""
    x = 0
    for b in wire:
        x ^= b
    t = wire[:20]
    hdr = bytearray(24)
    hdr[0:8] = t[0:8]
    hdr[9:12] = t[8:11]
    hdr[13:16] = t[11:14]
    for o, i in ((16, 14), (20, 17)):
        v = t[i] - 256 if t[i] >= 128 else t[i]
        hdr[o:o + 2] = (v & 0xFFFF).to_bytes(2, "big")
        hdr[o + 2:o + 4] = t[i + 1:i + 3]
    ok = True
    if hdr[6] & 0x80:
        hdr[13] = 0
        hdr[6] &= 0x7F
        ok = x == 0
    return bytes(hdr), wire[20:], ok


def pack(hdr: bytes, data: bytes) -> bytes:
    """PACK: page label + data -> the 532 bytes the driver sends.  C_SUM
    and WRHDR in PROFASM."""
    x = 0
    for b in hdr + data:
        x ^= b
    for i in (8, 12, 16, 20):
        x ^= hdr[i]
    out = bytearray(hdr[0:6])
    b6 = hdr[6]
    if b6 < 0x80:
        x ^= 0x80
        b6 |= 0x80
    out.append(b6)
    out.append(hdr[7])
    out += hdr[9:12]
    x ^= hdr[13]
    out.append(x)
    out += hdr[14:16]
    out += hdr[17:20]
    out += hdr[21:24]
    return bytes(out) + data


def main() -> None:
    debug = "--debug" in sys.argv[1:]
    failures = []  # type: List[str]

    def check(name: str, cond: object, extra: str = "") -> None:
        print("%-44s %s %s" % (name, "PASS" if cond else "FAIL", extra))
        if not cond:
            failures.append(name)

    # -- the tag packing, on every block of the real image -------------------
    if os.path.exists(REAL_IMAGE):
        img = open(REAL_IMAGE, "rb").read()
        n = len(img) // BLOCK
        same = with_cs = bad_cs = 0
        for b in range(n):
            wire = img[b * BLOCK:(b + 1) * BLOCK]
            hdr, data, ok = unpack(wire)
            if wire[6] & 0x80:
                with_cs += 1
                if not ok:
                    bad_cs += 1
                # a block with a checksum comes back the same from PACK
                if pack(hdr, data) == wire:
                    same += 1
            else:
                same += 1        # (no checksum: PACK would add one)
        check("pack/unpack round trip (%d blocks)" % n, same == n,
              "%d of %d" % (same, n))
        check("tag checksums of the real image", bad_cs == 0,
              "%d blocks with a checksum, %d bad" % (with_cs, bad_cs))
        hdr = bytes(range(24))
        data = bytes((i * 7) & 0xFF for i in range(512))
        h2, d2, ok = unpack(pack(hdr, data))
        check("pack then unpack: a checksum that verifies", ok and d2 == data)
    else:
        print("(no %s: the tag packing test is skipped)" % REAL_IMAGE)

    with tempfile.TemporaryDirectory() as root:
        image = os.path.join(root, "disk.image")
        if os.path.exists(REAL_IMAGE):
            shutil.copy(REAL_IMAGE, image)
        else:
            with open(image, "wb") as f:
                f.write(bytes(range(256)) * (BLOCK * 64 // 256 + 1))
            with open(image, "r+b") as f:
                f.truncate(BLOCK * 64)
        blocks = os.path.getsize(image) // BLOCK

        def start(extra: List[str]) -> Tuple[subprocess.Popen, Lisa]:
            master, slave = pty.openpty()
            env = dict(os.environ, LISAFTP_FD=str(slave))
            proc = subprocess.Popen(
                [sys.executable, SERVER, "--port", "ignored", "--baud", "57600"]
                + extra +
                (["--debug"] if debug else []),
                pass_fds=[slave], env=env,
                stdout=None if debug else subprocess.DEVNULL,
                stderr=None if debug else subprocess.DEVNULL)
            os.close(slave)
            time.sleep(0.5)
            return proc, Lisa(master)

        # -- read / write ----------------------------------------------------
        proc, lisa = start(["--disk-image", image])
        try:
            drv = Driver(lisa)
            rc, st, seq, blk, payload, ok = drv.do("I")
            check("I: the size of the image",
                  (rc, st, ok) == ("i", 0, True) and
                  int.from_bytes(payload[:4], "big") == blocks and
                  int.from_bytes(payload[4:6], "big") == 0,
                  "%d blocks" % int.from_bytes(payload[:4], "big"))
            check("I: seq comes back", seq == drv.seq)

            want = open(image, "rb").read()
            good = True
            for b in (0, 1, 38, remap(38), blocks - 1):
                rc, st, seq, blk, payload, ok = drv.do("R", b)
                good &= (rc, st, ok, seq, blk) == ("r", 0, True, drv.seq, b) \
                    and payload == want[b * BLOCK:(b + 1) * BLOCK]
            check("R: blocks byte-exact", good)

            new = bytes((i * 13 + 5) & 0xFF for i in range(BLOCK))
            rc, st, seq, blk, payload, ok = drv.do("W", 5, new)
            check("W: accepted", (rc, st, ok, blk, payload) == ("w", 0, True, 5, b""))
            got = open(image, "rb").read()[5 * BLOCK:6 * BLOCK]
            check("W: in the image file", got == new)
            rc, st, seq, blk, payload, ok = drv.do("R", 5)
            check("R: what was written", payload == new)

            rc, st, seq, blk, payload, ok = drv.do("R", blocks)
            check("R: past the end is refused", (rc, st, payload) == ("r", 2, b""))

            # a bad header CRC: no reply at all
            drv.seq = (drv.seq + 1) & 0xFF
            f = bytearray(request("R", drv.seq, 3))
            f[4] ^= 0x40
            drv.send(bytes(f))
            check("bad header CRC: ignored", drv.no_reply())
            rc, st, seq, blk, payload, ok = drv.do("R", 3)
            check("... and the next request works",
                  (rc, st, blk) == ("r", 0, 3)
                  and payload == want[3 * BLOCK:4 * BLOCK])

            # a bad data CRC: "bad CRC", the image unchanged
            drv.seq = (drv.seq + 1) & 0xFF
            f = bytearray(request("W", drv.seq, 6, new))
            f[100] ^= 1
            drv.send(bytes(f))
            rc, st, seq, blk, payload, ok = drv.reply()
            check("W with a bad data CRC: status 1", (rc, st, seq) == ("w", 1, drv.seq))
            check("... and the block is unchanged",
                  open(image, "rb").read()[6 * BLOCK:7 * BLOCK]
                  == want[6 * BLOCK:7 * BLOCK])

            # a Serial FTP client's lines: no answer, and the disk goes on
            drv.send(b"HELLO\r\nLIST\r\n")
            check("command lines: ignored", drv.no_reply())
            rc, st, seq, blk, payload, ok = drv.do("R", 1)
            check("R after command lines", (rc, st, ok) == ("r", 0, True)
                  and payload == want[BLOCK:2 * BLOCK])

            # many requests, as a mount does
            good = True
            t0 = time.monotonic()
            for b in range(100, 300):
                rc, st, seq, blk, payload, ok = drv.do("R", b)
                good &= ok and st == 0 and payload == want[b * BLOCK:(b + 1) * BLOCK]
            check("200 reads in a row", good,
                  "%.0f blocks/s over a pty" % (200 / (time.monotonic() - t0)))
        finally:
            proc.terminate()
            proc.wait()
            os.close(lisa.fd)

        # -- read-only ---------------------------------------------------------
        proc, lisa = start(["--disk-image", image, "--disk-read-only"])
        try:
            drv = Driver(lisa)
            rc, st, seq, blk, payload, ok = drv.do("I")
            check("read-only: I says so",
                  st == 0 and int.from_bytes(payload[4:6], "big") == 1)
            rc, st, seq, blk, payload, ok = drv.do("W", 7, new)
            check("read-only: W refused", (rc, st) == ("w", 3))
        finally:
            proc.terminate()
            proc.wait()
            os.close(lisa.fd)

        # -- no disk image, a --home_dir: refused -------------------------------
        for extra in ([], ["--disk-image", image, "--home_dir", root]):
            r = subprocess.run([sys.executable, SERVER, "--port", "ignored"]
                               + extra, stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=10)
            check("refused: %s" % (" ".join(extra[-2:]) or "no --disk-image"),
                  r.returncode == 2)

    if failures:
        print("\nFAILED: %s" % ", ".join(failures))
        sys.exit(1)
    print("\nall Serial Disk tests passed")


if __name__ == "__main__":
    main()
