# js Herdr plugin

Herdr plugin `js.launcher`: open js in a new pane beside the focused one.

- `js.launcher.new`: a fresh chat.
- `js.launcher.pick`: js's chat picker (`js --session`), to resume a chat there.

The pane takes the focused pane's directory and splits right when the pane is
wide, down when it is tall. The command is `js` unless the first line of
`command` in the plugin's config directory says otherwise (`js --agent coder`,
say); `herdr plugin config-dir js.launcher` prints that directory.

Install: `herdr plugin link ~/js/extras/herdr-plugin`. Bind keys in Herdr's
`config.toml`:

```toml
[[keys.command]]
key = "prefix+j"
type = "plugin_action"
command = "js.launcher.new"
description = "new js chat"
```

js itself reports its state to Herdr (`js/herdr.py`); this plugin only
launches it.
