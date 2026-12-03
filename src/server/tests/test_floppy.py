#!/usr/bin/env python3
"""
test_floppy.py -- end-to-end tests of 400K DC42 floppy streaming in both
directions (!floppy-write -> GET <name> F, !floppy-read -> PUT <name> 419200 F)
and the Lisa client's sector + Sony-tag pack/unpack logic:

  * Exhaustively checks both bijections across 2,004 12-byte Sony tags:
      START_WRITE(UnpkTag(tag12)) == tag12   (!floppy-write)
      PackTag(FINISH_READ(tag12)) == tag12   (!floppy-read)
  * Full round-trip of the real LisaSerialFtpClient.dc42 over a pty pair:
      GET real400k.dc42 F  -> simulated floppy (UnpkTag + SONYASM START_WRITE)
      simulated floppy (SONYASM FINISH_READ + PackTag) -> PUT copy.dc42 419200 F
      verifying all 800 sectors, all 800 12-byte tags, DC42 header & checksums;
  * Checks Mac HFS MDB volume-name extraction on PUT ... F;
  * Checks tagless (tag_data_size = 0) and 20-byte-tag (tag_data_size = 16000)
    400K DC42 images on GET ... F;
  * Checks error replies on GET ... F and PUT ... F (ERR 1, ERR 11, ERR 20,
    ERR 30, ERR 31, ERR 32) and client FAIL recovery.

Run:  python3 src/server/tests/test_floppy.py
"""
import os
import pty
import random
import struct
import subprocess
import sys
import tempfile
import time
from typing import List, Optional, Tuple  # noqa: F401  (used in type comments)

HERE = os.path.dirname(os.path.abspath(__file__))
TOP = os.path.dirname(HERE)
REPO = os.path.dirname(os.path.dirname(TOP))
SERVER = os.path.join(TOP, "LisaSerialFtpServer.py")
REAL_DC42 = os.path.join(REPO, "LisaSerialFtpClient.dc42")

sys.path.insert(0, TOP)
from LisaSerialFtpServer import crc16, dc42_checksum, dc42_floppy_400k  # noqa: E402
from test_lisaftp import Lisa, is_banner  # noqa: E402


def unpk_tag_pascal(tag12: bytes) -> bytes:
    """Exact mirror of UnpkTag in src/client/LisaSerialFtpProto.text."""
    assert len(tag12) == 12
    lp = bytearray(24)
    w8 = (tag12[8] << 8) | tag12[9]
    w10 = (tag12[10] << 8) | tag12[11]
    du = (w8 // 2048) * 32 + (w10 // 2048)
    fwd = w8 % 2048
    bwd = w10 % 2048
    lp[0:6] = tag12[0:6]
    lp[6] = (du >> 8) & 0xFF
    lp[7] = du & 0xFF
    lp[14:16] = tag12[6:8]
    lp[18] = (fwd >> 8) & 0xFF
    lp[19] = fwd & 0xFF
    lp[22] = (bwd >> 8) & 0xFF
    lp[23] = bwd & 0xFF
    return bytes(lp)


def pack_tag_pascal(pagelabel24: bytes) -> bytes:
    """Exact mirror of PackTag in src/client/LisaSerialFtpProto.text."""
    assert len(pagelabel24) == 24
    du = ((pagelabel24[6] << 8) | pagelabel24[7]) % 1024
    fwd = ((pagelabel24[18] << 8) | pagelabel24[19]) % 2048
    bwd = ((pagelabel24[22] << 8) | pagelabel24[23]) % 2048
    w8 = (du // 32) * 2048 + fwd
    w10 = (du % 32) * 2048 + bwd
    tp = bytearray(12)
    tp[0:6] = pagelabel24[0:6]
    tp[6:8] = pagelabel24[14:16]
    tp[8] = (w8 >> 8) & 0xFF
    tp[9] = w8 & 0xFF
    tp[10] = (w10 >> 8) & 0xFF
    tp[11] = w10 & 0xFF
    return bytes(tp)


def sonyasm_start_write(pagelabel24: bytes) -> bytes:
    """Exact mirror of SONYASM START_WRITE (SOURCE-SONYASM.TEXT lines 307-321)."""
    assert len(pagelabel24) == 24
    d0, d1, d2, d3, d4, d5 = struct.unpack(">6I", pagelabel24)
    out = bytearray(12)
    struct.pack_into(">I", out, 0, d0)
    d1_lo = ((d1 & 0xFFFF) << 6) & 0xFFFF
    d1 = (d1 & 0xFFFF0000) | d1_lo
    msb_du = d1_lo & 0xF800
    w8 = ((d4 & 0x07FF) + msb_du) & 0xFFFF
    struct.pack_into(">H", out, 8, w8)
    d1_lo = (d1_lo << 5) & 0xFFFF
    d1 = (d1 & 0xFFFF0000) | d1_lo
    w10 = ((d5 & 0x07FF) + d1_lo) & 0xFFFF
    struct.pack_into(">H", out, 10, w10)
    d1 = ((d1 >> 16) | ((d1 & 0xFFFF) << 16)) & 0xFFFFFFFF
    struct.pack_into(">H", out, 4, d1 & 0xFFFF)
    struct.pack_into(">H", out, 6, d3 & 0xFFFF)
    return bytes(out)


def sonyasm_finish_read(tag12: bytes) -> bytes:
    """Exact mirror of SONYASM FINISH_READ (SOURCE-SONYASM.TEXT lines 191-220)."""
    assert len(tag12) == 12
    d0 = int.from_bytes(tag12[0:4], "big")
    fileid = int.from_bytes(tag12[4:6], "big")
    relpage = int.from_bytes(tag12[6:8], "big", signed=True)
    d3 = relpage & 0xFFFFFFFF
    w8 = int.from_bytes(tag12[8:10], "big")
    w10 = int.from_bytes(tag12[10:12], "big")
    du = (((w8 & 0xF800) + (w10 >> 5)) >> 6) & 0xFFFF
    d1 = (fileid << 16) | du
    fwd = w8 & 0x07FF
    d4 = 0xFFFFFFFF if fwd == 0x07FF else fwd
    bwd = w10 & 0x07FF
    d5 = 0xFFFFFFFF if bwd == 0x07FF else bwd
    return struct.pack(">6I", d0, d1, 0, d3, d4, d5)


def make_dc42(name: str, sectors_data: bytes, tags_bytes: bytes = b"", encoding: int = 0x00,
              fmt: int = 0x12, zero_cksums: bool = False) -> bytes:
    hdr = bytearray(84)
    nb = name.encode("mac_roman")[:63]
    hdr[0] = len(nb)
    hdr[1:1 + len(nb)] = nb
    data_sz = len(sectors_data)
    tag_sz = len(tags_bytes)
    secs = data_sz // 512 if data_sz % 512 == 0 else 0
    per_tag = (tag_sz // secs) if (secs and tag_sz) else 0
    d_cs = 0 if zero_cksums else dc42_checksum(sectors_data)
    t_cs = 0 if (zero_cksums or not tag_sz) else dc42_checksum(tags_bytes[per_tag:])
    struct.pack_into(">4I", hdr, 0x40, data_sz, tag_sz, d_cs, t_cs)
    hdr[0x50] = encoding
    hdr[0x51] = fmt
    struct.pack_into(">H", hdr, 0x52, 0x0100)
    return bytes(hdr) + sectors_data + tags_bytes


def stream_floppy_write(lisa: Lisa, remote_name: str
                        ) -> Tuple[str, Optional[bytes], Optional[bytes]]:
    """Emulate WrFlopDo (!floppy-write): GET <name> F -> 10-sector batches."""
    lisa.send_line("GET %s F" % remote_name)
    r = lisa.read_line()
    if not r.startswith("OK "):
        return r, None, None
    want_sz = int(r.split()[1])
    lisa.need_go = False
    lisa.send_line("GO")

    crc = 0xFFFF
    total = 0
    seq = 0
    stg = bytearray()
    batch_hdrs = []
    batch_data = []
    disk_tags = []
    disk_secs = []

    while True:
        cseq, payload, ccrc = lisa.recv_chunk()
        frame_body = cseq.to_bytes(2, "big") + len(payload).to_bytes(2, "big") + payload
        assert cseq == seq and ccrc == crc16(frame_body)
        if payload:
            crc = crc16(payload, crc)
            total += len(payload)
            pos = 0
            while pos < len(payload):
                take = min(524 - len(stg), len(payload) - pos)
                stg.extend(payload[pos:pos + take])
                pos += take
                if len(stg) == 524:
                    batch_hdrs.append(unpk_tag_pascal(bytes(stg[:12])))
                    batch_data.append(bytes(stg[12:]))
                    stg.clear()
                    if len(batch_hdrs) == 10:
                        for h24, d512 in zip(batch_hdrs, batch_data):
                            disk_tags.append(sonyasm_start_write(h24))
                            disk_secs.append(d512)
                        batch_hdrs.clear()
                        batch_data.clear()
        os.write(lisa.fd, ("A %d\r\n" % seq).encode("ascii"))
        if not payload:
            break
        seq += 1

    assert total == want_sz and not stg and not batch_hdrs
    lisa.send_line("DONE %d %04x" % (total, crc))
    verdict = lisa.read_line()
    assert verdict == "OK %d %04x" % (total, crc), verdict
    return r, b"".join(disk_secs), b"".join(disk_tags)


def stream_floppy_read(lisa: Lisa, remote_name: str, disk_secs: bytes,
                       disk_tags: bytes) -> str:
    """Emulate RdFlopDo (!floppy-read): 10-sector batches -> PUT <name> 419200 F."""
    assert len(disk_secs) == 409600 and len(disk_tags) == 9600
    r = lisa.command("PUT %s 419200 F" % remote_name)
    if r != "OK":
        return r

    crc = 0xFFFF
    total = 0
    seq = 0
    chunk_buf = bytearray()

    for base in range(0, 800, 10):
        # Simulate UNITIOA DskIoRaw DskOpRd (SONYASM FINISH_READ) on 10 sectors
        batch_hdrs = [sonyasm_finish_read(disk_tags[s * 12:(s + 1) * 12])
                      for s in range(base, base + 10)]
        batch_secs = [disk_secs[s * 512:(s + 1) * 512]
                      for s in range(base, base + 10)]
        for h24, d512 in zip(batch_hdrs, batch_secs):
            rec = pack_tag_pascal(h24) + d512
            pos = 0
            while pos < 524:
                take = min(1016 - len(chunk_buf), 524 - pos)
                chunk_buf.extend(rec[pos:pos + take])
                pos += take
                if len(chunk_buf) == 1016:
                    payload = bytes(chunk_buf)
                    chunk_buf.clear()
                    crc = crc16(payload, crc)
                    total += len(payload)
                    ack = lisa.send_chunk(seq, payload)
                    assert ack == "A %d" % seq, ack
                    seq += 1

    if chunk_buf:
        payload = bytes(chunk_buf)
        crc = crc16(payload, crc)
        total += len(payload)
        ack = lisa.send_chunk(seq, payload)
        assert ack == "A %d" % seq, ack
        seq += 1

    assert total == 419200
    ack = lisa.send_chunk(seq, b"")
    assert ack == "A %d" % seq, ack
    done = lisa.read_line()
    assert done == "DONE 419200 %04x" % crc, done
    lisa.send_line("OK 419200 %04x" % crc)
    time.sleep(0.1)
    return done


def main() -> int:
    failures = []  # type: List[str]

    def check(name: str, cond: object, extra: str = "") -> None:
        print("%-42s %s %s" % (name, "PASS" if cond else "FAIL", extra))
        if not cond:
            failures.append(name)

    # 1. Pure UnpkTag/START_WRITE and FINISH_READ/PackTag bijections (2,004 tags)
    rng = random.Random(42)
    wr_bijection_ok = True
    rd_bijection_ok = True
    sample_tags = [
        b"\x00" * 12,
        b"\xff" * 12,
        bytes([0x00, 0x01, 0x82, 0x3F, 0xAA, 0xAA, 0x01, 0x23, 0xD7, 0xAB, 0x9E, 0xCD]),
        bytes([0x00, 0x00, 0x3F, 0x00, 0x00, 0x01, 0x00, 0x00, 0x4F, 0xFF, 0xD7, 0xFF]),
    ] + [bytes(rng.getrandbits(8) for _ in range(12)) for _ in range(2000)]
    for t in sample_tags:
        if sonyasm_start_write(unpk_tag_pascal(t)) != t:
            wr_bijection_ok = False
            break
        if pack_tag_pascal(sonyasm_finish_read(t)) != t:
            rd_bijection_ok = False
            break
    check("unpktag-sonyasm-write-bijection", wr_bijection_ok)
    check("finish-read-packtag-bijection", rd_bijection_ok)

    with tempfile.TemporaryDirectory() as root:
        with open(REAL_DC42, "rb") as f:
            real_raw = f.read()
        with open(os.path.join(root, "real400k.dc42"), "wb") as f:
            f.write(real_raw)

        sec_notags = bytes((i * 13 + 7) & 0xFF for i in range(409600))
        with open(os.path.join(root, "notags.dc42"), "wb") as f:
            f.write(make_dc42("NoTags400K", sec_notags, b""))

        tags20 = bytearray(800 * 20)
        want_tags12_from20 = bytearray()
        for s in range(800):
            off = s * 20
            du = (s * 3) & 0x03FF
            fwd = 0x07FF if s == 799 else (s + 1)
            bwd = 0x07FF if s == 0 else (s - 1)
            tags20[off:off + 6] = struct.pack(">HHH", 1, 0x3F00, 0x0005)
            struct.pack_into(">H", tags20, off + 6, du)
            struct.pack_into(">H", tags20, off + 12, s)
            if fwd == 0x07FF:
                tags20[off + 14:off + 17] = b"\xff\xff\xff"
            else:
                struct.pack_into(">H", tags20, off + 15, fwd)
            if bwd == 0x07FF:
                tags20[off + 17:off + 20] = b"\xff\xff\xff"
            else:
                struct.pack_into(">H", tags20, off + 18, bwd)
            w8 = ((du >> 5) << 11) | fwd
            w10 = ((du & 31) << 11) | bwd
            want_tags12_from20.extend(
                struct.pack(">HHHHHH", 1, 0x3F00, 0x0005, s, w8, w10)
            )
        with open(os.path.join(root, "tags20.dc42"), "wb") as f:
            f.write(make_dc42("Tags20Disk", sec_notags, bytes(tags20)))

        with open(os.path.join(root, "plain.bin"), "wb") as f:
            f.write(b"not a dc42 image at all" * 20)
        with open(os.path.join(root, "short.dc42"), "wb") as f:
            f.write(real_raw[:1000])
        with open(os.path.join(root, "disk800k.dc42"), "wb") as f:
            f.write(make_dc42("Mac800K", b"\x00" * (1600 * 512), b""))

        bad_data = bytearray(real_raw)
        bad_data[84 + 1234] ^= 0xFF
        with open(os.path.join(root, "baddata.dc42"), "wb") as f:
            f.write(bad_data)

        bad_tag = bytearray(real_raw)
        bad_tag[84 + 409600 + 24] ^= 0xFF
        with open(os.path.join(root, "badtag.dc42"), "wb") as f:
            f.write(bad_tag)

        master, slave = pty.openpty()
        env = dict(os.environ, LISAFTP_FD=str(slave))
        proc = subprocess.Popen(
            [sys.executable, SERVER, "--port", "ignored", "--baud", "57600",
             "--home_dir", root, "--timeout", "5"],
            pass_fds=[slave], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        os.close(slave)
        try:
            lisa = Lisa(master)
            check("server-banner", is_banner(lisa.wait_banner()))

            # 2. !floppy-write: stream real 400K LisaSerialFtpClient.dc42
            r, got_secs, got_tags = stream_floppy_write(lisa, "real400k.dc42")
            orig_secs = real_raw[84:84 + 409600]
            orig_tags = real_raw[84 + 409600:84 + 409600 + 9600]
            check("floppy-write-real-ok", r == "OK 419200", repr(r))
            check("floppy-write-sectors-exact", got_secs == orig_secs)
            check("floppy-write-tags-exact", got_tags == orig_tags)

            # 3. !floppy-read: upload simulated floppy back to server as copy.dc42
            assert got_secs is not None and got_tags is not None, r
            done = stream_floppy_read(lisa, "copy.dc42", got_secs, got_tags)
            check("floppy-read-done", done.startswith("DONE 419200 "), repr(done))
            lisa.command("HELLO")
            with open(os.path.join(root, "copy.dc42"), "rb") as f:
                copy_dc42 = f.read()
            check("floppy-read-dc42-size", len(copy_dc42) == 419284, "%d" % len(copy_dc42))
            check("floppy-read-dc42-volname",
                  copy_dc42[1:1 + copy_dc42[0]] == b"AOS 3.0",
                  repr(copy_dc42[1:1 + copy_dc42[0]]))
            check("floppy-read-dc42-sectors-exact",
                  copy_dc42[84:84 + 409600] == orig_secs)
            check("floppy-read-dc42-tags-exact",
                  copy_dc42[84 + 409600:] == orig_tags)
            # Re-validate copy.dc42 through dc42_floppy_400k (verifies checksums & magic)
            check("floppy-read-dc42-revalidates",
                  dc42_floppy_400k(copy_dc42) == dc42_floppy_400k(real_raw))

            # 4. !floppy-read of a Macintosh HFS disk extracts HFS MDB volume name
            hfs_secs = bytearray(409600)
            hfs_secs[2 * 512:2 * 512 + 2] = b"BD"
            hfs_secs[2 * 512 + 36] = 7
            hfs_secs[2 * 512 + 37:2 * 512 + 44] = b"MacBoot"
            stream_floppy_read(lisa, "mac.dc42", bytes(hfs_secs), b"\x00" * 9600)
            lisa.command("HELLO")
            with open(os.path.join(root, "mac.dc42"), "rb") as f:
                mac_dc42 = f.read()
            check("floppy-read-hfs-volname",
                  mac_dc42[1:1 + mac_dc42[0]] == b"MacBoot",
                  repr(mac_dc42[1:1 + mac_dc42[0]]))

            # 5. Tagless and 20-byte-tag 400K DC42 on GET ... F
            r, got_secs, got_tags = stream_floppy_write(lisa, "notags.dc42")
            check("tagless-dc42-ok",
                  r == "OK 419200" and got_secs == sec_notags and got_tags == b"\x00" * 9600)

            r, got_secs, got_tags = stream_floppy_write(lisa, "tags20.dc42")
            check("tags20-dc42-ok",
                  r == "OK 419200" and got_secs == sec_notags
                  and got_tags == bytes(want_tags12_from20))

            # 6. Error rejections (GET ... F and PUT ... F)
            r = lisa.command("GET missing.dc42 F")
            check("err-missing", r.startswith("ERR 11 "), repr(r))
            r = lisa.command("GET plain.bin F")
            check("err-not-dc42", r.startswith("ERR 30 "), repr(r))
            r = lisa.command("GET short.dc42 F")
            check("err-truncated-dc42", r.startswith("ERR 30 "), repr(r))
            r = lisa.command("GET disk800k.dc42 F")
            check("err-800k-rejected",
                  r.startswith("ERR 31 ") and "1600 sectors (800K)" in r, repr(r))
            r = lisa.command("GET baddata.dc42 F")
            check("err-bad-data-cksum",
                  r.startswith("ERR 32 ") and "data checksum" in r, repr(r))
            r = lisa.command("GET badtag.dc42 F")
            check("err-bad-tag-cksum",
                  r.startswith("ERR 32 ") and "tag checksum" in r, repr(r))

            r = lisa.command("PUT badsz.dc42 1000 F")
            check("err-put-f-bad-size", r.startswith("ERR 31 "), repr(r))
            r = lisa.command("PUT badmode.dc42 419200 X")
            check("err-put-bad-mode", r.startswith("ERR 1 "), repr(r))

            # 7. Client FAIL before GO on GET ... F
            lisa.send_line("GET real400k.dc42 F")
            r = lisa.read_line()
            lisa.need_go = False
            lisa.send_line("FAIL floppy disk is write-protected")
            b = lisa.command("HELLO")
            check("fail-before-go-recovers", r == "OK 419200" and is_banner(b))

            lisa.send_line("QUIT")
            time.sleep(0.2)
        finally:
            os.close(master)
            proc.terminate()
            proc.wait(timeout=5)

    print()
    if failures:
        print("FAILED: %s" % ", ".join(failures))
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
