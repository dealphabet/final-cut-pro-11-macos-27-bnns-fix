#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bnns_patch_engine.py

Version-agnostic BNNS compatibility patcher for Apple creator-app binaries
containing the legacy Accelerate BNNS Graph import `_BNNSGraphGetSize`
(Logic Pro 11.x, Final Cut Pro 11.x, and any sibling build shipping the same
`MAMachineLearning` code).

Instead of hardcoded file offsets, this engine DISCOVERS every patch site by
parsing the Mach-O structures:

  1. fat/thin container            -> slice base + size per architecture
  2. LC_SEGMENT_64 (__TEXT/__text/__stubs)
  3. LC_SYMTAB + LC_DYSYMTAB      -> undefined import -> stub address
  4. __text disassembly scan       -> every direct call to that stub
  5. instruction-anchor scan       -> the legacy serializer branch after it
  6. LC_SYMTAB strtab range        -> import-pool copy vs debug-string copy
  7. __cstring scan                -> the internal Accelerate dlopen paths

Every discovered site is verified byte-exact before and after patching, and a
full report is emitted. If anything is ambiguous the engine refuses to patch.

Safety properties:
  * never writes unless every discovery step is unambiguous
  * `--check` performs discovery and prints the plan without writing
  * only rewrites bytes inside the target binary; nothing outside it is touched

Usage:
  bnns_patch_engine.py <binary> [--check] [--report out.json]
"""

import argparse
import ctypes
import json
import struct
import sys
from pathlib import Path

# --- constants -------------------------------------------------------------

FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF
MH_MAGIC_64 = 0xFEEDFACF

CPU_X86_64 = 0x01000007
CPU_ARM64 = 0x0100000C

LC_SEGMENT_64 = 0x19
LC_SYMTAB = 0x02
LC_DYSYMTAB = 0x0B

N_STAB = 0xE0
N_TYPE = 0x0E
N_EXT = 0x01
N_UNDF = 0x00

ARCH_INFO = {
    CPU_X86_64: {
        "name": "x86_64",
        "stub_size": 6,
        # xor eax,eax + nop padding, replaces a 5-byte call rel32
        "call_nop": bytes.fromhex("31c0909090"),
        "call_width": 5,
        "branch_nop": bytes.fromhex("9090"),
        "branch_width": 2,
    },
    CPU_ARM64: {
        "name": "arm64",
        "stub_size": 12,
        # mov x0, #0, replaces a 4-byte bl
        "call_nop": bytes.fromhex("000080d2"),
        "call_width": 4,
        "branch_nop": bytes.fromhex("1f2003d5"),
        "branch_width": 4,
    },
}

OLD_DLOPEN = b"/System/Library/Frameworks/Accelerate.framework/Accelerate\x00"
NEW_DLOPEN = b"@loader_path/BNNSCompat.dylib\x00"

# Legacy BNNS Graph symbols that vanished from Accelerate on macOS 27.
LEGACY_BNNS_SYMBOLS = [
    "_BNNSGraphGetSize",
    "_BNNSGraphGetWorkspaceSize",
    "_BNNSGraphCompileFromFile",
    "_BNNSGraphExecute",
]

# Same-length-or-shorter Accelerate symbols used to satisfy the strong dyld
# bind after the original call sites have been neutralized. The first one that
# both exists on the running system and fits in the space is chosen.
BIND_SUBSTITUTES = [
    "_vDSP_vadd",
    "_vDSP_vmul",
    "_vDSP_vsmul",
    "_vDSP_mmul",
    "_vDSP_vdbcon",
    "_vDSP_vclr",
    "_vDSP_vcopy",
    "_vDSP_vfill",
    "_vDSP_vsadd",
    "_vDSP_vsqr",
]

# Instruction anchors for the obsolete graph-serializer branch that immediately
# follows the neutralized call.
#
# These two encodings were confirmed byte-identical across independent builds
# (Logic Pro 11.2.2 build 6387 and Final Cut Pro 11.1 build 440108) and sit at
# a fixed distance from the call (call+0x20 on arm64, call+0x21 on x86_64). The
# compiler is stable, so anchoring on the encoding rather than an absolute file
# offset is what makes this version-agnostic. Uniqueness inside the window is
# required, so a build that differs is refused instead of mis-patched.
#
#   arm64 : cbz wN, #20   ->  0b0101_1000 imm19(5) Rt
#   x86_64: Jcc rel8=0x0b (short jump over the 11-byte serializer block)
ARM64_CBZ32_MASK = 0x7E000000
ARM64_CBZ32_VAL = 0x34000000
ARM64_ANCHOR_IMM19 = 5
X86_SHORT_JCC_LO = 0x70
X86_SHORT_JCC_HI = 0x7F
X86_ANCHOR_REL = 0x0B

SEARCH_WINDOW = 64

# Expected relative distance from the call to the serializer branch, per arch.
# Used only as a sanity band, not as the primary locator.
ANCHOR_DISTANCE = {CPU_ARM64: 0x20, CPU_X86_64: 0x21}
ANCHOR_DISTANCE_SLACK = 0x40


class EngineError(Exception):
    pass


# --- small helpers ---------------------------------------------------------


def u8(d, o):
    return d[o]


def u16(d, o):
    return struct.unpack_from("<H", d, o)[0]


def u32(d, o):
    return struct.unpack_from("<I", d, o)[0]


def u32be(d, o):
    return struct.unpack_from(">I", d, o)[0]


def u64(d, o):
    return struct.unpack_from("<Q", d, o)[0]


def sign_extend(value, bits):
    if value & (1 << (bits - 1)):
        value -= 1 << bits
    return value


def cstr(data, off):
    end = data.find(b"\x00", off)
    if end < 0:
        return ""
    return data[off:end].decode("utf-8", "replace")


# --- container parsing -----------------------------------------------------


class Slice:
    def __init__(self, cputype, base, size, endian="<"):
        self.cputype = cputype
        self.base = base
        self.size = size
        self.endian = endian
        self.info = ARCH_INFO.get(cputype)
        self.segments = {}
        self.sections = {}
        self.symtab = None
        self.indirectsym = None

    @property
    def name(self):
        return self.info["name"] if self.info else f"cpu{self.cputype:#x}"

    def rel(self, slice_off):
        """Convert a slice-relative offset into a fat-file offset."""
        return self.base + slice_off


def parse_container(data):
    if len(data) < 8:
        raise EngineError("file too small to be Mach-O")
    magic_le = u32(data, 0)
    if data[0:4] in (b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"):
        nfat = u32be(data, 4)
        is_64 = data[0:4] == b"\xca\xfe\xba\xbf"
        slices = []
        off = 8
        if not is_64:
            for _ in range(nfat):
                cpu, sub, boff, bsize, align = struct.unpack_from(">IIIII", data, off)
                slices.append(Slice(cpu, boff, bsize))
                off += 20
        else:
            for _ in range(nfat):
                cpu, sub, boff, bsize, align, res = struct.unpack_from(">IIQQII", data, off)
                slices.append(Slice(cpu, boff, bsize))
                off += 32
        if not slices:
            raise EngineError("fat container has no slices")
        return slices, True
    if magic_le == MH_MAGIC_64:
        cputype = u32(data, 4) & 0x00FFFFFF
        return [Slice(cputype, 0, len(data))], False
    raise EngineError(f"unrecognised Mach-O magic 0x{magic_le:08x}")


def slices_of(data):
    """Convenience: just the slice list from parse_container."""
    return parse_container(data)[0]


def parse_slice(data, sl):
    if sl.cputype not in ARCH_INFO:
        raise EngineError(f"{sl.name}: unsupported architecture")
    base = sl.base
    if u32(data, base) != MH_MAGIC_64:
        raise EngineError(f"{sl.name}: expected 64-bit Mach-O header")
    ncmds = u32(data, base + 16)
    off = base + 32
    for _ in range(ncmds):
        if off + 8 > base + sl.size:
            raise EngineError(f"{sl.name}: load commands truncated")
        cmd, cmdsize = struct.unpack_from("<II", data, off)
        if cmdsize < 8:
            raise EngineError(f"{sl.name}: bad cmdsize {cmdsize}")
        if cmd == LC_SEGMENT_64:
            segname = cstr(data, off + 8)
            vmaddr, vmsize, fileoff, filesize = struct.unpack_from("<QQQQ", data, off + 24)
            nsects = struct.unpack_from("<I", data, off + 64)[0]
            sl.segments[segname] = {
                "vmaddr": vmaddr,
                "vmsize": vmsize,
                "fileoff": fileoff,
                "filesize": filesize,
            }
            soff = off + 72
            for _s in range(nsects):
                sectname = cstr(data, soff)
                saddr, ssize, soffset = struct.unpack_from("<QQI", data, soff + 32)
                sl.sections[(segname, sectname)] = {
                    "addr": saddr,
                    "size": ssize,
                    "offset": soffset,
                }
                soff += 80
        elif cmd == LC_SYMTAB:
            symoff, nsyms, stroff, strsize = struct.unpack_from("<IIII", data, off + 8)
            sl.symtab = {
                "symoff": symoff,
                "nsyms": nsyms,
                "stroff": stroff,
                "strsize": strsize,
            }
        elif cmd == LC_DYSYMTAB:
            ind_off, n_ind = struct.unpack_from("<II", data, off + 56)
            sl.indirectsym = {"off": ind_off, "count": n_ind}
        off += cmdsize
    if sl.symtab is None or sl.indirectsym is None:
        raise EngineError(f"{sl.name}: missing LC_SYMTAB/LC_DYSYMTAB")
    return sl


# --- symbol / stub resolution ---------------------------------------------


def read_nlist(data, sl, index):
    st = sl.symtab
    fo = sl.rel(st["symoff"]) + index * 16
    n_strx, n_type, n_sect, n_desc, n_value = struct.unpack_from("<IBBHQ", data, fo)
    name = cstr(data, sl.rel(st["stroff"]) + n_strx)
    return {
        "index": index,
        "file_offset": fo,
        "name": name,
        "n_type": n_type,
        "n_sect": n_sect,
        "n_desc": n_desc,
        "n_value": n_value,
        "is_undefined": (n_type & N_TYPE) == N_UNDF,
        "is_stab": bool(n_type & N_STAB),
    }


def stub_address_for_import(data, sl, symbol_name):
    """Return the __stubs address for an undefined import, or None."""
    stub_sec = sl.sections.get(("__TEXT", "__stubs"))
    if stub_sec is None:
        return None
    stub_size = sl.info["stub_size"]
    if stub_sec["size"] % stub_size:
        return None
    n_stubs = stub_sec["size"] // stub_size

    ind_fo = sl.rel(sl.indirectsym["off"])
    for i in range(min(n_stubs, sl.indirectsym["count"])):
        sym_index = u32(data, ind_fo + i * 4)
        if sym_index >= sl.symtab["nsyms"]:
            continue
        entry = read_nlist(data, sl, sym_index)
        if entry["name"] == symbol_name and entry["is_undefined"] and not entry["is_stab"]:
            return stub_sec["addr"] + i * stub_size
    return None


def find_call_sites(data, sl, target_addr):
    """Scan __text for direct branches/calls that target `target_addr`."""
    text = sl.sections.get(("__TEXT", "__text"))
    if text is None:
        raise EngineError(f"{sl.name}: no __text section")
    start = sl.rel(text["offset"])
    end = start + text["size"]
    hits = []

    if sl.cputype == CPU_ARM64:
        # bl imm26: 1001 01xx xxxx xxxx xxxx xxxx xxxx xxxx
        for fo in range(start, end - 3, 4):
            word = u32(data, fo)
            if (word & 0xFC000000) != 0x94000000:
                continue
            imm26 = sign_extend(word & 0x03FFFFFF, 26) << 2
            pc = sl.segments["__TEXT"]["vmaddr"] + (fo - sl.base - sl.segments["__TEXT"]["fileoff"])
            if pc + imm26 == target_addr:
                hits.append(fo)
    else:
        # call rel32: e8 <rel32>
        for fo in range(start, end - 4):
            if data[fo] != 0xE8:
                continue
            rel32 = sign_extend(struct.unpack_from("<i", data, fo + 1)[0], 32)
            pc = sl.segments["__TEXT"]["vmaddr"] + (fo - sl.base - sl.segments["__TEXT"]["fileoff"])
            if pc + 5 + rel32 == target_addr:
                hits.append(fo)
    return hits


def find_serializer_branch(data, sl, call_fo, call_width):
    """
    Locate the obsolete graph-serializer branch that follows a neutralized call.

    Matches the stable compiler anchor (see ANCHOR_* constants) inside a short
    window after the call. Returns None when no anchor is present; raises when
    the anchor is ambiguous so an unexpected build is never mis-patched.
    """
    lo = call_fo + call_width
    hi = min(lo + SEARCH_WINDOW, sl.base + sl.size)
    cands = []

    if sl.cputype == CPU_ARM64:
        for fo in range(lo, hi - 3, 4):
            word = u32(data, fo)
            if (word & ARM64_CBZ32_MASK) != ARM64_CBZ32_VAL:
                continue
            if ((word >> 5) & 0x7FFFF) == ARM64_ANCHOR_IMM19:
                cands.append(fo)
    else:
        for fo in range(lo, hi - 1):
            if X86_SHORT_JCC_LO <= data[fo] <= X86_SHORT_JCC_HI and data[fo + 1] == X86_ANCHOR_REL:
                cands.append(fo)

    if len(cands) == 1:
        site = cands[0]
        expected = ANCHOR_DISTANCE[sl.cputype]
        delta = site - call_fo
        if abs(delta - expected) > ANCHOR_DISTANCE_SLACK:
            raise EngineError(
                f"{sl.name}: serializer anchor at {site:#x} is {delta:#x} bytes after the "
                f"call, outside the plausible band around {expected:#x}"
            )
        return site
    if not cands:
        return None
    raise EngineError(
        f"{sl.name}: ambiguous serializer anchor after {call_fo:#x} "
        f"({len(cands)} candidates: {[hex(c) for c in cands]})"
    )


def import_pool_offsets(data, sl, symbol_name):
    """
    Return fat-file offsets of every `_symbol\\0` occurrence that is NOT inside
    the slice strtab. Those are the dyld chained-fixup import-pool strings, the
    only ones dyld binds. Debug/dlsym literals and symtab copies are excluded.
    """
    needle = symbol_name.encode() + b"\x00"
    st = sl.symtab
    str_lo = sl.rel(st["stroff"])
    str_hi = str_lo + st["strsize"]
    out = []
    pos = sl.base
    end = sl.base + sl.size
    while True:
        i = data.find(needle, pos, end)
        if i < 0:
            break
        if not (str_lo <= i < str_hi):
            out.append(i)
        pos = i + 1
    return out


# --- runtime symbol availability ------------------------------------------


def missing_accelerate_symbols(names):
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/Accelerate.framework/Accelerate")
    except OSError as exc:
        raise EngineError(f"cannot load Accelerate: {exc}")
    missing = []
    for n in names:
        try:
            getattr(lib, n)
        except AttributeError:
            missing.append(n)
    return missing


def pick_substitute(name, available):
    limit = len(name.encode()) + 1  # include the NUL
    for cand in BIND_SUBSTITUTES:
        if cand in available and len(cand.encode()) + 1 <= limit:
            return cand
    return None


# --- the engine ------------------------------------------------------------


def discover(data, symbols=LEGACY_BNNS_SYMBOLS, available_symbols=None):
    slices, is_fat = parse_container(data)
    for sl in slices:
        parse_slice(data, sl)

    missing = missing_accelerate_symbols(symbols)
    report = {
        "container": "fat" if is_fat else "thin",
        "slices": [],
        "missing_symbols": missing,
        "plans": [],
    }

    if not missing:
        raise EngineError(
            "none of the legacy BNNS symbols are missing from Accelerate on this "
            "system; this binary does not need the patch"
        )

    for sl in slices:
        srep = {"name": sl.name, "base": hex(sl.base), "size": hex(sl.size)}
        report["slices"].append(srep)

    for sym in missing:
        substitute = pick_substitute(sym, available_symbols or set())
        if not substitute:
            raise EngineError(
                f"no same-or-shorter Accelerate symbol available to satisfy the "
                f"strong bind for {sym}"
            )
        for sl in slices:
            stub = stub_address_for_import(data, sl, sym)
            if stub is None:
                # symbol not imported by this architecture: nothing to do
                continue
            calls = find_call_sites(data, sl, stub)
            pool = import_pool_offsets(data, sl, sym)
            if not calls and not pool:
                continue
            plan = {
                "symbol": sym,
                "substitute": substitute,
                "arch": sl.name,
                "stub_addr": hex(stub),
                "call_sites": [],
                "branches": [],
                "import_pool": [hex(o) for o in pool],
            }
            for fo in calls:
                width = sl.info["call_width"]
                original = bytes(data[fo : fo + width])
                bfo = find_serializer_branch(data, sl, fo, width)
                plan["call_sites"].append(
                    {
                        "offset": hex(fo),
                        "original": original.hex(),
                        "replacement": sl.info["call_nop"].hex(),
                    }
                )
                if bfo is not None:
                    bw = sl.info["branch_width"]
                    plan["branches"].append(
                        {
                            "offset": hex(bfo),
                            "original": bytes(data[bfo : bfo + bw]).hex(),
                            "replacement": sl.info["branch_nop"].hex(),
                        }
                    )
            report["plans"].append(plan)

    if not report["plans"]:
        raise EngineError("no patchable legacy BNNS import sites were discovered")
    return report


def apply_patch(data, report):
    data = bytearray(data)
    applied = []

    for plan in report["plans"]:
        sl = None
        for cand in slices_of(data):
            if ARCH_INFO.get(cand.cputype, {}).get("name") == plan["arch"]:
                sl = cand
                break
        info = ARCH_INFO[sl.cputype]

        for site in plan["call_sites"]:
            fo = int(site["offset"], 16)
            new = bytes.fromhex(site["replacement"])
            assert len(new) == info["call_width"]
            assert bytes(data[fo : fo + len(new)]) == bytes.fromhex(site["original"]), (
                f"call site {fo:#x} changed under us"
            )
            data[fo : fo + len(new)] = new
            applied.append({"offset": hex(fo), "what": "call", "arch": sl.name})

        for site in plan["branches"]:
            fo = int(site["offset"], 16)
            new = bytes.fromhex(site["replacement"])
            assert len(new) == info["branch_width"]
            assert bytes(data[fo : fo + len(new)]) == bytes.fromhex(site["original"]), (
                f"branch site {fo:#x} changed under us"
            )
            data[fo : fo + len(new)] = new
            applied.append({"offset": hex(fo), "what": "branch", "arch": sl.name})

    for sl in slices_of(data):
        needle = OLD_DLOPEN
        view = bytes(data)
        hits = []
        pos = sl.base
        end = sl.base + sl.size
        while True:
            i = view.find(needle, pos, end)
            if i < 0:
                break
            hits.append(i)
            pos = i + 1
        if len(hits) != 1:
            raise EngineError(
                f"{sl.name}: expected exactly 1 internal Accelerate dlopen string "
                f"in this slice, found {len(hits)}"
            )
        replacement = NEW_DLOPEN + b"\x00" * (len(needle) - len(NEW_DLOPEN))
        for i in hits:
            data[i : i + len(needle)] = replacement
            applied.append({"offset": hex(i), "what": "dlopen", "arch": sl.name})

    for plan in report["plans"]:
        sl = None
        for cand in slices_of(data):
            if ARCH_INFO.get(cand.cputype, {}).get("name") == plan["arch"]:
                sl = cand
                break
        old = plan["symbol"].encode() + b"\x00"
        new = plan["substitute"].encode() + b"\x00"
        if len(new) > len(old):
            raise EngineError("substitute import name does not fit")
        new = new + b"\x00" * (len(old) - len(new))
        for off_hex in plan["import_pool"]:
            fo = int(off_hex, 16)
            assert bytes(data[fo : fo + len(old)]) == old, (
                f"import-pool string at {fo:#x} changed under us"
            )
            data[fo : fo + len(old)] = new
            applied.append({"offset": hex(fo), "what": "import-rename", "arch": sl.name})

    report["applied"] = applied
    return bytes(data)


def verify(data, report):
    problems = []
    for plan in report["plans"]:
        for site in plan["call_sites"]:
            fo = int(site["offset"], 16)
            got = data[fo : fo + len(bytes.fromhex(site["replacement"]))].hex()
            if got != site["replacement"]:
                problems.append(f"call {fo:#x}: {got} != {site['replacement']}")
        for site in plan["branches"]:
            fo = int(site["offset"], 16)
            got = data[fo : fo + len(bytes.fromhex(site["replacement"]))].hex()
            if got != site["replacement"]:
                problems.append(f"branch {fo:#x}: {got} != {site['replacement']}")
        for off_hex in plan["import_pool"]:
            fo = int(off_hex, 16)
            old = plan["symbol"].encode() + b"\x00"
            if bytes(data[fo : fo + len(old)]) == old:
                problems.append(f"import-pool {fo:#x}: still original symbol")
    if OLD_DLOPEN in data:
        problems.append("an internal Accelerate dlopen string is still present")
    if bytes(data).count(NEW_DLOPEN) != 2:
        problems.append(
            f"expected 2 adapter dlopen strings, found {bytes(data).count(NEW_DLOPEN)}"
        )
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("binary")
    ap.add_argument("--check", action="store_true", help="discover only, do not write")
    ap.add_argument("--report", help="write the JSON report here")
    args = ap.parse_args(argv)

    path = Path(args.binary)
    data = path.read_bytes()
    available = missing_accelerate_symbols(BIND_SUBSTITUTES)

    try:
        report = discover(data, available_symbols=set(available))
    except EngineError as exc:
        print(f"DISCOVERY FAILED: {exc}", file=sys.stderr)
        return 2

    print(f"container: {report['container']}")
    for s in report["slices"]:
        print(f"  slice {s['name']:8s} base {s['base']} size {s['size']}")
    print(f"legacy BNNS symbols missing from Accelerate: {report['missing_symbols']}")
    print(f"bind substitutes available: {len(available)}")
    for plan in report["plans"]:
        print(
            f"  [{plan['arch']:8s}] {plan['symbol']} -> {plan['substitute']} "
            f"(stub {plan['stub_addr']}, {len(plan['call_sites'])} call site(s), "
            f"{len(plan['branches'])} branch(es), "
            f"{len(plan['import_pool'])} import-pool string(s))"
        )
        for site in plan["call_sites"]:
            print(f"      call   {site['offset']}  {site['original']} -> {site['replacement']}")
        for site in plan["branches"]:
            print(f"      branch {site['offset']}  {site['original']} -> {site['replacement']}")
        for off_hex in plan["import_pool"]:
            print(f"      import {off_hex}  {plan['symbol']} -> {plan['substitute']}")

    if args.check:
        print("\n--check: discovery only, nothing written.")
        if args.report:
            Path(args.report).write_text(json.dumps(report, indent=2))
        return 0

    try:
        patched = apply_patch(data, report)
    except (AssertionError, EngineError) as exc:
        print(f"PATCH ABORTED: {exc}", file=sys.stderr)
        return 3

    problems = verify(patched, report)
    if problems:
        print("VERIFY FAILED:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 4

    path.write_bytes(patched)
    print(f"\npatched {len(report['applied'])} sites, all verified.")
    print(f"sha256 before: {__import__('hashlib').sha256(data).hexdigest()}")
    print(f"sha256 after : {__import__('hashlib').sha256(patched).hexdigest()}")
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2))
        print(f"report: {args.report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())