# AGK Image API Contract

`scripts/agk2img.py` supports GPT Image models through the OpenAI-compatible Images API. Requests use Sub2API async routes by default.

Supported model IDs include `gpt-image-flash`, `gpt-image-pro`, and
`gpt-image-ultra`. The bundled `agk2k12` client defaults to
`gpt-image-flash` when no model has been explicitly saved in
the shared `~/.agk2k12/config.json` or provided on the command line.

## Configuration

- Shared saved config: `~/.agk2k12/config.json`
- Fixed API base URL: `https://llm.aigokey.com`
- Environment variable: `AGK2K12_API_KEY`

The API base URL is fixed and cannot be overridden. The CLI appends `/v1` before sending requests.

## Generation

Endpoint:

```text
POST /v1/images/generations
```

JSON payload fields:

- `model`
- `prompt`
- `n`
- `size`
- `quality`
- `output_format`
- `background`
- `moderation`
- `output_compression`
- `response_format` (optional, usually `b64_json` or `url`)
- GPT Image 2.6: `complexity`, `frame_count`, `frame_duration_ms` (see below)

Client-only controls:

- `--preset draft|standard|final` adjusts local defaults before sending payloads
- `--api-retries` retries API POST requests; the default is 0 because image generation is usually non-idempotent
- `--download-retries` retries temporary image URL downloads; the default is 2
- `--retries` is a compatibility alias for both POST and download retries when a specific flag is omitted
- `--idempotency-key` sets the stable `Idempotency-Key` request header
- `--recover-stale` replaces only an expired output reservation after explicit recovery checks
- `--skip-existing` checks output paths before any API call and skips only when all target outputs already exist
- `--progress-interval N` prints a heartbeat during long API calls; `0` disables it
- `--profile` prints phase timings for API, fetch/write, and resize work
- `--resize-to WIDTHxHEIGHT` is local post-processing after output files are written; it is not sent to the API

`--size` is forwarded unchanged to the configured provider. The CLI does not
translate an aspect-ratio label such as `16:9`; use a size value documented by
the provider. GPT image endpoints support standard values such as
`1024x1024`, `1536x1024`, `1024x1536`, and `auto`. Custom resolutions depend
on the model and gateway. For GPT Image 2.6, use multiples of 16 and respect
the provider's aspect-ratio/pixel limits. GIF `size` is per frame; use `auto`
when the provider should select a size within its animation budget.

## Editing

Endpoint:

```text
POST /v1/images/edits
```

Multipart fields:

- all generation fields above
- repeated `image` file fields
- optional `mask` file field
- optional GPT Image 2.6 `markup` file field (transparent PNG; cannot coexist with `mask`)
- optional `input_fidelity`

## GPT Image 2.6 controls

The CLI enables these capabilities only for `gpt-image-2.6-flare` and
`gpt-image-2.6-sunburst`, including a saved default or per-job model. Existing
models retain their request shapes when the new options are absent.

| CLI / JSONL | API field | Behavior |
| --- | --- | --- |
| `--complexity` / `complexity` | `complexity` | `low`, `medium`, `high`; omitted stays omitted (upstream default is high) |
| `--output-format gif` / `output_format` | `output_format: "gif"` | Generate or edit; save native GIF bytes |
| `--frame-count` / `frame_count` | `frame_count` | Integer 2–16; omitted uses upstream default 9 |
| `--frame-duration-ms` / `frame_duration_ms` | `frame_duration_ms` | CLI follows the guide's 20–2000 ms range; upstream rounds to 10 ms; omitted uses 200 ms |
| `--output-format svg` / `output_format` | `output_format: "svg"` | Text-only generation, `n=1`; save native UTF-8 SVG bytes |
| `--markup` / `markup` | multipart `markup` file | Transparent PNG overlay aligned to the first image after orientation |

Complexity controls planning, independently of visual rendering quality. Keep
the caller's `quality` choice; 2.6 accepts `auto`, `low`, `medium`, `high`,
`xhigh`, and `max`. There is no identity-lock parameter. For precise edits,
use the original first, upload every reference, specify what to preserve, and
consider low complexity for a focused change. The CLI rejects explicit
`input_fidelity` for 2.6 because it is not documented for these models.
Re-upload a chosen result for a subsequent edit; `parent_output` does not
automatically load it.

Markup validation requires Pillow and checks the actual image format,
transparency (including palette transparency), and dimensions after EXIF
orientation. The first image must be PNG/JPEG/WebP. Both it and the overlay
are limited to 16,777,216 pixels and 50 MB; annotations must remain a separate
PNG with transparent pixels. Additional images are references. File checks
are skipped when `--skip-existing` reuses completed outputs.

Invalid combinations fail before submitting: GIF frame controls on non-GIF
output, GIF plus mask, markup plus mask, SVG on edits, SVG with `n != 1`, and
GIF/SVG with output compression or local resizing. SVG files cannot be edit
references. Explicit `.gif`/`.svg` output suffixes must match the format; the
default output path automatically receives the correct native suffix.

Example JSONL (input/markup paths are relative to this file):

```jsonl
{"model":"gpt-image-2.6-flare","prompt":"A mascot waves and returns to its starting pose; static camera; seamless loop","output_format":"gif","frame_count":9,"frame_duration_ms":200,"complexity":"low","out":"mascot.gif"}
{"operation":"edit","model":"gpt-image-2.6-sunburst","prompt":"Recolor only the circled vase; preserve its shape and the rest of the room","images":["room.png"],"markup":"annotations.png","quality":"high","complexity":"low","out":"room-edited.png"}
{"model":"gpt-image-2.6-sunburst","prompt":"A simple two-color mountain icon, clean vector paths","output_format":"svg","n":1,"out":"mountain.svg"}
```

Use the mixed `batch` command for that file. A job can override shared CLI
controls; a JSON `null` clears an inherited optional control such as `markup`
or `frame_count`. Manifests record format/complexity/frame values, and task
receipts retain the format so `wait --task-id` recovers the same artifact.
`inspect` recognizes GIF/SVG dimensions; it does not assess animation quality
or artwork. The static `resize` helper refuses GIF/SVG, preserving source bytes.

These are upstream capabilities, not local GIF assembly or raster-to-vector
conversion. The gateway, async storage pipeline and API key must support
them. Returned bytes are checked for the requested GIF/SVG format; a silent
PNG downgrade is an uncertain result, not success and not permission to
submit another POST. Gateway compatibility and account access require live
verification; local tests use simulated HTTP endpoints.

Official references: [image generation](https://developers.openai.com/api/docs/guides/image-generation),
[image prompting](https://developers.openai.com/api/docs/guides/image-prompting),
[edit API](https://developers.openai.com/api/reference/python/resources/images/methods/edit).

## Sub2API asynchronous image tasks

When the configured gateway is Sub2API-compatible, the CLI uses the asynchronous image protocol by default:

```text
POST /v1/images/generations/async
POST /v1/images/edits/async
GET  /v1/images/tasks/{task_id}
```

The submit body is the same JSON or multipart body as its synchronous counterpart. A successful submit returns `202 Accepted` with `id`/`task_id` and `status: processing`. The CLI then polls with the same API key until `status` is one of `completed`, `succeeded`, `ready`, or `done`, or until the task reports failure. Pending states include `queued`, `submitted`, `processing`, and `running`.

Sub2API stores the large upstream Base64 image in the configured S3-compatible object storage and returns a compact final body such as:

```json
{"status":"completed","result":{"data":[{"url":"https://..."}]}}
```

`write_outputs` downloads that URL without sending the gateway API key to object storage. Async submission always makes one POST. Transient GET errors are retried within the local wait limit; polling/download failures never resubmit generation. Unavailable async endpoints stop with a diagnostic, and legacy synchronous operation requires explicit `--sync`. A lost submit response without a task ID remains `uncertain` and cannot be recovered automatically by this protocol.

Use `--sync` to force synchronous requests, `--async-poll-interval` to change the default 3-second poll interval, and `--async-max-wait` to change the default 30-minute local wait limit. An expired local wait does not cancel the server task. Accepted IDs are printed immediately and saved under `~/.agk2img/tasks/<task_id>.json` before polling, even without a manifest. Records contain the original gateway, a key fingerprint (not the key), absolute output paths, resize target, remote state, and hashes of downloaded images. Query or resume without another POST:

```powershell
& .\scripts\agk2img.ps1 status --task-id imgtask_0123456789abcdef
& .\scripts\agk2img.ps1 wait --task-id imgtask_0123456789abcdef
# For a task ID obtained outside this client:
& .\scripts\agk2img.ps1 wait --task-id imgtask_external --out output/imagegen/recovered.png
```

`status --task-id` queries once; `status --task-id --wait` polls and prints the result only. The `wait` command also downloads it and writes a separate recovery manifest. It checks for active local writers, only reuses partial files whose hashes match this task's saved bytes, and refuses unrelated files unless `--force` is explicit. Confirmed remote failures are recorded as `failed`; transport failures remain `uncertain` and retain the task ID. `--recover-stale` cannot discard an accepted task to send a new POST.

Sub2API async images require the server-side storage switch, complete S3/R2 credentials, and an OpenAI API key group. No S3 credentials belong in this client. Use the submitting API key to query; unknown, expired, and differently owned IDs can return 404. Stored URLs may expire independently; GET cannot be assumed to renew a signed URL. Consult the provider for expired-result recovery rather than generating again.

Protocol source: [Sub2API asynchronous image tasks](https://github.com/Wei-Shaw/sub2api/blob/main/docs/ASYNC_IMAGE_TASKS.md).

## Response

The preferred response shape is:

```json
{
  "data": [
    { "b64_json": "..." }
  ]
}
```

If the API supports it, callers can request base64 output with `--response-format b64_json` to avoid signed URL download failures. The CLI also accepts equivalent base64 fields:

```json
{
  "data": [
    { "base64": "..." }
  ]
}
```

or:

```json
{
  "data": [
    { "image": "..." }
  ]
}
```

The `image` value may be base64, a `data:image/...;base64,...` URI, or an HTTP(S) URL.

The CLI also accepts image URL responses:

```json
{
  "data": [
    { "url": "https://..." }
  ]
}
```

or:

```json
{
  "data": [
    { "image_url": "https://..." }
  ]
}
```

or nested forms such as:

```json
{
  "data": [
    { "output": { "image_url": { "url": "https://..." } } }
  ]
}
```

## Batch and inspection

Batch commands accept JSONL jobs:

- `generate-batch`: text-only generation; defaults every job to `/v1/images/generations`
- `img2img-batch`: reference-image work; defaults every job to `/v1/images/edits`
- `edit-batch`: precise edits; defaults every job to `/v1/images/edits`
- `batch`: mixed operations selected by each job's `operation`

Batch jobs may contain `operation`, `images`, `mask`, `markup`, `input_fidelity`, `complexity`, `frame_count`, `frame_duration_ms`, `scene_id`, `scene_state`, `revision`, `parent_output`, and `revision_reason`, in addition to generation payload controls. Relative job image, mask and markup paths resolve from the JSONL directory. CLI-level `--image`, `--mask`, `--markup`, and supported payload controls provide shared defaults. CLI-level prompt input is a shared prefix prepended to every job prompt.

Use `--concurrency N` for dynamic parallel scheduling (default: 1, serial), `--manifest path.json` to record live outputs and status, and `--skip-existing` to resume partial runs. Prefer an explicit 2 or 3 for independent work within provider limits. Batch manifests are written before networking and updated atomically for `queued`, `in_progress`, `ok`, `skipped`, `dry-run`, `error`, and `uncertain` transitions. If only some outputs for a multi-output job exist, the CLI fails before making the API call instead of generating an ambiguous partial replacement.

`inspect` reads local image headers for PNG, JPEG, and WebP files. It can check file validity, dimensions via `--expect-size WIDTHxHEIGHT`, and alpha presence via `--require-alpha`. Use `--warn-only` when mismatches should be reported without a non-zero exit code.

`resize` resizes existing image files locally without making another API request. It requires Pillow and writes a suffixed file by default, or a caller-provided `--out` / `--out-dir`.

An in-place resize whose dimensions already match preserves the original bytes and metadata without resampling or re-encoding. A different output path still produces a file.

## Reservations, manifests, and timing

Before a live POST, the CLI checks every output path and creates an exclusive `.<filename>.agk2img.lock` reservation. Existing outputs and reservations fail before networking unless a complete output set is explicitly skipped. Successful image and manifest writes use a temporary file plus atomic replacement. An interrupted or ambiguous request leaves an `uncertain` reservation so another command cannot silently submit the same generation.

Inspect recovery state without sending a request:

```powershell
python scripts/agk2img.py status --out output/imagegen/result.png --manifest output/imagegen/result.manifest.json
```

Only pass `--recover-stale` after `reservation_state` is `stale` and process/provider checks confirm the original request is no longer active.

Live manifests record `status`, client version, request timeout, retry counts, idempotency key, recommended parent timeout, and staged `preflight_seconds`, `api_seconds`, `output_seconds`, `total_seconds`, `request_attempts`, and optional `download_attempts`. Completed batch entries also record shared `batch_wall_seconds` and `batch_completed_at`. `status --manifest` adds batch counts, running job IDs, cumulative completed API seconds, and final wall time when available.

Timing boundaries: these fields exclude agent/tool orchestration and Python startup. `api_seconds` includes request serialization/multipart construction, transport, provider waiting, response reading, and JSON decoding; it is not pure model generation time. `output_seconds` combines image decoding/download, writing, and resizing; failed output stages may remain zero. A 30-second heartbeat does not delay a ready response. Socket/parent timeouts are not target durations; the parent recommendation does not fully include URL download retries or post-processing.
