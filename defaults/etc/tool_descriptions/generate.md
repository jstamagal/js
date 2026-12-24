Generate media with a media model: images, video, speech, transcripts, music and sound effects. This is `js generate`: each parameter is one of its options, and a call runs as the command does.

What comes back:
- each file written, one absolute path per line;
- with `submit_only`, `job ID` (fetch the result later with `resume=ID`);
- for `stt` and `list_voices` with no `output`, the transcript or voice list itself;
- with `dry_run`, the request as JSON, nothing sent;
- last, `cost $X` when the provider reports what the call cost.

Rules:
- A real call spends money. Make one only when the operator asked for media; use `dry_run` to check a request first.
- Pick `operation`; the model is `model`, else the IMAGE_MODEL, VIDEO_MODEL, TTS_MODEL, STT_MODEL, MUSIC_MODEL or SFX_MODEL setting for its kind.
- Name `output` with the extension of the format you want. Without it the file is `out.<ext>` in the working directory, replacing one already there.
- Relative input and output paths are read from the working directory; an input may also be an http(s) URL.
- A video call waits until the video is done, which can take minutes; `submit_only` returns at once and `resume` fetches it.
- With `enhance` (or `writer`), `prompt` is a brief: a prompt writer for the target model rewrites it first. Without it, `prompt` goes to the model verbatim.

<!--parameters-->

### operation

What to make: t2i (text to image), i2i (edit images: `image` or `ref`), t2v (text to video), i2v (`first_frame` to video), r2v (`ref` images to video), v2v (edit `video`), extend-video (continue `video`), tts (speak `prompt`), stt (transcribe `audio_file`), music, sfx (sound effect). Omit it only with `resume` or `list_voices`.

### prompt

What to make, or for tts the words to speak verbatim. A brief for the writer with `enhance`.

### model

The media model, as `--model` takes it (`provider/model`, or `hf.space/OWNER/SPACE`). Omit it for the setting of its kind.

### url

An endpoint URL instead of a saved login; a model name may ride in its user part (`http://MODEL@host/v1`).

### space

A Hugging Face Space (`OWNER/SPACE`) to run instead of a model.

### api_name

The Space function to call; only with `space`.

### params

Extra request fields: each key is sent with its JSON value as given.

### output

The file to write. Its extension picks the format. `-` returns the artifact as text (transcripts, voice lists).

### format

The output format (png, jpeg, webp, mp4, mp3, wav, txt, json, ...), when `output` has no extension.

### count

How many images; the files are numbered `NAME-001.EXT`, `NAME-002.EXT`, ...

### dry_run

Show the request, the output paths and, with `enhance`, the writer that would run; send nothing.

### enhance

Have the prompt writer for the target model turn `prompt` into the model's prompt first.

### writer

The prompt writer to use instead of the stock one for the target, by its name under media-agents/ (`h3-image`, `gpt-image`, `grok-video`, `media-writer`, ...). Implies `enhance`.

### enhance_model

The model the prompt writer runs on, instead of its own or MODEL; implies `enhance`.

### enhance_url

An endpoint for the prompt writer's model; implies `enhance`.

### image

i2i: the image to edit.

### ref

i2i, i2v, r2v: reference images, in order.

### mask

i2i: the mask image of the area to change.

### markup

i2i: an image marked up with the change to make.

### size

Images: the size, as the model takes it (1024x1024).

### quality

Images: the quality, as the model takes it (low, medium, high).

### background

Images: the background, as the model takes it (transparent, opaque).

### aspect_ratio

Images and video: the aspect ratio (16:9, 1:1, ...).

### resolution

Images and video: the resolution (720p, 1080p, 2K, ...).

### width

Images and video: the width in pixels; give `height` with it, and no `size`.

### height

Images and video: the height in pixels; give `width` with it, and no `size`.

### steps

Images and video: the number of denoising steps.

### cfg

Images and video: the classifier-free guidance scale (CFG).

### negative_prompt

Images and video: what to keep out of the result.

### seed

Images and video: the noise seed, for a repeatable result; -1 for random.

### sampler

Images and video: the sampler, by ComfyUI's name (euler, dpmpp_2m, ...).

### scheduler

Images and video: the noise scheduler, by ComfyUI's name (normal, karras, ...).

### lora

Images and video: LoRA adapters the server has loaded, each `NAME` or `NAME=WEIGHT`.

### video

v2v, extend-video: the source video.

### first_frame

i2v, r2v: the image the video starts on.

### last_frame

i2v, r2v: the image the video ends on.

### keyframe

i2v, r2v: images the video passes through, each `SEC=FILE`.

### audio

Video: true for a soundtrack, false for none; omit for the model's default.

### duration

Video, music, sfx: the length in seconds.

### submit_only

Video and Space jobs: submit and return the job id without waiting.

### resume

Fetch the result of a submitted job by its id; takes routing and output parameters only.

### audio_file

stt: the audio to transcribe.

### timestamps

stt: word timestamps (JSON output).

### diarize

stt: label the speakers (JSON output).

### list_voices

tts: list the model's voices instead of speaking.

### voice

tts: the voice.

### instructions

tts: how to speak it (tone, pace, accent).

### language

tts, stt: the language.

### composition_plan

music: a JSON composition plan file.

### lyrics

music: the lyrics, sent verbatim.

### instrumental

music: no vocals.

### loop

sfx: make the effect loop seamlessly.
