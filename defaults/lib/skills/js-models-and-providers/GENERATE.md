# `js generate`: media models in brief

`js generate` is a command in the `js/commands.py` table, with its own
parser (`js/generate_cli.py`, `allow_abbrev=False`). It calls media endpoints
directly over httpx2, **not** through the `ai` SDK. `js generate --help` is
the full flag list.

```
js generate (--t2i|--i2i|--t2v|--i2v|--r2v|--v2v|--extend-video|--tts|--stt|--music|--sfx)
  [-m MODEL] [-u URL] [--space OWNER/NAME] [--api-name FN] [--param-json KEY=JSON ...]
  [-p TEXT | -p - | --prompt-file F] [-o PATH | -o -] [--format FMT] [--dry-run]
  [--enhance] [-a AGENT] [--enhance-model M] [--enhance-url URL]
  + per-kind flags: --image --ref --mask --markup -n --size --quality --background
    --aspect-ratio --resolution --video --first-frame --last-frame --keyframe SEC=FILE
    --audio/--no-audio --duration --submit-only --resume ID --audio-file --timestamps
    --diarize --list-voices --voice --instructions --language --composition-plan
    --lyrics --instrumental --loop
  + diffusion sampling (images and video): -W/--width N -H/--height N --steps N --cfg/--guidance-scale SCALE
    --negative-prompt TEXT -s/--seed N --sampler NAME --scheduler NAME --lora NAME[=WEIGHT]
```

The diffusion flags go out under diffusers' names: `num_inference_steps`,
`guidance_scale`, `negative_prompt`, `seed`, `sampler`, `scheduler`, and
`loras` as `[{"name", "weight"}]`; `-W`/`-H` go as `width`/`height` on
images and as `size` `WxH` on video (radiance's video route reads no
`width`), which is what radiance (`~/Repos/radiance`,
`core/server/images.cpp` and `videos.cpp`) reads. Google native image routes
refuse them. A Space gets `steps` and `seed` (the H3 Turbo workflow's inputs)
and refuses the rest: name its own inputs with `--param-json`.

Exactly one operation per run. A flag that does not belong to the operation
is an error. `--resume` alone means `--t2v`; `--list-voices` alone means `--tts`.

## Choosing the model

| Kind | Setting | Env |
| --- | --- | --- |
| t2i, i2i | `IMAGE_MODEL` | `JS_IMAGE_MODEL` |
| t2v, i2v, r2v, v2v, extend-video | `VIDEO_MODEL` | `JS_VIDEO_MODEL` |
| tts | `TTS_MODEL` | `JS_TTS_MODEL` |
| stt | `STT_MODEL` | `JS_STT_MODEL` |
| music | `MUSIC_MODEL` | `JS_MUSIC_MODEL` |
| sfx | `SFX_MODEL` | `JS_SFX_MODEL` |

Precedence: `-m` > env > jsrc layers. `js generate` has no `--extra`. With no
model at all: `js generate: set JS_IMAGE_MODEL or pass -m MODEL`.

A model may be a role of `MODEL_ROLES`. A failed request is judged like a chat's
(`ERRORS.md`): sent again, or sent to the role's next model with a line on
stderr. Neither once the endpoint made, charged or started the job: asking again
would pay twice. A connection lost after the request went out may have cost too,
so the same model is not asked again, only the next one.

- **`-m provider/model`** routes like chat models (`routing.resolve`): it needs a saved login, a pinned `PROVIDER`, or `OPENROUTER_API_KEY`. `elevenlabs/<id>` with no login goes to `https://api.elevenlabs.io/v1` with `ELEVENLABS_API_KEY`.
- **`-u URL`** is the same `model[:key]@host/path` form as chat `-u`. Key order: the URL, `JS_API_KEY`, an `API_KEY` set for that same URL or with no model, provider or URL, `ELEVENLABS_API_KEY` (for the ElevenLabs host), `ENDPOINT_DEFAULT_KEY`. `EXTRA_HEADERS` are added.
- **Spaces.** `--space owner/name`, or model `hf.space/owner/name`, is a Hugging Face Gradio Space (token `HF_TOKEN`); images and video only.
- **Base URL fallbacks** when the route has none: `openai` → api.openai.com/v1, `mistral` → api.mistral.ai/v1, `elevenlabs` → api.elevenlabs.io/v1. Any other provider needs a base URL.

## Endpoint families (`js/generate_request.py`)

| Family | Detected by | Endpoints |
| --- | --- | --- |
| OpenAI images (default) | anything else | `POST /images/generations`, `/images/edits` (multipart `image[]` + `mask`, or JSON with `--markup`) |
| Grok | provider `xai`, host api.x.ai, or model `grok-*` | JSON image edits; mask/markup refused |
| Google native | host generativelanguage.googleapis.com, a base ending `/v1beta`, or `cpa`/`cliproxyapi` with a `gemini-*image*` model | `/v1beta/models/<m>:generateContent`; `imagen-*` via `:predict` (t2i only) |
| Video (xAI shape) | video kinds | `POST /videos/generations` / `/videos/edits` / `/videos/extensions`, then poll `GET /videos/{id}` every 5 s |
| ElevenLabs | always for music and sfx; tts on the ElevenLabs provider or host | `/music`, `/sound-generation`, `/text-to-speech/{voice}`, `GET /voices` |
| Speech / transcription | tts / stt | `/audio/speech`, Grok `/tts`, `/audio/transcriptions` |

## Output

- **Default name.** `./out.png`, `./out.mp4`, or `./out.mp3` for tts, music and sfx. `stt` and `--list-voices` print to stdout.
- **Overwrites.** An existing file is **replaced** without warning (temp file, then `os.replace`).
- **Count.** `-n N` with N > 1 writes `stem-001.ext`, `stem-002.ext`, and so on.
- **Async jobs.** `--submit-only` prints the job id; `--resume ID` fetches the result later.
- **Dry run.** `--dry-run` prints the request JSON (method, url, fields, outputs) without calling anything.

## `--enhance` (a prompt writer model)

- **Turning it on.** `-a AGENT`, `--enhance-model M` or `--enhance-url URL` each turn it on.
- **Which writer agent.** `-a` (a full agent name), else the first `generate_writer.WRITERS` row matching the kind and the model's last path segment, else `media-writer`. The stock writers are the agents under `defaults/etc/agents/media/` (`media/h3-image`); only `js generate` and the `generate` tool run them, and the tool's `writer` takes no other agent:
  - image: `h3-image`, `gpt-image`, `^grok-` → grok-image, `gemini-*image` / `nano-banana` → gemini-image, `^imagen-` → imagen-image;
  - video: `^grok-` → grok-video, `hailuo` / `minimax-h3` → h3-video;
  - tts: `^gpt-*tts` → gpt-speech;
  - music → elevenlabs-music; sfx → elevenlabs-sfx.
- **Which model writes.** `--enhance-model`, else the model in `--enhance-url`, else the agent's `model:`, else `MODEL`. The stock writers name no `model:`, so by default they run on `MODEL`.
- **The call.** One tool-free call. The reply replaces the prompt (for tts it becomes `--instructions`). The run fails unless the reply finishes with `stop`.
- **Refused** for ElevenLabs tts, native Grok TTS and `--composition-plan`.

## Examples

The first and third were dry-run against this code. The Grok pair needs an `xai` login: without one it stops with `Provider 'xai' is not logged in`.

```sh
# Local OpenAI-style image server, no login; key falls back to ENDPOINT_DEFAULT_KEY
js generate --t2i -u http://sd-model@localhost:8888/v1 -p 'An owl at dusk' --aspect-ratio 16:9 --dry-run

# Grok video: submit, then resume (needs an xai login or PROVIDER=xai)
js generate --i2v -m xai/grok-imagine-video --first-frame out.png -p 'Slow push in' --duration 6 --submit-only
js generate --i2v -m xai/grok-imagine-video --resume <request_id> -o clip.mp4

# Image with a local refiner model writing the prompt (--dry-run shows the writer without calling it)
js generate --t2i -u http://sd-model@localhost:8888/v1 -p 'a heron' --enhance-url http://refiner-27b@gpubox:8080/v1 --dry-run
```

`docs/generate-media.md` lists options js does not have; none of its flags
exist.
