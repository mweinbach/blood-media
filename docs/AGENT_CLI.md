# Media jobs for agents

`blood-media agent` accepts structured jobs. It calls the same native probe and conversion code as the interactive CLI. No shell, FFmpeg executable or network service is required.

## Discover, plan, run

```sh
blood-media agent tools
blood-media agent plan @jobs.json
blood-media agent run @jobs.json
```

1. Read `tools[]` from `agent tools`. Each item supplies a `name`, `description`, JSON Schema in `input_schema` and a valid job in `example`. A tool adapter can pass its chosen job as JSON on stdin.
2. Use `agent plan` to check the whole request and inspect the equivalent CLI argument arrays. Planning opens no media files. Codec availability, matching streams, file permissions and device support are checked during execution.
3. Pass the same request to `agent run`. Check the exit code and parse the single JSON document on stdout even on failure. Array entries run in order. The runner passes arguments directly to the media library. Treat `argv` as an array for inspection and keep it out of shell command strings.

Both commands accept one JSON object or a nonempty array of up to 32 jobs. Omit the argument or use `-` for stdin, supply inline JSON as one argument, or use `@path` for a JSON file. A request is limited to 64 KiB and eight nesting levels. Text fields have a 4096-byte limit. Use local file paths relative to the process working directory or absolute paths. Create the output directories beforehand.

## Example batch

Save this as `jobs.json`. With a supported video and a replacement WAV file, it makes a silent five-second cut, adds a new soundtrack, saves a cover image and inspects the result. Specify the encoder explicitly when the target codec matters.

```json
[
  {"id":"cut","op":"video","input":"clip.mp4","output":"cut.mp4","start":"00:02.500","duration":5,"size":"640x360","video_codec":"h264","mute":true},
  {"id":"dub","op":"mux","input":"cut.mp4","audio_input":"voice.wav","output":"final.mp4","video_codec":"copy","audio_codec":"aac"},
  {"id":"cover","op":"frame","input":"final.mp4","output":"cover.png","start":1,"size":"320x180"},
  {"id":"verify","op":"probe","input":"final.mp4"}
]
```

Use the same path spelling when one job consumes another job's result. If a writer fails, downstream jobs referencing that destination receive `dependency_failed` even when an older file is present. Independent jobs continue. Successful outputs are retained.

## Operations

Each job needs `op` and `input`. Writers also require `output`, whose extension selects the container or image type. Optional string `id` values and destination paths must be unique in the batch. See `agent tools` for the fields allowed for each operation.

| Operation | What it does | Useful options |
|---|---|---|
| `probe` | Read format and stream metadata | Use `results[0].media.streams` to choose a workflow |
| `video` | Edit the first video stream and keep the first audio stream if present | `start`, `duration`, `size`, `fps`, `video_filter`, `video_codec`, `mute` |
| `frame` | Write one still from a video | `start`, `size`, `quality` |
| `image` | Convert, resize or filter a still | `size`, `video_filter`, `quality` |
| `audio` | Extract or convert audio | `sample_rate`, `channels`, `audio_codec`, `audio_filter`, `start`, `duration` |
| `mux` | Pair the first video track with the first audio track from the required `audio_input` file | `video_codec`, `audio_codec`, `audio_filter` |
| `remux` | Copy all mapped streams to a compatible container without re-encoding | Choose a compatible output extension |

For example, crop and rotate a clip, convert a PNG to JPEG, extract mono speech and change a container without re-encoding.

```sh
blood-media agent run <<'JSON'
[
  {"op":"video","input":"clip.mp4","output":"rotated.mp4","video_filter":"crop=320:180:0:0,transpose=1","video_codec":"h264","mute":true},
  {"op":"image","input":"photo.png","output":"small.jpg","size":"640x480","quality":85},
  {"op":"audio","input":"interview.mp4","output":"speech.wav","sample_rate":16000,"channels":1,"audio_filter":"volume=-6dB"},
  {"op":"remux","input":"clip.mp4","output":"clip.mov"}
]
JSON
```

Times accept seconds or a timestamp such as `"01:23.500"`. Each time must be within 24 hours and duration must be positive. Use `fps` for cadence changes. Use one comma-separated chain of single-input filters per stream. Stream copy cannot apply filters or re-encode settings to the copied track. Run `filters --implemented`, `codecs video --implemented` or `formats --implemented` to inspect the native CLI's support. Some codec, pixel format and container combinations require a runtime check.

### Apple Silicon

Check the actual machine before selecting an accelerated encoder. Use [the macOS build](HWACCEL.md#apple-silicon-on-macos) for both commands.

```sh
blood-media-macos hwaccels --codec h264 --json
blood-media-macos agent run '{"op":"video","input":"clip.mp4","output":"edit.mp4","decode":"videotoolbox","video_codec":"h264_videotoolbox","mute":true}'
```

Check decode and encode separately. Explicit hardware requests can fail with `unsupported`. For a software retry use `"decode":"none"` and `"video_codec":"h264"`. When acceleration is requested the conversion report includes `video_decode` and `video_encode` for the active backends.

## Results and file handling

Version 1 returns ordered `results` with zero-based `index`, optional `id`, `op`, paths and `ok`. A plan includes `argv` without the executable. A run reports `bytes` and either a `media` object for probes or `streams`, `frames_decoded`, `frames_encoded` and `packets` for writers. Stream copies can have zero decoded and encoded frames.

| Exit | Meaning | Where to look |
|---|---|---|
| 0 | Discovery, planning or all jobs succeeded | `tools` or `results` |
| 1 | At least one job failed during execution | Read `results[i].error.code` and `message` for each failed job |
| 2 | Invalid request, no jobs executed | Read the top-level `error`, optional `error.field` and `index` |

Existing destinations cause `output_exists` by default. Set `"overwrite":true` only for files the caller intends to replace. The runner renders in a temporary directory beside the destination and publishes each completed output separately. A failed conversion or zero-packet result leaves an existing destination intact. Default publication requires a filesystem that supports hard links. Keep the process's file permissions limited to the files and directories the caller is allowed to use.
