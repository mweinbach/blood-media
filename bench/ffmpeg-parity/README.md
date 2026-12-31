# Comparing blood-media with FFmpeg

This developer benchmark runs synthetic CLI workloads on Linux. It is independent of
the Blood build and test suite. It uses Python 3.12 or later (standard library only),
Linux 5.3 or later with procfs and pidfds, and FFmpeg/ffprobe executables (FFmpeg 3.4
through `master` are supported as candidates; pin `--ref-ffmpeg` / `--ref-ffprobe` to
a single modern build for multi-version runs). The full set needs lavfi, x264,
10-bit-capable x265, libvpx, SVT-AV1, libdav1d, libopus, libvorbis and LAME.
Available codecs, filters and muxers depend on your FFmpeg build.

From the repository root, start with a small smoke test.

```sh
blood build blood_media.main --release -o build/blood-media
python3 -B bench/ffmpeg-parity/test_parity.py
python3 -B bench/ffmpeg-parity/parity.py list
python3 -B bench/ffmpeg-parity/parity.py run cut-wav-exact probe-mp4 resize-bilinear-raw \
  --scratch build/parity --results build/parity/smoke --pairs 1 --max-pairs 1
```

For measurements on an idle machine, use the default pair count and a new results
directory. Select case names, quoted globs or groups. Override executables with
`--blood-media`, `--ffmpeg` and `--ffprobe`. For cross-version sweeps, decouple the
fixture generator and validation oracle from the timed candidate with `--ref-ffmpeg`,
`--ref-ffprobe`, `--inputs-dir` and `--work-dir` (for example on `/dev/shm` to avoid
writeback jitter on large raw Y4M outputs).

```sh
python3 -B bench/ffmpeg-parity/parity.py run 'thumb-*' remux \
  --ref-ffmpeg /path/to/ffmpeg-9.1 --ref-ffprobe /path/to/ffprobe-9.1 \
  --ffmpeg /path/to/ffmpeg-candidate --ffprobe /path/to/ffprobe-candidate \
  --scratch build/parity --inputs-dir build/parity/inputs --work-dir /dev/shm/bm-parity \
  --results build/parity/run
python3 -B bench/ffmpeg-parity/parity.py report --results build/parity/run
```

With no selector, `run` includes all ordinary cases. Add `--slow` to include
non-local means denoising, or request that case by name. Generating the inputs and
checking the outputs can take longer than timing. Allow several GiB of free disk
space for the cached fixtures and paired raw outputs.

## How it works

- `inputs.py` generates only synthetic signals, pictures, captions and subtitles using
  `--ref-ffmpeg` (default `--ffmpeg`). The cache records recipes and SHA-256 hashes
  keyed by the oracle binary's SHA-256 so switching `--ffmpeg` never regenerates or
  drifts fixtures. The two GOP fixtures encode the same ten seconds at 30 fps with
  keyframe intervals of 30 and 300 frames. The long-GOP thumbnail targets frame 246.
  The resize cases emit 60 frames at 640 × 360 and 30 fps using output `-frames:v 60`.
  Bitstreams can vary across encoder builds.
- `cases.py` defines both command lines and uses explicit, algorithm-matched flags where
  defaults diverge: `libvpx-vp9` (`-row-mt 1 -tile-columns 1 -cpu-used 4`), `libsvtav1`
  pinned to `-preset 8`, `libvorbis` (not experimental native `vorbis`), `-c:v libdav1d`
  on AV1 decode when the candidate ships `libdav1d`, explicit `-g` on lossy inter-frame
  video encodes, FFV1 v3 (`-level 3 -coder 1 -context 0 -g 1 -slices 4 -slicecrc 1`),
  TIFF Deflate, lossless JP2 (`-pred 1`), quality-matched MJPEG (`{q}`), and unified
  `-vf scale=W:H:flags=bicubic|bilinear` on both tools. Default `medium` H.264/HEVC
  cases remain alongside explicitly labeled fast-tier (`-fast`, `veryfast` with no
  B-frames and 1 reference), bitrate-matched ABR (`transcode-h264-1080p-to-720p-abr`),
  and PNG adaptive-filter (`image-bmp-to-png-mixed`) cases. Single-image FFmpeg outputs
  pass `-update 1` (omitted on `blood-media`). A batch compares one agent invocation
  with the corresponding sequence of CLI calls. Probe workloads use ffprobe.
- Both sides must complete a validation run before timing. `checks.py` runs exclusively
  against `--ref-ffmpeg` / `--ref-ffprobe`, probing `-fps_mode` vs `-vsync`,
  `-enc_time_base demux` vs `-1`, and `setparams` support dynamically. Still reference
  caches include the oracle `ref_ffmpeg` SHA-256 and stage atomically in the cache
  directory to avoid cross-filesystem `EXDEV` errors. On YUV-to-YUV PSNR/SSIM checks,
  matching `setparams=range=tv:colorspace=bt709` is injected on both inputs (when
  neither side is exclusively full-range `pc`) so VUI-tag differences do not trigger
  FFmpeg 9.1+ `auto_scale` drops; `color_range` and `color_space` tags remain recorded
  in metrics, and RGB24 still/MJPEG comparisons leave `setparams` off so `tv→pc` bugs
  are still caught.
- Lossy video validation enforces matching pixel formats and allows 0.1 dB less PSNR and
  0.002 less SSIM against the source with at most 3% more bytes (recording `delta_psnr`
  and `delta_ssim`). Copied audio checks packet `framemd5` before falling back to
  decoded comparison. Exact audio checks preserve full source bit-depth (`s32le` for
  24/32-bit, `f32le` for float32) and stream oracle decode output in 64 KiB chunks or
  temporary files so Python RSS stays flat across `posix_spawn`/`vfork`. Faststart MP4
  remuxes verify `moov` precedes `mdat`, and directory sizes for HLS/DASH exclude
  top-level `stdout`/`stderr` capture files. JPEG/MJPEG `{q}` searches `[50, 89]` before
  `[90, 98]` to avoid bisecting across `blood-media`'s `q=90` 4:2:0→4:4:4 switch.
- After one warm-up per tool, the runner times 5 to 15 pairs by default, alternating
  which runs first. It retains every pair and checks the last outputs again.
  Elapsed time uses a monotonic clock and includes process startup and file I/O.
  CPU time sums child user and system time from `wait4`. Peak RSS is the largest
  child high-water mark; each case records `launcher_rss_kib` for the launcher floor
  and `deterministic` (`null` when a case has no named output file).

## Reading the report

`summary.md` shows median wall time for blood-media divided by median wall time for
the candidate FFmpeg. A checked ratio at or below 1 is a pass, above 1 is slower.
There is no aggregate score. Incorrect, lower-quality or oversized outputs are
incomparable and get no ratio. On `blood-media`, exit code 2 is classified as
`invalid-arg` and exit code 3 as `unsupported`; execution failures, timeouts and
missing/failing FFmpeg comparators (`no-comparator`) are listed separately.

Provisional rows in either direction stay separate. Fewer than five pairs marks a
smoke test. Noise includes any pair with more than 10% estimated unrelated CPU
usage (after subtracting one `CLK_TCK` jiffy of `/proc/stat` quantization slack, and
checking pinned CPUs when `--cpus` is set), substantial memory or I/O pressure, or
median absolute deviation above 10% of median wall time. A ratio within 5% of 1 or
more than one fifth of pairs disagreeing with the median verdict is borderline.

- `--ref-ffmpeg` and `--ref-ffprobe` pin the oracle binaries (default: `--ffmpeg` /
  `--ffprobe`). `--inputs-dir` (default: `SCRATCH/inputs`) and `--work-dir` (default:
  `SCRATCH/work`) separate cached fixtures from temporary per-run outputs.
- `--threads-mode {auto,1}` defaults to `auto`. In `1` mode, FFmpeg receives
  `-filter_threads 1 -filter_complex_threads 1`, `-threads 1` before every `-i` and
  before the output, plus `OMP_NUM_THREADS=1`; `blood-media` receives `BLOOD_THREADS=1`
  and `-threads 1` on conversion invocations. Pair with `--cpus 0` for strict 1-core
  pinning.
- `--resume` skips recorded cases. `--flagged` retries provisional cases and
  prefers quieter measurements. Keep separate results directories for different
  builds, oracles, CPU sets, and `--threads-mode` settings.
- `--cpus` sets the same CPU affinity for both tools. `--lock` shares a case lock
  across runners (default: `SCRATCH/bench.lock`).
- `--max-load` and `--quiet-wait` (default 600 seconds) control the idle check.
  `--even-if-busy` skips `wait_until_quiet` when `--quiet-wait` is not explicitly set,
  and times anyway when an explicit wait expires (flagging busy runs noisy).
  `--timeout` limits each side (60 seconds by default). `--memory` requests a systemd
  user scope (4G by default, empty to disable); the scope probe is cached once per limit
  and `memory_enforced` is recorded in `meta.json`.
- `meta.json` records full `ffmpeg -version` (including `configuration:` and library
  lines), `ref_ffmpeg`/`ref_ffprobe` info and SHA-256 digests, probed capabilities,
  `git_head`, `threads_mode`, `memory_enforced`, `psi_available`, and host details.
  Inspect local JSON before sharing. Regenerate the Markdown report with `report`
  without running either executable.
