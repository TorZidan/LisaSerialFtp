#!/usr/bin/env python3
"""
LisaSerialFtpOsDriverExperimentalServer.py -- serves a ProFile disk image to
the Lisa's Serial Disk driver (SYSTEM.CD_Serial Disk, in this folder), which
shows it on the Lisa as a hard disk.  EXPERIMENTAL: tested in LisaEm only.

It serves the disk only, not files: there is no --home_dir, and the Serial
FTP clients' command lines are ignored (run src/server/LisaSerialFtpServer.py
for them, on the other serial port).  The serial port code, the CRC and the
console come from LisaSerialFtpServer.py, imported from ../server.

Usage:
    python3 LisaSerialFtpOsDriverExperimentalServer.py --port /dev/ttyUSB0 \\
        --baud 9600 --disk-image ~/lisa-disks/serial.image

The protocol: binary frames that start with the byte 0xD5:
  request: 0xD5 cmd seq b2 b1 b0 crc(2) [532 bytes crc(2) if cmd 'W']
  reply:   0xD5 rcmd status seq b2 b1 b0 len(2) payload crc(2)
cmd 'R' reads block b2b1b0, 'W' writes it, 'I' asks the size of the image
(payload: blocks (4), flags (2): 1 read-only).  rcmd is cmd in lower case,
seq and the block number are sent back as they came, the CRC (CCITT-FALSE,
the same as LisaSerialFtpServer.py's chunks') covers cmd..b0, the 532
bytes, and rcmd..payload.  A request with a bad CRC is ignored (the driver
times out and sends it again).  See README.md, "The wire protocol".
"""

import argparse
import errno
import os
import sys
from typing import TYPE_CHECKING, Callable, Optional, cast

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "server"))

from LisaSerialFtpServer import (  # noqa: E402
    AUTO_MODES, BAUDS, PORT_SETUP_ERRORS, ClientGone, Console, LisaFtpServer,
    SerialPort, auto_port, crc16)

if TYPE_CHECKING:
    from LisaSerialFtpServer import Port

DISK_SYNC = 0xD5        # the first byte of a block request/reply frame
DISK_BLOCK = 532        # a ProFile block: 20-byte tag + 512 data bytes
DISK_OK, DISK_BADCRC, DISK_RANGE, DISK_RDONLY, DISK_NONE, DISK_IOERR, \
    DISK_BADCMD = 0, 1, 2, 3, 4, 5, 6       # the status byte of a reply
DISK_RO_FLAG = 1        # 'I' reply flags: the image is read-only
DISK_NOREMAP_FLAG = 2   # 'I' reply flags: block numbers are not remapped
                        # (the driver then sends the OS's block numbers
                        # as they are; never set by this server)
IDLE = 1.0              # seconds without a request: the disk is quiet


class BlockRequest:
    """A Serial Disk request (see serve_block): cmd 'R', 'W' or 'I', its
    sequence byte, the block number, and for 'W' the 532 block bytes (None
    if their CRC was bad)."""
    def __init__(self, cmd: str, seq: int, block: int, data: Optional[bytes] = None,
                 bad_data: bool = False) -> None:
        self.cmd, self.seq, self.block = cmd, seq, block
        self.data, self.bad_data = data, bad_data


class DiskImage:
    """The disk image of --disk-image: a raw ProFile image (.image, as
    LisaEm, ESProfile, Cameo/Aphid, IDEFile and LisaFileSystemTool use it),
    532-byte records, record N holding the block the drive returns for a
    read of block N.  The Lisa's Serial Disk driver sends the same block
    numbers as the ProFile driver sends to a drive, so the image is the
    same as on a ProFile."""

    def __init__(self, path: str, read_only: bool = False) -> None:
        self.path = path
        self.read_only = read_only
        size = os.path.getsize(path)
        if size < 64 * DISK_BLOCK:
            raise ValueError("%s is not a ProFile image: it is only %d bytes "
                             "(a block is a 20-byte tag and 512 data bytes)"
                             % (path, size))
        # whole blocks only (some images have a few bytes more, e.g. 5 MB
        # ones of 9729 blocks and 492 bytes)
        self.blocks = size // DISK_BLOCK
        self.f = open(path, "rb" if read_only else "r+b")
        self.reads = self.writes = 0

    def read(self, block: int) -> bytes:
        self.f.seek(block * DISK_BLOCK)
        data = self.f.read(DISK_BLOCK)
        if len(data) != DISK_BLOCK:
            raise OSError(errno.EIO, "short read")
        self.reads += 1
        return data

    def write(self, block: int, data: bytes) -> None:
        self.f.seek(block * DISK_BLOCK)
        self.f.write(data)
        self.f.flush()          # the file always has what the Lisa wrote
        self.writes += 1

    def close(self) -> None:
        try:
            self.f.close()
        except OSError:
            pass


class DiskServer(Console):
    """Answers the Serial Disk driver's requests, one at a time."""

    # borrowed from the file server: the timeout of the rest of a frame
    # (needs self.args.baud), and dropping a garbled frame's tail.  The
    # casts are for the type checker (they need a DiskServer for self).
    t_block = cast("Callable[[DiskServer, int], float]",
                   LisaFtpServer.t_block)
    _discard_until_quiet = cast("Callable[[DiskServer], None]",
                                LisaFtpServer._discard_until_quiet)

    def __init__(self, args: argparse.Namespace, disk: DiskImage,
                 port: Optional["Port"] = None) -> None:
        """args: the command line (see main).  disk: the DiskImage.  port:
        an open port to use instead of opening args.port."""
        Console.__init__(self, args.debug)
        self.args = args
        self.disk = disk
        self.port = port or SerialPort(args.port, args.baud, args.debug)
        self._disk_shown = (0, 0)       # reads, writes in the last summary line
        self._other = 0                 # bytes that were not disk requests

    def read_block_request(self) -> Optional[BlockRequest]:
        """The rest of a Serial Disk request, whose DISK_SYNC byte was read:
        a BlockRequest, or None if it was garbled (a bad CRC, a lost byte):
        then nothing is answered, and the driver times out and sends it
        again."""
        try:
            head = self.port.read(7, self.t_block(7))
        except TimeoutError:
            self.dlog("disk: an incomplete request header, dropped")
            return None
        if crc16(head[:5]) != (head[5] << 8 | head[6]) or \
                chr(head[0]) not in "RWI":
            self.dlog("disk: a request header with a bad CRC, dropped: %s"
                      % head.hex())
            self._discard_until_quiet()
            return None
        req = BlockRequest(chr(head[0]), head[1],
                           head[2] << 16 | head[3] << 8 | head[4])
        if req.cmd == "W":
            try:
                body = self.port.read(DISK_BLOCK + 2,
                                      self.t_block(DISK_BLOCK + 2))
            except TimeoutError:
                self.dlog("disk: write of block %d: incomplete data, dropped"
                          % req.block)
                return None
            if crc16(body[:DISK_BLOCK]) != (body[-2] << 8 | body[-1]):
                req.bad_data = True     # answered, so it is sent again at once
            else:
                req.data = body[:DISK_BLOCK]
        return req

    def send_block_reply(self, req: BlockRequest, status: int, payload: bytes = b"") -> None:
        body = bytes([ord(req.cmd.lower()), status, req.seq,
                      req.block >> 16 & 0xFF, req.block >> 8 & 0xFF,
                      req.block & 0xFF, len(payload) >> 8, len(payload) & 0xFF])
        body += payload
        c = crc16(body)
        self.port.write(bytes([DISK_SYNC]) + body + bytes([c >> 8, c & 0xFF]))

    def serve_block(self, req: BlockRequest) -> None:
        """Answer a Serial Disk request: 'I' the size of the image, 'R' a
        block, 'W' write a block."""
        disk = self.disk
        what = {"R": "read", "W": "write", "I": "info"}[req.cmd]
        if req.cmd == "I":
            flags = DISK_RO_FLAG if disk.read_only else 0
            self.send_block_reply(req, DISK_OK, disk.blocks.to_bytes(4, "big")
                                  + flags.to_bytes(2, "big"))
            self.say("disk: the Lisa's Serial Disk driver is there: %s, %d "
                     "blocks%s" % (disk.path, disk.blocks,
                                  ", read-only" if disk.read_only else ""))
            return
        if req.block >= disk.blocks:
            self.send_block_reply(req, DISK_RANGE)
            self.say("disk: %s of block %d: no such block (the image has %d)"
                     % (what, req.block, disk.blocks))
            return
        if req.cmd == "R":
            try:
                data = disk.read(req.block)
            except OSError as e:
                self.send_block_reply(req, DISK_IOERR)
                self.say("disk: read of block %d failed: %s" % (req.block, e))
                return
            self.send_block_reply(req, DISK_OK, data)
            self.dlog("disk: read block %d" % req.block)
            return
        # 'W'
        if req.bad_data:
            self.send_block_reply(req, DISK_BADCRC)
            self.dlog("disk: write of block %d: bad CRC, asked again"
                      % req.block)
            return
        if disk.read_only:
            self.send_block_reply(req, DISK_RDONLY)
            self.say("disk: write of block %d refused: the image is "
                     "read-only" % req.block)
            return
        assert req.data is not None     # set when the data CRC was good
        try:
            disk.write(req.block, req.data)
        except OSError as e:
            self.send_block_reply(req, DISK_IOERR)
            self.say("disk: write of block %d failed: %s" % (req.block, e))
            return
        self.send_block_reply(req, DISK_OK)
        self.dlog("disk: wrote block %d" % req.block)

    def summary(self) -> None:
        """When the line goes quiet: how many blocks were read and written
        since the last summary (the requests are too many for a line each,
        except with debug output on), and any bytes that were not disk
        requests."""
        now = (self.disk.reads, self.disk.writes)
        if now != self._disk_shown:
            self.say("disk: %d blocks read, %d written (%d, %d in all)"
                     % (now[0] - self._disk_shown[0],
                        now[1] - self._disk_shown[1], now[0], now[1]))
            self._disk_shown = now
        if self._other:
            self.say("ignored %d bytes that were not disk requests (a Serial "
                     "FTP client? This server serves only the disk: run "
                     "src/server/LisaSerialFtpServer.py for the clients)"
                     % self._other)
            self._other = 0

    def serve(self) -> None:
        """Wait for requests and answer them, until the port goes away."""
        while True:
            try:
                b = self.port.read(1, IDLE)
            except TimeoutError:
                self.summary()
                continue
            if b[0] != DISK_SYNC:
                self._other += 1
                continue
            req = self.read_block_request()
            if req is None:
                continue
            try:
                self.serve_block(req)
            except TimeoutError:
                self.say("disk: the reply could not be sent")

    def run(self) -> None:
        d = self.disk
        self.say("serving the disk image %s (%d blocks%s) on %s at %d baud, "
                 "debug output %s"
                 % (d.path, d.blocks, ", read-only" if d.read_only else "",
                    self.args.port, self.args.baud,
                    "on" if self.debug_on else "off"))
        try:
            while True:
                try:
                    self.serve()
                except ClientGone as e:
                    self.summary()
                    self.say("the port went away (%s); waiting for it" % e)
                    self.port.wait_back()
        except KeyboardInterrupt:
            pass
        finally:
            self.summary()
            self.port.close()
            d.close()


def main() -> None:
    ap = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Serve a ProFile disk image to the Lisa's Serial Disk "
                    "driver (experimental).",
        epilog="""examples:
  LisaEm, Serial A set to PseudoTTY named /tmp/lisaem-port-a:
    python3 LisaSerialFtpOsDriverExperimentalServer.py \\
        --port /tmp/lisaem-port-a --baud 9600 --disk-image serial.image

  a real Lisa on a USB-serial adapter, Serial Disk on Serial B:
    python3 LisaSerialFtpOsDriverExperimentalServer.py --port /dev/ttyUSB0 \\
        --baud 57600 --disk-image serial.image

The baud rate must be the driver's: 9600 on Serial A, 57600 on Serial B.""")
    ap.add_argument("--port", default="auto", metavar="DEVICE",
                    help="the serial device connected to the Lisa, e.g. "
                         "/dev/ttyUSB0 (Windows: COM3), or LisaEm's PseudoTTY "
                         "link.  Default: auto = find it (as "
                         "LisaSerialFtpServer.py does; also auto-pty, "
                         "auto-serial)")
    ap.add_argument("--baud", type=int, default=57600, choices=sorted(BAUDS),
                    help="baud rate (default 57600: the driver's rate on "
                         "Serial B; on Serial A it is 9600)")
    ap.add_argument("--disk-image", metavar="FILE", required=True,
                    help="the ProFile disk image (.image: 532-byte blocks, as "
                         "LisaEm and ESProfile use) to serve.  Do not open it "
                         "anywhere else (e.g. in LisaEm) while it is served")
    ap.add_argument("--disk-read-only", action="store_true",
                    help="refuse the Serial Disk's writes")
    ap.add_argument("--debug", action="store_true",
                    help="a line per block read or written, to stderr")
    args = ap.parse_args()
    try:
        disk = DiskImage(args.disk_image, args.disk_read_only)
    except (OSError, ValueError) as e:
        ap.error("--disk-image: %s" % e)
    try:
        if args.port in AUTO_MODES and not os.environ.get("LISAFTP_FD"):
            args.port = auto_port(args.port)
        DiskServer(args, disk).run()
    except KeyboardInterrupt:
        pass                        # Ctrl-C while waiting for the port
    except PORT_SETUP_ERRORS as e:
        sys.exit("cannot set up %s: %s" % (args.port, e))
    except OSError as e:
        sys.exit("cannot open %s: %s" % (args.port, e))


if __name__ == "__main__":
    main()
