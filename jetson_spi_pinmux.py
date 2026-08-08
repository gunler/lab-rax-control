#!/usr/bin/env python3
"""Route the Jetson's 40-pin header to SPI1 at runtime, without a device tree.

The Orin Nano ships with pins 19/21/23/24 unrouted: `/dev/spidev0.0` opens, the
SPI controller runs, writes succeed - and the pads are still owned by nobody, so
nothing reaches the header. `pinmux-pins` says it plainly:

    pin 135 (SPI1_MOSI_PZ5): (MUX UNCLAIMED) (GPIO UNCLAIMED)

NVIDIA's answer is jetson-io, which rewrites the device tree and needs a reboot.
On a board that boots its DTB from a partition that path also means pointing
extlinux at a different DTB, which is a boot-time risk to fix a lighting bug.

This is the other answer: write the four pads' pinmux registers directly. The
kernel's spidev driver keeps doing everything else - clocks, transfers, the
ioctls - exactly as before. Nothing here replaces a driver; it only connects the
controller that is already running to the pins it was always meant to use.

The register map comes from JETGPIO by Rubberazer (MIT licensed),
https://github.com/Rubberazer/JETGPIO - specifically the constants in jetgpio.h
and the pad setup at the top of spiOpen() in orin.c. Addresses are facts about
the SoC rather than code, but the work of finding them was somebody else's and
is worth naming.

Everything written here lives in volatile registers: a reboot undoes all of it.
That is the point. `--restore` puts back exactly what was read, and a power
cycle is the fallback if even that goes wrong.

    sudo python3 jetson_spi_pinmux.py --dump       # read only, changes nothing
    sudo python3 jetson_spi_pinmux.py --apply      # route the pads to SPI1
    sudo python3 jetson_spi_pinmux.py --restore    # put back what --apply saved

Needs root: it maps /dev/mem.
"""

import argparse
import json
import mmap
import os
import struct
import sys

PAGE = 4096

# PADCTL_A13 - the pad control block carrying header pins 13/16/18/19/21/22/
# 23/24/26/37 on the Orin family.
PINMUX_BASE = 0x0243D000

# The non-AON GPIO controller. Its per-pin CNF register decides whether the pad
# answers to the GPIO block or to the peripheral behind it.
CNF_BASE = 0x02210000

# Config-register payloads, named as JETGPIO names them: the drive/slew settings
# that go with an output pad and an input pad respectively.
CFG_OUT = 0x01F1F000
CFG_IN = 0x00000000

# (label, pinmux offset, pinmux value, cfg offset, cfg value, cnf offset, cnf bits)
#
# MOSI is the only one the LED strip needs - a WS2812B has no clock line and no
# chip select. The other three are set anyway because the SPI controller drives
# them regardless, and a half-routed bus is a stranger thing to debug than a
# whole one.
SPI1_PADS = (
    ("pin 19  SPI1_MOSI_PZ5", 0x40, 0x00000400, 0x44, CFG_OUT, 0x014A0, 0x3),
    ("pin 21  SPI1_MISO_PZ4", 0x18, 0x00000440, 0x1C, CFG_IN, 0x01480, 0x1),
    ("pin 23  SPI1_SCK_PZ3", 0x28, 0x00000400, 0x2C, CFG_OUT, 0x01460, 0x3),
    ("pin 24  SPI1_CS0_PZ6", 0x08, 0x00000400, 0x0C, CFG_OUT, 0x014C0, 0x3),
)

STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "spi_pinmux_backup.json")


class Mem(object):
    """32-bit reads and writes against physical addresses, via /dev/mem.

    One mapping per page, cached: the four pads sit in two pages between them,
    so this ends up being two mmaps rather than twelve.
    """

    def __init__(self):
        self._fd = os.open("/dev/mem", os.O_RDWR | os.O_SYNC)
        self._pages = {}

    def _page(self, addr):
        base = addr & ~(PAGE - 1)
        if base not in self._pages:
            self._pages[base] = mmap.mmap(self._fd, PAGE, mmap.MAP_SHARED,
                                          mmap.PROT_READ | mmap.PROT_WRITE,
                                          offset=base)
        return self._pages[base], addr - base

    def read(self, addr):
        page, off = self._page(addr)
        return struct.unpack("<I", page[off:off + 4])[0]

    def write(self, addr, value):
        page, off = self._page(addr)
        page[off:off + 4] = struct.pack("<I", value & 0xFFFFFFFF)

    def close(self):
        for page in self._pages.values():
            page.close()
        self._pages = {}
        os.close(self._fd)


def addresses():
    """Every (label, kind, address) this script touches, in order."""
    out = []
    for label, pmo, _pmv, cfgo, _cfgv, cnfo, _cnfb in SPI1_PADS:
        out.append((label, "pinmux", PINMUX_BASE + pmo))
        out.append((label, "cfg", PINMUX_BASE + cfgo))
        out.append((label, "cnf", CNF_BASE + cnfo))
    return out


def dump(mem):
    print("%-24s %-7s %-12s %s" % ("pad", "reg", "adress", "värde"))
    for label, kind, addr in addresses():
        print("%-24s %-7s 0x%08x   0x%08x" % (label, kind, addr, mem.read(addr)))


def apply_pads(mem):
    # Read everything before writing anything, so a backup exists even if a
    # later write faults.
    before = {"0x%08x" % addr: mem.read(addr) for _l, _k, addr in addresses()}

    # Never overwrite an existing backup. Once this runs at every boot - which
    # is what it is for - the second run would otherwise save the values the
    # first run wrote, and --restore would put back the state it was meant to
    # undo. The first capture is the only one worth keeping.
    if os.path.exists(STATE_PATH):
        print("behåller befintlig backup i %s" % STATE_PATH)
    else:
        with open(STATE_PATH, "w") as f:
            json.dump(before, f, indent=2, sort_keys=True)
        print("sparade ursprungsvärden i %s" % STATE_PATH)

    for label, pmo, pmv, cfgo, cfgv, cnfo, cnfb in SPI1_PADS:
        mem.write(PINMUX_BASE + pmo, pmv)
        mem.write(PINMUX_BASE + cfgo, cfgv)
        # Read-modify-write: the rest of this register belongs to the GPIO
        # block and is none of our business.
        cnf_addr = CNF_BASE + cnfo
        mem.write(cnf_addr, mem.read(cnf_addr) | cnfb)
        print("routade %s" % label)


def restore(mem):
    try:
        with open(STATE_PATH) as f:
            saved = json.load(f)
    except (OSError, ValueError) as e:
        print("ingen sparad backup att återställa från: %s" % e)
        return 1

    for addr_text, value in sorted(saved.items()):
        mem.write(int(addr_text, 16), value)
    print("återställde %d register från %s" % (len(saved), STATE_PATH))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dump", action="store_true",
                       help="skriv ut nuvarande registervärden, ändra ingenting")
    group.add_argument("--apply", action="store_true",
                       help="routa pinne 19/21/23/24 till SPI1")
    group.add_argument("--restore", action="store_true",
                       help="skriv tillbaka värdena som --apply sparade")
    args = parser.parse_args()

    if os.geteuid() != 0:
        print("måste köras som root - /dev/mem", file=sys.stderr)
        return 2

    mem = Mem()
    try:
        if args.dump:
            dump(mem)
            return 0
        if args.apply:
            apply_pads(mem)
            print()
            dump(mem)
            return 0
        return restore(mem)
    finally:
        mem.close()


if __name__ == "__main__":
    sys.exit(main())
