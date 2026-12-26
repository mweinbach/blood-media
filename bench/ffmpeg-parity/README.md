# Comparing blood-media with FFmpeg

This developer benchmark runs synthetic CLI workloads on Linux. It is independent of
the Blood build and test suite. It uses Python 3.12 or later (standard library only),
Linux 5.3 or later with procfs and pidfds, and recent FFmpeg and ffprobe executables.
The full set needs lavfi, x264, 10-bit-capable x265, libvpx, SVT-AV1, libopus and LAME.
Available codecs, filters and muxers depend on your FFmpeg build.

From the repository root, start with a small smoke test.

```sh
blood build blood_media.main --release -o build/blood-media
python3 bench/ffmpeg-parity/test_parity.py
python3 bench/ffmpeg-parity/parity.py list
python3 bench/ffmpeg-parity/parity.py run cut-wav-exact probe-mp4 resize-bilinear-raw \
  --scratch build/parity --results build/parity/smoke --pairs 1 --max-pairs 1
```

For measurements on an idle machine, use the default pair count and a new results
directory. Select case names, quoted globs or groups. The example uses the default
executable paths. Override them with `--blood-media`, `--ffmpeg` and `--ffprobe`.

```sh
python3 bench/ffmpeg-parity/parity.py run 'thumb-*' remux \
  --scratch build/parity --results build/parity/run
python3 bench/ffmpeg-parity/parity.py report --results build/parity/run
```

With no selector, `run` includes all ordinary cases. Add `--slow` to include
non-local means denoising, or request that case by name. Generating the inputs and
checking the outputs can take longer than timing. Allow several GiB of free disk
space for the cached fixtures and paired raw outputs.

## How it works

- `inputs.py` generates only synthetic signals, pictures, captions and subtitles.
  The cache records recipes and SHA-256 hashes. The two GOP fixtures encode the
  same ten seconds at 30 fps with keyframe intervals of 30 and 300 frames.
  The long-GOP thumbnail targets frame 246. The resize cases require 60 frames at
  640 × 360 and 30 fps. Bitstreams can vary across encoder builds.
- `cases.py` defines both command lines. FFmpeg uses normal threading. Neither
  tool gets a faster preset for the comparison. Both write real output files.
  A batch compares one agent invocation with the corresponding sequence of CLI
  calls. Probe workloads use ffprobe.
- Both sides must complete a validation run before timing. `checks.py` compares
  decoded frames, presentation times, audio samples, streams, segment boundaries
  or reported values as appropriate. Where exact matching is inappropriate, it
  applies explicit tolerances. For example, lossy video encoding allows 0.1 dB
  less PSNR and 0.002 less SSIM against the source, with at most 3% more bytes.
  Single-image JPEG cases search for a matching quality setting before timing.
  These checks are workload-specific and cannot establish codec conformance.
- After one warm-up per tool, the runner times 5 to 15 pairs by default, alternating
  which runs first. It retains every pair and checks the last outputs again.
  Elapsed time uses a monotonic clock and includes process startup and file I/O.
  CPU time sums child user and system time from wait4. Peak RSS is the largest
  child high-water mark and can include the Python launcher's memory footprint.

## Reading the report

`summary.md` shows median wall time for blood-media divided by median wall time for
the reference. A checked ratio at or below 1 is a pass, above 1 is slower.
There is no aggregate score. Incorrect, lower-quality or oversized outputs are
incomparable and get no ratio. Execution failures, timeouts, unsupported operations
and missing comparators are listed separately.

Provisional rows in either direction stay separate. Fewer than five pairs marks a
smoke test. Noise includes any pair with more than 10% estimated unrelated CPU
usage, substantial memory or I/O pressure, or median absolute deviation above 10%
of median wall time. A ratio within 5% of 1 or more than one fifth of pairs
disagreeing with the median verdict is borderline. Load estimates are system-wide
and can miss contention on individual cores.

- `--resume` skips recorded cases. `--flagged` retries provisional cases and
  prefers quieter measurements. Keep separate results directories for different
  builds and configurations.
- `--cpus` sets the same CPU affinity for both tools. `--lock` shares a case lock
  across runners. The default lock is in the scratch directory.
- `--max-load` and `--quiet-wait` control the idle check. `--even-if-busy` permits
  a noisy run. `--timeout` limits each side (60 seconds by default).
  `--memory` requests a systemd user scope for each measurement process (4G by
  default). The cap is optional and requires a working user manager.
- Local JSON includes commands, paths, machine details, input hashes, validation
  metrics and samples. Inspect it before sharing. Regenerate the Markdown report
  with `report` without running either executable.
