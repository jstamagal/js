# Sculta: register sculta-mcp with js (lazy: loads through tool_discovery) and
# install its skill, unless the operator already has either.
"$JS_PY" -m js.mcp_install sculta "{\"command\": \"$BIN/sculta-mcp\", \"load\": \"lazy\"}"
skills="$JS_HOME/lib/skills"
if [ -e "$skills/sculta" ] || [ -L "$skills/sculta" ]; then
    echo "skill sculta: already in $skills"
else
    mkdir -p "$skills" && cp -R "$TOOL_DIR/skill" "$skills/sculta" && echo "skill sculta: installed in $skills"
fi
