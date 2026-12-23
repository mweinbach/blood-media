# Testing, Conformance & Verification

`Status: normative`. Every module in `blood-media` is held to deterministic, reproducible verification against specifications and black-box reference oracles.

## 1. Finish gate (required before landing any change)

```sh
blood check
blood test
blood lint
```

All three must exit `0` with zero warnings or advice (including `lexicon: true`). When changing `media.cabi` or `apps/blood-media`, also run:

```sh
blood build blood_media.main -o build/blood-media
blood build media.cabi --emit cdylib --emit-header include/generated/blood_media.h -o build/libblood_media.so
blood build media.cabi --emit staticlib -o build/libblood_media.a
```

## 2. Correctness tolerances by category

| Category | Required Accuracy | Comparison Metric |
|---|---|---|
| **Lossless video & audio decoders** (FFV1, UtVideo, HuffYUV, MagicYUV, FLAC, ALAC, WavPack lossless, APE, TTA, MLP, TrueHD, DTS-HD MA XLL, PNG, QOI, BMP, PNM, lossless WebP/JXL) | **Bit-exact** (0 LSB difference) | `framemd5` / `media.pipeline.hex_md5` against reference decoder |
| **Lossy video decoders** (H.264, HEVC, VVC, VP8, VP9, AV1, AV2, MPEG-1/2/4, VC-1, ProRes, DNx, Theora, MJPEG, JPEG, JXL) | **Bit-exact** (where spec defines exact integer IDCT/reconstruction, incl. H.264/HEVC/VVC/VP8/VP9/AV1/AV2) or IEEE-1180 / spec-mandated tolerance (MPEG-1/2/4, JPEG) | `framemd5` against `ffmpeg` / `dav1d` / `aomdec` / `avmdec` / JM / HM / VTM |
| **Lossy audio decoders** (MP1/2/3, AAC, HE-AAC, Opus, Vorbis, AC-3, E-AC-3, DTS, WMA, LC3, MPEG-H) | Spec compliance (e.g. RFC 8251 `opus_compare` Q >= 48.1, ISO/IEC 13818-4 / 14496-4 RMS & max-abs error <= spec limit) | Max abs error, RMS diff, SNR in dB against reference decoder |
| **Containers & BSFs** | Packet bytes, stream count, codec ID, timestamps, extradata, `ColorDescriptor`, `SideData` (HDR/DV/spatial), chapters, tags, attachments | `ffprobe -show_streams -show_packets -show_data_hash md5` & round-trip remux |
| **HDR metadata (DV RPU, HDR10+, ST 2094-50, ST 2086)** | **Bit-exact** round-trip parse -> serialize on canonical inputs; exact CRC-32; exact field values | `dovi_tool`, `hdr10plus_tool`, `ffmpeg` |
| **Color & tone mapping** | Transfer curves accurate to <= `1e-6` (`f64`); exact CICP codes; invertible matrices within `1e-5` | Analytical reference + `libplacebo` / `zimg` / `ffmpeg` |
| **Audio resampling & loudness** | Resampler stopband rejection meets preset (`VeryHigh` >= 140 dB, `Mastering` >= 175 dB); EBU R128 matches EBU Tech 3341/3342 vectors within `+/- 0.1 LU` | `soxr`, `libebur128`, EBU Tech 3341/3342 |
| **Encoders** | Self-round-trip (lossless: bit-exact) **plus** decoded cleanly without errors/warnings by `ffmpeg` (and reference decoder where applicable) | External decoder + PSNR/SSIM/SNR sanity |

## 3. Clean-room oracle rule

External tools (`ffmpeg`, `ffprobe`, `dav1d`, `aomdec`, `avmdec`, `HM`, `VTM`, `dovi_tool`, `hdr10plus_tool`, `flac`, `opusdec`, `iamf_tools`, `sox`, `libjxl`, `openexr`) may be used **strictly as black-box oracles** to generate tiny test fixtures and compare output bytes/hashes. Never copy or translate GPL/LGPL source code into this repository.

## 4. Mandatory security & robustness tests

Every new parser, demuxer, and decoder test file (`*_tests.blood`) must include:
1. **Empty input** (`[]`) and **1-byte** input -> returns `Error.Truncated` or `Error.Malformed`, never traps.
2. **Every prefix truncation** of at least one valid header (for `i in 0..header.len()`).
3. **Hostile `Limits` test** (e.g. `width = 0xFFFF_FFFF`, `height = 0xFFFF_FFFF`, `box_size = std.u64.MAX`, deeply nested EBML/ISOBMFF/RIFF exceeding `Limits.max_depth`) -> fails `Error.LimitExceeded` or `Error.Malformed` without allocating.
4. **Property / fuzz test** using Blood's built-in seeded tape:
   ```blood
   test "fuzz my_parser never traps" (seed: u64, mut random: std.Tape) {
       let n = random.pick(256)
       let buf = std.bytes.Bytes.with_capacity(n)
       for _ in 0..n { buf.push_byte(random.pick(256).to_u8()) }
       let _ = try { parse(buf, media.core.Limits.strict())?; true }
               catch {
                   media.core.Error.Truncated | media.core.Error.Malformed | media.core.Error.Unsupported
                   | media.core.Error.LimitExceeded | media.core.Error.InvalidArgument | media.core.Error.ChecksumMismatch => false
                   media.core.Error.Eof | media.core.Error.Again | media.core.Error.BufferTooSmall
                   | media.core.Error.NotFound | media.core.Error.Io | media.core.Error.Canceled => fail media.core.Error.Io
               }
   }
   ```
   Run heavier fuzz sweeps during wave verification with `blood test --fuzz 10s -k 'fuzz'` or `blood test --seeds 1000`.
5. **Side-data preservation test** for any container, BSF, filter, or pipeline touching HDR or spatial metadata.

## 5. SIMD kernel parity & benchmarking

- Every SIMD-tuned kernel file must pass a unit test comparing its output bit-for-bit against the scalar reference across short, misaligned, edge-value (0, `MIN`, `MAX`), and large inputs.
- Put the exact 3-line header at the top of the kernel file:
  ```blood
  // Kernel: <op> uses simd<T, N> to ...
  // Reference: pkg/media/.../file_tests.blood#ref_op
  // Test: pkg/media/.../file_tests.blood#exact test title
  ```
- Measure before optimizing with `blood bench` and `blood profile --alloc`.

## 6. Test fixtures & repository hygiene

- Keep unit-test inputs **inline as tiny synthetic byte arrays** (or deterministic generators) whenever possible so `blood test` runs in milliseconds with `caps: []` and zero binary bloat.
- Do not commit copyrighted media files or multi-megabyte test clips to Git. Put tiny generated fixtures (< 64 KiB, documented provenance) under `fixtures/` only when inline literals are impractical, and keep larger conformance suites (AOM AV1/AV2 vectors, ITU-T H.264/HEVC/VVC bitstreams, EBU R128 WAVs, ISO/IEC 14496-4 AAC) out-of-tree via an env var such as `BLOOD_MEDIA_CORPUS`.
