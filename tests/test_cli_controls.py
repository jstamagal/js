
import pytest

from js import persona, run_assembly, skills, snippets, verify
from js.cli_options import RunOptions, invocation
from js.config import Config
from js.toolkit import policy
from js.toolkit.registry import build_default_registry


def test_prompt_file_bypasses_agent_and_instructions(tmp_path, monkeypatch):
    roots = tuple(tmp_path / name for name in ('repo', 'global', 'project'))
    default = roots[1] / 'defaultagent'
    default.mkdir(parents=True)
    (default / 'agent.yaml').write_text('tools: [fetch:eager]\n')
    (default / 'bad.md').write_text('NEVER LOAD THIS')
    prompt = tmp_path / 'prompt'
    prompt.write_text('Only {{PROMPT_WORD}}')
    monkeypatch.setenv('PROMPT_WORD', 'this')
    cfg = Config(model='test', prompt_roots=roots, prompts_dir=tmp_path / 'missing')
    with invocation(RunOptions(system_prompt_file=str(prompt))):
        spec = persona.load_configured_prompt_spec(cfg)
    assert spec.system == 'Only this'
    assert spec.tool_selectors == ('fetch:eager',)
    assert not spec.exchanges


@pytest.mark.parametrize('selection,expected', [
    ('fetch', ('fetch',)),
    ('shell:eager,fetch:lazy', ('shell:eager', 'fetch:lazy')),
    ('web*, tag:read_only', ('web*', 'tag:read_only')),
    ('*:ban, shell fetch:lazy', ('*:ban', 'shell', 'fetch:lazy')),
])
def test_tools_list_is_exactly_these_and_chat_suppresses_environment(selection, expected, monkeypatch):
    monkeypatch.delenv('JS_NOENV', raising=False)
    with invocation(RunOptions(chat=True, tools=selection)):
        import os
        assert os.environ['JS_NOENV'] == '1'
        assert RunOptions(chat=True, tools=selection).selectors(('read:eager',)) == expected
    assert 'JS_NOENV' not in os.environ
    assert RunOptions(tools=selection).selectors(('read:eager',)) == expected


def _surface(selection, tmp_path, tools_yaml=''):
    """What `--tools selection` puts on the run: (eager, lazy) tool names."""
    config_file = tmp_path / 'tools.yaml'
    config_file.write_text(tools_yaml)
    chosen = policy.select(build_default_registry().tools, RunOptions(tools=selection).selectors(('read:eager',)),
                           policy.load_tools_config(config_file), warn=False)
    return set(chosen.eager), set(chosen.lazy)


def test_tools_list_reads_the_agent_yaml_grammar(tmp_path):
    every = {tool.name for tool in build_default_registry().tools}
    read_only = {tool.name for tool in build_default_registry().tools if tool.read_only}

    assert _surface('*:ban, shell', tmp_path) == ({'shell'}, set())
    assert _surface('shell fetch:lazy', tmp_path) == ({'shell'}, {'fetch'})
    assert _surface('*, shell:ban, fetch:lazy', tmp_path) == (every - {'shell', 'fetch'}, {'fetch'})
    assert _surface('fs_*:lazy', tmp_path)[1] == {name for name in every if name.startswith('fs_')}
    assert _surface('read, tag:read_only:lazy', tmp_path) == ({'read'}, read_only - {'read'})
    assert _surface('tag:read_only:lazy, read', tmp_path) == (set(), read_only)
    assert _surface('tag:web, *:ban', tmp_path, 'tags:\n  web: [fetch, browse:lazy]\n') == ({'fetch'}, {'browse'})


@pytest.mark.parametrize('selection', ['shell:weird', '["shell:eager"]', ':lazy', 'shell:', 'tag:',
                                       'tag:web:lazy'])
def test_tools_list_refuses_what_it_cannot_read(selection):
    with pytest.raises(ValueError):
        RunOptions(tools=selection).selectors(())


def test_no_tools_starts_from_nothing_and_drops_mcp_and_skills():
    options = RunOptions(no_tools=True)
    assert options.selectors(('read:eager', 'shell:eager')) == ()
    assert options.skips_mcp and options.skips_skills


def test_a_run_from_nothing_has_the_mcp_tools_its_tools_list_names():
    # --chat --tools LIST: the list decides, MCP entries included.
    assert not RunOptions(chat=True, tools='jev, ptyd').skips_mcp
    assert RunOptions(chat=True).skips_mcp
    # --no-mcp turns the servers off whatever a list names.
    assert RunOptions(no_mcp=True, tools='mcp').skips_mcp


def test_tools_entries_are_checked_against_the_configured_mcp_servers():
    tools = build_default_registry().tools
    settings = {'MCP_SERVERS': {'ptyd': {'command': 'ptyd'}}}
    assert RunOptions(tools='jev, ptyd, ptyd__term_start, ptyd__*, mcp, mcp_prompt_get').unmatched_tools(
        tools, settings) == ()
    assert RunOptions(tools='jev, cua, cua__page, cua__*').unmatched_tools(tools, settings) == (
        'cua', 'cua__page', 'cua__*')


def _roots_with_agent(tmp_path, name='a', tools='tools: [fetch:eager]\n'):
    roots = tuple(tmp_path / part for part in ('repo', 'global', 'project'))
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
    directory = roots[1] / name
    directory.mkdir()
    (directory / 'agent.yaml').write_text(tools)
    (directory / '01-prompt.md').write_text('PERSONA')
    (directory / '02-env.md').write_text('ENVIRONMENT')
    (directory / 'README.md').write_text('README')
    (directory / '01-user.md').write_text('SEED')
    default = roots[1] / 'defaultagent'
    if not default.exists():
        default.mkdir()
        (default / 'agent.yaml').write_text('tools: [shell:eager]\n')
        (default / '01-prompt.md').write_text('DEFAULT PERSONA')
    return roots


def test_you_are_is_identity_text_and_appends_with_zero_tools(tmp_path):
    roots = _roots_with_agent(tmp_path, 'defaultagent')
    instructions = tmp_path / 'AGENTS.md'
    instructions.write_text('PROJECT RULES')
    cfg = Config(model='cpa/hyper/glm-5.3', agent_id='defaultagent', prompt_roots=roots,
                 agents_files=(instructions,))
    with invocation(RunOptions(you_are='Answer in one word.', append_system_prompt=('tail',))):
        settled = run_assembly.settle(cfg)
    identity = snippets.render('model-identity', MODEL='glm-5.3')
    assert settled.system.split() == f'{identity} Answer in one word. tail'.split()
    assert settled.prompt_spec.tool_selectors == ()
    assert not settled.registry.tools
    assert not settled.prompt_spec.exchanges


def test_you_are_without_text_runs_no_envctx(tmp_path, monkeypatch):
    monkeypatch.delenv('JS_NOENV', raising=False)
    roots = _roots_with_agent(tmp_path, 'defaultagent')
    cfg = Config(model='m', agent_id='defaultagent', prompt_roots=roots)
    with invocation(RunOptions(you_are='')):
        import os
        assert os.environ['JS_NOENV'] == '1'
        spec = persona.load_configured_prompt_spec(cfg)
    assert spec.system.split() == snippets.render('model-identity', MODEL='m').split()
    options = RunOptions(you_are='')
    assert options.skips_mcp and options.skips_skills and options.skips_agents_md


def test_you_are_takes_tools_only_from_the_tools_flag(tmp_path):
    roots = _roots_with_agent(tmp_path, 'defaultagent')
    cfg = Config(model='m', agent_id='defaultagent', prompt_roots=roots)
    with invocation(RunOptions(you_are='', tools='read')):
        spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert spec.tool_selectors == ('read',)


def test_system_prompt_replaces_only_the_prompt_files(tmp_path):
    roots = _roots_with_agent(tmp_path)
    instructions = tmp_path / 'AGENTS.md'
    instructions.write_text('PROJECT RULES')
    cfg = Config(model='m', agent_id='a', prompt_roots=roots, agents_files=(instructions,))
    with invocation(RunOptions(system_prompt='REPLACED')):
        spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert sorted(filter(None, spec.system.splitlines())) == ['ENVIRONMENT', 'PROJECT RULES', 'REPLACED']
    assert spec.tool_selectors == ('fetch:eager',)
    assert spec.exchanges


def test_no_env_leaves_out_env_files(tmp_path):
    roots = _roots_with_agent(tmp_path)
    cfg = Config(model='m', agent_id='a', prompt_roots=roots)
    with invocation(RunOptions(no_env=True)):
        spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert spec.system.strip() == 'PERSONA'
    assert spec.tool_selectors == ('fetch:eager',)


def test_chat_with_agent_loads_only_its_prompt_files(tmp_path):
    roots = _roots_with_agent(tmp_path)
    instructions = tmp_path / 'AGENTS.md'
    instructions.write_text('PROJECT RULES')
    cfg = Config(model='m', agent_id='a', prompt_roots=roots, agents_files=(instructions,))
    with invocation(RunOptions(chat=True, agent='a')):
        spec = persona.load_configured_prompt_spec(cfg, expand=False)
    assert spec.system.strip() == 'PERSONA'
    assert spec.tool_selectors == ()
    assert not spec.exchanges


def test_chat_does_not_load_any_instruction_or_agent_file(tmp_path):
    cfg = Config(model='test', prompts_dir=tmp_path / 'missing', agents_files=(tmp_path / 'missing-instructions',))
    with invocation(RunOptions(chat=True)):
        spec = persona.load_configured_prompt_spec(cfg)
    assert spec.system == ''
    assert spec.tool_selectors == ()
    assert not spec.exchanges


def test_no_skills_removes_access_and_skips_discovery(tmp_path, monkeypatch):
    def unexpected(*args):
        pytest.fail('skill directories were scanned')
    monkeypatch.setattr(skills, '_skill_paths', unexpected)
    with invocation(RunOptions(no_skills=True)):
        assert not skills.discover_skills(tmp_path).skills
        assert RunOptions(no_skills=True).selectors(('skill:eager',)) == ('skill:ban', 'skill:eager')


def test_verify_reports_bad_manifest_without_executing_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.paths, 'home', lambda: tmp_path)
    monkeypatch.setattr(verify.paths, 'global_agents_dir', lambda: tmp_path / 'agents')
    directory = tmp_path / 'agents' / 'broken'
    directory.mkdir(parents=True)
    (directory / 'agent.yaml').write_text('tools: invalid')
    (directory / 'prompt.md').write_text('!{sh exit 99}')
    errors = verify.verify('broken')
    assert errors and str(directory) in errors[0]


def test_verify_checks_the_agent_roots_only(tmp_path, monkeypatch):
    monkeypatch.setattr(verify.paths, 'home', lambda: tmp_path)
    monkeypatch.setattr(verify.paths, 'global_agents_dir', lambda: tmp_path / 'agents')
    monkeypatch.chdir(tmp_path)
    for elsewhere in (tmp_path / 'worktrees' / 'js-x' / 'prompts' / 'stale',
                      tmp_path / 'scratch' / 'old'):
        elsewhere.mkdir(parents=True)
        (elsewhere / 'agent.yaml').write_text('tools: invalid')
        (elsewhere / 'agents.yaml').write_text('tools: invalid')
    assert not [error for error in verify.verify() if str(tmp_path / 'worktrees') in error
                or str(tmp_path / 'scratch') in error]


@pytest.mark.parametrize('extra', [{}, {'you_are': ''}, {'chat': True}])
@pytest.mark.parametrize('selection', ['nosuchtool', 'read,nosuchtool:lazy', 'nosuch*'])
def test_a_tools_entry_that_matches_no_tool_is_refused(tmp_path, extra, selection):
    roots = _roots_with_agent(tmp_path, 'defaultagent')
    cfg = Config(model='m', agent_id='defaultagent', prompt_roots=roots)
    with invocation(RunOptions(tools=selection, **extra)):
        with pytest.raises(ValueError) as excinfo:
            persona.load_configured_prompt_spec(cfg, expand=False)
    assert 'nosuch' in str(excinfo.value)
