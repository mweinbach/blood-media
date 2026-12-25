# Target Format & Specification Matrix

For **live** implementation status, run:

```sh
blood run blood_media.main -- summary
blood run blood_media.main -- formats
blood run blood_media.main -- codecs video
```

The single source of truth for per-format status (`planned`, `probe`, `read`, `write`, `read+write`, `experimental`) is `pkg/media/registry/`. This document lists the specification citations, implementation waves, ownership directories, and black-box differential oracle tools for every target family.

## Containers (`pkg/media/registry/containers.blood`)

| Family | Formats | Owner Directory | Wave | Key Spec / Notes | Oracle |
|---|---|---|---|---|---|
| ISOBMFF | MP4, MOV, M4A/M4B, 3GP/3G2, fMP4/CMAF, HEIF/HEIC, AVIF, AVIF2, JP2 | `pkg/media/container/isobmff/` | W2–W4 | ISO/IEC 14496-12/14/15, QTFF, MIAF, CMAF; must carry `dvcC`/`dvvC`/`dvwC`, `mdcv`, `clli`, `colr`, `amve`, `iacb`, `avcC`, `hvcC`, `vvcC`, `av1C`, `av2C`, `dac3`, `dec3`, `mlpa`, `dops`, `dfLa`, `elst`, `chpl` | `ffmpeg`, `ffprobe`, `MP4Box` |
| Matroska / WebM | MKV, MKA, MKS, MK3D, WebM | `pkg/media/container/matroska/` | W2 | RFC 9559 (Matroska), RFC 8794 (EBML), WebM; `BlockAdditionMapping` for DV & T.35, `Colour`/`MasteringMetadata`, `Cues`, `Chapters`, `Attachments`, `Tags`, content encodings | `ffmpeg`, `mkvinfo`, `mkvmerge` |
| MPEG | MPEG-TS, BDAV M2TS, MPEG-PS/VOB | `pkg/media/container/mpegts/` | W2–W3 | ISO/IEC 13818-1, ISO/IEC 11172-1; PAT/PMT/PCR/PES, dual-layer DV BL+EL, PGS/DVB/Teletext | `ffmpeg`, `tsduck` |
| Ogg | Ogg, OGA, OGV, Opus, SPX, FLAC-in-Ogg | `pkg/media/container/ogg/` | W2 | RFC 3533, RFC 5334, RFC 7845, RFC 9639; chaining & granulepos seek | `ffmpeg`, `ogginfo` |
| RIFF / RF64 | WAV, BWF, RF64/BW64 (ADM `axml`/`chna`), Wave64, AVI/OpenDML | `pkg/media/container/riff/` | W2–W3 | EBU Tech 3306 (RF64), ITU-R BS.2088 (BW64), OpenDML 1.02 | `ffmpeg`, `sox` |
| Apple Audio | AIFF, AIFC, CAF | `pkg/media/container/caf/` | W2–W3 | Apple CAF spec, EA IFF 85 | `ffmpeg`, `afinfo` |
| FLV / Broadcast / Legacy | FLV + Enhanced RTMP v2, MXF (OP1a/OPAtom), ASF/WMV/WMA, NUT, GXF, RM, SWF, DV, image2 | `pkg/media/container/{flv,mxf,asf,legacy}/` | W3–W5 | Enhanced RTMP v2, SMPTE ST 377-1 (MXF), ASF 01.20.05 | `ffmpeg` |
| Raw / Interchange | IVF, YUV4MPEG2 (Y4M), Annex-B, ADTS, LOAS/LATM, raw AC-3 and E-AC-3 (demux) | `pkg/media/container/legacy/` | W2–W4 | Y4M, ITU-T H.264/H.265/H.266 Annex-B, ISO/IEC 14496-3, ATSC A/52 | `ffmpeg` |
| Immersive Audio | IAMF (`.iamf`, Eclipsa Audio) | `pkg/media/spatial/iamf/` | W2 | AOMedia IAMF v1.1.0 & v2.0.0 | `iamf_tools`, `ffmpeg` |
| Audio-specific | FLAC, MP3 (ID3v1/v2/APEv2/Xing/VBRI), WavPack, APE, TTA, TAK, MPC, DSF, DFF, AU, MIDI | `pkg/media/container/legacy/` | W2–W5 | RFC 9639, ID3v2.3/2.4, DSF/DSDIFF | `ffmpeg`, `flac`, `wvunpack` |
| Streaming Manifests | HLS (M3U8), MPEG-DASH (MPD), RTSP/RTP/SDP, RTMP, SRT framing | `pkg/media/container/streaming/` | W4–W5 | RFC 8216 (HLS), ISO/IEC 23009-1 (DASH), RFC 3550/8866 (pure parsing/framing; no sockets) | `ffmpeg` |

## Video codecs (`pkg/media/registry/video.blood`)

| Tier | Codecs | Package / Folder | Wave | Spec | License Class | Oracle |
|---|---|---|---|---|---|---|
| Raw & Lossless | RawVideo, FFV1 (v1/v3), UtVideo, HuffYUV/FFVHuff, MagicYUV, Lagarith | `pkg/media/video/{raw,ffv1,utvideo,huffyuv,magicyuv,legacy}/` | W2–W5 | RFC 9043 (FFV1) | `open-royalty-free` (`MagicYUV`: `open-standard`) | `ffmpeg` |
| Mezzanine / Broadcast | ProRes (422/4444/XQ), DNxHD, DNxHR, CineForm HD, HAP/HAP Q, MJPEG, DV, Dirac/VC-2, JPEG XS | `pkg/media/video/{prores,dnx,cineform,hap,mjpeg,dv,dirac,jpegxs}/` | W2–W5 | SMPTE RDD 36, ST 2019, ST 2073, ST 2042, ISO/IEC 21122 | `open-standard` / `open-royalty-free` (`JPEG XS`: `patent-encumbered`) | `ffmpeg` |
| Classic / Legacy | MPEG-1, MPEG-2, MPEG-4 Part 2, H.263/+, VC-1/WMV3, Theora, VP6, FLV1, Cinepak, MS-MPEG4 | `pkg/media/video/{mpeg12,mpeg4,h263,vc1,theora,vp6,legacy}/` | W3–W5 | ISO/IEC 11172-2, 13818-2, 14496-2, SMPTE ST 421M, Theora I | `open-royalty-free` / `open-standard` | `ffmpeg` |
| VPx | VP8, VP9 (Profiles 0–3, 8/10/12-bit, 4:2:0–4:4:4) | `pkg/media/video/{vp8,vp9}/` | W3 | RFC 6386, VP9 Bitstream v0.6 | `open-royalty-free` | `ffmpeg`, `vpxdec` |
| H.264 / AVC | Baseline, Main, High, High 10, High 4:2:2, High 4:4:4, CAVLC/CABAC, MBAFF/PAFF, MVC | `pkg/media/video/h264/` | W3 | ITU-T H.264 / ISO/IEC 14496-10 | `patent-encumbered` | `ffmpeg`, JM (`ldecod`) |
| AV1 | Main, High, Professional (8/10/12-bit, 4:2:0–4:4:4), CDEF, LR, Film Grain, AVIF | `pkg/media/video/av1/` | W3 | AOMedia AV1 1.0.0 | `open-royalty-free` | `dav1d`, `aomdec`, `ffmpeg` |
| H.265 / HEVC | Main, Main 10, Main 12, RExt, SCC, MV-HEVC (DV P20), DV `UNSPEC62`/`63` | `pkg/media/video/hevc/` | W4 | ITU-T H.265 / ISO/IEC 23008-2 | `patent-encumbered` | `ffmpeg`, HM (`TAppDecoder`) |
| AV2 | 8/10/12-bit, extended recursive & semi-decoupled partitioning, transform partitioning, improved intra/CfL & inter, AFGS1 | `pkg/media/video/av2/` | W4 | AOMedia AV2 v1.0.0 (released May/June 2026, `av2.aomedia.org`) | `open-royalty-free` | `avmdec` (AOM v1.0.0 ref), `ffmpeg` |
| H.266 / VVC | Main 10, Main 10 4:4:4, Multilayer, QTMT, LMCS, ALF/CCALF, CIIP/GPM | `pkg/media/video/vvc/` | W5 | ITU-T H.266 / ISO/IEC 23090-3 | `patent-encumbered` | `ffmpeg`, VTM / VVdeC |

## Audio codecs (`pkg/media/registry/audio.blood`)

| Tier | Codecs | Package / Folder | Wave | Spec | Oracle |
|---|---|---|---|---|---|
| PCM & DSD | PCM U8/S8/S16/S24/S32/S64/F32/F64 (LE/BE), G.711 mu/A-law, ADPCM IMA/MS, DSD64–1024 (LSBF/MSBF) | `pkg/media/audio/{pcm,dsd}/` | W2–W3 | IEEE 754, ITU-T G.711, Scarlet Book | `ffmpeg`, `sox` |
| Lossless | FLAC, ALAC, WavPack (incl. hybrid/float/DSD), APE, TTA, TAK, ALS, MLP, Shorten | `pkg/media/audio/{flac,alac,wavpack,ape,tta,legacy}/` + `dolby/` | W2–W5 | RFC 9639 (FLAC), ALAC, WavPack 5, ISO/IEC 14496-3 | `flac`, `wvunpack`, `ffmpeg` |
| Opus | SILK, CELT, Hybrid, mapping families 0/1/2/3 (Ambisonics)/255, FEC/PLC | `pkg/media/audio/opus/` | W2 | RFC 6716, RFC 7845, RFC 8486 | `opusdec`, `opus_demo`, `ffmpeg` |
| AAC | LC/Main/SSR/LTP, HE-AAC v1 (SBR), HE-AAC v2 (PS), LD/ELD, xHE-AAC (USAC) | `pkg/media/audio/aac/` | W2–W4 | ISO/IEC 13818-7, 14496-3, 23003-3 | `ffmpeg`, `fdk-aac` (oracle only) |
| Classic / Speech / BT | MP1/MP2/MP3, Vorbis, WMA v1/v2/Pro/Lossless, Musepack, ATRAC3/3+/9, AMR-NB/WB, Speex, GSM, G.722/726, SBC, LC3, LDAC, aptX | `pkg/media/audio/{mpeg,vorbis,wma,speech,bluetooth,legacy}/` | W2–W5 | ISO/IEC 11172-3, Vorbis I, 3GPP TS 26.071/171, Bluetooth LC3 | `ffmpeg`, `mpg123`, `oggdec` |
| Dolby | AC-3, E-AC-3, E-AC-3 JOC (Atmos), TrueHD, TrueHD Atmos (FBA/evo), AC-4 | `pkg/media/audio/dolby/` | W3–W5 | ATSC A/52, ETSI TS 102 366, 103 420, 103 190 | `ffmpeg` |
| DTS | DTS (DCA), DTS-ES, DTS 96/24, DTS-HD HRA, DTS-HD MA (XLL), DTS Express, DTS:X | `pkg/media/audio/dts/` | W3–W5 | ETSI TS 102 114, ETSI TS 103 491 | `ffmpeg`, `dcadec` |
| MPEG-H 3D | Channels + objects + HOA, MHAS/`mhm1`/`mha1` | `pkg/media/audio/mpegh/` | W4 | ISO/IEC 23008-3 | `mpeghdec`, `ffmpeg` |

## Images, subtitles, filters & bitstream filters

- **Images (`pkg/media/image/`):** PNG/APNG (`cICP`/`mDCV`/`cLLI`), JPEG (+ ISO 21496-1 Ultra HDR gain map), JPEG 2000 / HTJ2K, JPEG XL (Modular + VarDCT + HDR + gain maps), JPEG XR, WebP (VP8/VP8L/anim), GIF, BMP, TIFF/BigTIFF, TGA, PNM/PAM/PFM, QOI, OpenEXR (half/float, ZIP/ZIPS/PIZ/RLE/PXR24/B44/DWAA/DWAB), DPX, Radiance RGBE HDR, ICO/CUR; plus AVIF/AVIF2/HEIC composed via `isobmff` + `av1`/`av2`/`hevc`.
- **Subtitles (`pkg/media/subtitle/`):** SRT, WebVTT, ASS/SSA, TTML/IMSC1/EBU-TT-D, `mov_text` (`tx3g`), SAMI, MicroDVD, LRC, CEA-608/708, DVB Teletext/Subtitle, HDMV PGS (`.sup`), VobSub (`IDX/SUB`), ARIB STD-B24.
- **Filters & BSFs (`pkg/media/registry/filters.blood`):** 34 core video/audio/HDR/spatial/metric filters and 14 bitstream filters registered in the live catalog (run `blood-media filters` and `blood-media bsfs`).
