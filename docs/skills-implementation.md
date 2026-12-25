# Skills

How js finds, lists and loads skills, beside what the Agent Skills client guide
(`agentskills.io/client-implementation/adding-skills-support`) says.

## What js does today

| Stage | Client guide | js |
|---|---|---|
| Discover | `<root>/<name>/SKILL.md` across project + user roots | Same. Layers, lowest first: built-in `defaults/lib/skills/` (ships in the package), global `~/.js/lib/skills`, project `./.js/lib/skills` in each chain directory. `.agents/skills` belongs to other harnesses and is not read; a project symlinks a skill from it into `.js/lib/skills`. A project dir that resolves to the global dir (js run from `$HOME`) is skipped, so those skills keep the `global` source and are scanned once. A higher layer shadows a lower one by name. |
| Parse | frontmatter `name`, `description`; body kept on disk | Same, plus `tools`, `disable-model-invocation` and `paths`. `js/skills.py` indexes metadata only; bodies read at activation. |
| Disclose | name + description of every skill visible to the model at session start | The `skill` tool includes an `<available_skills>` block and a name enum, in 32 KiB; a larger catalog has its descriptions clipped, then is left to `tool_discovery` (below). Built per turn after applying `SKILLS_DISABLED`, user-only skills and agent tool policy. No loadable skill: no block and no `skill` tool. |
| Activate | dedicated tool or file read; returns body, strips frontmatter | Model: `skill(name)` tool and `tool_discovery load=skill:<name>`; user: `/skill <name> [request]`. All three return one `<skill_content name="...">` block: body, `Skill directory: <dir>` with the relative-path rule, `<skill_resources>` listing up to 50 bundled files (not read), and the declared-tool outcome. `/skill` in the REPL lists every skill, user-only ones marked. |
| Path-scoped | not in the guide; Claude Code's `paths:` | The first `read`, `edit` or `write` of a matching file starts its result with one `<js-reminder>` offering the skill, once per session (see `docs/tools-reference.md`, `skill`). The skill stays in the catalog either way. |
| User-only | `disable-model-invocation: true` | Honored. The skill is absent from the `tool_discovery` catalog, `skill` and `load=skill:<name>` refuse it, and `/skill <name>` still loads it. |
| Disable | hide disabled skills from the catalog | `SKILLS_DISABLED` (a JSON list of names) leaves those skills out of discovery for the model and the user: absent from the `tool_discovery` catalog and path-scoped offers, refused by `skill`, `load=skill:<name>` and `/skill <name>`. Bare `/skill` opens a picker that lists every skill with its source and description; space switches one on or off, enter sets the setting, `/save` keeps it. |
| Validate | `name`: lowercase, digits, single hyphens, ≤64, matches its directory; `description` ≤1024 | A name breaking the character/length rule, or not matching its directory, loads with a warning (the client guide's lenient rule). A name js cannot use (spaces, slashes) skips the skill. Descriptions are cut at 1024. A missing description is still derived from the body. |
| Protect | exempt skill content from compaction | Microcompaction never clears a tool result that starts with `<skill_content`. A summary compaction summarizes it like everything else. |

## Built-in skills

`defaults/lib/skills/<name>/SKILL.md` ships in the package (`pyproject.toml`
package-data) and is the lowest layer, so a global or project skill with the
same name shadows it. The built-in set is the `js-*` skills, written in
this repository about js itself, and `herdr`. Third-party skills are not shipped; install
them into `~/.js/lib/skills` (or a project's `.js/lib/skills`).

## How js does it

The catalog goes in the `skill` tool's description, not the system prompt.
js settles the system prompt at run assembly and records it in the session
file, before the turn's tool surface exists; what the model may load
(`SKILLS_DISABLED`, `disable-model-invocation`, whether the agent has `skill`
at all) is decided on that surface (`TurnToolSurface` in
`js/toolkit/registry.py`, `with_catalog` in `js/toolkit/skill.py`). The block
is sorted by name, so it is byte-stable and caches with the tool set.

The listing has a 32 KiB budget (`_CATALOG_BYTES_MAX`, names enum included).
When the full block is over it, every skill stays listed and the longest
descriptions are clipped to one shared length, the largest that fits, ending
in `…`; short descriptions stay whole. Only when bare names alone do not fit
does the tool point at `tool_discovery` instead.

Repeat activations are not refused: the tool description tells the model not
to reload a loaded skill, and a summary compaction may make a reload the right
call.
