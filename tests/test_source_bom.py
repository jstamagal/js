"""A leading UTF-8 signature is not part of a jsrc, prompt command or agent
file; a U+FEFF inside the text is kept."""

import codecs

import pytest

from js import persona, prompt_commands, setting_layers, settings


def _source(path, text, bom=True):
    data = (codecs.BOM_UTF8 if bom else b"") + text.encode("utf-8")
    path.write_bytes(data)
    return data


@pytest.mark.parametrize("bom", [False, True])
def test_jsrc_first_line_is_read(tmp_path, bom):
    path = tmp_path / "jsrc"
    original = _source(path, "set SHELL_WAIT 77\nset BANNER inside﻿value\n", bom)
    live = settings.seed_defaults()
    assert setting_layers.load_config_files([path], live) == []
    assert live["SHELL_WAIT"] == 77
    assert live["BANNER"] == "inside﻿value"
    assert path.read_bytes() == original


@pytest.mark.parametrize("bom", [False, True])
def test_prompt_command_frontmatter_is_read(tmp_path, bom):
    path = tmp_path / "review.md"
    _source(path, "---\ndescription: Review changes\n---\nbody﻿text\n", bom)
    command = prompt_commands._load(path, None)
    assert command.description == "Review changes"
    assert command.body == "body﻿text\n"


@pytest.mark.parametrize("bom", [False, True])
def test_agent_prompt_and_exchange_lose_only_the_signature(tmp_path, bom):
    _source(tmp_path / "01-prompt.md", "ordinary﻿Unicode 界\n", bom)
    _source(tmp_path / "02-user.md", "one\r\ninside﻿text\r\n", bom)
    spec = persona.load_prompt_spec(tmp_path, env=False)
    assert spec.system.startswith("ordinary﻿Unicode 界")
    assert spec.exchanges[0].user == "one\r\ninside﻿text\r\n"


@pytest.mark.parametrize("bom", [False, True])
def test_legacy_frontmatter_is_refused_under_a_signature(tmp_path, bom):
    _source(tmp_path / "00-prompt.md", "---\nmodel: old-model\n---\nold prompt\n", bom)
    with pytest.raises(ValueError):
        persona.load_prompt_spec(tmp_path, env=False)


def test_benchmark_frontmatter_is_read_under_a_signature(tmp_path):
    _source(tmp_path / "00-benchmark.md", "---\nmax_tokens: 42\n---\nbench body\n")
    [benchmark] = persona.load_benchmarks(tmp_path)
    assert benchmark.max_tokens == 42
    assert benchmark.prompt == "bench body"
