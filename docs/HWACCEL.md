# Hardware Acceleration Architecture (`media.hwaccel`)

`blood-media` keeps its core stack **100% pure Blood, zero `unsafe`, zero FFI, `caps: []`**. Hardware acceleration is wired as an opt-in, pure-Blood effect-service contract in `pkg/media/hwaccel/` (`media.hwaccel.Accelerator`, defaulting to `Accelerator.None`) paired with isolated future FFI driver packages under `pkg/media/hwaccel/<backend>/`.

> **Honest status:** In the core workspace, **all 21 concrete backends carry `SupportLevel.Planned`**. No native OS GPU/codec driver binaries are linked by default. The CLI binds `Accelerator.None` at its single swap point in `apps/blood-media/main.blood`, and `media.cabi` remains export-only with **0 host imports on `wasm32-unknown-unknown`**. `Accelerator.Emulated` is strictly an opt-in in-memory test/reference layer (`is_emulated: true`, `silicon_class: .CpuEmulated`) and is never wired into production CLI/C-ABI defaults or `Accelerator.None`.

## Architecture & layering

```mermaid
flowchart LR
    cli["apps/blood-media<br/>provide { Accelerator.None }"]
    drv["pkg/media/hwaccel/&lt;backend&gt;/<br/>(isolated FFI / driver layer)"]
    guard["Accelerator.Guarded<br/>(ResourceLimits + Limits)"]
    svc["media.hwaccel.Accelerator<br/>(caps: [], default None)"]
    flt["media.filter.negotiate<br/>(MemoryKind, HwUpload/Download/Map)"]
    pipe["media.pipeline<br/>HwRuntime, VideoDecoderSession,<br/>VideoEncoderSession, *_with_hw"]
    cabi["media.cabi<br/>bmedia_hwaccel_* (0 wasm imports)"]

    cli --> pipe
    cli -. swaps in .-> drv
    drv --> guard --> svc
    pipe --> svc
    pipe --> flt
    flt --> svc
    cabi --> pipe
```

- **Why `media.core.VideoFrame` stays strictly CPU-resident:** Blood uses `linear struct` + `defer` (not implicit `Drop` destructors). Keeping `VideoFrame` CPU-only guarantees that dropping a `VideoFrame` inside `media.filter` can never silently leak a GPU handle (`CVPixelBufferRef`, `VASurfaceID`, `VkImage`, `ID3D12Resource`, `AHardwareBuffer`, or `dma-buf` fd). Hardware-resident frames travel as `media.hwaccel.VideoFrameData.Hw(SurfaceFrame)` and are released via `Accelerator.release_surface(id)` (or `OwnedSurface` linear guard / `release_frame_list`).
- **Why no empty FFI backend stubs live under `pkg/media/hwaccel/<backend>/`:** `workspace.blood` declares `members: ["pkg/**", "apps/*"]`. Any OS-specific driver package added under `pkg/media/hwaccel/` is compiled as part of the workspace unless guarded or placed outside the default member glob; templates below show the exact manifest layout when building an opt-in backend on its target OS.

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

### Apple VideoToolbox + Metal (`pkg/media/hwaccel/videotoolbox/package.blood`)
```blood
Package {
    name: "media.hwaccel.videotoolbox"
    src: "."
    caps: [.Ffi]
    deps: [Dep { name: "media.core" }, Dep { name: "media.hwaccel" }]
    ffi: Ffi {
        symbols: ["bmedia_vt_*"]
        link: Link {
            macos: LinkPlatform {
                c_sources: ["shim/vt_shim.m"]
                frameworks: ["VideoToolbox", "CoreVideo", "CoreMedia", "CoreFoundation", "Metal"]
            }
        }
    }
}
```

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
  - Unlinked explicit backend exits with code `3` naming the expected package path and suggesting `--hwaccel-fallback cpu`.
- **C-ABI (`media.cabi`, additive v1, `0` wasm imports):**
  - `HWACCEL_*` constants matching `BACKEND_ID_*`
  - `bmedia_hwaccel_count`, `bmedia_hwaccel_id_from_name`, `bmedia_hwaccel_name`, `bmedia_hwaccel_list_json`, `bmedia_hwaccel_preferred_for_target`, `bmedia_hwaccel_parse_codec`

## Differential testing against pure-Blood CPU

Before promoting any backend's `SupportLevel` above `Planned`:
1. Wrap the backend in `Accelerator.Guarded(ResourceLimits.strict(), Limits.strict())` and verify zero leaked handles on normal exit, EOF, truncation, and oversized/malformed inputs.
2. Decode conformance streams with `transcode_with_hw` (and `DownloadCpu`) and compare bit-exact `framemd5` (or PSNR/SSIM tolerance for lossy/rounding-permitted profiles) against pure-Blood `transcode` and external oracles (`ffmpeg`, `dav1d`, `HM`, `VTM`).
3. Verify zero-copy `decode -> hw filter -> encode` keeps `uploads == 0` and `downloads == 0` while preserving `SideData` (`MasteringDisplay`, `ContentLightLevel`, `Hdr10Plus`, `DolbyVisionRpu`) and `ColorDescriptor`.
