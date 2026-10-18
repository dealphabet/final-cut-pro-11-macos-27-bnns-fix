#!/bin/bash
set -euo pipefail

# Apple creator-app BNNS compatibility patcher for macOS 27
# ---------------------------------------------------------------------------
# Fixes apps that abort at launch with:
#     Termination Reason: Namespace DYLD, Code 4, Symbol missing
#     Symbol not found: _BNNSGraphGetSize
#
# Known affected (all ship the legacy `MAMachineLearning` BNNS Graph code):
#   Logic Pro 11.1.2 / 11.2.x
#   Final Cut Pro 11.0.x / 11.1 / 11.2
#   sibling builds of the same frameworks
#
# How it works
#   The offending framework is discovered inside the app, then every patch site
#   is DISCOVERED by parsing the Mach-O structures (see bnns_patch_engine.py)
#   rather than hardcoded, so new point releases work without a script update:
#     1. undefined BNNS import -> its __stubs address
#     2. __text scan -> every direct call to that stub
#     3. compiler-anchored scan -> the obsolete serializer branch after the call
#     4. strtab range -> import-pool copy of the name (renamed to an existing
#        Accelerate symbol so the strong dyld bind resolves)
#     5. __cstring -> internal Accelerate dlopen path (redirected to a locally
#        built adapter that maps the legacy calls onto BNNS GraphContext)
#
# Safety
#   * The ORIGINAL app is never modified; a copy is patched.
#   * Refuses to write unless every discovered site is unambiguous and the
#     pre-image bytes still match what discovery recorded.
#   * Re-verifies every site after patching, before anything is signed.
#   * No /System change, no Accelerate replacement, no SIP change, no SSV
#     change, no licence/account change.
#   * Only the patched copy is re-signed, ad-hoc, innermost framework outward.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENGINE="$SCRIPT_DIR/bnns_patch_engine.py"
SHIM_SOURCE="$SCRIPT_DIR/BNNSCompat.c"

say()  { printf '%s\n' "$*"; }
step() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

TMP_WORK=""
TMP_REPORT=""
cleanup() {
  local code=$?
  [ -n "${TMP_WORK:-}" ] && [ -d "$TMP_WORK" ] && rm -rf "$TMP_WORK" || true
  [ -n "${TMP_REPORT:-}" ] && [ -f "$TMP_REPORT" ] && rm -f "$TMP_REPORT" || true
  exit "$code"
}
trap cleanup EXIT

CHECK_ONLY=0
[ "${1:-}" = "--check" ] && CHECK_ONLY=1

# --- locate the app --------------------------------------------------------

find_app() {
  local name ver
  for cand in "$APP_OVERRIDE" \
              "/Applications/Final Cut Pro.app" \
              "/Applications/Final Cut Pro Trial.app" \
              "/Applications/Logic Pro.app" \
              "/Applications/Compressor.app" \
              "/Applications/MainStage.app" \
              "/Applications/Motion.app" \
              "/Applications/Pixelmator Pro.app"; do
    [ -n "$cand" ] || continue
    if [ -d "$cand" ]; then
      ver="$(defaults read "$cand/Contents/Info.plist" CFBundleShortVersionString 2>/dev/null || echo "?")"
      name="$(basename "$cand")"
      APP="$cand"; APP_VERSION="$ver"; APP_LABEL="$name"
      return 0
    fi
  done
  return 1
}

APP_OVERRIDE="${APP_OVERRIDE:-}"
find_app || die "No supported app found. Set APP_OVERRIDE=/path/to/App.app and retry."

say "============================================================"
say " Apple BNNS compatibility patcher (macOS 27)"
say "============================================================"
say "App:        $APP"
say "Version:    $APP_VERSION"
say "Mode:       $([ $CHECK_ONLY -eq 1 ] && echo 'check only (no changes)' || echo 'patch a copy')"
say ""

# --- environment -----------------------------------------------------------

[ "$(uname -s)" = "Darwin" ] || die "macOS only."
[ -f "$ENGINE" ]      || die "bnns_patch_engine.py must sit next to this script."
[ -f "$SHIM_SOURCE" ] || die "BNNSCompat.c must sit next to this script."
command -v python3 >/dev/null || die "python3 is required."
xcrun --find clang  >/dev/null 2>&1 || die "Xcode Command Line Tools are required (xcrun clang)."
command -v lipo     >/dev/null || die "lipo is required."
sw_vers -productVersion | grep -q '^27\.' || \
  say "NOTE: this patch targets macOS 27.x; you are on $(sw_vers -productVersion). Continuing anyway."

# --- locate the offending framework ---------------------------------------

step "Locating the BNNS framework inside $APP_LABEL"
ML_BIN="$(find "$APP/Contents" -type f -name MAMachineLearning -path '*MAMachineLearning.framework*' 2>/dev/null | head -n 1 || true)"
[ -n "$ML_BIN" ] || die "Could not find MAMachineLearning.framework inside $APP_LABEL."

ML_FRAMEWORK="$(cd "$(dirname "$ML_BIN")/../.." && pwd)"
ML_DIR="$(cd "$(dirname "$ML_BIN")" && pwd)"

say "Binary:   ${ML_BIN#$APP/}"
say "SHA-256:  $(shasum -a 256 "$ML_BIN" | awk '{print $1}')"
say "Archs:    $(lipo -archs "$ML_BIN" 2>/dev/null || echo '?')"
say ""

# --- discovery / patch -----------------------------------------------------

if [ $CHECK_ONLY -eq 1 ]; then
  step "Discovery only"
  python3 "$ENGINE" "$ML_BIN" --check
  say ""
  say "If the plan above lists sites, this build is fixable."
  exit 0
fi

DEST="${PATCH_DEST:-$HOME/Desktop/$APP_LABEL BNNS Patched.app}"
[ ! -e "$DEST" ] || die "Destination already exists: $DEST  (move or delete it first)"

step "Copying app (original stays untouched)"
say "Source: $APP"
say "Copy:   $DEST"
ditto "$APP" "$DEST"
say "Copy complete."

DST_BIN="$DEST/${ML_BIN#$APP/}"
DST_DIR="$(cd "$(dirname "$DST_BIN")" && pwd)"
DST_FW="$(cd "$(dirname "$DST_BIN")/../.." && pwd)"

# The original framework must survive the copy intact.
ORIG_HASH="$(shasum -a 256 "$ML_BIN" | awk '{print $1}')"
COPY_HASH="$(shasum -a 256 "$DST_BIN" | awk '{print $1}')"
[ "$ORIG_HASH" = "$COPY_HASH" ] || { rm -rf "$DEST"; die "Copy did not match the source; removed."; }

TMP_REPORT="$(mktemp "${TMPDIR:-/tmp}/bnns-patch-report.XXXXXX.json")"

step "Patching (discovery-driven)"
python3 "$ENGINE" "$DST_BIN" --report "$TMP_REPORT" \
  || { rm -rf "$DEST"; die "Patch aborted during discovery or verification; copy removed."; }

step "Building the BNNS compatibility adapter"
TMP_WORK="$(mktemp -d "${TMPDIR:-/tmp}/bnns-patch.XXXXXX")"
xcrun --sdk macosx clang -std=c11 -O2 -Wall -Wextra -fvisibility=hidden \
  -arch arm64 -arch x86_64 -dynamiclib \
  -Wl,-install_name,@loader_path/BNNSCompat.dylib \
  -o "$TMP_WORK/BNNSCompat.dylib" "$SHIM_SOURCE" \
  || { rm -rf "$DEST"; die "Adapter build failed; copy removed."; }
ARCHS="$(lipo -archs "$TMP_WORK/BNNSCompat.dylib")"
say "Adapter architectures: $ARCHS"
cp "$TMP_WORK/BNNSCompat.dylib" "$DST_DIR/BNNSCompat.dylib"
chmod 755 "$DST_DIR/BNNSCompat.dylib"

EXPORTS="$(nm -gU "$TMP_WORK/BNNSCompat.dylib" 2>/dev/null || true)"
MISSING=""
for sym in BNNSGraphCompileFromFile BNNSGraphExecute BNNSGraphOptionsCreateDefault \
            BNNSGraphOptionsSetSingleThread BNNSGraphGetWorkspaceSize BNNSGraphGetSize \
            BNNSGraphContextGetArgPosition BNNSGraphGetNumInputs BNNSGraphGetInputNames \
            BNNSGraphGetNumOutputs BNNSGraphGetOutputNames BNNSGraphGetTensorDescriptor \
            BNNSGraphOptionsSetPredefinedOptimizations BNNSGraphGetArgumentPosition; do
  printf '%s\n' "$EXPORTS" | grep -q "_${sym}$" || MISSING="$MISSING $sym"
done
[ -z "$MISSING" ] || { rm -rf "$DEST"; die "Adapter missing exports:$MISSING ; copy removed."; }
say "Adapter exports verified."

step "Re-signing the copy (innermost bundle outward)"
cur="$DST_DIR"
while [ "$cur" != "/" ] && [ -n "$cur" ]; do
  base="$(basename "$cur")"
  case "$base" in
    Contents) break ;;
    *.framework|*.bundle|*.xpc|*.app|*.plugin|*.appex)
      # The adapter is signed first when it sits inside a bundle, so the
      # enclosing bundle signature covers a clean, already-signed member.
      for inner in "$cur"/Contents/Frameworks/*.framework/Versions/A/*.dylib \
                   "$cur"/Versions/A/*.dylib \
                   "$cur"/Versions/Current/*.dylib; do
        [ -f "$inner" ] || continue
        codesign --force --sign - "$inner" >/dev/null 2>&1 || true
      done
      if ! cs_out="$(codesign --force --sign - "$cur" 2>&1)"; then
        rm -rf "$DEST"
        printf 'ERROR: codesign failed on %s:\n%s\n' "$base" "$cs_out" >&2
        die "copy removed."
      fi
      if ! cs_out="$(codesign --verify --verbose=2 "$cur" 2>&1)"; then
        rm -rf "$DEST"
        printf 'ERROR: signature verification failed on %s:\n%s\n' "$base" "$cs_out" >&2
        die "copy removed."
      fi
      say "  signed + verified: $base"
      ;;
  esac
  cur="$(dirname "$cur")"
done

APP_SIZE="$(du -sh "$DEST" | cut -f1)"
say ""
say "============================================================"
say " SUCCESS"
say "============================================================"
say "Patched app:  $DEST ($APP_SIZE)"
say "Original:     $APP (untouched)"
say ""
say "Next steps:"
say "  1. Launch the patched copy (right-click > Open the first time)."
say "  2. Open a DUPLICATE of your library/project, never the live one."
say "  3. Exercise an ML feature, then read the adapter log:"
say "       /tmp/BNNSCompat.log"
say ""
say "Undo: delete the patched copy. The original is unchanged."
say "============================================================"