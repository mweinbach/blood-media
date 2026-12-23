# Platforms, Targets & Embedding

Because the entire `media.*` core is pure Blood with zero `unsafe`, zero C libraries, and `caps: []`, the exact same codebase compiles for desktop, server, mobile, and WebAssembly targets supported by Blood (`anomalyco/blood` `docs/targets.md`).

## Target matrix

| Target (`--target`) | LLVM Triple | Supported `--emit` | Notes |
|---|---|---|---|
| `linux-x64` | `x86_64-unknown-linux-gnu` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | **Verified locally** (CLI, `cdylib` + header, `staticlib`). Requires glibc 2.27+, AVX2/BMI2 (or `BLOOD_CPU=generic`), Clang 16+, and `lld` on Blood `0.0.19` (`anomalyco/blood#59`). |
| `linux-arm64` | `aarch64-unknown-linux-gnu` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | glibc 2.27+, Clang 16+; `BLOOD_CPU=generic` drops Armv8.2 dotprod requirement. |
| `x86_64-unknown-linux-musl` / `aarch64-unknown-linux-musl` | same | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | Needs `musl-dev` or `BLOOD_MUSL_SYSROOT`. |
| `macos-arm64` | `aarch64-apple-darwin` | `exe`, `cdylib`, `staticlib`, `dylib`, `ir` | macOS 15+, Xcode Command Line Tools. |
| `macos-x64` | `x86_64-apple-darwin` | `exe`, `cdylib`, `dylib`, `ir` | Cross-compile only (no `staticlib`). |
| `windows-x64` / `windows-arm64` | `*-pc-windows-msvc` | `exe`, `cdylib`, `dylib`, `ir` | Experimental in Blood `0.x` (no `staticlib`). |
| `wasm32-unknown-unknown` | `wasm32-unknown-unknown` | `exe`, `cdylib`, `ir` | Needs `wasm-ld` **and Clang 19+** (verified on `0.0.19`: Blood emits LLVM 19's `getelementptr nuw`, which Ubuntu 24.04's default Clang 18.1.3 rejects). SIMD128 enabled by default (`BLOOD_CPU=-mno-simd128` disables it). |
| `ios-arm64`, `ios-sim-arm64`, `maccatalyst-arm64`, `tvos-*`, `visionos-*`, `watchos-*` | Apple SDK triples | `staticlib`, `ir` | Cross-compile on macOS with Xcode SDK (`BLOOD_IOS_SDK`, etc.). |
| `android-arm64` | `aarch64-unknown-linux-android28` | `exe`, `cdylib`, `dylib`, `ir` | Android NDK API 28+ (`ANDROID_NDK_HOME` or `BLOOD_CC`; no `staticlib`). |

## Build commands

```sh
# 1. Native CLI binary
blood build blood_media.main -o build/blood-media

# 2. C11 shared library + auto-generated header
blood build media.cabi --emit cdylib \
  --emit-header include/generated/blood_media.h \
  -o build/libblood_media.so

# 3. Static archive (Linux ELF / Apple arm64)
blood build media.cabi --emit staticlib -o build/libblood_media.a

# 4. Shared library with custom runtime symbol prefix (when linking multiple Blood libs)
blood build media.cabi --emit cdylib --rt-prefix bmedia_rt_ \
  --emit-header include/generated/blood_media.h \
  -o build/libblood_media.so

# 5. WebAssembly (requires Clang 19+ and wasm-ld)
BLOOD_CC=clang-19 blood build media.cabi \
  --target wasm32-unknown-unknown --emit cdylib \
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
    const uint8_t mp4[12] = {0,0,0,20,'f','t','y','p','i','s','o','m'};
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
