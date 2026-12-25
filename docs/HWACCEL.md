# Hardware Acceleration Architecture (`media.hwaccel`)

The portable CLI and libraries use the pure-Blood `media.hwaccel.Accelerator` contract with `caps: []`. The default provider is `Accelerator.None`. The static catalog describes target APIs and default memory types. Use live device discovery for the current executable. `Accelerator.Emulated` is a test provider only.

## Apple Silicon on macOS

The opt-in `blood_media_macos.main` executable queries VideoToolbox on the current Mac for each codec and operation. Build natively on arm64 macOS with the Xcode Command Line Tools and Blood 0.0.23. The executable links VideoToolbox, CoreMedia, CoreVideo and CoreFoundation. The portable CLI, C ABI and WebAssembly builds keep their existing dependencies.

```sh
mkdir -p build
blood build blood_media_macos.main --release --opt 3 --lto off -o build/blood-media-macos
B=./build/blood-media-macos
"$B" hwaccels --codecs
"$B" hwaccels --codec av1 --json
"$B" hwaccels --codec prores
"$B" hwaccels --codec apch

# CPU encode, hardware encode, hardware decode, and hardware transcode
"$B" -i input.y4m -c:v h264 cpu.mp4
"$B" -i input.y4m -c:v h264_videotoolbox apple.mp4
"$B" -hwaccel videotoolbox -i apple.mp4 -c:v rawvideo decoded.y4m
"$B" -hwaccel videotoolbox -i apple.mp4 -c:v hevc_videotoolbox output.mp4
"$B" -hwaccel videotoolbox -i av1.webm -c:v prores_videotoolbox -profile:v hq edit.mov
"$B" -hwaccel videotoolbox -i vp9.webm -c:v mjpeg_videotoolbox preview.avi
"$B" -i alpha.y4m -vf format=yuva420p -c:v hevc_videotoolbox transparent.mov
```

Use `-hwaccel videotoolbox` before `-i` for decoding and the `_videotoolbox` suffix for encoding. Plain codec names select CPU encoding. At the default log level, the CLI prints the active backend for each video stage. An explicit request fails when the requested session cannot open. To allow software fallback at selection or open, pass `--hwaccel-fallback cpu`. A failure after the session starts stops the conversion. The CLI does not replay a partly consumed stream.

### Check the current Mac

`hwaccels --codecs` prints one row per native FourCC. `hwaccels --codec NAME` accepts a codec family, a listed name or a FourCC. Add `--json` for a JSON array with `codec`, `fourcc`, and independent `hardware` and `adapter` decode/encode booleans. A known codec with no hardware support returns false values and exit status 0. Unknown names exit with status 2.

- **Hardware** shows what macOS reports on this computer. The host registers supplemental VP9 and professional codecs, calls `VTIsHardwareDecodeSupported` per subtype and checks the hardware-only entries from `VTCopyVideoEncoderList`. A CPU model string or an OS version does not determine this matrix. In particular, AV1, VP9 and individual ProRes profiles can be absent on older machines.
- **Adapter** shows the intersection of those results and the operations this CLI implements. RAW sensor data, depth/disparity maps and Dolby Vision-specific sessions are discovery-only. A positive result still depends on the file's profile, resolution, timing and the ability to allocate a session.
- **Opening a session** checks the exact direction and subtype again. The host requires hardware in the creation specification and checks the active hardware property. Some JPEG components omit the optional property. For JPEG only, the provider accepts a successful hardware-required session when that property is unsupported. A reported false value always rejects the session. A sandbox, VM or busy media engine can prevent session creation.

### Supported inputs and outputs

| Codec | Decode | Encode | Input constraints and examples |
|---|---|---|---|
| H.264 / HEVC | Yes | Yes | Progressive, four-byte NAL lengths, fixed avcC/hvcC. Output is H.264 Baseline or HEVC Main without B-frames. |
| HEVC with alpha | Yes | Yes | Paired base and alpha layers in hvcC, including alpha-channel information. YUVA420P input selects the separate hardware subtype. |
| AV1 | Yes | — | Main, 8-bit 4:2:0, one displayed picture per access unit. Accepts av1C or a sequence header in the first sample, including IVF. |
| VP9 | Yes | — | Profile 0, one displayed frame per packet. The provider reads vpcC from MOV/MP4 or constructs it for WebM. |
| ProRes | Yes | Yes | Each of Proxy, LT, Standard, HQ, 4444 and 4444 XQ is queried separately. Use MOV with `-profile:v proxy\|lt\|standard\|hq\|4444\|4444xq`. The default hardware profile is Standard. |
| Motion JPEG | Yes | Yes | One complete 8-bit, three-component baseline JPEG per packet. Encode with `mjpeg_videotoolbox`. OpenDML JPEG has its own decode query. |

Use even dimensions from 16 through 4096 on each axis. The provider in `pkg/media/hwaccel/videotoolbox/` validates limits, codec headers, input planes and session lifetimes. A packet must yield one frame in submission order. Use CPU decoding for B-frame reordering, interlaced material, in-band parameter changes or Annex B. For H.264 and HEVC the MP4 muxer gets its configuration record from the first encoded sample. Average bitrate and constant quality map to the corresponding encoder properties. ProRes selects quality by profile.

The pipeline exchanges CPU planes with the system bindings in `apps/blood-media-macos/native/session.c`. The default is progressive, 8-bit, video-range 4:2:0. Motion JPEG decodes to full range. ProRes encoding also accepts 10-bit 4:2:2 planar input. The decoder downloads 8-bit 4:2:0, including a separate alpha plane for HEVC with alpha and ProRes 4444/4444 XQ. Only these alpha-capable encoders accept `yuva420p`. For a Y4M export with transparency, request `-vf format=yuva444p`. Use software for 10-bit output, HDR or other unsupported formats. The host copies CPU planes to and from CoreVideo pixel buffers, including when both stages use VideoToolbox.

### Reproducing the software comparison

Run `./build/blood-media-macos bench-videotoolbox` for H.264 and HEVC. Add `--codec av1`, `--codec vp9`, `--codec mjpeg`, `--codec prores` or `--codec all` to select other paths. The benchmark checks the local direction mask and skips unsupported hardware. It never counts CPU fallback as hardware.

The benchmark generates 30 moving 1280×720 frames at 30 fps, warms each path once and reports the median of three in-memory transcodes. Both encoders receive the same frames. ProRes Standard uses a 10-bit 4:2:2 version of the pattern. The other tests use 8-bit 4:2:0. H.264 and HEVC request 3 Mb/s and a 60-frame keyframe interval. The other codecs use their default quality settings. Timings include session setup, copies, demux, drain and mux. They exclude fixture generation and disk I/O.

Both decoders consume the same compressed bytes, using a software-encoded fixture for decode-only hardware. The benchmark checks frame counts, strict backend selection and decoded planes. For differing samples it prints decoder-to-decoder luma PSNR. The 8-bit comparison includes normalization of the software ProRes output. Compare encode speed alongside file size and luma PSNR. The encoders can select different bitrates and quantization on this one-second test.

#### Example from an Apple M5 Max

This run used a native arm64 release build with Blood 0.0.23, optimization level 3 and LTO disabled. Each row covers a full in-memory video pipeline. Decode timings include Y4M output.

| Operation | Pure Blood | VideoToolbox | Speedup |
|---|---:|---:|---:|
| H.264 encode | 18.6 fps | 188.8 fps | 10.16× |
| H.264 decode | 437.4 fps | 1013.7 fps | 2.32× |
| HEVC encode | 16.3 fps | 142.3 fps | 8.73× |
| HEVC decode | 208.8 fps | 1197.3 fps | 5.73× |
| AV1 decode | 194.1 fps | 771.5 fps | 3.97× |
| VP9 decode | 344.2 fps | 741.7 fps | 2.15× |
| ProRes Standard encode | 125.4 fps | 609.4 fps | 4.86× |
| ProRes Standard decode | 149.4 fps | 539.3 fps | 3.61× |
| Motion JPEG encode | 200.0 fps | 944.8 fps | 4.72× |
| Motion JPEG decode | 311.0 fps | 959.9 fps | 3.09× |

Both decoders produced identical planes on all 30 frames for H.264, HEVC, AV1 and VP9. The ProRes and Motion JPEG decoders differed, with 58.33 dB and 76.62 dB luma PSNR between decoders respectively. This Mac reported no AV1 or VP9 hardware encoder.

The next table compares each encoder's output against the original pattern. File sizes differ, so the speed comparisons do not establish equal quality at a fixed bitrate.

| Codec | CPU bytes | VideoToolbox bytes | CPU luma PSNR | VideoToolbox luma PSNR |
|---|---:|---:|---:|---:|
| H.264 | 352,506 | 421,602 | 48.61 dB | 43.39 dB |
| HEVC | 371,082 | 434,396 | 45.33 dB | 46.60 dB |
| ProRes Standard | 7,038,701 | 9,606,779 | 53.14 dB | 66.31 dB |
| Motion JPEG | 4,188,516 | 2,366,352 | 41.03 dB | 32.89 dB |

## Architecture & layering

```mermaid
flowchart LR
    cli["apps/blood-media<br/>provide { Accelerator.None }"]
    drv["apps/blood-media-macos<br/>VideoToolbox host + Apple layer"]
    guard["Accelerator.Guarded<br/>(ResourceLimits + Limits)"]
    svc["media.hwaccel.Accelerator<br/>(caps: [], default None)"]
    flt["media.filter.negotiate<br/>(MemoryKind, HwUpload/Download/Map)"]
    pipe["media.pipeline<br/>HwRuntime, VideoDecoderSession,<br/>VideoEncoderSession, *_with_hw"]
    cabi["media.cabi<br/>bmedia_hwaccel_* (0 wasm imports)"]

    cli --> pipe
    drv --> pipe
    drv --> guard --> svc
    pipe --> svc
    pipe --> flt
    flt --> svc
    cabi --> pipe
```

- **Why `media.core.VideoFrame` stays strictly CPU-resident:** Blood uses `linear struct` + `defer` (not implicit `Drop` destructors). Keeping `VideoFrame` CPU-only guarantees that dropping a `VideoFrame` inside `media.filter` can never silently leak a GPU handle (`CVPixelBufferRef`, `VASurfaceID`, `VkImage`, `ID3D12Resource`, `AHardwareBuffer`, or `dma-buf` fd). Hardware-resident frames travel as `media.hwaccel.VideoFrameData.Hw(SurfaceFrame)` and are released via `Accelerator.release_surface(id)` (or `OwnedSurface` linear guard / `release_frame_list`).

## OS × silicon × backend matrix

| Backend (`name`) | ID | Native API / library | Default memory | Decode mode | Target OS | Silicon vendors | Interop / sync |
|---|---:|---|---|---|---|---|---|
| `videotoolbox` | 2 | VideoToolbox / CoreVideo (`VideoToolbox.framework`) | `CvPixelBuffer` | Bitstream | macOS, iOS, iPadOS, tvOS, visionOS, Mac Catalyst, watchOS | Apple, Intel, AMD | `IoSurfaceId` / `IoSurfaceMachPort` (implicit) |
| `metal` | 3 | Metal / MPS (`Metal.framework`) | `MetalTexture` | Filter/compute | macOS, iOS, iPadOS, tvOS, visionOS, Mac Catalyst | Apple, Intel, AMD | `IoSurfaceId` / `CVMetalTextureCache` |
| `vaapi` | 4 | libva (`libva.so.2`) | `VaSurface` | Stateless | Linux, FreeBSD | Intel, AMD, NVIDIA (bridge), VirtIO | `DmaBufFd` + `SyncFileFd` / `VaSurfaceId` |
| `cuda` (`Nvcodec`) | 5 | nvcuvid / nvEncodeAPI / CUDA Driver (`libnvcuvid.so.1` / `nvcuvid.dll`) | `CudaDevice` | Hybrid | Linux, Windows | NVIDIA | `OpaqueFd` / `Win32NtHandle` / `Win32D3d11Texture` + timeline semaphore |
| `qsv` | 6 | oneVPL (`libvpl.so.2` / `libvpl.dll`) | `Opaque` | Bitstream | Linux, Windows | Intel | `VaSurfaceId` / `Win32D3d11Texture` |
| `amf` | 7 | AMD AMF (`amfrt64.dll` / `libamfrt64.so.1`) | `Opaque` | Bitstream | Windows, Linux | AMD | `Win32D3d11Texture` / `DmaBufFd` |
| `d3d12va` | 8 | `ID3D12VideoDevice` / `ID3D12VideoEncoder` (`d3d12.dll`) | `D3d12Resource` | Stateless | Windows | Intel, AMD, NVIDIA, Qualcomm, Microsoft | `Win32NtHandle` + `ID3D12Fence` timeline semaphore |
| `d3d11va` | 9 | `ID3D11VideoDevice` / DXGI (`d3d11.dll`) | `D3d11Texture2d` | Stateless | Windows | Intel, AMD, NVIDIA, Qualcomm, Microsoft | `Win32D3d11Texture` / `Win32NtHandle` |
| `mediafoundation` | 10 | `IMFTransform` / MFPlat (`mfplat.dll`) | `MediaFoundationSample` | Bitstream | Windows (incl. WoA) | Qualcomm, Intel, AMD, NVIDIA, Microsoft | DXGI device manager |
| `vulkan` | 11 | `VK_KHR_video_queue` / decode / encode (`libvulkan.so.1` / `vulkan-1.dll`) | `VulkanImage` | Stateless | Linux, Windows, Android, FreeBSD, macOS/iOS | NVIDIA, AMD, Intel, Qualcomm, Arm, Imagination, Apple, Samsung, Google | `DmaBufFd` / `Win32NtHandle` / `AHardwareBufferPtr` + timeline semaphore |
| `mediacodec` | 12 | `AMediaCodec` / `AHardwareBuffer` (`libmediandk.so`) | `AHardwareBuffer` | Bitstream | Android | Qualcomm, Google, MediaTek, Samsung, Arm, Rockchip, Amlogic | `AHardwareBufferPtr` + `SyncFileFd` |
| `v4l2m2m` | 13 | Linux V4L2 stateful M2M (`/dev/video*`) | `DmaBuf` | Bitstream | Linux | Broadcom, Qualcomm, MediaTek, Samsung, Amlogic, NXP, TI, NVIDIA, VirtIO | `DmaBufFd` |
| `v4l2request` | 14 | Linux V4L2 stateless Request API (`/dev/media*` + `/dev/video*`) | `DmaBuf` | Stateless | Linux | Rockchip, Allwinner, Broadcom, Amlogic, MediaTek, NXP, Qualcomm | `DmaBufFd` + `SyncFileFd` |
| `rkmpp` | 15 | Rockchip MPP / RGA (`librockchip_mpp.so.1`) | `MppBuffer` | Bitstream | Linux | Rockchip | `DmaBufFd` |
| `opencl` | 16 | OpenCL ICD (`libOpenCL.so.1` / `OpenCL.dll`) | `OpenClImage` | Filter/compute | Linux, Windows, Android, FreeBSD, macOS | Intel, AMD, NVIDIA, Qualcomm, Arm, Apple | `VaSurfaceId` / `OpaqueFd` / `cl_khr_sharing` |
| `webcodecs` | 17 | W3C WebCodecs (`VideoDecoder` / `VideoEncoder` / `ImageDecoder`) | `WebCodecsFrame` | Bitstream | Browser (`wasm32`) | Host-managed | `WebCodecsId` (via separate host-import package) |
| `webgpu` | 18 | W3C WebGPU (`GPUDevice` / WGSL) | `WebGpuTexture` | Filter/compute | Browser (`wasm32`), Linux, Windows, Android, macOS, iOS | Host-managed | `WebCodecsId` / native sharing |
| `drm` | 19 | Linux DRM PRIME (`libdrm.so.2`) | `DmaBuf` | Transfer/interop | Linux | All KMS/DRM SoCs & GPUs | `DmaBufFd` |
| `vdpau` | 20 | `libvdpau` (`libvdpau.so.1`) | `VdpauSurface` | Stateless | Linux, FreeBSD | NVIDIA, AMD | `OpaquePtr` (legacy decode) |
| `rocm` | 21 | AMD ROCm / HIP (`libamdhip64.so`) | `RocmDevice` | Filter/compute | Linux, Windows | AMD | `OpaqueFd` / `Win32NtHandle` |
| `custom` | 255 | Caller-supplied `Accelerator` layer (ASIC/FPGA/C-ABI/Wasm host) | `Opaque` | Bitstream | All | Any | `OpaquePtr` / `ExternalHandleKind` |

Special sentinel IDs: `none` (`0`, CPU baseline) and `auto` (`1`, preference-order selection).

## `std.os.target()` caveat (Blood `0.0.19`)

`TargetOs.current_compile_time()` uses Blood's intrinsic `std.os.target()` (`caps: []`, safe on `wasm32`), which currently exposes four coarse variants: `Linux`, `MacOs`, `Windows`, and `Wasm`. It folds **Android** into `.Linux` and **iOS / iPadOS / tvOS / visionOS / watchOS / Mac Catalyst** into `.MacOs`. Mobile/XR embedders and concrete backend layers should pass their exact `TargetOs` explicitly via `DeviceInfo.target_os` and `SelectionRequest.target_os` / `HwPipelineConfig.target_os` (or `--target android` / `--target ios` in `blood-media hwaccels`).

## Multi-backend stacking & handle tagging

Every concrete backend should be written as a **wrapping layer**:

```blood
pub layer Accelerator.Vaapi: Accelerator needs { Accelerator } { ... }
```

1. Tag every issued `DeviceId`, `PoolId`, `SurfaceId`, `DecoderId`, `EncoderId`, and `FilterId` using `encode_tagged_handle(backend, local_id)` (high 8 bits = `Backend.id()`, low 56 bits = non-zero backend-local handle or generation-tagged slot).
2. On `enumerate_devices()`, append this backend's devices to `Accelerator.enumerate_devices()?`.
3. On `open_device(spec)`, handle `spec.backend == <mine>` and forward all others inward.
4. On handle-taking operations, inspect `handle_backend(id.raw)` and forward unrecognized tags inward to `Accelerator`.
5. Stack layers over `Accelerator.None` and optionally wrap the outside in `Accelerator.Guarded(rlimits, climits)` to enforce `ResourceLimits` and `media.core.Limits` on every call and release invalid or over-limit backend-returned surfaces:

```blood
provide { media.hwaccel.Accelerator.None } {
    provide { media.hwaccel.Accelerator.Vaapi } {
        provide { media.hwaccel.Accelerator.Vulkan } {
            provide { media.hwaccel.Accelerator.Guarded(rlimits, climits) } {
                run_cli()?
            }
        }
    }
}
```

## Bitstream vs. stateless decode & framing BSFs

- **Bitstream decoders** (`VideoToolbox`, `Qsv`, `Amf`, `MediaFoundation`, `MediaCodec`, `V4l2M2m`, `Rkmpp`, `WebCodecs`): consume complete compressed `Packet` access units via `decoder_send_packet`. `VideoDecoderSession.open` inspects `CodecCap.framing` and calls `hw_required_framing_bsf` — if a backend requires `PacketFraming.AnnexB` and container extradata is length-prefixed (AVCC/HVCC/VVCC), it automatically initializes `h264_mp4toannexb`, `hevc_mp4toannexb`, or `vvc_mp4toannexb` via `BsfChain`.
- **Stateless decoders** (`Vaapi`, `D3d12va`, `D3d11va`, `Vulkan`, `V4l2Request`, `Vdpau`): accept parsed parameter buffers (`ParamKind` / `ParamBlob`), DPB `RefSurface` lists, and slice byte ranges via `decoder_submit_picture(decoder, PictureSubmit)`, reusing `blood-media`'s existing pure-Blood bitstream parsers in `media.video.{h264,hevc,vvc,av1,av2}` instead of linking C header parsers.
- **Zero-copy interop (`hwmap`):** Prefer `derive_device` + `map_surface` when two backends share a driver handle; otherwise use `export_surface` -> `ExternalSurfaceDesc` -> `import_surface`, honoring `SyncToken` (`wait_sync`) and storing raw OS pointers/fds strictly as opaque integer tokens outside `media.hwaccel`.
- **`SideData` preservation:** `VideoDecoderSession` attaches incoming packet `SideData` (ST 2086, CLLI, HDR10+, ST 2094-50, Dolby Vision RPU, captions) via `append_side_data_checked` so drivers that omit metadata cannot silently drop it; `upload_frame` and `download_frame` preserve `ColorDescriptor`, `Timestamp`, and `SideData` via `cpu_meta_to_surface` / `surface_to_cpu_frame`.

## Manifest templates for future backend packages

Concrete driver packages live in `pkg/media/hwaccel/<backend>/` (isolated from core `caps: []` packages). Because Blood's `Ffi` `Link` groups link settings by `common`, `macos`, `linux`, and `windows` (with `c_sources`, `include_dirs`, `c_flags`, `libs`, `lib_dirs`, `frameworks`, `ld_flags`):

### Linux VA-API / NVDEC / Vulkan / V4L2 / RKMPP (`pkg/media/hwaccel/vaapi/package.blood`)
```blood
Package {
    name: "media.hwaccel.vaapi"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_va_*"]
        link: Link {
            linux: LinkPlatform {
                c_sources: ["shim/va_shim.c"]
                libs: ["va", "va-drm", "drm"] // or dlopen at runtime to avoid hard SONAME dep
            }
        }
    }
}
```
- **NVDEC/NVENC:** `dlopen` `libnvcuvid.so.1` / `libnvidia-encode.so.1` (Linux) or `LoadLibraryW` `nvcuvid.dll` / `nvEncodeAPI64.dll` (Windows) so no CUDA SDK runtime is required at link time.
- **Vulkan Video:** `libs: ["vulkan"]` (or `vulkan-1` on Windows) + `VK_KHR_video_queue` function loading via `vkGetDeviceProcAddr`.
- **V4L2-M2M / V4L2-Request:** Linux `ioctl` shim over `/dev/video*` and `/dev/media*` (zero extra shared libraries).
- **RKMPP:** `libs: ["rockchip_mpp", "rga"]`.

### Windows D3D12VA / D3D11VA / MediaFoundation / AMF / QSV (`pkg/media/hwaccel/d3d12va/package.blood`)
```blood
Package {
    name: "media.hwaccel.d3d12va"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_d3d12_*"]
        link: Link {
            windows: LinkPlatform {
                c_sources: ["shim/d3d12_shim.c"]
                libs: ["d3d12", "dxgi"] // d3d11+dxgi for D3D11VA; mfplat+mfuuid for MediaFoundation
            }
        }
    }
}
```

### Android MediaCodec (`pkg/media/hwaccel/mediacodec/package.blood`)
```blood
Package {
    name: "media.hwaccel.mediacodec"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_mc_*"]
        link: Link {
            linux: LinkPlatform {
                c_sources: ["shim/mc_shim.c"]
                libs: ["mediandk", "android"]
            }
        }
    }
}
```

### Browser WebCodecs / WebGPU (`pkg/media/hwaccel/webcodecs/package.blood`)
Keep `media.cabi` strictly `0` host imports. A browser build that opts into WebCodecs/WebGPU links a separate wrapper package declaring its `extern "C"` host-import bridge symbols (`bmedia_wc_*` / `bmedia_wgpu_*`) and storing opaque JS object table IDs in `DeviceId`/`SurfaceId` (local 56-bit slot) and `ExternalSurfaceDesc.handle_bits`.

## CLI & C-ABI surface

- **CLI:**
  - `blood-media hwaccels [--target <os>] [--all] [--implemented] [--json]`
  - `-init_hw_device type[=alias][:selector[,k=v...]|@source]`
  - `-filter_hw_device alias`
  - Per-input: `-hwaccel <name|auto|none>`, `-hwaccel_device <sel|alias>`, `-hwaccel_output_format <fmt|keep|cpu>`, `-extra_hw_frames <N>`
  - Hardware-suffixed codecs: `-c:v h264_videotoolbox`, `-c:v hevc_nvenc`, `-c:v av1_vaapi`, etc.
  - Fallback & transfer control: `--hwaccel-fallback strict|next|cpu|next-then-cpu` (explicit backend defaults to `strict`; `-hwaccel auto` defaults to `next-then-cpu`), `--no-hw-implicit-transfer`
  - An unavailable or unsupported explicit backend exits with code `3` and suggests `--hwaccel-fallback cpu`.
- **C-ABI (`media.cabi`, additive v1, `0` wasm imports):**
  - `HWACCEL_*` constants matching `BACKEND_ID_*`
  - `bmedia_hwaccel_count`, `bmedia_hwaccel_id_from_name`, `bmedia_hwaccel_name`, `bmedia_hwaccel_list_json`, `bmedia_hwaccel_preferred_for_target`, `bmedia_hwaccel_parse_codec`

## Differential testing against pure-Blood CPU

Before promoting any backend's `SupportLevel` above `Planned`:
1. Wrap the backend in `Accelerator.Guarded(ResourceLimits.strict(), Limits.strict())` and verify zero leaked handles on normal exit, EOF, truncation, and oversized/malformed inputs.
2. Decode conformance streams with `transcode_with_hw` (and `DownloadCpu`) and compare bit-exact `framemd5` (or PSNR/SSIM tolerance for lossy/rounding-permitted profiles) against pure-Blood `transcode` and external oracles (`ffmpeg`, `dav1d`, `HM`, `VTM`).
3. Verify zero-copy `decode -> hw filter -> encode` keeps `uploads == 0` and `downloads == 0` while preserving `SideData` (`MasteringDisplay`, `ContentLightLevel`, `Hdr10Plus`, `DolbyVisionRpu`) and `ColorDescriptor`.
