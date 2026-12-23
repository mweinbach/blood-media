# High-Quality & Spatial Audio

`Status: normative` for `pkg/media/audio*`, `pkg/media/resample`, `pkg/media/spatial`, `pkg/media/container`, and `pkg/media/filter`.

## 1. High-resolution PCM, DSD & sample conversion (`media.resample`)

- **Internal processing precision:** default to planar IEEE `f64` (`F64p`) or `f32` (`F32p`) for resampling, filtering, mixing, and spatial rendering so 24-bit and 32-bit studio masters never lose dynamic range or clip on inter-sample peaks.
- **PCM formats:** signed/unsigned 8/16/24/32/64-bit integer and 32/64-bit float, both LE and BE, planar and interleaved, plus G.711 mu-law/A-law and ADPCM.
- **DSD (`Dsd1p`):** DSD64 (2.8224 MHz) through DSD1024 (45.1584 MHz) in DSF (LSB-first) and DSDIFF/DFF (MSB-first), including optional DST lossless compression notes. Multi-stage linear-phase FIR decimation for DSD -> PCM (352.8/176.4/88.2 kHz DXD/PCM with configurable analog-style ultrasonic roll-off at 30–50 kHz).
- **Resampling:** polyphase Kaiser-windowed sinc resampler (SoXR quality tiers `Quick` through `Mastering`, targeting >140 dB stopband rejection at `VeryHigh` and >175 dB at `Mastering`), supporting linear, intermediate, and minimum phase, both rational and arbitrary ratios.
- **Dithering & noise shaping:** `None`, `Rectangular` (RPDF), `Triangular` (TPDF), `TriangularHighPass`, `Shibata`, `Lipshitz`, and `FWeighted` whenever quantizing to 16-bit or 24-bit integer.

## 2. Loudness & metering (`media.resample`)

- **ITU-R BS.1770-4 / BS.1770-5** K-weighting filter (including arbitrary sample-rate bilinear coefficients, not just hardcoded 48 kHz!), 400 ms momentary and 3 s short-term sliding blocks, absolute (-70 LKFS) and relative (-10 LU) gating, and proper surround/height channel weights (incl. 7.1.4 / 9.1.6 / 22.2).
- **EBU R128:** integrated loudness (LUFS), loudness range (LRA, EBU Tech 3342), short-term/momentary max, and 4x-oversampled (minimum 192 kHz) polyphase FIR true peak (dBTP).
- **ReplayGain 2.0** and **ATSC A/85** dialogue-gated support.
- `loudnorm` filter supports both single-pass dynamic and two-pass transparent linear normalization.

## 3. Lossless, classic & modern audio codecs

- **Lossless (bit-exact):** FLAC (RFC 9639, up to 32-bit/1.048 MHz/8 ch, MD5 verification), ALAC, WavPack 5 (incl. 32-bit float, DSD, and hybrid `.wvc`), Monkey's Audio (APE), TTA, TAK (notes below), MPEG-4 ALS, MLP, TrueHD, DTS-HD MA (XLL), Shorten.
- **Modern lossy:** Opus (RFC 6716 / 7845 / 8486, SILK/CELT/Hybrid, channel mapping families 0, 1, 2, 3, 255), AAC (LC/Main/SSR/LTP, HE-AAC v1 SBR, HE-AAC v2 PS, LD/ELD, xHE-AAC/USAC), Bluetooth LE Audio LC3.
- **Classic & speech:** MP1/MP2/MP3 (incl. gapless LAME/iTunes/Xing/VBRI padding), Vorbis, WMA v1/v2/Pro/Lossless, Musepack, ATRAC3/3+/9, AMR-NB/WB, Speex, GSM, G.722/G.726, SBC/LDAC/aptX.

## 4. Spatial, immersive & object-based audio (`media.spatial`)

| Format | Standard | Target Scope | Honest Boundary |
|---|---|---|---|
| **Channel beds & rematrix** | ITU-R BS.775, BS.2051 | Mono through 7.1.4, 9.1.4, 9.1.6, 22.2; exact downmix/upmix with LFE management and headroom protection | Open standard. |
| **IAMF v1.1 & v2.0 (Eclipsa Audio)** | AOMedia IAMF (`v1.1.0`, `v2.0.0`) | Standalone `.iamf` and ISOBMFF `iacb` / MKV carriage; IA Sequence OBUs, codec configs (Opus/AAC/FLAC/LPCM), channel & scene-based (Ambisonics) audio elements, mix presentations, recon gain, parameter blocks, loudness | Open royalty-free. Oracle against `iamf_tools` and `ffmpeg`. |
| **OAR v1.0** | AOMedia Open Audio Renderer (`1.0.0`, 2026) | Loudspeaker and binaural rendering paired with IAMF | Open royalty-free. |
| **Ambisonics (FOA & HOA)** | AmbiX / RFC 8486 | Orders 1–7+, ACN & FuMa ordering, SN3D / N3D / maxN normalization, yaw/pitch/roll Wigner-D rotation, SAD/EPAD/AllRAD loudspeaker decoding, binaural decoding | Open royalty-free. |
| **ADM / BWF & S-ADM** | ITU-R BS.2076, BS.2088, BS.2125, BS.2127 (EAR) | RF64/BW64 `axml`/`chna` chunks, direct speakers, objects, HOA, matrix tracks, block-format interpolation, EAR-compatible speaker/binaural rendering | Open standard. |
| **Dolby Atmos (E-AC-3 JOC)** | ETSI TS 102 366, ETSI TS 103 420 | Full AC-3/E-AC-3 bed decode, EMDF/JOC framing inspection, metadata extraction, lossless remux/passthrough; object-bed upmix per published ETSI TS 103 420 | **Patent/proprietary boundary:** certified Dolby Atmos encoding & proprietary room/headphone virtualization remain outside open clean-room scope; label `ProprietarySpec` where extensions are unpublished. |
| **Dolby Atmos (TrueHD)** | MLP / TrueHD + 4th FBA/evolution substream | Bit-exact lossless TrueHD bed decode (up to 7.1), `truehd_core` BSF, lossless passthrough of Atmos FBA/evolution substreams across MKV/M2TS/MP4 | **Proprietary / NDA boundary:** unpublished TrueHD Atmos object-reconstruction internals are preserved losslessly on remux and parsed only where publicly documented; do not claim certified Atmos object encoding. |
| **Dolby AC-4** | ETSI TS 103 190 | Framing/TOC/metadata parsing, passthrough, progressive decoder work in Wave 5 | `PatentEncumbered`. |
| **DTS / DTS-HD MA / DTS:X** | ETSI TS 102 114, ETSI TS 103 491 | DCA core, XXCH (DTS-ES), X96, ExSS, XLL (DTS-HD MA bit-exact lossless), LBR; DTS:X UHD/MDA framing inspection & lossless passthrough | **Proprietary boundary:** unpublished DTS:X object rendering internals are passthrough/inspection unless publicly specified. |
| **MPEG-H 3D Audio** | ISO/IEC 23008-3 | MHAS / `mhm1` / `mha1` framing, config, channels + objects + HOA decoding and scene rendering | `PatentEncumbered`. |
| **Binaural / HRTF & Panning** | AES69 (SOFA) | VBAP (2D/3D), DBAP, MDAP panning; partitioned FFT overlap-save convolution; SOFA HRIR loading (plus compact built-in public-domain HRIR fallback for zero-asset testing); optional head-tracking rotation | Open standard. |

## 5. Gapless playback & padding

Every audio codec and container preserves `AudioParams.initial_padding` (encoder delay) and `AudioParams.trailing_padding` (MP3 LAME/iTunes `iTunSMPB`, AAC `elst`/`sgpd`/`sbgp`, Opus `pre_skip` + `discard_padding`, Vorbis granulepos) so round-trip encodes and concatenations remain sample-accurate.
