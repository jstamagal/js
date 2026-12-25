# The Hugging Face CLI (hf), for models and datasets.
[ -x "$BIN/hf" ] && [ "$UPDATE" = 0 ] && exit 0
UV_TOOL_BIN_DIR="$BIN" uv tool install --quiet --upgrade "huggingface_hub[cli]"
