# Platforms, Targets & Embedding

Because the entire `media.*` core is pure Blood with zero `unsafe`, zero C libraries, and `caps: []`, the exact same codebase compiles for desktop, server, mobile, and WebAssembly targets supported by Blood (`anomalyco/blood` `docs/targets.md`).

## Target matrix

| Target (`--target`) | LLVM Triple | Supported `--emit` | Notes |
|---|---|---|---|
| `linux-x64` | `x86_64-unknown-linux-gnu` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | **Verified locally** (CLI, `cdylib` + C11 header, `staticlib`; both `.so` and `.a` pass strict C11 smoke test). Requires glibc 2.27+, AVX2/BMI2 (or `BLOOD_CPU=generic`), Clang 16+, and `lld` on Blood `0.0.19` (`anomalyco/blood#59`). `--lto thin` works smoothly (`--lto off` is faster for iteration). |
| `linux-arm64` | `aarch64-unknown-linux-gnu` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | **Verified cross-compiled & emulated** (`exe`, `cdylib`, `staticlib`; bit-exact `wav -> flac -> wav`, `png -> qoi -> png`, and NEON `scale`/`bwdif` parity vs `linux-x64` under `qemu-aarch64`). glibc 2.27+, Clang 16+, `aarch64-linux-gnu` sysroot; `BLOOD_CPU=generic` drops Armv8.2 dotprod requirement. |
| `x86_64-unknown-linux-musl` / `aarch64-unknown-linux-musl` | same | `exe`, `ir` | **`x86_64-unknown-linux-musl` `exe` verified PASS** (`--release --opt 3 --lto off`: `18,564,144 B` / `17.7 MiB` statically linked, stripped ELF; `ldd` reports `not a dynamic executable`; `blood-media summary` exits `0`). `aarch64-unknown-linux-musl` and `media.cabi` remain IR/codegen verified. On Blood `0.0.19`, musl targets support static executables only (no `cdylib`) and require `musl-dev` or `BLOOD_MUSL_SYSROOT` to link. |
| `macos-arm64` | `aarch64-apple-darwin` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | IR/codegen verified from Linux; linking requires macOS 15+, Xcode Command Line Tools, and Apple `ld64`. |
| `macos-x64` | `x86_64-apple-darwin` | `exe`, `cdylib`, `dylib`, `ir` | Cross-compile only (no `staticlib`). |
| `windows-x64` / `windows-arm64` | `*-pc-windows-msvc` | `exe`, `cdylib`, `dylib`, `ir` | IR/codegen verified from Linux; linking requires MSVC CRT / Windows SDK (`ucrt.lib`, `vcruntime.lib`). Experimental in Blood `0.x` (no `staticlib`). |
| `wasm32-unknown-unknown` | `wasm32-unknown-unknown` | `exe`, `cdylib`, `ir` | **Verified `media.cabi` `--release --opt s` PASS in Node.js** (`14,122,129 B` / `13.5 MiB`, `0` host imports, `33` exports including `28` `bmedia_*`, `new WebAssembly.Instance(mod, {})` succeeds, `bmedia_abi_version = 1`). Needs `wasm-ld-19`, **Clang 19+** (Blood emits LLVM 19's `getelementptr nuw`, rejected by Clang 18), and `libclang_rt.builtins-wasm32.a` passed via `BLOOD_WASM_LD` for `__udivti3`. Release Wasm always uses ThinLTO (`--lto off` is rejected). On Blood `0.0.19`, `--dev` emits an `i64.load` validation error in `std.rt.str_block_take`; use `--release`. SIMD128 enabled by default (`BLOOD_CPU=-mno-simd128` disables it). |
| `wasm32-wasip1` | `wasm32-wasip1` | `exe`, `cdylib`, `ir` | `media.cabi` (`caps: []`) compiles and links (`cdylib`); `blood_media.main` cannot target `wasm32-wasip1` because `std.tasks.PoolTasks` pulls in `pthread_self` (`linux`/`macos` only). |
| `ios-arm64`, `ios-sim-arm64`, `maccatalyst-arm64`, `tvos-*`, `visionos-*`, `watchos-*` | Apple SDK triples | `staticlib`, `ir` | Cross-compile on macOS with Xcode SDK (`BLOOD_IOS_SDK`, etc.; fails before IR without SDK). |
| `android-arm64` | `aarch64-unknown-linux-android28` | `exe`, `cdylib`, `dylib`, `ir` | IR/codegen verified from Linux; linking requires Android NDK API 28+ (`ANDROID_NDK_HOME` or `BLOOD_CC`; no `staticlib`). |

For hardware video acceleration on Apple Silicon, build the [macOS VideoToolbox host](HWACCEL.md#apple-silicon-on-macos). An arm64 Mac with media engine access is required for the hardware comparison.

## Workspace cache

Blood 0.0.23 creates a fresh compiler store under `<cache>/v1/ws/<key>/f36/` on the first build or check. The old `.blood/` directory can stay in place during the upgrade. Deleting it or removing a worktree leaves the new cache intact.

Set `BLOOD_CACHE_DIR` to a writable directory outside the checkout if the default location is unavailable. If you set `BLOOD_DB` explicitly, point it at a separate store for this checkout. Use `blood cache prune --dry-run` to preview cache cleanup.

## Build commands

```sh
# 1. Native CLI binary (pass --release --opt 3 --lto thin for best cross-shard throughput)
BLOOD_CC=clang-19 blood build blood_media.main --release --opt 3 --lto off -o build/blood-media

# 2. C11 shared library + auto-generated header
BLOOD_CC=clang-19 blood build media.cabi --release --opt 3 --lto off --emit cdylib \
  --emit-header include/generated/blood_media.h \
  -o build/libblood_media.so

# 3. Static archive (Linux ELF / Apple arm64)
BLOOD_CC=clang-19 blood build media.cabi --release --opt 3 --lto off --emit staticlib \
  -o build/libblood_media.a

# 4. Shared library with custom runtime symbol prefix (when linking multiple Blood libs)
BLOOD_CC=clang-19 blood build media.cabi --release --opt 3 --lto off --emit cdylib \
  --rt-prefix bmedia_rt_ --emit-header include/generated/blood_media.h \
  -o build/libblood_media.so

# 5. WebAssembly release (requires Clang 19+, wasm-ld-19, and compiler-rt wasm32 builtins)
# Wrap wasm-ld to append libclang_rt.builtins-wasm32.a (for __udivti3) and point BLOOD_WASM_LD at it.
BLOOD_CC=clang-19 BLOOD_WASM_LD=/path/to/wasm-ld-wrap blood build media.cabi \
  --target wasm32-unknown-unknown --emit cdylib --release --opt s \
  -o build/blood_media.wasm
```

## Embedding in Blood

Depend on the umbrella `media` package or any individual `media.*` sub-package:

```blood
Package {
    name: "my-app"
    deps: [
        Dep { name: "media", source: .Git { url: "https://github.com/mweinbach/blood-media", tag: "v0.1.0", path: "pkg/media" } }
    ]
}
```

## Embedding in C / C++ / Rust / Swift / Kotlin / Python / Go

Build `media.cabi` with `--emit-header include/generated/blood_media.h` and link `libblood_media.{so,dylib,dll,a}`:

```c
#include <stdint.h>
#include <stdio.h>
#include "blood_media.h"

int main(void) {
    blood_thread_enter();
    const uint8_t mp4[16] = {0,0,0,16,'f','t','y','p','i','s','o','m',0,0,0,0};
    uint8_t out[64] = {0};
    if (bmedia_probe_bytes(mp4, sizeof(mp4), out, sizeof(out)) == 0) {
        uint32_t score = (uint32_t)out[0] | ((uint32_t)out[1] << 8);
        uint32_t len = (uint32_t)out[8] | ((uint32_t)out[9] << 8);
        printf("container=%.*s score=%u\n", (int)len, (const char *)(out + 16), score);
    }
    blood_thread_leave();
    return 0;
}
```

On macOS, the shared library uses `@rpath/libblood_media.dylib`. Save the example as `build/probe.c` and link it with the library built in the [quick start](../README.md#quick-start). The executable will look for the library beside itself.

```sh
clang -std=c11 -Iinclude/generated build/probe.c build/libblood_media.dylib \
  -Wl,-rpath,@loader_path -o build/probe
./build/probe
```
