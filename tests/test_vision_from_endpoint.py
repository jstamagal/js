"""Image input as the route's own server reports it, read from responses
recorded off real servers (tests/fixtures/served_models/):

- radiance-v1-models.json: Radiance GET /v1/models, the owner's live server
  serving qwen4-35b-unbound (2026-12-11).
- llamacpp-{vision,text}-{v1-models,props}.json: upstream llama-server
  (ggml-org/llama.cpp 7bc9394) on Qwen3.6-35B-A3B-UD-Q4_K_XL, with and without
  --mmproj; the text one served under --alias qwen3.6-35b-a3b.
- ollama-*.json: ollama 0.40.5 GET /v1/models and POST /api/show for
  moondream and gemma3:270m (/api/show trimmed of tensors, modelfile,
  template and license); ollama-empty-v1-models.json with no model pulled.

vLLM, SGLang and LM Studio responses are built field for field from their
source and docs, cited in `js.model_metadata`."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from js import config, model_metadata
from js.config import vision_enabled_for_model

FIXTURES = Path(__file__).parent / "fixtures" / "served_models"
RADIANCE = "http://localhost:18226/v1"
LLAMACPP = "http://127.0.0.1:18987/v1"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    model_metadata.reset_caches()
    monkeypatch.setattr(config, "_TEXT_ONLY_MODELS", set())
    yield
    model_metadata.reset_caches()


def serve(monkeypatch, pages: dict):
    """Answer each (method, url) from ``pages``; anything else fails as an
    unreachable server does. Returns the requests made."""
    calls = []

    def request(method, url, *, json_body=None):
        calls.append((method, url, json_body))
        key = (method, url) if (method, url) in pages else (method, url, json.dumps(json_body, sort_keys=True))
        if key not in pages:
            raise ConnectionError(f"no such page: {method} {url}")
        return copy.deepcopy(pages[key])

    monkeypatch.setattr(model_metadata, "_request_json", request)
    return calls


def test_radiance_reports_image_input_for_the_model_it_serves(monkeypatch):
    calls = serve(monkeypatch, {("GET", f"{RADIANCE}/models"): fixture("radiance-v1-models.json")})

    served = model_metadata.served_model("qwen4-35b-unbound", "openai-completions", base_url=RADIANCE)

    assert served.image_input is True
    # Its `root`, a Hugging Face cache path: the weights file and the repo.
    assert served.names == ("qwen4-35b-a3b-unbound-iqr-v4-df2", "Qwen4-35B-A3B-Unbound-Radiance-IQR-V4-DFlash2")
    assert vision_enabled_for_model("qwen4-35b-unbound", {}, provider_id="openai-completions",
                                    base_url=RADIANCE) is True
    # The owner asked for `qwen4-35b`; the one model Radiance lists is the one it serves.
    assert vision_enabled_for_model("qwen4-35b", {}, provider_id="openai-completions", base_url=RADIANCE) is True
    assert calls == [("GET", f"{RADIANCE}/models", None)]


def test_a_server_that_reports_no_image_beats_the_catalog(monkeypatch):
    """qwen3.6-35b-a3b takes images by the catalog, but this llama-server was
    started without --mmproj and says so."""
    assert model_metadata.accepts_image_input("qwen3.6-35b-a3b") is True
    calls = serve(monkeypatch, {("GET", f"{LLAMACPP}/models"): fixture("llamacpp-text-v1-models.json")})

    assert vision_enabled_for_model("qwen3.6-35b-a3b", {}, provider_id="openai-completions",
                                    base_url=LLAMACPP) is False
    assert calls == [("GET", f"{LLAMACPP}/models", None)]


def test_radiance_reporting_no_image_stays_off(monkeypatch):
    listing = fixture("radiance-v1-models.json")
    listing["data"][0]["capabilities"]["image"] = False
    serve(monkeypatch, {("GET", f"{RADIANCE}/models"): listing})

    assert vision_enabled_for_model("qwen4-35b-unbound", {}, provider_id="openai-completions",
                                    base_url=RADIANCE) is False


def test_the_vision_setting_and_a_refusal_beat_the_server(monkeypatch):
    calls = serve(monkeypatch, {("GET", f"{RADIANCE}/models"): fixture("radiance-v1-models.json")})
    route = {"provider_id": "openai-completions", "base_url": RADIANCE}

    assert vision_enabled_for_model("qwen4-35b-unbound", {"VISION": False}, **route) is False
    monkeypatch.setenv("JS_VISION", "off")
    assert vision_enabled_for_model("qwen4-35b-unbound", **route) is False
    assert calls == []

    monkeypatch.delenv("JS_VISION")
    config.mark_text_only("qwen4-35b-unbound", **route)
    assert vision_enabled_for_model("qwen4-35b-unbound", {}, **route) is False
    assert calls == []
    # Another server of the same model has not refused any.
    config.mark_text_only("qwen4-35b-unbound", "openai-completions", "http://other.test/v1")
    config._TEXT_ONLY_MODELS.discard(("qwen4-35b-unbound", *route.values()))
    assert vision_enabled_for_model("qwen4-35b-unbound", {}, **route) is True


def test_llamacpp_listing_reports_input_modalities(monkeypatch):
    calls = serve(monkeypatch, {("GET", f"{LLAMACPP}/models"): fixture("llamacpp-vision-v1-models.json")})

    # No --alias: the id is the model path; its file and directory name the model.
    served = model_metadata.served_model("whatever", "openai-completions", base_url=LLAMACPP)

    assert served == model_metadata.ServedModel(True, ("Qwen3.6-35B-A3B-UD-Q4_K_XL", "qwen36-UD-Q4_K_XL"))
    assert calls == [("GET", f"{LLAMACPP}/models", None)]


@pytest.mark.parametrize("variant,expected", [("vision", True), ("text", False)])
@pytest.mark.parametrize("query", ["", "key=1"])
def test_llamacpp_without_modalities_in_its_listing_is_asked_at_props(monkeypatch, variant, expected, query):
    """An older llama-server lists no `architecture`; /props has `modalities`.
    Found by provider, or by `owned_by: llamacpp` behind a plain URL. A query
    of the base URL ends each request's URL, as it ends the chat's own."""
    listing = fixture(f"llamacpp-{variant}-v1-models.json")
    del listing["data"][0]["architecture"]
    del listing["models"]
    model = listing["data"][0]["id"]
    base, listed = (f"{url}?{query}" if query else url for url in (LLAMACPP, f"{LLAMACPP}/models"))
    props = f"http://127.0.0.1:18987/props?model={model.replace('/', '%2F')}" + (f"&{query}" if query else "")
    for provider in ("llama.cpp", "openai-completions"):
        model_metadata.reset_caches()
        calls = serve(monkeypatch, {("GET", listed): listing,
                                    ("GET", props): fixture(f"llamacpp-{variant}-props.json")})
        served = model_metadata.served_model(model, provider, base_url=base)
        assert served.image_input is expected
        assert "Qwen3.6-35B-A3B-UD-Q4_K_XL" in served.names
        assert calls == [("GET", listed, None), ("GET", props, None)]


@pytest.mark.parametrize("listing", ["ollama-v1-models.json", "ollama-empty-v1-models.json"])
@pytest.mark.parametrize("model,show,expected", [
    ("moondream", "ollama-show-moondream.json", True),
    ("gemma3:270m", "ollama-show-gemma3-270m.json", False),
])
def test_ollama_show_reports_vision(monkeypatch, listing, model, show, expected):
    base = "http://127.0.0.1:11434/v1"
    body = json.dumps({"model": model}, sort_keys=True)
    calls = serve(monkeypatch, {("GET", f"{base}/models"): fixture(listing),
                                ("POST", "http://127.0.0.1:11434/api/show", body): fixture(show)})

    assert vision_enabled_for_model(model, {}, provider_id="ollama", base_url=base) is expected
    assert calls[-1] == ("POST", "http://127.0.0.1:11434/api/show", {"model": model})


def test_ollama_behind_a_plain_url_is_known_by_owned_by(monkeypatch):
    base = "http://box:11434/v1"
    body = json.dumps({"model": "moondream"}, sort_keys=True)
    serve(monkeypatch, {("GET", f"{base}/models"): fixture("ollama-v1-models.json"),
                        ("POST", "http://box:11434/api/show", body): fixture("ollama-show-moondream.json")})

    assert model_metadata.served_model("moondream", "openai-completions", base_url=base).image_input is True


def test_vllm_reports_no_modalities_and_its_root_names_the_model(monkeypatch):
    # vllm/entrypoints/serve/engine/protocol.py ModelCard, filled in
    # vllm/entrypoints/openai/models/serving.py show_available_models.
    base = "http://box:8000/v1"
    listing = {"object": "list", "data": [{
        "id": "my-finetune", "object": "model", "created": 1796980000, "owned_by": "vllm",
        "root": "Qwen/Qwen3.6-35B-A3B", "parent": None, "max_model_len": 262144,
        "permission": [{"id": "modelperm-1", "object": "model_permission", "allow_view": True}],
    }]}
    calls = serve(monkeypatch, {("GET", f"{base}/models"): listing})

    assert model_metadata.served_model("my-finetune", "vllm", base_url=base) == model_metadata.ServedModel(
        None, ("Qwen3.6-35B-A3B",))
    # The catalog does not know `my-finetune`; it knows the root.
    assert model_metadata.accepts_image_input("my-finetune") is None
    assert vision_enabled_for_model("my-finetune", {}, provider_id="vllm", base_url=base) is True
    assert calls == [("GET", f"{base}/models", None)]


@pytest.mark.parametrize("model_info_answers", [True, False])
def test_sglang_model_info_reports_image_understanding(monkeypatch, model_info_answers):
    # python/sglang/srt/entrypoints/openai/protocol.py ModelCard;
    # http_server.py model_info + server_utils.py build_model_info_fields.
    base = "http://127.0.0.1:30000/v1"
    info = {"model_path": "/srv/models/Qwen3-VL-8B-Instruct", "served_model_name": "vl",
            "is_generation": True, "has_image_understanding": True, "has_audio_understanding": False,
            "model_type": "qwen3_vl", "architectures": ["Qwen3VLForConditionalGeneration"]}
    pages = {("GET", f"{base}/models"): {"object": "list", "data": [
                {"id": "vl", "object": "model", "created": 1, "owned_by": "sglang", "root": "vl",
                 "max_model_len": 32768}]},
             ("GET", "http://127.0.0.1:30000/get_model_info"): info}
    if model_info_answers:
        pages[("GET", "http://127.0.0.1:30000/model_info")] = info
    serve(monkeypatch, pages)

    served = model_metadata.served_model("vl", "openai-completions", base_url=base)

    assert served.image_input is True
    assert "Qwen3-VL-8B-Instruct" in served.names


@pytest.mark.parametrize("v1_answers", [True, False])
def test_lmstudio_reports_vision(monkeypatch, v1_answers):
    # https://lmstudio.ai/docs/developer/rest/list (/api/v1/models) and
    # https://lmstudio.ai/docs/developer/rest/endpoints (/api/v0/models).
    base = "http://127.0.0.1:1234/v1"
    pages = {("GET", f"{base}/models"): {"object": "list", "data": [
                {"id": "google/gemma-4-26b-a4b", "object": "model"},
                {"id": "deepseek-r1", "object": "model"}]},
             ("GET", "http://127.0.0.1:1234/api/v0/models"): {"object": "list", "data": [
                {"id": "google/gemma-4-26b-a4b", "object": "model", "type": "vlm"},
                {"id": "deepseek-r1", "object": "model", "type": "llm"}]}}
    if v1_answers:
        pages[("GET", "http://127.0.0.1:1234/api/v1/models")] = {"models": [
            {"type": "llm", "key": "google/gemma-4-26b-a4b",
             "loaded_instances": [{"id": "google/gemma-4-26b-a4b"}], "capabilities": {"vision": True}},
            {"type": "llm", "key": "deepseek-r1", "loaded_instances": [], "capabilities": {"vision": False}}]}
    serve(monkeypatch, pages)

    assert model_metadata.served_model("google/gemma-4-26b-a4b", "lmstudio", base_url=base).image_input is True
    assert model_metadata.served_model("deepseek-r1", "lmstudio", base_url=base).image_input is False


def test_a_server_that_does_not_answer_says_nothing_and_is_not_asked_every_time(monkeypatch):
    calls = serve(monkeypatch, {})
    route = {"provider_id": "openai-completions", "base_url": RADIANCE}

    for _ in range(3):
        # Unknown everywhere: the name hints answer.
        assert vision_enabled_for_model("some-private-build", {}, **route) is False
        assert vision_enabled_for_model("some-private-build-vl", {}, **route) is True
    assert calls == [("GET", f"{RADIANCE}/models", None)]

    monkeypatch.setattr(model_metadata, "SERVED_RETRY_S", 0.0)
    model_metadata.served_model("some-private-build", **route)
    assert len(calls) == 2


def test_the_listing_is_fetched_once_for_image_input_and_the_context_window(monkeypatch):
    calls = serve(monkeypatch, {("GET", f"{RADIANCE}/models"): fixture("radiance-v1-models.json")})

    assert vision_enabled_for_model("qwen4-35b-unbound", {}, provider_id="openai-completions",
                                    base_url=RADIANCE) is True
    assert model_metadata.probe_local_context_window("qwen4-35b-unbound", "openai-completions",
                                                     base_url=RADIANCE) == 262144
    assert calls == [("GET", f"{RADIANCE}/models", None)]


@pytest.mark.parametrize("provider_id,base_url", [
    ("openrouter", None),                        # a hosted API at its own address
    ("openai", None),
    ("deepseek", "http://localhost:9999/v1"),    # a transport with no model listing to read
    ("anthropic-custom", "http://localhost:9999"),
])
def test_hosted_and_non_openai_routes_are_not_asked(monkeypatch, provider_id, base_url):
    calls = serve(monkeypatch, {})

    assert model_metadata.served_model("qwen4-35b-unbound", provider_id, base_url=base_url) == (
        model_metadata.ServedModel())
    assert calls == []
