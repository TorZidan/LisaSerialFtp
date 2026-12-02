# Serial Disk: a ProFile disk image, "mounted" on the Lisa over the serial cable

Note: the files in this folder are self-contained and are independent of the larger [**Lisa Serial FTP**](../../README.md) project

**A cool experiment**: In this folder you can find a new OS driver for Lisa Office System (LOS) and Workshop
that can "mount" a ProFile disk image on the Lisa over a serial port (A or B);
on the other side of the serial cable (your modern PC) we use a python-based server that serves the disk image bits over the wire.

`SYSTEM.CD_Serial Disk` is a new disk driver for the Lisa Office
System 3.x (and the Workshop 3.0, which uses the same OS). It shows a disk image
that sits on your modern computer as a hard disk on the Lisa. On the Office
System desktop it appears with the ProFile icon ("disk attached to serial A
connector"); in the Workshop it is a volume like any other. You copy documents
and folders to and from it by drag and drop, as between a floppy and a ProFile.

![The Office System desktop in LisaEm: the "Serial Disk" icon next to the
boot disk, and its Get Info window: "the disk attached to serial B
connector", 9690 blocks in all, 3358 of them free](screenshot.png)

*The Office System in LisaEm with the served image on Serial B (renamed to
"Serial Disk"): its icon at the right, and what the "File/Print -> Attributes of Serial Disk"
menu says about it.*

The disk image is served by
[`LisaSerialFtpOsDriverExperimentalServer.py`](LisaSerialFtpOsDriverExperimentalServer.py);
it borrows its serial port, CRC and console code from
[`LisaSerialFtpServer.py`](../server/LisaSerialFtpServer.py) (imported from
`../server`). The image is an ordinary raw ProFile image (`.image`: 532-byte blocks,
a 20-byte tag then 512 data bytes), the kind LisaEm, ESProfile, Cameo/Aphid and
IDEFile use, so you can open it on the PC with
[LisaFileSystemTool](https://github.com/TorZidan/LisaFileSystemTool)
(`list`, `list-los`, `get`, `put`, ...) while the Lisa is not using it.

## Quick start

We will use two disk images: one that we will boot Lisa from (`src/serial-os-driver-experiment/profile-5MB-LOSAndWorkshop3-WithSerialDiskDriver.image`), and one that we will serve over the serial port (`profile-5MB-LOSAndWorkshop3.image`), so that the latter will appear as a separate disk on the Lisa.

1. **Start the server** with the image to serve (not the boot image!), and let it auto-discover the serial port (by omitting `--port ...`):

   ```sh
   python3 src/serial-os-driver-experiment/LisaSerialFtpOsDriverExperimentalServer.py --disk-image ./profile-5MB-LOSAndWorkshop3.image
   ```
  
2. The disk image `profile-5MB-LOSAndWorkshop3-WithSerialDiskDriver.image` already has the new driver installed.
So boot up your Lisa (or the LisaEm emulator) from it into Lisa Office System. You will see two disks on the desktop. One is the "serial disk" mounted over the serial cable, and the other is the Lisa's ProFile hard disk. You can use the "serial disk" as a regular ProFile disk. Obviously, it is a bit slower because of the over-the-serial-cable access. Cool.

In addition, if you open the "Preferences" desktop app, you will see that "Serial Port B" is set to "Serial Disk" (vs. the usual "Serial Cable"). This is how we tell the Lisa to "mount this disk at startup, over serial Port B". As we can see, the Lisa uses a serial port for one thing at a time : "serial disk" (for this experiment) or "serial cable" (for the serial FTP client app); you can't do both at the same time. 

Note: if you start the Lisa and boot into LOS, but the serial server is not running (or the serial cable is disconnected), the serial disk will appear with a "?" (meaning "offline").

Note: The served image must not be open/used by anything/anyone else at the at the same time (aside by the LisaSerialFtpOsDriverExperimentalServer.py server)
: two writers would corrupt it.

## Building it

The disk image `profile-5MB-LOSAndWorkshop3-WithSerialDiskDriver.image` (in this folder) already has the serial driver built and installed.
However, if you want to build it yourself, just run the `./make.sh` in this folder.

## How it works

The driver is built like Apple's ProFile driver (`source/PROFILE.TEXT` and
`PROFILEASM.TEXT` in the Lisa OS sources): the OS's generic hard disk layer,
HDISK, queues the requests, handles the page labels and retries; the driver
moves one block at a time. Instead of the parallel port's handshakes, it sends
a request frame over the serial chip (the SCC) and waits for the reply frame,
all interrupt driven:

| file | what |
|---|---|
| [`SerialDisk.text`](SerialDisk.text) | the Pascal part, the unit `SDISK`: set-up (`hdinit`: the SCC, the size of the disk), sending the request for HDISK's current block (`hdskio`), finishing it when the reply is in (`dinterrupt`), the timeout watchdog (`dalarms`), `dcontrol` |
| [`SerialDiskAsm.text`](SerialDiskAsm.text) | the 68000 part: the entry point and the calls into the OS's driver jump table at `$210`, the SCC interrupt handler (a byte at a time into the frame), building and checking frames, the CRC, and packing/unpacking the 20-byte ProFile tag (the same as `WRHDR`/`RDHDR` in `PROFASM`, with its checksum byte) |
| [`SerialDiskMain.text`](SerialDiskMain.text) | the main program: a driver must be linked as a program, whose first code is the entry |
| [`LisaSerialFtpOsDriverExperimentalServer.py`](LisaSerialFtpOsDriverExperimentalServer.py) | the server, on the modern computer |
| [`make.sh`](make.sh) | builds `build/SYSTEM.CD_Serial Disk.OBJ` (linked like Apple's drivers: no OSData block, domain 0), and installs it on the boot disk image |
| [`install_serial_disk.py`](install_serial_disk.py) | puts the driver on a boot disk image and adds/replaces its `SYSTEM.CDD` entry |

Details:

* **Blocks on the wire are ProFile blocks.** The driver sends the same block
  numbers the ProFile driver sends to a drive (the low 4 bits remapped, the 5:1
  interleave), and the same 532 bytes (tag + data); so record N of the image is
  block N, exactly as on an ESProfile card or in LisaEm.
* **The disk's size** comes from the server (`I` request). As the ProFile
  driver does, a 5 MB image (9,720-9,730 blocks) is a 9,720-block disk;
  anything else is its block count less the start block.
* **Timeouts** are a watchdog: a request is given up (and HDISK tries it
  again, up to 2 more times) only after 2 s with no byte going out or coming
  in, so a slow line or an emulator whose clock runs faster than its serial
  port does not trip it.
* **Interrupts**: the SCC interrupts at level 6, above HDISK's usual level, so
  the driver raises HDISK's interrupt level to 6 for its queue (`int_prio`).
* The driver has no global data (a configurable driver cannot): its state and
  its two 544-byte buffers are one record in sysglobal space.
* `DEVICE_CONTROL` code 60 returns the driver's counters: requests sent,
  timeouts, receive errors, HDISK restarts, the disk's size, the server's
  flags.

## Is this it? Can we share files from the server to the Lisa?

This experiment shares a disk image present on the serial server, with the Lisa.
It can read and write files and apps to /from it. So can we expand on this code, so that the Lisa can "see" files on my PC, the way the Serial FTP client app does?

Not so fast: the serial driver is block-based (give me block number A, overwrite block number B, etc), which is far from "give me the contents of file C on the server (in chunks of N bytes each)". Things get further complicated by the fact that LOS has two layers of file access: its special file `{!CATALOG}` is a LIBDB B-tree database which maps the file and folder names that the user sees to file names on the disk volume.

It is feasible, but hacky.  The most obvious approach is to build (at server startup) a real disk image on the server that mirrors the folder on the server, and then keep it in sync with the files in that folder:

* While the server runs, after each burst of writes from the Lisa, the server reads the image (with [LisaFileSystemTool](https://github.com/TorZidan/LisaFileSystemTool)'s code: reading every file of a 50 MB volume takes about 0.1 s) and writes the files the Lisa created, changed or deleted to the folder.
* When the server starts, the files added, changed or deleted in the folder while it was stopped go onto the image (LisaFileSystemTool's `put` and `delete`), before the Lisa sees the disk.
* For the Office System, the Desktop does not have to be fooled about `{!CATALOG}`: when it mounts a hard disk that has a file named `{#Catalog}`, it renames that file to `{!Catalog}` and rebuilds the catalog from the document files `{D<id>T<tool>}` on the disk (`VerifyCat` and `RecoverCatalog` in `APPS/APDM` of the Lisa sources). It takes each document's name and folder from the file's label, so the labels would have to be kept on the PC too.

Why it is hacky:

* The Lisa keeps parts of its disk in memory (the file system's tables, the Desktop's catalog), so nothing may change the disk under it: it only works if nothing on the PC writes to the folder while the server runs, and changes made on the PC reach the Lisa only at the next start.
* The folder can lag behind: the Lisa may keep a file's size or directory entry in memory until the file is closed. And the image is often half updated in the middle of a write, so the server must take only readings that are consistent, and must not delete a file from the folder until it has been missing for a while.
* On the Office System desktop, a PC file shows up only if it is a document of a Lisa tool (in that tool's format); the Workshop lists every file.

## The commands the driver sends

The driver sends three requests (see [The wire protocol](#the-wire-protocol) for the frames):

* `I` (info): sent once, when the device is set up (at boot, or when it is connected in Preferences); up to 3 tries, 4 s each. The reply tells the size of the image in blocks (the size of the disk: a 9,720 to 9,730 block image is a 9,720 block disk, as on a ProFile; anything else is its block count less the start block) and two flags: 1 the image is read-only (the server then refuses every write), 2 the block numbers are sent as the OS numbers them, without the ProFile's interleave remapping. No answer: no disk (error 1884), which is why the server must be running before the Lisa sets up the device.
* `R` (read): read one block. The reply carries the 532 bytes of the block: its 20-byte tag, then its 512 data bytes.
* `W` (write): write one block; the request carries the 532 bytes. The reply has no data, only its status.

The driver sends one request at a time, whichever of the three it is, and waits for its reply (or gives up on it) before sending the next. It sends an `R` or a `W` for each block that the OS's hard disk layer (HDISK) asks the driver for, with the same block numbers as the ProFile driver sends to a ProFile. An `R` or `W` that gets no answer is sent again by HDISK (3 tries in all), then the OS sees an I/O error.

## The wire protocol

The frames are binary and start with the byte `0xD5`; the server ignores any
other byte.

```
request: D5 cmd seq b2 b1 b0 crcH crcL                      (8 bytes)
         ... and for 'W': 532 block bytes, crcH crcL
reply:   D5 rcmd status seq b2 b1 b0 lenH lenL payload crcH crcL
```

* `cmd`: `R` read block `b2b1b0`, `W` write it, `I` the image's size;
  `rcmd` is `cmd` in lower case.  `seq` (counted by the driver) and the block
  number come back as they were sent: a late reply to an earlier try is
  recognized by its `seq` and skipped.
* The CRC is Serial FTP's chunk CRC, CRC-16/CCITT-FALSE, over `cmd..b0` of a
  request, over the 532 block bytes, and over `rcmd..payload` of a reply.
* A block is a ProFile block as a drive sends it: the 20-byte tag, then the
  512 data bytes; record N of the image file is block N.  The block numbers
  are the ones the ProFile driver sends (its 5:1 interleave remapping).
* Payloads: `r`: the 532 bytes; `i`: the number of blocks (4 bytes) and
  flags (2 bytes: 1 read-only, 2 the block numbers are not remapped; the
  server never sets 2); `w`: none.
* `status`: 0 ok, 1 bad CRC of the written data (the driver retries at
  once), 2 no such block, 3 read-only (`--disk-read-only`), 4 no disk image
  served, 5 the server's I/O error.
* A request with a bad header CRC, or one cut short, gets no reply: the
  driver's watchdog (2 s with no byte moving) gives up, and the OS's hard disk
  layer sends it again (3 tries in all).
* Stop and wait: one request at a time, so the Lisa never receives more than
  one 541-byte reply at a time, into the driver's own buffer (not the serial
  driver's type-ahead buffer: the Serial Disk does not use Apple's RS-232
  driver at all).
* The server's console shows a summary line when the disk goes quiet
  (`disk: 25 blocks read, 3 written`), with `--debug` a line per block.

## Testing

* [`tests/test_serial_disk.py`](tests/test_serial_disk.py)
  plays the driver against the server over a pty: the frames, errors, other
  bytes in between, the command line, and the tag packing over every block of
  the repository's ProFile image:
  `python3 src/serial-os-driver-experiment/tests/test_serial_disk.py`
* In LisaEm: Serial A set to PseudoTTY, the server on that PseudoTTY, the
  parameter memory with Serial Disk at `#10#1`. Tested: mounting, opening the disk, and
  moving a folder between it and the boot disk in both directions. Not tested
  yet on a real Lisa.
