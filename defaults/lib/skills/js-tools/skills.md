# Skills

A skill is a directory holding a `SKILL.md`, in the Agent Skills format: `<root>/<name>/SKILL.md`. Code: `js/skills.py` (discovery, indexing, `<skill_content>`), `js/toolkit/skill.py` (the `skill` tool), `js/toolkit/registry.py` (`activate_tools`, the skill catalog in `tool_discovery`), `js/skill_picker.py` (`/skills`), `js/paths.py` (roots).

## Where skills are discovered

The roots are listed from the lowest layer to the highest. A higher layer replaces a lower one **by name** (the comparison ignores case).

1. **builtin:** `defaults/lib/skills/`.
2. **global** (skipped under `.isolate`): `~/.js/lib/skills/` (`<home>/lib/skills` under `--home`/`JS_HOME`).
3. **project:** each directory from the repository root down to the working directory: its `.js/lib/skills/`.

**Not read:** `.agents/skills/` (home or project) and `.claude/skills/`; those belong to other harnesses. A project that wants a skill visible to other harnesses and js keeps the real directory in `.agents/skills/` and symlinks it into `.claude/skills/` and `.js/lib/skills/`.

**When the same name appears twice in one root**, the second is reported as a duplicate and skipped.

**Turning skills off**
- `SKILLS_DISABLED` (a JSON list) removes skills from the catalog. The REPL's skill picker, bare `/skill`, edits it.
- `--no-skills`, `--no-tools`, `--chat` and `--pi-strict` skip discovery.

## Frontmatter keys js honours

| Key | Effect |
|---|---|
| `name` | Defaults to the directory name. An unsafe name skips the skill. A name that is not lowercase-hyphen and at most 64 characters, or that differs from its directory, loads with a warning |
| `description` | At most 1024 characters, whitespace collapsed. When missing, it is taken from the body's first paragraph or heading. This is what the model sees when deciding whether to load the skill, so say *when* to use it |
| `tools` | A list or comma string of tool names. Loading the skill activates them: lazy tools in the agent's policy go live. **It never widens policy**: banned or unlisted tools are reported, not added |
| `disable-model-invocation` | `true` hides the skill from the model, so only the user loads it. Must be a boolean or `"true"`/`"false"`; anything else is an error |
| `paths` | Globs, as a list or comma string, with `{a,b}` expansion. The first `read`, `write` or `patch` of a matching file starts its result with a one-time `<js-reminder>` offering the skill. `**` alone means no scoping |

Other keys are **ignored silently**, with no unknown-key check: `argument-hint`, `allowed-tools`, `model`, `context`, `SOURCE` and so on.

## How a skill is loaded

**By the model, with the `skill` tool** (`skill {"name": "…"}`)
- The tool's description carries an `<available_skills>` list and a `name` enum while they fit in 8 KiB. Past that, it tells the model to search with `tool_discovery` `kind="skill"`.
- The `skill` tool is dropped when no model-invocable skill exists. It must be selected in agent.yaml (`skill:eager`).

**By the model, with `tool_discovery`**: `{"load": "skill:NAME"}`. Skills appear in the catalog when `skill` is on the surface.

**By the user, in the REPL**: `/skill <name> [request]`.
- This is the **only** way into a `disable-model-invocation: true` skill.
- It does not activate the skill's `tools`. It appends `Tools this skill declares (load them with tool_discovery): …`.
- Bare `/skill` lists skills and marks the user-only ones.
- There is no `$name` syntax, and `-p` does not expand `/skill`. In a one-shot run, paste the instructions, or use a model-invocable skill.

**Refusals**
- `ERROR: skill 'x' is user-only; the user loads it with /skill x`.
- Through `tool_discovery`, a user-only skill is simply not in the catalog: `ERROR: no allowed catalog entry with id 'skill:x'`.

## What the model receives

```
<skill_content name="rusty">
Skill directory: /…/rusty
Relative paths in this skill are relative to the skill directory.
<skill_resources>
<file>ref.txt</file>
</skill_resources>
Tools loaded for this skill: jev
Skill tool requirements unavailable: policy-denied: kernel; unknown: nosuch

…SKILL.md body…
</skill_content>
```

**Paths in a skill.** The model resolves relative paths in the body against the skill directory, and passes absolute paths to tools. Bundled files are listed but not inlined.

**Persistence.** Loaded skills are recorded in the session's surface mark, and so are skills already offered through `paths:`. Skill text is not replayed on resume; it stays in history.

## Writing a skill for js

```markdown
---
name: my-skill
description: What it covers and exactly when to load it (≤1024 chars).
tools: [jev, kernel]        # optional; activates lazy tools on load
paths: ["src/**/*.rs"]      # optional; offer when these files are touched
---

Body: instructions. Put deep reference in sibling files and link them by relative path.
```

**Where to put it**
- Stock: `defaults/lib/skills/<name>/`.
- Personal: `~/.js/lib/skills/<name>/`.
- Shared with other harnesses: `.agents/skills/<name>/`, symlinked into `.js/lib/skills/`.
- One project only: `<project>/.js/lib/skills/<name>/`.

Discovery re-indexes a file when its size or mtime changes.
