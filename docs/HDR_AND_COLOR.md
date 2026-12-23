# HDR, Color Science & Gain Maps

`Status: normative` for `pkg/media/color`, `pkg/media/hdr`, `pkg/media/container`, `pkg/media/video/*`, `pkg/media/image`, and `pkg/media/filter`.

HDR metadata is a **first-class citizen** in `blood-media`, never an afterthought. Every frame and stream carries an ITU-T H.273 / CICP `media.core.ColorDescriptor` plus typed/raw `media.core.SideData`.

## 1. Color signaling & transfer functions (`media.color`)

- **CICP (ITU-T H.273 / ISO/IEC 23091-2):** primaries, transfer characteristics, matrix coefficients, color range (`Limited` / `Full`), and chroma sample location (`Left`, `Center`, `TopLeft`, etc.).
- **Implemented today:** `pq_from_linear`, `pq_to_linear`, `pq_from_nits`, `pq_to_nits` (SMPTE ST 2084, `1.0 == 10,000 nits`), `hlg_from_linear`, `hlg_to_linear` (ARIB STD-B67), `srgb_from_linear`, `srgb_to_linear` (IEC 61966-2-1), `HDR_REFERENCE_WHITE_NITS = 203.0` (ITU-R BT.2408).
- **Planned in `media.color`:**
  - Remaining transfer curves: BT.709/BT.601/BT.2020 OETF, BT.1886 EOTF, linear, SMPTE ST 428-1, HLG OOTF (system gamma adjusted for target peak luminance), camera logs (ARRI LogC3/LogC4, Sony S-Log3, Panasonic V-Log, RED Log3G10, Apple Log).
  - Primaries & chromatic adaptation (Bradford / CAT16): BT.601 (525/625), BT.709, BT.2020/BT.2100, Display P3 (D65), DCI-P3 (DCI white), ACES AP0/AP1, CIE XYZ.
  - Matrices: YCbCr (BT.601/709/2020 NCL & CL), YCgCo / YCgCo-R, ICtCp (PQ & HLG), IPT-PQ-C2 (Dolby Vision Profile 5 with reshaping), Oklab / Oklch, JzAzBz.
  - High-bit-depth scaling (16-bit integer or `f32` linear-light option), chroma siting-accurate resampling, alpha premultiply/unpremultiply, ordered / Floyd-Steinberg / error-diffusion / blue-noise dithering, `.cube` 1D/3D LUTs, and ICC profile parsing.

## 2. Supported HDR formats (`media.hdr`)

| Format | Standard / Transport | Container / Bitstream Carrier | Target Scope | Honest Boundary |
|---|---|---|---|---|
| **HDR10** | SMPTE ST 2086 + CTA-861.3 + ST 2084 | MP4 `mdcv`/`clli`, MKV `Colour`/`MasteringMetadata`, HEVC/H.264/VVC SEI (137/144), AV1/AV2 `METADATA_HDR_*`, PNG `mDCV`/`cLLI` | Full parse, validate, write, passthrough, generate, tone-map | Open standard; `mdcv`/`clli` parser already in `pkg/media/hdr/hdr.blood`. |
| **HLG** | ARIB STD-B67 / ITU-R BT.2100 | CICP transfer `18`, HEVC/H.264/VVC SEI (147 alt transfer) | Full parse, write, OETF/EOTF/OOTF, SDR fallback handling | Open royalty-free. |
| **HDR10+** | SMPTE ST 2094-40 (ITU-T T.35 `0xB5`/`0x003C`/`0x0001`) | HEVC/VVC SEI (4), AV1/AV2 `METADATA_ITUT_T35`, MKV/MP4 side data, JSON interop | Full parse, validate, write, JSON import/export, passthrough, Bezier tone-mapping | Open standard; oracle against `hdr10plus_tool` and `ffmpeg`. |
| **HDR10+ Advanced** | Next-gen HDR10+ extension | HEVC/AV1/AV2/VVC T.35 & container signaling | Lossless parse/passthrough + schema as public spec stabilizes | Proprietary/evolving extension; never fabricate undocumented fields. |
| **Eclipsa Video** | SMPTE ST 2094-50:2026 | ITU-T T.35 metadata in AV1/AV2/HEVC, ISOBMFF, MKV | Full parse, validate, write, adaptive headroom tone-mapping & SDR/HDR compositing | Open standard (published 2026). |
| **Dolby Vision** | SMPTE ST 2094-10, `dvcC`/`dvvC`/`dvwC`, RPU | MP4 `dvcC`/`dvvC`/`dvwC`, MKV `BlockAdditionMapping` (`0x64766343`/`0x64767643`/`0x64767743`), MPEG-TS/M2TS BL+EL, HEVC `UNSPEC62` (RPU) & `UNSPEC63` (EL), AV1/AV2 T.35 `0xB5`/`0x003B` EMDF | Full config parse/write (`dvcC`/`dvvC`/`dvwC` parser already present); RPU parse/validate (CRC-32)/write (mapping polynomial/MMR, NLQ, DM L0–L11, L254/L255 CMv2.9 & CMv4.0); extract/inject/reorder/delay; profile conversions (e.g. P7 MEL -> P8.1, P8.1 -> P8.4 metadata, P5 reshaping/IPTPQc2 decode); L5 active-area crop update; MEL/FEL BL+EL demux/remux/composition; HDR10+ <-> DV L1/L6 translation | **Proprietary / NDA-gated boundary:** certified Dolby Vision proprietary Display Management (CMv4.0) trim-generation engine, Dolby-certified encoding, and **Dolby Vision 2 / 2 Max** (2026) undocumented Content Intelligence / Authentic Motion internals are NOT claimed. For DV2, preserve and signal metadata losslessly; only decode/apply fields documented by public specs. Oracle RPU handling against `dovi_tool` and `ffmpeg`. |
| **SL-HDR1 / 2 / 3** | SMPTE ST 2094-20 / ETSI TS 103 433 | ITU-T T.35 `0xB5`/`0x003A` | Parse, write, passthrough; reconstruction in Wave 4/5 | ETSI public spec (`PatentEncumbered`). |
| **HDR Vivid** | CUVA / T/UWA 005.1 | ITU-T T.35 `0x26`/`0x0004` | Parse, write, passthrough, tone-mapping | Public Chinese UHD standard (`PatentEncumbered`). |
| **Ambient Viewing Env** | ITU-T H.274 / ISO `amve` | MP4 `amve`, HEVC/VVC SEI (148) | Full parse, write, passthrough | Open standard. |
| **ISO HDR Gain Maps** | ISO/TS 21496-1 (Ultra HDR / Apple ISO HDR) | JPEG MPF/APP2, AVIF/HEIC `tmap` auxiliary item, JPEG XL `jhgm`, PNG | Full parse, write, adaptive target-headroom rendering, base+gainmap generation | Open standard. |

## 3. Film grain synthesis metadata

- **AV1** in-loop film grain parameters (AOM AV1 spec).
- **H.274 / VSEI** Film Grain Characteristics (SEI 19) for H.264/HEVC/VVC.
- **AFGS1** (AOMedia Film Grain Synthesis 1) for AV2 and standalone T.35 carriage.
- Preserved as `SideData` during remux/transcode unless explicitly stripped or baked in via the `filmgrain` filter.

## 4. Tone mapping, gamut mapping & compositing

- Always tone-map in a well-defined linear or perceptual space (ICtCp, Oklab, JzAzBz, or maxRGB/luminance with desaturation roll-off) — never clip raw YCbCr.
- Supported operators in `media.hdr.ToneMapOperator`: `Clip`, `Bt2390`, `Bt2446A`, `Spline`, `Hable`, `Mobius`, `Reinhard`, `Aces`, `Agx`, `St209440`, `St209450`.
- **SDR-in-HDR subtitle & overlay compositing:** scale SDR diffuse white (`1.0`) to `HDR_REFERENCE_WHITE_NITS` (`203.0` nits by default, configurable via `media.subtitle.RenderOptions.hdr_white_nits`), never blasting SDR white text to `10,000` nits.
- **Cross-container fidelity:** every remux test involving HDR10/HDR10+/ST 2094-50/Dolby Vision (e.g. MKV <-> MP4 <-> M2TS) must assert byte-for-byte (or canonically equivalent) preservation of `dvcC`/`dvvC`, RPU payloads, `mdcv`, `clli`, and `ColorDescriptor`.
