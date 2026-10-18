# Apple creator apps on macOS 27 — BNNS compatibility patch

Fixes Apple creator apps that **abort at launch** on macOS 27 with:

```text
Termination Reason: Namespace DYLD, Code 4, Symbol missing
Symbol not found: _BNNSGraphGetSize
Referenced from: .../MAMachineLearning.framework/Versions/A/MAMachineLearning
Expected in:     .../Accelerate.framework/Versions/A/Accelerate
(terminated at launch; ignore backtrace)
```

macOS 27 removed the legacy BNNS Graph CPU API that Logic Pro 11.x and Final
Cut Pro 11.x were compiled against, so `dyld` refuses to load them at all.

## Supported builds

| App | Versions | Notes |
|---|---|---|
| Logic Pro | 11.1.2, 11.2.x | verified: 11.1.2 (6162) and 11.2.2 (6387) |
| Final Cut Pro | 11.0.x, 11.1, 11.2 | verified: 11.1 (440108) |

Other point releases are handled automatically — see *How it works*.
Trial, standalone, and Creator Studio installs are all fine; the patcher finds
the app itself.

## Quick start

1. Back up your libraries/projects. The original app is never touched, but your
   work still needs its own backup.
2. Make sure you have free disk space roughly equal to the app (Final Cut Pro is
   ~5.9 GB; the patcher works on a full copy).
3. Double-click **`BNNS-Patcher.command`**.
4. Launch the patched copy from the Desktop via right-click → Open.
5. Open a **duplicate** of your library/project, exercise an ML feature, then
   read `/tmp/BNNSCompat.log`.

To see whether a build is affected without changing anything:

```bash
./BNNS-Patcher.command --check
```

To patch an app somewhere else:

```bash
APP_OVERRIDE="/path/to/Some App.app" ./BNNS-Patcher.command
PATCH_DEST="/path/to/output.app"     APP_OVERRIDE="..." ./BNNS-Patcher.command
```

## How it works

macOS 27 dropped `BNNSGraphGetSize` and friends from Accelerate. These apps load
the old symbols through their private `MAMachineLearning` framework.

Rather than hardcoding byte offsets — which breaks on every point release —
`bnns_patch_engine.py` **discovers** every patch site by parsing Mach-O:

1. fat/thin container → slice base and size per architecture
2. `LC_SEGMENT_64` → `__TEXT`, `__text`, `__stubs`
3. `LC_SYMTAB` + `LC_DYSYMTAB` → undefined BNNS import → its `__stubs` address
4. `__text` scan → every direct call (`bl` / `call rel32`) to that stub
5. compiler-anchored scan → the obsolete graph-serializer branch after the call
6. `LC_SYMTAB` strtab range → the import-pool copy of the name, as opposed to the
   debug-string and symtab copies
7. `__cstring` scan → the internal Accelerate `dlopen` path

Then it applies five changes per architecture:

- neutralize the direct `BNNSGraphGetSize` call (`mov x0, #0` / `xor eax,eax`)
- skip the obsolete serializer branch
- rename the import-pool entry to a symbol that still exists, so the strong dyld
  bind resolves (the original call is already gone, so the rebound slot is never
  used)
- redirect the internal `dlopen` to a locally built `BNNSCompat.dylib`, which
  translates the legacy calls onto the current BNNS Graph / GraphContext API
- re-sign only the patched copy, ad-hoc, innermost bundle outward

The anchors used for step 5 (`cbz wN, #20` on arm64, `Jcc rel8=0x0b` on x86_64)
were confirmed byte-identical across two independent builds — Logic 11.2.2 and
Final Cut Pro 11.1 — and the engine independently rediscovered exactly the same
file offsets that the upstream Logic patcher hardcodes, which is a useful
cross-check.

## Safety

- **The original app is never modified.** Everything happens on a copy.
- Refuses to write unless every discovered site is unambiguous; an ambiguous or
  unexpected build is reported, not patched.
- Every site is re-read before patching and re-verified after, before signing.
- Only the patched copy is re-signed, ad-hoc, inside-out.
- Nothing in `/System` is touched. No Accelerate replacement, no SIP change, no
  Signed System Volume change, no licence or trial-state change.
- If any step fails, the incomplete copy is deleted automatically.

## Requirements

macOS command-line tools (`xcrun`, `clang`, `lipo`) and `python3`. The adapter is
compiled locally from `BNNSCompat.c` — no prebuilt binary is shipped.

## Diagnostics

Adapter log:

```text
/tmp/BNNSCompat.log
```

Look for `first Tensor BNNSGraphContextExecute_v2 call succeeded`. Failures show
up as `ERROR: first BNNSGraphContextExecute_v2 failure rc=-1`, sometimes with
`compatibility shadow buffers active: count=N undersized=N`.

If an ML feature misbehaves, please report:

- macOS version/build, app version/build, Mac architecture
- which feature, and what you expected vs heard/saw
- newest `~/Library/Logs/DiagnosticReports/<App>*.ips`
- `/tmp/BNNSCompat.log`
- optionally `bnns_patch_engine.py --check` output for your build

## Status

Unofficial and not affiliated with or supported by Apple. Launch-verified on
macOS 27; ML feature behaviour is not guaranteed identical to a supported build
— the adapter is a compatibility shim, not Apple's own code path. Back up your
work. For production deadlines, prefer the current App Store / Apple Creator
Studio builds, which support macOS 27 natively.

## Credits

Ported from the Logic Pro 11.2.2 fix by
[`NewtonPuff`](https://github.com/NewtonPuff/logic-pro-11-macos-27-bnns-fix) —
see `ATTRIBUTION.md`.