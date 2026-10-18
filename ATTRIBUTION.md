# Attribution

This tool is derived from the Logic Pro 11.2.2 / macOS 27 BNNS compatibility
work by [`NewtonPuff`](https://github.com/NewtonPuff/logic-pro-11-macos-27-bnns-fix):

- `BNNSCompat.c` is that project's `BNNSCompat-v4.c` adapter source, with the log
  path changed to `/tmp/BNNSCompat.log` so it is app-agnostic. Upstream uses
  `/tmp/LogicBNNSCompat-v4.log`.
- The patch *strategy* (neutralize the legacy call, redirect the internal
  `dlopen` to a locally built adapter) is upstream's.
- `bnns_patch_engine.py` and `BNNS-Patcher.command` are new work in this repo.
  Instead of hardcoded file offsets, they discover every patch site by parsing
  Mach-O structures, which is what makes Final Cut Pro 11.0.x and other point
  releases work without a script update.
- The `_vDSP_vadd` import-pool rename substitutes a symbol that still exists on
  macOS 27 for the missing one; that particular trick is specific to this repo.

## Licence

Upstream had no `LICENSE` file when this was written (2026-10-18), which means
all rights reserved by default. `BNNSCompat.c` is therefore redistributed here
for the same purpose it was written for — patching Apple apps on macOS 27 — and
is credited above. A licence has been requested upstream.

If upstream later adds a licence, this file will be updated to match it.
