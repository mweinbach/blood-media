---
name: blood-media-contributor
description: Implement, test, or review a container, codec, HDR, spatial audio, filter, or pipeline module inside `blood-media`. Use before editing any `.blood` file in this repository or coordinating a swarm wave.
---

# Contributing to `blood-media`

Follow this checklist whenever adding or updating a module in `blood-media`.

## 1. Read the contracts first

1. Read `AGENTS.md` (invariants and package map).
2. Read the version-matched Blood skill (`~/.agents/skills/blood/SKILL.md` or `blood guide`) for exact compiler syntax.
3. Read the domain doc for your task:
   - `docs/ARCHITECTURE.md` (DAG, `media.io`, `SideData`, `Limits`, C-ABI)
   - `docs/HDR_AND_COLOR.md` (HDR10, HLG, HDR10+, ST 2094-50, Dolby Vision, gain maps)
   - `docs/AUDIO_AND_SPATIAL.md` (PCM/DSD, resampling, loudness, IAMF/OAR, Ambisonics, ADM, Atmos/DTS:X, HRTF)
   - `docs/TESTING_AND_CONFORMANCE.md` (oracle tolerances, fuzzing, `Limits`, SIMD parity)
   - `docs/SWARM_PLAYBOOK.md` (file ownership & wave boundaries)
4. Inspect live signatures with `blood map pkg/media/core --sig` and `blood show --docs SYMBOL` instead of assuming.

## 2. Hard constraints

- **Zero C FFI, zero `unsafe`, `caps: []`** everywhere under `pkg/media/` except `media.io.fs` (`caps: [.Fs]`) and `media.cabi` (`@export` boundary only).
- **Zero-trust parsing:** accept `media.core.Limits` and call `check_dimensions` / `check_byte_limit` before every allocation; cap recursion with `limits.max_depth`.
- **Clean-room:** implement from public specs (RFC, ITU-T, ISO/IEC, SMPTE, ETSI, AOMedia). Use `ffmpeg`, `dav1d`, `aomdec`, `avmdec`, `dovi_tool`, `hdr10plus_tool`, `flac`, `opusdec`, `iamf_tools`, etc. strictly as black-box differential test oracles.
- **Honest status & failures:** return `fail .Unsupported` for unimplemented paths; never emit fabricated frames or silent PCM. Only promote `SupportLevel` in `pkg/media/registry/` after tests pass (and only when authorized by your swarm brief).
- **Preserve `SideData`:** carry HDR/DV/gain-map/film-grain/spatial/caption/tag side data through demuxers, BSFs, filters, and pipelines; never drop it silently.
- **No `blood-lint` issues:** `pub`/`priv` explicit visibility, `//`/`///` comments only (no `/* */`), no `let mut`, no namespace-stuttering type names, no `@derive(Copy)` on structs > 64 bytes, no wildcard `silent_catch` arms, no 4+ consecutive `str` params.

## 3. Folder layout inside your package

- Keep the parent `namespace` (do **not** add a nested `package.blood` unless marking a new capability, FFI, or optional-dependency boundary).
- Place sibling tests in `*_tests.blood`.
- For SIMD-tuned kernels, keep a dedicated file with a scalar reference and the 3-line header:
  ```blood
  // Kernel: ...
  // Reference: pkg/media/.../foo_tests.blood#ref_foo
  // Test: pkg/media/.../foo_tests.blood#exact test title
  ```

## 4. Minimum verification before finishing

```sh
blood check && blood test && blood lint
```

Include in every test file:
1. Valid round-trip / reference-oracle vector tests.
2. Empty input (`[]`), 1-byte input, and every prefix truncation of a valid header.
3. Hostile `Limits` test (huge dimensions/lengths/nesting rejected without allocating).
4. Seeded fuzz test (`(seed: u64, mut random: std.Tape)`).
