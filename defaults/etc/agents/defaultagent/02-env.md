```!sh
[ -n "%%JAIL_DIR%%" ] && exit 0
echo "<js-reminder welcome-to=\"$(hostname)\">"
ENVCTX_SKIP=js sh "$JS_ROOT/tools/envctx.c"
echo "</js-reminder>"
```
