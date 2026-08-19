#!/usr/bin/env python3
"""fw2patch — ROM patch utility for FreeWili 2 display firmware (FW2Display.uf2).

Applies small, well-understood byte patches to a FW2Display.uf2 image taken
from your own board's SD card. Patch sites are located by scanning for a
unique instruction-byte signature (not by hardcoded file offsets), and every
byte is verified before and after patching. If your firmware build doesn't
match a patch's signature exactly, the tool refuses to touch it.

The input file is never modified; a patched copy is written alongside it.

Usage:
  fw2patch.py list
  fw2patch.py status FW2Display.uf2
  fw2patch.py apply  FW2Display.uf2 -p lightshow-manual [-o OUT.uf2]
  fw2patch.py revert FW2Display.uf2 -p lightshow-manual [-o OUT.uf2]

This is an unofficial community tool, not affiliated with FreeWili.
USE AT YOUR OWN RISK — see README.md for the safety notes and the
flash / revert / recovery procedure before flashing anything.
"""

import argparse
import hashlib
import os
import re
import struct
import sys
from dataclasses import dataclass
from typing import List, Optional, Tuple

__version__ = "0.1.0"

# ---------------------------------------------------------------- UF2 format

UF2_MAGIC0 = 0x0A324655  # "UF2\n"
UF2_MAGIC1 = 0x9E5D5157
UF2_MAGIC_END = 0x0AB16F30
UF2_FLAG_NOT_MAIN_FLASH = 0x00000001
UF2_FLAG_FAMILY_ID = 0x00002000
UF2_BLOCK_SIZE = 512
UF2_MAX_PAYLOAD = 476

# The FreeWili 2 display code image travels under this vendor family id
# ("FWD2" in ASCII). The ~5 MiB asset pack uses a separate family and is
# never touched by this tool.
FW2_DISPLAY_CODE_FAMILY = 0x46574432

# Sanity cap when densifying a family into a flat image for scanning.
MAX_FAMILY_IMAGE = 64 * 1024 * 1024

# Known-good whole-file SHA-256 hashes, purely informational for `status`.
KNOWN_FILE_HASHES = {
    "0d49cdd3ebf4e0068c283da2bd6d141a2cd76f4f1c78ddc3ac6422cfb6a0bdc9":
        "stock FW2Display v07 (as shipped on SD card, 2026-08)",
    "f1fb54694258938b10ccbea3b9ed780f5ceb0df1164d3139c4bdf358d18879a7":
        "FW2Display v07 + lightshow-manual",
}


@dataclass(frozen=True)
class Uf2Block:
    index: int      # block index within the file
    flags: int
    addr: int       # target flash address of this block's payload
    payload_size: int
    family: Optional[int]

    @property
    def file_payload_offset(self) -> int:
        return self.index * UF2_BLOCK_SIZE + 32

    @property
    def flashable(self) -> bool:
        return self.payload_size > 0 and not (self.flags & UF2_FLAG_NOT_MAIN_FLASH)


class PatchError(Exception):
    pass


def parse_uf2(data: bytes) -> List[Uf2Block]:
    if len(data) == 0:
        raise PatchError("file is empty")
    if len(data) % UF2_BLOCK_SIZE != 0:
        raise PatchError(
            f"file size {len(data)} is not a multiple of {UF2_BLOCK_SIZE}"
            " — not a UF2 file")
    blocks = []
    for i in range(len(data) // UF2_BLOCK_SIZE):
        off = i * UF2_BLOCK_SIZE
        m0, m1, flags, addr, psize = struct.unpack_from("<5I", data, off)
        (mend,) = struct.unpack_from("<I", data, off + 508)
        if m0 != UF2_MAGIC0 or m1 != UF2_MAGIC1 or mend != UF2_MAGIC_END:
            raise PatchError(f"block {i}: bad UF2 magic — corrupt or not a UF2 file")
        if psize > UF2_MAX_PAYLOAD:
            raise PatchError(f"block {i}: payload size {psize} exceeds UF2 limit")
        family = None
        if flags & UF2_FLAG_FAMILY_ID:
            (family,) = struct.unpack_from("<I", data, off + 28)
        blocks.append(Uf2Block(i, flags, addr, psize, family))
    return blocks


@dataclass(frozen=True)
class FamilyImage:
    base: int                  # flash address of image[0]
    image: bytes               # dense image (gaps filled with 0xff)
    blocks: List[Uf2Block]     # flashable blocks of this family, file order

    def file_pos_for_addr(self, addr: int) -> int:
        """Map a flash address to its byte position in the .uf2 file.

        When blocks overlap, the last block in file order wins — matching
        how the dense image was built (and how flashing replays blocks).
        """
        for b in reversed(self.blocks):
            if b.addr <= addr < b.addr + b.payload_size:
                return b.file_payload_offset + (addr - b.addr)
        raise PatchError(f"flash address {addr:#x} not covered by any UF2 block")


def build_family_image(data: bytes, blocks: List[Uf2Block],
                       family: int) -> Optional[FamilyImage]:
    fam_blocks = [b for b in blocks if b.family == family and b.flashable]
    if not fam_blocks:
        return None
    lo = min(b.addr for b in fam_blocks)
    hi = max(b.addr + b.payload_size for b in fam_blocks)
    if hi - lo > MAX_FAMILY_IMAGE:
        raise PatchError(
            f"family {family:#010x} spans {hi - lo} bytes — too sparse to scan")
    img = bytearray(b"\xff" * (hi - lo))
    for b in fam_blocks:
        p = data[b.file_payload_offset:b.file_payload_offset + b.payload_size]
        img[b.addr - lo:b.addr - lo + b.payload_size] = p
    return FamilyImage(lo, bytes(img), fam_blocks)


# ------------------------------------------------------------------- patches

@dataclass(frozen=True)
class Site:
    """One patch site, located by scanning for its exact byte signature.

    `stock` is the byte sequence as it appears in unpatched firmware;
    `edits` are (offset-within-signature, patched-byte) pairs. The site is
    found by searching the code image for either the stock or the patched
    form — anything else means an unknown firmware build, and we refuse.
    """
    stock: bytes
    edits: Tuple[Tuple[int, int], ...]
    what: str            # one-line description of the instruction change

    @property
    def patched(self) -> bytes:
        b = bytearray(self.stock)
        for off, val in self.edits:
            b[off] = val
        return bytes(b)


@dataclass(frozen=True)
class Patch:
    name: str
    title: str
    family: int
    sites: Tuple[Site, ...]
    description: str


PATCHES = {
    "lightshow-manual": Patch(
        name="lightshow-manual",
        title="Boot LED light show -> MANUAL (LEDs dark at boot)",
        family=FW2_DISPLAY_CODE_FAMILY,
        sites=(
            Site(
                # Display boot LED init (v07 @ flash 0x100028cc):
                #   movs r3, #0x0a        <- patched immediate: 10 -> 0
                #   mov.w r8, #0x3e8
                #   strb.w r4, [r6, #0x28]
                #   str  r3, [r6, #0x2c]  <- STATE.pattern = r3
                #   add.w r5, r6, #0x33
                # All encodings are position-independent, so the signature
                # survives address shifts between builds.
                stock=bytes.fromhex("0a234ff47a7886f82840f36206f13305"),
                edits=((0, 0x00),),
                what="movs r3,#10 -> movs r3,#0  (boot STATE.pattern: "
                     "BARGRAPH -> MANUAL)",
            ),
        ),
        description=(
            "On firmware v07 the display CPU hardcodes the boot LED pattern to\n"
            "10 (BARGRAPH, the sound-reactive show); the lshowdef setting is\n"
            "never read at boot, so no setting can disable it. This one-byte\n"
            "patch changes the hardcoded boot pattern to 0 (MANUAL), which\n"
            "installs no animation — the LEDs stay dark at power-on until\n"
            "something explicitly drives them. All light-show apps and\n"
            "settings still work normally after boot."
        ),
    ),
}


# ------------------------------------------------------------------ scanning

@dataclass(frozen=True)
class SiteLocation:
    site: Site
    state: str        # "stock" | "applied"
    offset: int       # offset of the signature within the family image


def locate_site(fam: FamilyImage, site: Site) -> SiteLocation:
    # Scan for the signature with the edited byte positions wildcarded, so a
    # site that is neither fully stock nor fully patched is still found and
    # diagnosed as corrupt instead of being mistaken for an unknown build.
    edit_offsets = {off for off, _ in site.edits}
    pattern = b"".join(
        b"." if i in edit_offsets else re.escape(bytes((b,)))
        for i, b in enumerate(site.stock))
    hits = [m.start() for m in re.finditer(pattern, fam.image, re.DOTALL)]
    if not hits:
        raise PatchError(
            "patch site not found in this firmware image.\n"
            "  This build's code doesn't match the byte signature this patch\n"
            "  was verified against (v07). Refusing to guess — nothing was\n"
            "  written. If this is a newer official firmware, the patch needs\n"
            "  to be re-derived for it; please open an issue with your\n"
            "  firmware version.")
    if len(hits) > 1:
        locs = ", ".join(f"{fam.base + o:#x}" for o in hits)
        raise PatchError(
            f"patch signature matched more than once ({locs}) — ambiguous,\n"
            "  refusing to patch this build.")
    offset = hits[0]
    found = fam.image[offset:offset + len(site.stock)]
    if found == site.stock:
        state = "stock"
    elif found == site.patched:
        state = "applied"
    else:
        raise PatchError(
            f"patch site found at flash {fam.base + offset:#x}, but the bytes\n"
            "  at the patch position are neither stock nor patched — this\n"
            "  image looks corrupted or partially patched. Do not flash it.")
    return SiteLocation(site, state, offset)


# ------------------------------------------------------------------ commands

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.exists(b) and os.path.samefile(a, b)
    except OSError:
        return False


def read_input(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise PatchError(f"cannot read {path}: {e}")


def resolve_patches(names: List[str], want_all: bool) -> List[Patch]:
    if want_all:
        return list(PATCHES.values())
    if not names:
        raise PatchError(
            "no patch selected — use -p/--patch NAME (repeatable) or --all.\n"
            "  Available: " + ", ".join(PATCHES))
    out = []
    for n in dict.fromkeys(names):  # dedupe, preserving order
        if n not in PATCHES:
            raise PatchError(
                f"unknown patch {n!r}. Available: " + ", ".join(PATCHES))
        out.append(PATCHES[n])
    return out


def cmd_list(_args) -> int:
    for p in PATCHES.values():
        print(f"{p.name}")
        print(f"  {p.title}")
        for line in p.description.splitlines():
            print(f"    {line}")
        for s in p.sites:
            print(f"  site: {s.what}")
        print()
    return 0


def describe_file(data: bytes, blocks: List[Uf2Block]) -> None:
    digest = sha256(data)
    known = KNOWN_FILE_HASHES.get(digest)
    print(f"file: {len(data)} bytes, {len(blocks)} UF2 blocks")
    print(f"sha256: {digest}" + (f"\n  recognized: {known}" if known else ""))
    fams = {}
    for b in blocks:
        if b.flashable:
            lo, hi, n = fams.get(b.family, (None, None, 0))
            lo = b.addr if lo is None else min(lo, b.addr)
            hi = b.addr + b.payload_size if hi is None else max(hi, b.addr + b.payload_size)
            fams[b.family] = (lo, hi, n + 1)
    for fam, (lo, hi, n) in sorted(fams.items(), key=lambda kv: kv[1][0]):
        tag = "  <- display code (patch target)" if fam == FW2_DISPLAY_CODE_FAMILY else ""
        fid = f"{fam:#010x}" if fam is not None else "none"
        print(f"family {fid}: {n} blocks, flash {lo:#x}..{hi:#x}{tag}")


def cmd_status(args) -> int:
    data = read_input(args.file)
    blocks = parse_uf2(data)
    describe_file(data, blocks)
    print()
    for p in PATCHES.values():
        fam = build_family_image(data, blocks, p.family)
        if fam is None:
            print(f"{p.name}: family {p.family:#010x} not present — not a "
                  "FW2Display image?")
            continue
        try:
            locs = [locate_site(fam, s) for s in p.sites]
        except PatchError as e:
            print(f"{p.name}: {e}")
            continue
        state = ("applied" if all(l.state == "applied" for l in locs)
                 else "stock" if all(l.state == "stock" for l in locs)
                 else "PARTIAL — inconsistent, do not flash")
        where = ", ".join(f"{fam.base + l.offset:#x}" for l in locs)
        print(f"{p.name}: {state}  (site at flash {where})")
    return 0


def plan_edits(data: bytes, blocks: List[Uf2Block], patches: List[Patch],
               revert: bool) -> List[Tuple[int, int, int, int]]:
    """Return byte edits as (file_pos, flash_addr, old, new), validated."""
    edits = []
    need, target = ("applied", "stock") if revert else ("stock", "applied")
    verb = "revert" if revert else "apply"
    for p in patches:
        fam = build_family_image(data, blocks, p.family)
        if fam is None:
            raise PatchError(
                f"family {p.family:#010x} not present in this file — this does\n"
                "  not look like a FW2Display.uf2 image.")
        for s in p.sites:
            loc = locate_site(fam, s)
            if loc.state == target:
                raise PatchError(
                    f"{p.name}: already {target} — nothing to {verb}.")
            if loc.state != need:
                raise PatchError(f"{p.name}: unexpected state {loc.state!r}")
            for rel, patched_val in s.edits:
                addr = fam.base + loc.offset + rel
                pos = fam.file_pos_for_addr(addr)
                old = s.stock[rel] if not revert else patched_val
                new = patched_val if not revert else s.stock[rel]
                if data[pos] != old:
                    raise PatchError(
                        f"internal consistency check failed at file offset "
                        f"{pos:#x}: expected {old:#04x}, found {data[pos]:#04x}")
                edits.append((pos, addr, old, new))
    return edits


def verify_output(orig: bytes, out: bytes,
                  edits: List[Tuple[int, int, int, int]],
                  patches: List[Patch], revert: bool) -> None:
    """Independently confirm the output differs in exactly the planned bytes
    and that every patch site now reads back in its intended state."""
    if len(out) != len(orig):
        raise PatchError("verification failed: output size changed")
    expected = bytearray(orig)
    for pos, _addr, old, new in edits:
        if orig[pos] != old:
            raise PatchError(
                f"verification failed: input byte at {pos:#x} is not {old:#04x}")
        if out[pos] != new:
            raise PatchError(
                f"verification failed: planned edit at {pos:#x} missing")
        expected[pos] = new
    if bytes(expected) != bytes(out):
        raise PatchError(
            "verification failed: output differs from input beyond the "
            "planned edits")
    want = "stock" if revert else "applied"
    out_blocks = parse_uf2(out)
    for p in patches:
        fam = build_family_image(out, out_blocks, p.family)
        if fam is None:
            raise PatchError(
                f"verification failed: family {p.family:#010x} missing "
                "from output")
        for s in p.sites:
            if locate_site(fam, s).state != want:
                raise PatchError(
                    f"verification failed: {p.name} does not read back as {want}")


def cmd_apply(args, revert: bool = False) -> int:
    verb = "revert" if revert else "apply"
    patches = resolve_patches(args.patch, args.all)
    data = read_input(args.file)
    blocks = parse_uf2(data)

    out_path = args.output
    if out_path is None:
        stem, ext = os.path.splitext(args.file)
        out_path = f"{stem}.{'reverted' if revert else 'patched'}{ext or '.uf2'}"
    if os.path.abspath(out_path) == os.path.abspath(args.file) or \
            _same_file(args.file, out_path):
        raise PatchError("output path equals input path — refusing to modify "
                         "the input file in place.")
    if os.path.exists(out_path) and not args.force:
        raise PatchError(f"output file {out_path} already exists "
                         "(use --force to overwrite).")

    edits = plan_edits(data, blocks, patches, revert)

    out = bytearray(data)
    for pos, _addr, _old, new in edits:
        out[pos] = new
    verify_output(data, out, edits, patches, revert)

    # Write to a temp file, read it back, and only then rename into place —
    # a failed or corrupt write never leaves a flashable file at out_path.
    tmp_path = f"{out_path}.tmp{os.getpid()}"
    try:
        with open(tmp_path, "wb") as f:
            f.write(out)
        if read_input(tmp_path) != out:
            raise PatchError("read-back of the written file does not match — "
                             "bad disk write; nothing was left at the output "
                             "path.")
        os.replace(tmp_path, out_path)
    except OSError as e:
        raise PatchError(f"cannot write {out_path}: {e}")
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    print(f"{verb} ok: {', '.join(p.name for p in patches)}")
    for pos, addr, old, new in edits:
        print(f"  flash {addr:#x} (file offset {pos:#x}): "
              f"{old:#04x} -> {new:#04x}")
    out_digest = sha256(out)
    print(f"  input  sha256 {sha256(data)}")
    print(f"  output sha256 {out_digest}  -> {out_path}")
    known = KNOWN_FILE_HASHES.get(out_digest)
    if known:
        print(f"  output recognized: {known}")
    else:
        print("  output hash not in the known-good table (expected for "
              "builds other than v07)")
    print("verified: output differs from input in exactly the bytes above.")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="fw2patch.py",
        description=__doc__.split("\n\n")[0],
        epilog="Unofficial community tool — use at your own risk. "
               "Read README.md before flashing.")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="list available patches")

    p_status = sub.add_parser("status", help="show file info and patch states")
    p_status.add_argument("file", help="FW2Display.uf2 to inspect")

    for name, help_ in (("apply", "apply patches to a copy of the file"),
                        ("revert", "restore stock bytes on a copy of the file")):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("file", help="input .uf2 (never modified)")
        sp.add_argument("-p", "--patch", action="append", default=[],
                        metavar="NAME", help="patch name (repeatable); "
                        "see `list`")
        sp.add_argument("--all", action="store_true",
                        help="select all known patches")
        sp.add_argument("-o", "--output", metavar="OUT",
                        help="output path (default: <input>.patched.uf2 / "
                        "<input>.reverted.uf2)")
        sp.add_argument("--force", action="store_true",
                        help="overwrite an existing output file")

    args = ap.parse_args(argv)
    try:
        if args.command == "list":
            return cmd_list(args)
        if args.command == "status":
            return cmd_status(args)
        if args.command == "apply":
            return cmd_apply(args)
        if args.command == "revert":
            return cmd_apply(args, revert=True)
    except PatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
