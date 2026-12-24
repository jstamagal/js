# Short model names: `opus`, `sol`, `terra` ...

**State:** built on branch `short-names`, with model roles in place of the files of points 1 and 5: a table of stock names in `js/model_roles.py`, and a role of the same name in `MODEL_ROLES` replaces one. `js models names` is the list of point 4.

## Why

`cpa/claude-opus-5-6` names a proxy and an exact version. It breaks the day either changes. Claude Code just writes `opus`. js should resolve short names itself, and an agent must never be the one deciding what a name means: agents' knowledge of model names is stale.

Names js should resolve: opus, sonnet, haiku, astra, sol, terra, luna, argon, hydrogen, carbon, grok, deepseek, glm, glm flash.

Checked against the owner's model list (602 models) on 2026-11-29: each name matches many models (opus 23, sol 21, grok 31), the newest on the default provider is usually obvious (`claude-opus-5-6`, `gpt-6.2-sol`), a plain sort on `grok` lands on a voice model, and several names live on providers other than the default.

## Design

1. **Each short name is a small file.** Stock ones ship with js (`defaults/models/opus`, `sol`, `glm-flash` ...). A file of the same name in the home's `etc/models/` replaces it. The file holds the pattern, e.g. `claude-opus-*`.
2. **js resolves the name when a run starts:** every matching model from the providers the owner is logged into; chat models only; newest wins (release date from js's model data, else the version in the id); the default provider breaks ties.
3. **It works everywhere a model is written:** `-m opus`, `model: opus` in `agent.yaml`, the task tool's `model`, `/model opus`.
4. **js always says what it picked:** the run line shows `opus -> cpa/claude-opus-5-6`; a command lists every short name, what it resolves to now, and the runners-up.
5. **Pinning is the same file:** an exact id in the home's file freezes that name.
6. **An unknown name is an error that lists the known names.** js never guesses.

Then every subagent says `model: opus` or `model: sol`.

## Not checked

Whether js's model data carries a release date for every model on the list.
