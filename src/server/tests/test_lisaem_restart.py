#!/usr/bin/env python3
"""LisaEm restarted: its new PseudoTTY has another number.

The server was on LisaEm's own pty, /dev/pts/A.  LisaEm quits (the master
end closes) and starts again on /dev/pts/B, while /dev/pts/A may meanwhile
belong to another program.  wait_back must not reopen /dev/pts/A: with
refind set (as main does for LisaEm's own pty), it must wait while no LisaEm
runs and then move to /dev/pts/B.

Run: python3 tests/test_lisaem_restart.py   (Linux / macOS)
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
os.environ.pop("LISAFTP_FD", None)

import LisaSerialFtpServer as srv  # noqa: E402


def main() -> None:
    m_a, s_a = os.openpty()           # the old LisaEm's pty
    path_a = os.ttyname(s_a)
    os.close(s_a)
    port = srv.PosixSerialPort(path_a, 57600)
    os.close(m_a)                     # LisaEm quits
    try:
        os.read(port.fd, 1)
        gone = False
    except OSError:
        gone = True
    assert gone or port._gone_now(), "old pty should read as gone"

    # another program now holds a pty: it must not be taken for LisaEm
    m_other, s_other = os.openpty()
    m_b, s_b = os.openpty()           # the restarted LisaEm's pty
    path_b = os.ttyname(s_b)
    os.close(s_b)

    answers = [None, None, path_b]    # no LisaEm for a while, then the new one
    calls = []

    def refind():
        calls.append(1)
        return answers.pop(0) if answers else path_b

    port.refind = refind
    port.wait_back(poll=0.01)
    assert port.path == path_b, (port.path, path_b)
    assert len(calls) == 3, calls

    # the server talks to the new LisaEm
    port.write(b"HELLO\r\n")
    got = b""
    while not got.endswith(b"\n"):
        got += os.read(m_b, 64)
    assert got == b"HELLO\r\n", got
    os.write(m_b, b"OK\r\n")
    assert port.read(4, 2.0) == b"OK\r\n"

    port.close()
    for fd in (m_other, s_other, m_b):
        os.close(fd)
    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
