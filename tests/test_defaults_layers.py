"""Stock setup remains available when a profile overrides individual files."""
import os
import subprocess

import pytest

from js import config, fset, paths, persona
from js.toolkit import descriptions, policy


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_find_uses_files_and_preserves_empty_override(tmp_path, monkeypatch):
    stock, own = (tmp_path / name for name in ('stock', 'own'))
    user = tmp_path / 'user'
    user.mkdir()
    monkeypatch.setenv('HOME', str(user))
    monkeypatch.setattr(paths, 'defaults_dir', lambda: stock)
    monkeypatch.setattr(paths, 'home', lambda: own)
    monkeypatch.chdir(tmp_path)
    (tmp_path / '.git').mkdir()
    _write(stock / 'etc/help/set.txt', 'stock')
    _write(own / 'etc/help/set.txt', '')
    _write(own / 'help/set.txt', 'the top of the home is not a layer for stock files')
    _write(stock / 'etc/themes/stock', '00 black')
    _write(own / 'etc/themes/own', '')
    _write(tmp_path / '.js/etc/themes/stock', 'project must not select themes')
    assert paths.find('help/set.txt') == own / 'etc/help/set.txt'
    assert paths.find('help/set.txt').read_text() == ''
    assert sorted(paths.names('themes')) == ['own', 'stock']
    assert paths.find('themes/stock') == stock / 'etc/themes/stock'
    assert paths.find('absent') is None


def test_find_follows_isolation_marker_changes(tmp_path, monkeypatch):
    stock, own = tmp_path / 'stock', tmp_path / 'own'
    monkeypatch.setattr(paths, 'defaults_dir', lambda: stock)
    monkeypatch.setattr(paths, 'home', lambda: own)
    project = tmp_path / 'project'
    (project / '.git').mkdir(parents=True)
    monkeypatch.chdir(project)
    stock_theme = _write(stock / 'etc/themes/paper', 'stock')
    home_theme = _write(own / 'etc/themes/paper', 'home')

    assert paths.find('themes/paper') == home_theme
    marker = _write(project / '.isolate', '')
    assert paths.find('themes/paper') == stock_theme
    marker.unlink()
    assert paths.find('themes/paper') == home_theme


def test_a_home_default_agent_replaces_the_stock_one_whole(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    own = paths.home()
    override = _write(own / 'etc/agents/defaultagent/01-prompt.md', 'replacement prompt')
    roots = (paths.stock_agents_dir(), own / 'etc/agents', tmp_path / '.js/etc/agents')
    spec = persona.load_agent_prompt_spec('defaultagent', roots)
    assert spec.system.strip() == override.read_text()
    assert spec.tool_selectors == ()


def test_home_and_stock_themes_list_and_empty_theme_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stock_names = {p.name for p in (paths.stock_etc_dir() / 'themes').iterdir()}
    theme = _write(paths.etc_dir() / 'themes/personal', '00 #123456\n')
    assert set(fset.themes()) == stock_names | {'personal'}
    assert fset.theme_path('personal') == theme
    _write(paths.etc_dir() / 'themes/bitchx', '')
    assert fset.theme_entries('bitchx') == {}


def test_cp_a_of_defaults_makes_the_home_a_whole_stock_js(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    paths.ensure_home()
    own = paths.home()
    subprocess.run(["sh", "-c", 'cp -a "$0"/* "$1"/', str(paths.defaults_dir()), str(own)], check=True)
    assert os.readlink(own / 'agents') == 'etc/agents' and os.readlink(own / 'skills') == 'lib/skills'
    for directory in paths.layout_dirs():
        assert (paths.defaults_dir() / directory.relative_to(own)).is_dir()
    assert {entry.name for entry in paths.defaults_dir().iterdir()} == {entry.name for entry in own.iterdir()}
    for path in paths.stock_etc_dir().rglob('*'):
        if path.is_file():
            assert paths.find(path.relative_to(paths.stock_etc_dir())) == own / 'etc' / path.relative_to(paths.stock_etc_dir())
    assert config.from_env(cwd=tmp_path, save_session=False).prompts_dir == (own / 'etc/agents/defaultagent',)


def test_every_stock_file_uses_default_when_no_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for path in paths.stock_etc_dir().rglob('*'):
        if path.is_file():
            assert paths.find(path.relative_to(paths.stock_etc_dir())) == path


def test_descriptions_and_tools_yaml_are_file_overrides(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(paths.etc_dir() / 'tool_descriptions/shell.md', '')
    descriptions.reset_cache()
    assert descriptions.load_description('shell') == ''
    stock = tmp_path / 'stock'
    monkeypatch.setattr(paths, 'defaults_dir', lambda: stock)
    _write(stock / 'tools.yaml', 'tags:\n  review: [read:eager]\n')
    assert policy.load_tools_config().tags['review'] == ('read:eager',)
    _write(paths.home() / 'tools.yaml', '')
    assert policy.load_tools_config().tags == {}


def test_real_config_reports_the_agent_directory_that_wins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    own = paths.global_agents_dir() / 'defaultagent'
    _write(own / '01-prompt.md', 'custom')
    cfg = config.from_env(cwd=tmp_path, save_session=False)
    assert cfg.prompts_dir == (own,)
    assert config.Config(model='test', prompts_dir=own).prompts_dir == own


def test_unknown_agent_names_searched_directories(tmp_path):
    roots = tuple(tmp_path / name for name in ('stock', 'home', 'project'))
    with pytest.raises(FileNotFoundError) as error:
        persona.load_agent_prompt_spec('missing', roots)
    assert 'missing' in str(error.value)
    assert all(str(root) in str(error.value) for root in roots)


def test_help_descriptions_and_fset_follow_home_when_profiles_change(tmp_path, monkeypatch):
    from js import settings
    for name in ('first', 'second'):
        own = tmp_path / name
        monkeypatch.setattr(paths, 'home', lambda own=own: own)
        _write(own / 'etc/help/fset.txt', f'TEST\n  {name}\n')
        _write(own / 'etc/tool_descriptions/shell.md', name)
        _write(own / 'etc/fset', f'fset TEST {name}\n')
        _write(own / 'etc/themes/custom', f'fset 00 {name}\n')
        assert settings.read_help(settings.FSET_HELP_FILE)['TEST'] == name
        assert descriptions.load_description('shell') == name
        assert fset.defaults()['TEST'] == name
        assert fset.theme_entries('custom')['00'] == name


def test_unknown_theme_names_searched_directories():
    error = str(fset.theme_error('missing'))
    assert 'missing' in error
    assert all(str(root / 'themes') in error for root in (paths.stock_etc_dir(), paths.etc_dir()))
    with pytest.raises(ValueError):
        fset.theme_entries('missing')


def test_unknown_theme_in_jsrc_exits_two_before_model(tmp_path, monkeypatch, capsys):
    from js import cli, runtime
    monkeypatch.chdir(tmp_path)
    _write(paths.home() / 'jsrc', 'fset THEME missing-theme\n')
    monkeypatch.setattr(runtime.model_client, 'stream_model_async',
        lambda **kwargs: pytest.fail('provider reached'))
    assert cli.main(['-p', 'hello']) == 2
    error = capsys.readouterr().err
    assert 'missing-theme' in error
    assert all(str(root / 'themes') in error for root in (paths.stock_etc_dir(), paths.etc_dir()))


def test_parameter_prose_follows_the_selected_tool_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(paths.etc_dir() / 'tool_descriptions/fixture.md',
           'Home contract.\n<!--parameters-->\n### path\nHome parameter.\n')
    assert descriptions.load_description('fixture') == 'Home contract.'
    assert descriptions.load_parameter_description('fixture', 'path') == 'Home parameter.'
    _write(paths.etc_dir() / 'tool_descriptions/fixture.md', '')
    assert descriptions.load_parameter_description('fixture', 'path') == ''


def test_parameter_missing_value_names_its_source_file(tmp_path):
    path = _write(paths.etc_dir() / 'tool_descriptions/fixture.md',
                  'Contract.\n<!--parameters-->\n### path\n{{REQUIRED}}\n')
    with pytest.raises(ValueError) as error:
        descriptions.load_parameter_description('fixture', 'path')
    assert str(path) in str(error.value)
    assert 'REQUIRED' in str(error.value)


def test_invalid_tool_description_names_its_source_file(tmp_path):
    path = paths.etc_dir() / 'tool_descriptions/fixture.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'\xff')
    with pytest.raises(ValueError) as error:
        descriptions.load_description('fixture')
    assert str(path) in str(error.value)
