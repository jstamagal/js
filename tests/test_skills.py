from pathlib import Path

import pytest

from js.skills import (
    _MAX_DESCRIPTION,
    BUILTIN_SKILLS_DIR,
    SkillCatalog,
    SkillInvocationError,
    ToolActivationResult,
    discover_skills,
    expand_user_invocation,
    load_skill,
    user_invoked_skill,
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _catalog(tmp_path: Path, package: Path, global_dir: Path) -> SkillCatalog:
    return discover_skills(
        tmp_path,
        builtin_dir=package,
        global_dir=global_dir,
    )


def test_skill_catalog_indexes_metadata_without_instruction_body(tmp_path):
    sentinel = "BODY_ONLY_SENTINEL_92a441"
    package = tmp_path / "package"
    global_dir = tmp_path / "global"
    _write(
        package / "deploy" / "SKILL.md",
        "---\nname: deploy\ndescription: Ship a release safely\ntools: [shell, read]\n---\n"
        f"# ignored\n\n{sentinel}\n",
    )

    catalog = _catalog(tmp_path / "project", package, global_dir)
    metadata = catalog.get("DEPLOY")

    assert metadata is not None
    assert metadata.name == "deploy"
    assert metadata.description == "Ship a release safely"
    assert metadata.tools == ("shell", "read")
    assert sentinel not in repr(catalog.skills)
    assert load_skill(catalog, "deploy").instructions == f"# ignored\n\n{sentinel}\n"


def test_explicit_loader_activates_declared_tools_and_reports_failures(tmp_path):
    package = tmp_path / "package"
    sentinel = "FULL_INSTRUCTIONS_0d489a"
    _write(
        package / "deploy" / "SKILL.md",
        "---\nname: deploy\ndescription: Deploy safely\n"
        "tools: [shell, browser, missing, denied]\n---\n"
        f"# Deploy\n\n{sentinel}\n",
    )
    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    class Activator:
        def __init__(self):
            self.requested = None

        def activate_tools(self, names):
            self.requested = names
            return ToolActivationResult(
                activated=("browser", "shell"),
                denied=("denied",),
                missing=("missing",),
            )

    activator = Activator()
    loaded = load_skill(catalog, "DEPLOY", tool_registry=activator)

    assert loaded is not None
    assert activator.requested == ("shell", "browser", "missing", "denied")
    assert loaded.instructions == f"# Deploy\n\n{sentinel}\n"
    assert sorted(loaded.activation.activated) == ["browser", "shell"]
    rendered = loaded.render()
    assert rendered.startswith('<skill_content name="deploy">\n')
    assert f"# Deploy\n\n{sentinel}" in rendered
    assert "denied" in rendered and "missing" in rendered


def test_explicit_loader_keeps_legacy_body_byte_for_byte_with_plain_registry(tmp_path):
    package = tmp_path / "package"
    body = "legacy body without trailing newline"
    _write(package / "legacy" / "SKILL.md", body)
    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    loaded = load_skill(catalog, "legacy", tool_registry=object())

    assert loaded is not None
    assert loaded.instructions == body
    assert f"\n{body}\n" in loaded.render()


def test_skill_catalog_scans_every_layer_for_skill_dirs(tmp_path):
    package = tmp_path / "package"
    global_dir = tmp_path / "global"
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    expected = {
        "package-dir": _write(package / "package-dir" / "SKILL.md", "package dir"),
        "global-skill": _write(global_dir / "global-skill" / "SKILL.md", "global skill"),
        "project-native": _write(
            project / ".js" / "lib" / "skills" / "project-native" / "SKILL.md",
            "project native",
        ),
    }
    # Not skills: loose .md files and README-only dirs are ignored — the Agent
    # Skills format is a directory holding SKILL.md, nothing else counts.
    _write(project / ".js" / "lib" / "skills" / "loose-note.md", "loose note")
    _write(project / ".js" / "lib" / "skills" / "readme-only" / "README.md", "readme")
    # Not js's: the cross-client .agents/skills belongs to other harnesses.
    _write(project / ".agents" / "skills" / "project-agents" / "SKILL.md", "project agents")

    catalog = _catalog(project, package, global_dir)

    assert {item.name: item.path for item in catalog.skills} == expected


def test_project_beats_global_beats_package(tmp_path):
    package = tmp_path / "package"
    global_dir = tmp_path / "global"
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    _write(package / "same" / "SKILL.md", "package")
    _write(global_dir / "same" / "SKILL.md", "global")
    winning_path = _write(project / ".js" / "lib" / "skills" / "same" / "SKILL.md", "project")

    catalog = _catalog(project, package, global_dir)

    assert catalog.get("same").source == "project"
    assert catalog.get("same").path == winning_path
    assert load_skill(catalog, "same").instructions == "project"


def test_metadata_is_derived_and_bounded(tmp_path):
    package = tmp_path / "package"
    _write(package / "release-helper" / "SKILL.md", "# Release Helper\n\n" + "word " * 2000)

    metadata = _catalog(tmp_path / "project", package, tmp_path / "global").get(
        "release-helper"
    )

    assert metadata is not None
    assert metadata.description.startswith("word word")
    # Cut at the bound, not words before it.
    assert _MAX_DESCRIPTION - len("word ") <= len(metadata.description) <= _MAX_DESCRIPTION


def test_catalog_skips_each_malformed_skill_and_warns_with_its_path(tmp_path, capsys):
    package = tmp_path / "package"
    project = tmp_path / "project"
    global_dir = tmp_path / "global"
    malformed = {
        "bad-yaml": "---\nname: [\n---\nbody",
        "bad-name": "---\nname: has space\n---\nbody",
        "no-close": "---\nname: never-closed\nbody",
        "duplicate-tools": "---\ntools: [ok, ok]\n---\nbody",
        "duplicate-second": "---\nname: duplicate\n---\ntwo",
    }
    _write(package / "valid" / "SKILL.md", "---\ndescription: Still indexed\n---\nvalid body")
    _write(package / "duplicate-first" / "SKILL.md", "---\nname: duplicate\n---\none")
    for dirname, text in malformed.items():
        _write(package / dirname / "SKILL.md", text)

    catalog = _catalog(project, package, global_dir)

    assert {skill.name for skill in catalog.skills} == {"duplicate", "valid"}
    warnings = capsys.readouterr().err
    for dirname in malformed:
        assert str(package / dirname / "SKILL.md") in warnings, dirname
    assert str(package / "valid" / "SKILL.md") not in warnings


def test_frontmatter_closing_delimiter_is_found_beyond_metadata_prefix(tmp_path):
    package = tmp_path / "package"
    filler = "# padding beyond the former prefix\n" * 3_000
    path = _write(
        package / "big" / "SKILL.md",
        "---\nname: big\ndescription: Large valid manifest\n" + filler + "---\nbody\n",
    )
    assert path.stat().st_size > 64 * 1024

    metadata = _catalog(tmp_path / "project", package, tmp_path / "global").get("big")

    assert metadata is not None
    assert metadata.description == "Large valid manifest"


def test_plain_description_with_colon_is_discovered_and_loadable(tmp_path):
    package = tmp_path / "package"
    description = 'Build charts. The user never runs charts: you build the deck and hand them a launcher.'
    _write(package / "charts" / "SKILL.md", f"---\nname: charts\ndescription: {description}\n---\nbody\n")

    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    assert catalog.get("charts") is not None
    assert catalog.get("charts").description == description
    assert load_skill(catalog, "charts").instructions == "body\n"


def test_comma_separated_tools_are_discovered_and_loaded(tmp_path):
    package = tmp_path / "package"
    _write(package / "automation" / "SKILL.md", "---\ntools: Read, Glob, Grep, Bash\n---\nbody\n")

    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    assert catalog.get("automation") is not None
    assert catalog.get("automation").tools == ("Read", "Glob", "Grep", "Bash")
    assert load_skill(catalog, "automation").instructions == "body\n"


def test_skills_are_found_in_any_case(tmp_path):
    package = tmp_path / "package"
    for name in ("zulu", "Alpha", "beta"):
        _write(package / name / "SKILL.md", "body")
    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    assert {skill.name for skill in catalog.skills} == {"Alpha", "beta", "zulu"}
    assert catalog.get("aLpHa").name == "Alpha"


_USER_ONLY = "---\ndescription: Only when asked\ndisable-model-invocation: true\n---\nuser-only body\n"


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_bom_skill_keeps_frontmatter_and_user_only_rule(tmp_path, newline):
    package = tmp_path / "package"
    text = "\ufeff" + _USER_ONLY.replace("\n", newline)
    _write(package / "secret" / "SKILL.md", text)
    catalog = _catalog(tmp_path, package, tmp_path / "global")
    metadata = catalog.get("secret")
    assert metadata.description == "Only when asked"
    assert not metadata.model_invocable
    assert load_skill(catalog, "secret") is None
    assert load_skill(catalog, "secret", user=True).instructions == "user-only body\n"


@pytest.mark.parametrize("prefix", ["", "\ufeff"])
def test_frontmatter_is_read_after_a_bom(prefix):
    from js.skills import _split_frontmatter

    text = prefix + _USER_ONLY
    manifest, body = _split_frontmatter(text)
    assert manifest["disable-model-invocation"] is True
    assert body == "user-only body\n"


def test_frontmatter_strips_only_one_leading_bom():
    from js.skills import _split_frontmatter

    assert _split_frontmatter("\ufeff\ufeffbody") == ({}, "\ufeffbody")
    assert _split_frontmatter("body\ufeff") == ({}, "body\ufeff")


def test_user_only_skill_is_hidden_from_model_and_unloadable_by_it(tmp_path):
    package = tmp_path / "package"
    _write(package / "secret" / "SKILL.md", _USER_ONLY)
    _write(package / "open" / "SKILL.md", "---\ndisable-model-invocation: false\n---\nopen body")

    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    assert {skill.name for skill in catalog.skills} == {"open", "secret"}
    assert [skill.name for skill in catalog.model_skills] == ["open"]
    assert load_skill(catalog, "secret") is None
    assert load_skill(catalog, "open").instructions == "open body"
    assert load_skill(catalog, "secret", user=True).instructions == "user-only body\n"


def test_non_boolean_disable_model_invocation_is_malformed(tmp_path, capsys):
    package = tmp_path / "package"
    bad = _write(package / "bad" / "SKILL.md", "---\ndisable-model-invocation: sometimes\n---\nx")

    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    assert catalog.skills == ()
    assert str(bad) in capsys.readouterr().err


def test_user_invocation_loads_user_only_skill_with_request(tmp_path):
    package = tmp_path / "package"
    path = _write(package / "secret" / "SKILL.md", _USER_ONLY)
    catalog = _catalog(tmp_path / "project", package, tmp_path / "global")

    message = expand_user_invocation(catalog, "/skill SECRET sharpen this plan")

    assert message is not None
    assert "user-only body" in message
    assert message.rstrip().endswith("sharpen this plan")
    assert str(path.parent) in message
    assert user_invoked_skill(message) == "secret"
    assert "description: Only when asked" not in message


def test_user_invocation_ignores_other_lines_and_rejects_unknown_names(tmp_path):
    catalog = _catalog(tmp_path / "project", tmp_path / "package", tmp_path / "global")

    assert expand_user_invocation(catalog, "hello /skill x") is None
    assert expand_user_invocation(catalog, "/skillful x") is None
    with pytest.raises(SkillInvocationError):
        expand_user_invocation(catalog, "/skill nosuch")
    with pytest.raises(SkillInvocationError):
        expand_user_invocation(catalog, "/skill")


def test_the_user_invokes_a_skill_the_model_may_not(tmp_path, monkeypatch):
    from dataclasses import replace

    from repl_driver import record_turns, run_async

    from js import skills
    from js.config import from_env

    monkeypatch.chdir(tmp_path)
    _write(tmp_path / ".js" / "lib" / "skills" / "secret" / "SKILL.md", _USER_ONLY)
    cfg = replace(from_env(), session_file=tmp_path / "session.jsonl")
    turns = record_turns(monkeypatch)

    run_async(monkeypatch, cfg, ["/skill secret sharpen this plan"], wait=True)

    [turn] = turns
    message = turn.messages[-1]["content"]
    assert skills.user_invoked_skill(message) == "secret"
    assert "user-only body" in message


def test_fresh_install_lists_the_builtin_skills(tmp_path):
    catalog = discover_skills(tmp_path / "project")

    builtin = {skill.name for skill in catalog.skills if skill.source == "builtin"}
    shipped = {path.parent.name for path in BUILTIN_SKILLS_DIR.glob("*/SKILL.md")}
    assert shipped and builtin == shipped


def test_user_skill_shadows_builtin_of_same_name(tmp_path):
    global_dir = tmp_path / "global"
    mine = _write(global_dir / "js-tools" / "SKILL.md", "my js-tools")

    catalog = discover_skills(tmp_path / "project", global_dir=global_dir)

    assert catalog.get("js-tools").source == "global"
    assert catalog.get("js-tools").path == mine
    assert load_skill(catalog, "js-tools").instructions == "my js-tools"


def test_malformed_skill_warns_once(tmp_path, capsys):
    package = tmp_path / "package"
    bad = _write(package / "charts" / "SKILL.md", "---\nname: charts\ndescription: [unclosed\n---\nbody")

    for _ in range(3):
        catalog = _catalog(tmp_path / "project", package, tmp_path / "global")
        assert catalog.get("charts") is None

    assert capsys.readouterr().err.count(str(bad)) == 1


def test_run_from_home_reads_only_the_js_global_dir(tmp_path):
    # The conftest's HOME is tmp_path: its .js/lib/skills is the global root,
    # and its .agents/skills belongs to other harnesses.
    _write(tmp_path / ".agents" / "skills" / "shared" / "SKILL.md", "---\ndescription: Shared skill\n---\nBody\n")
    _write(tmp_path / ".js" / "lib" / "skills" / "native" / "SKILL.md", "---\ndescription: Native skill\n---\nBody\n")
    catalog = discover_skills(tmp_path, builtin_dir=tmp_path / "package")
    assert {skill.name: skill.source for skill in catalog.skills} == {"native": "global"}
