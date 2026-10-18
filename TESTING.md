# Testing

Launch the patched copy via right-click → Open (first run only, Gatekeeper).

1. Open a **duplicate** of your library/project — never the live one first.
2. Play something back. That confirms the app, the copy and the signing chain.
3. Try one ML-backed feature at a time. Record the feature and the time.

   | App | Features worth testing |
   |---|---|
   | Logic Pro | Mastering Assistant, ChromaGlow, Stem Splitter, Pitch |
   | Final Cut Pro | Enhance Audio, Scene Removal Mask, any object-tracking tools |

4. Read the adapter log:

```bash
tail -n 60 /tmp/BNNSCompat.log
```

   - `first Tensor BNNSGraphContextExecute_v2 call succeeded` → good
   - `ERROR: first BNNSGraphContextExecute_v2 failure rc=-1` → that model failed
   - `compatibility shadow buffers active: count=N undersized=N` → the adapter had
     to substitute buffers for this model; flag it if audio sounds wrong

5. Check a build before patching it:

```bash
./BNNS-Patcher.command --check
```

## Collecting a report

```bash
APP="$(ls -t ~/Library/Logs/DiagnosticReports/ | grep -iE 'final cut|logic pro' | head -1)"
cp ~/Library/Logs/DiagnosticReports/"$APP" ~/Desktop/bnns-crash.ips
cp /tmp/BNNSCompat.log ~/Desktop/bnns-adapter.log 2>/dev/null || true
```

Then report: macOS version/build, app version/build, Mac architecture, the
feature used, what you expected vs what happened, plus those two files.

## Expected behaviour

The adapter is a compatibility shim, not Apple's original code path. Features are
expected to be usable; bit-exact output versus a supported macOS is not
guaranteed. If a model sounds wrong, trust your ears over the "succeeded" line
and report it — that is exactly the kind of bug worth knowing about.
