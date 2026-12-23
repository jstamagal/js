# Media generation: what js does not do

`js generate` is built; [Generate media](user-guide.md#generate-media) is its
page. This is the rest of the research of 2026-11-24: options and workflows js
has no form of. Every flag in the tables is a proposed spelling `js generate` does not take.

## Flags

| Area | Candidate flags | What they buy |
| --- | --- | --- |
| Operations | `--inpaint`, `--outpaint`, `--upscale` | Image work beyond an edit with `--mask`. |
| Sources and roles | `--style-ref`, `--subject-ref`, `--pose-ref`, `--voice-ref FILE` | A reference with a stated role; `--ref` is one ordered list. |
| Files and pipes | `--negative-prompt-file`, `--output-dir DIR`, `--output-template TEMPLATE`, `--force`, `--metadata-out FILE`, `-q/--quiet`, `--json`, `--json-stream` | Named sets, and paths, media types and job IDs as JSON. |
| Full endpoint surface | `--request-file JSON`, `--schema` | A whole request as the base, and the endpoint's own inputs listed. |
| Image render | `--compression`, `--style`, `--palette`, `--complexity`, `--input-fidelity`, `--strength`, `--scale`, `--tile` | Edit fidelity, denoising strength and seamless textures. Even models of one family accept different fields. |
| Diffusion | `--clip-skip`, `--denoise`, `--control-image`, `--control-type`, `--control-strength`, `--checkpoint`, `--vae`, `--device`, `--offload` | Pose, depth and edge guidance and local memory choices where the backend has them. |
| Video | `--fps`, `--frames`, `--motion-strength`, `--shot-type`, `--camera`, `--extend-direction`, `--reference-weight`, `--watermark` | Camera moves may compile into documented prompt tokens. |
| Speech | `--speed`, `--pitch`, `--volume`, `--stability`, `--similarity`, `--speaker-boost`, `--pronunciation-dictionary`, `--normalize-text`, `--previous-text`, `--next-text`, `--sentence-silence`, `--timestamps-out FILE` | Phonemes, pacing and neighbouring context for pickup lines. |
| Music | `--lyrics-file`, `--respect-section-durations`, `--melody-ref`, `--continue-from`, `--genre`, `--mood`, `--instrument`, `--bpm`, `--key`, `--time-signature` | A guiding melody or continuation audio. With text-only controls, tempo and key become directions in the prompt. |
| Sound effects and audio encoding | `--prompt-influence`, `--codec`, `--sample-rate`, `--bitrate`, `--channels` | A specific delivery encoding. |

Until one of these exists, `--param-json KEY=JSON` sends a field the endpoint
takes.

## Around a run

| Feature | Candidate interface | Behavior |
| --- | --- | --- |
| Prompt enhancement | `--enhance-only`, `--save-prompt FILE`, `--edit-prompt`, `--provider-optimizer on\|off\|auto` | Print, keep or edit what the writer wrote before anything is submitted. |
| Remote jobs | `--wait SEC`, `--status ID`, `--cancel ID`, `--logs` | More than `--submit-only` and `--resume`. |
| Receipt and replay | `--manifest FILE`, `--replay FILE`, `--embed-metadata`, `--save-request FILE` | Save model, prompts, input hashes, seed, output paths and warnings; run it again with overrides. |
| Auditions and batch | `--batch FILE.jsonl`, repeatable `--variant TEXT`, `--seed-list`, `--concurrency N`, `--skip-existing`, `--retry-failed`, `--contact-sheet FILE` | Stable job and output names, one result per input, a visual index for choosing takes. |
| Cost and progress | `--estimate`, `--max-cost`, `--progress`, `--open`, `--play` | An estimate with units; for a hard budget, an unknown price stops the run. |
| Delivery | `--subtitles FILE.srt`, `--alignment FILE.json`, `--thumbnail FILE`, `--poster-time SEC`, `--last-frame-out FILE`, `--transcode FORMAT`, `--normalize-loudness` | Reuse native timing and artifacts first; the rest is local media work. |
| Native ComfyUI | an API-format workflow at `POST /prompt` | Bind the inputs to the workflow, find the outputs by prompt ID, fetch them through `/view`. [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes) |

## Workflows

Proposed, each with a precedent and the extra work it needs.

| Workflow | A command one might want | What makes it worth building |
| --- | --- | --- |
| Audition a prompt across models | `js generate --compare models.txt --t2i -p 'A squirrel with big nuts' --contact-sheet picks.png` | Arrange models in columns and original/enhanced prompts in rows. Label each cell with its model, cost when known and output ID. Keep a winning image as the next reference. A common seed across different engines cannot guarantee a matched composition. [Variant generation](https://github.com/niieani/imagegen) · [OpenAI comparison guidance](https://developers.openai.com/api/docs/guides/image-prompting) |
| Storyboard with replaceable shots | `js generate --storyboard shots.yaml --shot 3 --assemble trailer.mp4` | Generate stills, approve the anchors, animate shots independently, then assemble in order. Save the chosen last frame as the next first frame. Changing shot 3 can invalidate shot 4 if it uses that frame. Track that dependency explicitly. [Veo first/last frame](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/video/generate-videos-from-first-and-last-frames) · [Higgsfield explainer blocks](https://github.com/higgsfield-ai/cli#video-explainer) |
| Draw a change at a timestamp | `js generate --v2v --video scene.mp4 --at 2.4 --markup arrows.png -p 'Follow this arc'` | Extract the frame, annotate where movement should go, and submit the source plus annotated frame. A backend with that workflow can do the heavy lifting. [Higgsfield draw-to-video workflow](https://github.com/higgsfield-ai/cli#workflows) |
| Write motion before spending on video | `js generate --storyboard shots.yaml --enhance-only --save-prompt motion.json` | Have a vision model look at each approved still and draft just the action and camera movement. Edit the manifest, then submit only the chosen shots. This is particularly useful when a cheap still reveals something the original text missed. [fal-media-pipeline prompt editing](https://github.com/JChan2787/fal-media-pipeline#motion-prompt-editing-workflow) |
| Regenerate one spoken line | `js generate --script scene.json --replace-line 7 --subtitles scene.srt` | Retain the neighboring context and voice, synthesize the pickup, splice it into the track, and shift later subtitle timestamps using alignment. Saves paying for and re-auditioning the rest of the performance. [ElevenLabs context](https://elevenlabs.io/docs/api-reference/text-to-speech/convert) · [Speech alignment](https://elevenlabs.io/docs/api-reference/text-to-speech/convert-with-timestamps) |
| Hum a cue, score a scene | `js generate --music --melody-ref hum.wav -p 'Muted trumpet over brushed drums'` | Melody guidance is a single call on a compatible MusicGen checkpoint. A deeper workflow first drafts a section plan, renders alternatives, then mixes a chosen bed under dialogue with ducking and loopable room tone. [MusicGen melody conditioning](https://github.com/facebookresearch/audiocraft/blob/main/docs/MUSICGEN.md) · [ElevenLabs composition plans](https://elevenlabs.io/docs/eleven-api/guides/how-to/music/composition-plans) · [FFmpeg audio filters](https://ffmpeg.org/ffmpeg-filters.html#Audio-Filters) |
| Reopen an image as a recipe | `js generate --replay hero.png --variant 'blue hour' -o hero-blue.png` | Read embedded parameters or the sibling manifest, recover references by hash, and rerun with one change. Report unavailable inputs or revisions. Comfy outputs can carry the graph that generated them. [Comfy workflow metadata](https://github.com/Comfy-Org/docs/blob/main/development/api-development/workflow-metadata.mdx) |
| Shell pipelines and named workflows | `js generate --t2i -p 'A forest at dawn' -o - \| js generate --i2v --first-frame - -p 'Slow push in' -o forest.mp4` | The simple pipeline can work as soon as single-artifact stdin/stdout works. For branching, propose `--workflow FILE --input name=value --from-step ID` with named outputs, cached steps and durable job IDs. Replicate chains predictions and can scaffold code from a prediction. Comfy CLI already runs exported graphs. [Replicate CLI](https://github.com/replicate/cli) · [Comfy CLI](https://github.com/Comfy-Org/comfy-cli) |

## CLI patterns to borrow

| Existing command | Design lesson |
| --- | --- |
| `genmedia run ENDPOINT --help` | Show the exact endpoint's flags on demand. This makes a very large option surface navigable. [fal genmedia CLI](https://github.com/fal-ai-community/genmedia-cli) |
| `replicate model schema suno-ai/bark` | Inspect typed inputs, choices and output shapes before building a command. [Replicate CLI](https://github.com/replicate/cli#view-a-models-inputs-and-outputs) |
| `comfy run --workflow ./workflow.json --where cloud` | A reusable graph and a job ID work across submission, waiting and retrieval. [Comfy CLI](https://github.com/Comfy-Org/comfy-cli) |
| `sd-cli -m model.safetensors -p 'A lighthouse at dusk'` | A local runner can have the same one-line ergonomics as a hosted API. [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp) |
| `edge-tts --text 'Winter came early.' --write-media line.mp3 --write-subtitles line.srt` | Timing sidecars are useful even for a one-line voice command. [edge-tts](https://github.com/rany2/edge-tts) |
| `elevenlabs music compose --json - --output bed.mp3` | A structured composition plan can come through stdin, while the audio goes straight to a named file. [ElevenLabs CLI](https://github.com/elevenlabs/cli/blob/main/reference.md) |

## Sources

Checked 2026-11-24 against published API contracts, implementation source and local tool help. The flag names are proposed js spellings. The headings identify verified implementations. Individual models, installed nodes and server versions determine availability.

- **Image HTTP routes.** Compare sd.cpp's separate OpenAI compatibility, sdapi and native field tables with OpenAI's generation/edit contracts. The variations reference explicitly documents the replacement operation. [sd.cpp server routes and fields](https://github.com/leejet/stable-diffusion.cpp/blob/master/examples/server/api.md) · [GPT Image generation](https://developers.openai.com/api/reference/resources/images/methods/generate) · [GPT Image editing](https://developers.openai.com/api/reference/resources/images/methods/edit) · [Retired variations endpoint](https://developers.openai.com/api/reference/resources/images/methods/create_variation)
- **Local rendering.** sd.cpp's CLI has a standalone UPSCALE branch. ComfyUI exposes graph nodes for sampling, padding, masks, tiling and model-based upscaling. IPAdapter Plus supplies the style/composition inputs. [sd.cpp CLI](https://github.com/leejet/stable-diffusion.cpp/blob/master/examples/cli/main.cpp) · [ComfyUI server routes](https://docs.comfy.org/development/comfyui-server/comms_routes) · [Core nodes](https://github.com/Comfy-Org/ComfyUI/blob/master/nodes.py) · [Masks](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_extras/nodes_mask.py) · [Upscaler](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_extras/nodes_upscale_model.py) · [Video conditioning](https://github.com/Comfy-Org/ComfyUI/blob/master/comfy_extras/nodes_video_model.py) · [IPAdapter Plus](https://github.com/cubiq/ComfyUI_IPAdapter_plus/blob/main/IPAdapterPlus.py)
- **Hosted image and video.** The Grok video guide distinguishes generation, frame pins, editing and extension. The reference guide specifies file IDs and ordered subject references. [Grok images](https://docs.x.ai/developers/model-capabilities/images/generation) · [Grok video](https://docs.x.ai/developers/model-capabilities/video/generation) · [Grok references](https://docs.x.ai/developers/model-capabilities/video/reference-to-video) · [Google image generation](https://ai.google.dev/gemini-api/docs/image-generation)
- **Speech, sound and music.** [OpenAI speech fields](https://developers.openai.com/api/reference/resources/audio/subresources/speech/methods/create) · [ElevenLabs speech fields](https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/text_to_speech/client.py) · [Voice settings](https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/types/voice_settings.py) · [Sound effects](https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/text_to_sound_effects/client.py) · [Music composition](https://github.com/elevenlabs/elevenlabs-python/blob/main/src/elevenlabs/music/client.py) · [ElevenLabs CLI](https://github.com/elevenlabs/cli/blob/main/reference.md) · [Piper](https://github.com/OHF-Voice/piper1-gpl/blob/main/docs/CLI.md) · [edge-tts](https://github.com/rany2/edge-tts/blob/master/src/edge_tts/util.py) · [ACE-Step](https://github.com/ace-step/ACE-Step-1.5/blob/main/docs/en/API.md) · [MusicGen](https://github.com/facebookresearch/audiocraft/blob/main/docs/MUSICGEN.md)
- **Prompt and workflow features.** [Wan2.2 generator](https://github.com/Wan-Video/Wan2.2/blob/main/generate.py) · [FLUX.2 prompt upsampling](https://github.com/black-forest-labs/flux2/blob/main/docs/flux2_with_prompt_upsampling.md) · [Hailuo camera syntax](https://platform.minimax.io/docs/api-reference/video-generation-i2v) · [Staged motion prompts](https://github.com/JChan2787/fal-media-pipeline) · [X/Y/Z parameter grid](https://github.com/AUTOMATIC1111/stable-diffusion-webui/blob/master/scripts/xyz_grid.py) · [Higgsfield workflows](https://github.com/higgsfield-ai/cli)
- **CLI operations and file processing.** Checked the installed FFmpeg filter/option lists and ImageMagick commands. A synthetic FFmpeg run also produced a two-frame contact sheet using crop, pad, fps and tile. [OpenAI image CLI](https://github.com/openai/skills/blob/main/skills/.system/imagegen/references/cli.md) · [Comfy CLI](https://github.com/Comfy-Org/comfy-cli) · [FFmpeg filters](https://ffmpeg.org/ffmpeg-filters.html) · [FFmpeg options](https://ffmpeg.org/ffmpeg.html) · [ImageMagick options](https://imagemagick.org/script/command-line-options.php)
