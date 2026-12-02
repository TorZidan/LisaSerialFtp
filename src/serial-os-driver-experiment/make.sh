#!/bin/sh
# make.sh -- build the Serial Disk driver, SYSTEM.CD_Serial Disk, on a PC with
# the Lisa Pascal cross-compiler (https://github.com/TorZidan/LisaPascalCrossCompiler),
# and optionally install it on a Lisa Office System boot disk image.
#
#   1. assemble SerialDiskAsm.text   -> build/SerialDiskAsm.OBJ
#   2. compile  SerialDisk.text      -> build/SerialDisk.OBJ   (the unit SDISK)
#   3. compile  SerialDiskMain.text  -> build/SerialDiskMain.OBJ
#   4. link them, SerialDiskAsm first (its first code, SDJT, is the driver's
#      entry), as Apple linked its configurable drivers: no OSData block
#      (Linker option -O) and code for domain 0 (+F)
#                                    -> build/SYSTEM.CD_Serial Disk.OBJ
#   5. install_serial_disk.py puts the driver on the boot disk image and adds
#      its SYSTEM.CDD entry (LisaEm must not have that image open)
#
#   ./make.sh                 build, and install on the boot disk image
#                             profile-5MB-LOSAndWorkshop3-WithSerialDiskDriver.image
#                             of this folder (if it is there)
#   ./make.sh IMAGE           build, and install on the boot disk image IMAGE
#   ./make.sh build           build only
#   ./make.sh clean           delete build/
#
# Environment:
#   LISA_PASCAL   the LisaPascalCrossCompiler folder (default: next to this
#                 repository, ../../../LisaPascalCrossCompiler)
#   LISA_BOOT     the boot volume folder (default: $LISA_PASCAL/libs/workshop3.0)
#   BUILD_DIR     where the outputs go (default: build)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
LISA_PASCAL=${LISA_PASCAL:-$HERE/../../../LisaPascalCrossCompiler}
BUILD_DIR=${BUILD_DIR:-$HERE/build}
OUT="SYSTEM.CD_Serial Disk"

die() { echo "make.sh: $*" >&2; exit 1; }

cd "$HERE"
DEFAULT_IMAGE="$HERE/profile-5MB-LOSAndWorkshop3-WithSerialDiskDriver.image"
IMAGE=
case "$1" in
  clean) rm -rf "$BUILD_DIR"; echo "deleted $BUILD_DIR/"; exit 0 ;;
  build) ;;
  "")    if [ -f "$DEFAULT_IMAGE" ]; then IMAGE=$DEFAULT_IMAGE
         else echo "make.sh: no $DEFAULT_IMAGE: building only" >&2; fi ;;
  *)     [ -f "$1" ] || die "no disk image $1"
         IMAGE=$(cd "$(dirname "$1")" && pwd)/$(basename "$1") ;;
esac

[ -d "$LISA_PASCAL" ] || die "no compiler at $LISA_PASCAL (set LISA_PASCAL)"
LISA_PASCAL=$(cd "$LISA_PASCAL" && pwd)
[ -f "$LISA_PASCAL/pascal/lpc.py" ] || die "no pascal/lpc.py in $LISA_PASCAL (set LISA_PASCAL)"
command -v python3 > /dev/null || die "python3 is needed"
export LISA_BOOT=${LISA_BOOT:-$LISA_PASCAL/libs/workshop3.0}

mkdir -p "$BUILD_DIR"
BUILD_DIR=$(cd "$BUILD_DIR" && pwd)
cp "$HERE"/*.text "$BUILD_DIR/"

echo "checking 8-character identifier rules in SerialDisk.text (audit_8char.py)"
( cd "$BUILD_DIR" && python3 "$LISA_PASCAL/pascal/audit_8char.py" -q --boot "$LISA_BOOT" SerialDisk ) ||
  die "audit_8char.py found identifier collisions in SerialDisk.text"

echo "assembling SerialDiskAsm.text"
( cd "$BUILD_DIR" && rm -f SerialDiskAsm.OBJ &&
  python3 "$LISA_PASCAL/assembler/assembler.py" SerialDiskAsm '' SerialDiskAsm > asm.log 2>&1 ) ||
  { cat "$BUILD_DIR/asm.log"; die "the assembler failed (see $BUILD_DIR/asm.log)"; }

for u in SerialDisk SerialDiskMain; do
  echo "compiling $u.text"
  ( cd "$BUILD_DIR" && rm -f "$u.OBJ" PROGCOMM.TEXT ./*.I &&
    python3 "$LISA_PASCAL/pascal/lpc.py" "$u" '' "$u" < /dev/null > "compile-$u.log" 2>&1 &&
    [ -f "$u.OBJ" ] ) ||
    { tail -40 "$BUILD_DIR/compile-$u.log"; die "the compilation failed (see $BUILD_DIR/compile-$u.log)"; }
done

echo "linking $OUT"
( cd "$BUILD_DIR" && rm -f "$OUT.OBJ" &&
  python3 "$LISA_PASCAL/linker/lisalinker.py" --no-osdata --domain0 -o "$OUT" \
    -m SerialDisk.map SerialDiskAsm SerialDisk SerialDiskMain > link.log 2>&1 ) ||
  { cat "$BUILD_DIR/link.log"; die "the link failed (see $BUILD_DIR/link.log)"; }
# the driver's entry must be the first code (SDJT: JMP DRIVER)
head -2 "$BUILD_DIR/SerialDisk.map" | grep -q 'module SDJT     \$000000' ||
  die "SDJT is not the first module (see $BUILD_DIR/SerialDisk.map)"
echo "  $(head -1 "$BUILD_DIR/link.log")"
echo "  $BUILD_DIR/$OUT.OBJ: $(wc -c < "$BUILD_DIR/$OUT.OBJ") bytes"

if [ -n "$IMAGE" ]; then
  python3 "$HERE/install_serial_disk.py" --driver "$BUILD_DIR/$OUT.OBJ" \
    --fs-tools "$LISA_PASCAL/file-system-tools" "$IMAGE"
fi
