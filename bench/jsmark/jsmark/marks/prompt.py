"""Prompt Mark: prompt assembly in every form, in the js under test's
process.

Directives go through `persona.expand_agent_text`, the one function every
agent file, message file and benchmark file is expanded by, with a settled
run's config. Agents go through what a run does to start
(`run_assembly.from_env`, then `settle_for`: the layered load, the model
profile, the expansion), as `js expand` does.

The forms are read from js: the subsystems from `promptexpand._SUBSYSTEMS`,
the built-in variables from `promptexpand.session_variables`, the escapes
from the escape groups of `promptexpand._DIRECTIVE`, the control words from
`agent_messages`, the stock agents from the stock agents directory.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import jsapi
from ..cases import Case, slug

# A body that prints a marker, per subsystem language; `fail` exits 3 with
# nothing on stdout, `partial` exits 3 after printing.
BODIES = {
    "sh": {"ok": "echo jsmark-{tag}", "fail": "echo oops >&2; exit 3", "partial": "echo jsmark-{tag}; exit 3"},
    "bash": {"ok": "printf 'jsmark-%s\\n' {tag}", "fail": "echo oops >&2; exit 3",
             "partial": "echo jsmark-{tag}; exit 3"},
    "python": {"ok": "print('jsmark-{tag}')", "fail": "import sys; sys.exit(3)",
               "partial": "print('jsmark-{tag}'); raise SystemExit(3)"},
    "node": {"ok": "console.log('jsmark-{tag}')", "fail": "process.exit(3)",
             "partial": "console.log('jsmark-{tag}'); process.exit(3)"},
    "c": {"ok": '#include <stdio.h>\nint main(void){{puts("jsmark-{tag}");return 0;}}',
          "fail": "int main(void){{return 3;}}",
          "partial": '#include <stdio.h>\nint main(void){{puts("jsmark-{tag}");return 3;}}'},
}
LANGUAGE = {"py": "python", "js": "node"}
SHELLS = ("sh", "bash")
READ_ONLY = ("env", "file")

# Each escape group of promptexpand._DIRECTIVE and a text that takes it.
ESCAPES = {
    "bs": ("\\```!sh\necho escaped-fence\n```", "```!sh"),
    "ibs": ("\\!{sh echo escaped-inline}", "!{sh echo escaped-inline}"),
    "ebs": ("\\{{HOME}}", "{{HOME}}"),
    "vbs": ("\\%%JS_HOME%%", "%%JS_HOME%%"),
    "itick": ("say `!{sh echo in-span}` here", "`!{sh echo in-span}`"),
    "etick": ("say `{{HOME}}` here", "`{{HOME}}`"),
    "vtick": ("say `%%JS_HOME%%` here", "`%%JS_HOME%%`"),
    "literal_span": ("a ``double !{sh echo x} span`` here", "``double !{sh echo x} span``"),
}


@dataclass
class PromptCase:
    test: str
    name: str
    run: Callable[[], str]                  # returns the text to check
    expect: Callable[[str], str]            # "" when right, else why not
    covers: dict = field(default_factory=dict)
    samples_min: int = 5


def contains(*needles: str, absent: str = "") -> Callable[[str], str]:
    def check(text: str) -> str:
        for needle in needles:
            if needle not in text:
                return f"lacks {needle!r}: {text[:160]!r}"
        if absent and absent in text:
            return f"holds {absent!r}"
        return ""
    return check


def equals(want: str) -> Callable[[str], str]:
    return lambda text: "" if text == want else f"is {text[:160]!r}, not {want[:160]!r}"


def to_case(case: PromptCase) -> Case:
    def sample() -> tuple[float, str]:
        started = time.perf_counter_ns()
        text = case.run()
        ms = (time.perf_counter_ns() - started) / 1e6
        return ms, case.expect(text)

    return Case(f"prompt.{case.test}/{case.name}", sample, samples_min=case.samples_min, covers=case.covers)


class Prompt:
    """The js under test's prompt machinery, a settled config, and the
    directories the cases load from."""

    def __init__(self, work: Path) -> None:
        from js import agent_messages, paths, persona, promptexpand, run_assembly
        from js.config import InvocationSources

        self.P, self.M, self.X, self.R, self.paths = persona, agent_messages, promptexpand, run_assembly, paths
        self.sources = InvocationSources()
        self.work = work
        self.project = work / "project"
        self.cfg = self.settle(None).config
        self.cfg_no_code = _copy(self.cfg, allow_inline_code=False)
        self.cfg_code = _copy(self.cfg, allow_inline_code=True)

    def settle(self, agent: str | None, cwd: Path | None = None):
        old = Path.cwd()
        os.chdir(cwd or self.work)
        try:
            cfg = self.R.from_env(None, save_session=False, sources=self.sources, agent_id=agent)
            return self.R.settle_for(self.R.PROMPT, cfg, resumed=self.R.resume(cfg, None, None))
        finally:
            os.chdir(old)

    def expand(self, text: str, *, code: bool = True, variables: dict | None = None) -> str:
        return self.P.expand_agent_text(text, self.cfg_code if code else self.cfg_no_code, variables)


def _copy(cfg, **fields):
    """``cfg`` (a frozen dataclass) with ``fields`` changed."""
    from dataclasses import replace

    return replace(cfg, **fields)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _agent(root: Path, agent_id: str, prompt: str, yaml: str = "", files: dict | None = None) -> None:
    directory = root.joinpath(*agent_id.split("/"))
    _write(directory / "01-prompt.md", prompt)
    _write(directory / "agent.yaml", yaml or "description: a JS Mark agent.\nkind: subagent\ntools:\n  - read:eager\n")
    for name, text in (files or {}).items():
        _write(directory / name, text)


def layout(px: Prompt) -> dict:
    """The agents and files the agent and message cases load: written into
    the bench home's and a project's agent directories."""
    from js import paths

    home_agents = paths.global_agents_dir()
    project = px.project
    if not (project / ".git").exists():
        project.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q", str(project)], check=True)
    project_agents = project / ".js" / "etc" / "agents"
    stock = paths.defaults_dir() / "agents"
    # the home layer shadows a stock agent whole
    _agent(home_agents, "slim", "jsmark home slim prompt %%CURRENT_SESSION_AGENT%%\n")
    _agent(home_agents, "jsmark-home", "jsmark home agent\n!{sh echo jsmark-home-sh}\n")
    _agent(project_agents, "jsmark-project", "jsmark project agent in %%CURRENT_PROJECT%%\n")
    _agent(project_agents, "jsmark-home", "jsmark project shadows home\n")
    _agent(home_agents, "jsmark-group/jsmark-nested", "jsmark nested agent\n")
    _agent(home_agents, "jsmark-profiled", "jsmark profiled base\n",
           "description: profiled.\nkind: subagent\ntools:\n  - read:eager\nmodels:\n"
           "  - match: fake\n    mode: replace\n    tools: [shell:eager]\n    prompt: jsmark-persona\n"
           "    sampling: {temperature: 0.3}\n    reasoning: low\n")
    _agent(home_agents, "jsmark-persona", "jsmark persona prompt\n")
    _agent(home_agents, "jsmark-messages", "jsmark messages agent\n", files={
        "02-user.md": "jsmark first user turn %%CURRENT_SESSION_AGENT%%\n",
        "02-agent.md": "jsmark fabricated answer !{sh echo from-sh}\n",
        "03-user.md": "jsmark second user turn with %%PROMPT%%\n",
        "04-agent.md": "jsmark assistant-only turn\n",
    })
    for word in px.M.PASS, px.M.LOOP, px.M.HALT:
        _agent(home_agents, f"jsmark-control-{word.lower()}", "jsmark control agent\n", files={
            "02-user.md": f"jsmark control user\n%%{word}%%\n", "02-agent.md": "never recorded\n",
            "03-user.md": "jsmark after the control word\n"})
    _agent(home_agents, "jsmark-bench", "jsmark benchmark agent\n",
           "description: benchmarks.\nkind: benchmark\ntools:\n  - read:eager\n", files={
               "02-benchmark.md": "---\nmax_tokens: 64\n---\njsmark benchmark one %%CURRENT_SESSION_AGENT%%\n",
               "03-benchmark.md": "jsmark benchmark two !{sh echo bench-sh}\n"})
    _agent(home_agents, "jsmark-large", "jsmark large prompt\n" + "".join(
        f"- rule {n}: %%CURRENT_PROJECT%% {{{{HOME}}}} !{{env HOME}}\n" for n in range(300)))
    big = px.work / "include-1m.md"
    if not big.exists():
        _write(big, "jsmark included line of text for the large include case\n" * 18000)
    _write(px.work / "include-small.md", "jsmark-included-small\n")
    _write(Path.home() / "jsmark-tilde.md", "jsmark-tilde\n")
    _write(px.work / "not-utf8.md", "")
    (px.work / "not-utf8.md").write_bytes(b"\xff\xfe\x00bad")
    return {"stock": sorted(p.name for p in stock.iterdir() if (p / "agent.yaml").exists()),
            "home": home_agents, "project": project}


def directive_cases(px: Prompt) -> list[PromptCase]:
    out: list[PromptCase] = []
    subsystems = sorted(px.X._SUBSYSTEMS)
    variables = sorted(px.X.session_variables(px.cfg))
    os.environ["JSMARK_SET"] = "jsmark-env-value"
    os.environ.pop("JSMARK_UNSET", None)
    # Variables: every built-in, every environment form
    for name in variables:
        want = px.X.session_variables(px.cfg_code)[name]
        out.append(PromptCase("variables", f"builtin-{slug(name)}", lambda n=name: px.expand(f"[%%{n}%%]"),
                              equals(f"[{want}]"), {"variable": name}))
    out.append(PromptCase("variables", "builtin-unknown", lambda: px.expand("[%%ZZ_NOT_A_BUILTIN%%]"),
                          equals("[%%ZZ_NOT_A_BUILTIN%%]"), {"variable": "unknown"}))
    out.append(PromptCase("variables", "builtin-in-sh-body", lambda: px.expand("!{sh echo %%CURRENT_SESSION_AGENT%%-x}"),
                          contains("-x"), {"variable": "in-body"}))
    out.append(PromptCase("variables", "prompt-builtin", lambda: px.expand("[%%PROMPT%%]", variables={"PROMPT": "jp"}),
                          equals("[jp]"), {"variable": "PROMPT"}))
    out += [
        PromptCase("variables", "env-braces-set", lambda: px.expand("[{{JSMARK_SET}}]"), equals("[jsmark-env-value]"),
                   {"env": "braces"}),
        PromptCase("variables", "env-braces-unset", lambda: px.expand("[{{JSMARK_UNSET}}]"), equals("[]"),
                   {"env": "braces-unset"}),
        PromptCase("variables", "env-braces-not-a-name", lambda: px.expand("[{{not a name}}]"),
                   equals("[{{not a name}}]"), {"env": "not-a-name"}),
        PromptCase("variables", "env-subsystem", lambda: px.expand("[!{env JSMARK_SET}]"), equals("[jsmark-env-value]"),
                   {"subsystem": "env", "form": "inline"}),
        PromptCase("variables", "env-subsystem-unset", lambda: px.expand("[!{env JSMARK_UNSET}]"), equals("[]"),
                   {"subsystem": "env", "form": "inline-unset"}),
        PromptCase("variables", "env-subsystem-fenced", lambda: px.expand("```!env\nJSMARK_SET\n```"),
                   equals("jsmark-env-value"), {"subsystem": "env", "form": "fenced"}),
        PromptCase("variables", "js-home-in-shell", lambda: px.expand("!{sh echo $JS_HOME}"),
                   contains(str(px.paths.home())), {"env": "JS_HOME"}),
        PromptCase("variables", "js-work-in-shell", lambda: px.expand("!{sh echo $JS_WORK}"), contains("/"),
                   {"env": "JS_WORK"}),
        PromptCase("variables", "js-root-in-shell", lambda: px.expand("!{sh echo $JS_ROOT}"), contains("/"),
                   {"env": "JS_ROOT"}),
    ]
    for group, (text, literal) in ESCAPES.items():
        out.append(PromptCase("variables", f"escape-{slug(group)}", lambda t=text: px.expand(t), contains(literal),
                              {"escape": group}))
    out.append(PromptCase("variables", "single-pass", lambda: px.expand("!{sh echo '!{sh echo nested}'}"),
                          equals("!{sh echo nested}"), {"escape": "single-pass"}))
    out.append(PromptCase("variables", "many-directives", lambda: px.expand(
        "".join(f"line {n} %%CURRENT_PROJECT%% {{{{JSMARK_SET}}}} !{{env JSMARK_SET}}\n" for n in range(500))),
        contains("line 499", "jsmark-env-value"), {"variable": "many"}))
    out.append(PromptCase("variables", "no-directives", lambda: px.expand("plain text " * 20000),
                          contains("plain text"), {"variable": "none"}))
    # Includes
    small, big = px.work / "include-small.md", px.work / "include-1m.md"
    out += [
        PromptCase("includes", "present", lambda: px.expand(f"!{{file {small}}}"), equals("jsmark-included-small\n"),
                   {"subsystem": "file", "form": "inline"}),
        PromptCase("includes", "present-fenced", lambda: px.expand(f"```!file\n{small}\n```"),
                   contains("jsmark-included-small"), {"subsystem": "file", "form": "fenced"}),
        PromptCase("includes", "missing", lambda: px.expand("[!{file /no/such/jsmark/file.md}]"), equals("[]"),
                   {"subsystem": "file", "form": "missing"}),
        PromptCase("includes", "large", lambda: px.expand(f"!{{file {big}}}"), contains("large include case"),
                   {"subsystem": "file", "form": "large"}),
        PromptCase("includes", "not-text", lambda: px.expand(f"[!{{file {px.work / 'not-utf8.md'}}}]"), equals("[]"),
                   {"subsystem": "file", "form": "not-text"}),
        PromptCase("includes", "tilde-path", lambda: px.expand("[!{file ~/jsmark-tilde.md}]"), equals("[jsmark-tilde\n]"),
                   {"subsystem": "file", "form": "tilde"}),
    ]
    # Shell and Code: every code subsystem, inline and fenced, ok, failing, partial
    for sub in subsystems:
        if sub in READ_ONLY:
            continue
        language = LANGUAGE.get(sub, sub)
        test = "shell" if sub in SHELLS else "code"
        bodies = BODIES[language]
        tag = f"{sub}-out"
        ok = bodies["ok"].format(tag=tag)
        fenced_ok = ok.replace("{{", "{").replace("}}", "}") if language == "c" else ok
        inline_ok = ok if "\n" not in ok and "}" not in ok else None
        if inline_ok is not None:
            out.append(PromptCase(test, f"{sub}-inline", lambda s=sub, b=inline_ok: px.expand(f"!{{{s} {b}}}"),
                                  equals(f"jsmark-{tag}"), {"subsystem": sub, "form": "inline"}))
        else:
            # one line, its braces balanced, stays whole inline
            body = ('int puts(const char *); int main(void){puts("jsmark-' + tag + '"); return 0;}'
                    if language == "c" else fenced_ok.replace("\n", " "))
            out.append(PromptCase(test, f"{sub}-inline", lambda s=sub, b=body: px.expand(f"!{{{s} {b}}}"),
                                  contains(f"jsmark-{tag}"), {"subsystem": sub, "form": "inline"}))
        out.append(PromptCase(test, f"{sub}-fenced", lambda s=sub, b=fenced_ok: px.expand(f"```!{s}\n{b}\n```"),
                              equals(f"jsmark-{tag}"), {"subsystem": sub, "form": "fenced"}))
        fail = bodies["fail"].replace("{{", "{").replace("}}", "}")
        out.append(PromptCase(test, f"{sub}-failing", lambda s=sub, b=fail: px.expand(f"[\n```!{s}\n{b}\n```\n]"),
                              equals("[\n\n]"), {"subsystem": sub, "form": "failing"}))
        partial = bodies["partial"].format(tag=tag).replace("{{", "{").replace("}}", "}")
        out.append(PromptCase(test, f"{sub}-exit-with-output", lambda s=sub, b=partial: px.expand(f"```!{s}\n{b}\n```"),
                              contains(f"jsmark-{tag}"), {"subsystem": sub, "form": "partial"}))
        out.append(PromptCase(test, f"{sub}-code-off",
                              lambda s=sub, b=fenced_ok: px.expand(f"[\n```!{s}\n{b}\n```\n]", code=False),
                              equals("[\n\n]"), {"subsystem": sub, "form": "off"}))
    out += [
        PromptCase("shell", "unknown-subsystem", lambda: px.expand("[!{zzsub echo x}]"), equals("[]"),
                   {"subsystem": "unknown"}),
        PromptCase("shell", "fence-in-body", lambda: px.expand("```!sh\necho a\n```python\nx\n```"),
                   contains("```python"), {"subsystem": "malformed"}),
        PromptCase("shell", "braces-in-args", lambda: px.expand("!{sh echo ${JSMARK_SET:-x} | awk '{print $1}'}"),
                   equals("jsmark-env-value"), {"subsystem": "sh", "form": "braces"}),
        # past SHELL_OUTPUT_MAX: the output is cut and marked
        PromptCase("shell", "large-output", lambda: px.expand("!{sh seq 1 2000000}"), contains("\n1000\n"),
                   {"subsystem": "sh", "form": "large"}),
        PromptCase("shell", "indented-fence", lambda: px.expand("- item\n   ```!sh\n   echo indented\n   ```\n"),
                   contains("   indented"), {"subsystem": "sh", "form": "indented"}),
    ]
    return out


def agent_cases(px: Prompt, made: dict) -> list[PromptCase]:
    out: list[PromptCase] = []

    def system(agent: str | None, cwd: Path | None = None) -> str:
        return px.settle(agent, cwd).system

    for agent in made["stock"]:
        out.append(PromptCase("agents", f"stock-{slug(agent)}", lambda a=agent: system(a), lambda text: "" if text.strip()
                              else "empty system prompt", {"agent": agent}))
    out += [
        PromptCase("agents", "default", lambda: system(None), lambda t: "" if t.strip() else "empty", {"layer": "default"}),
        PromptCase("agents", "home-shadows-stock", lambda: system("slim"), contains("jsmark home slim prompt slim"),
                   {"layer": "home"}),
        PromptCase("agents", "home", lambda: system("jsmark-home"), contains("jsmark home agent", "jsmark-home-sh"),
                   {"layer": "home-own"}),
        PromptCase("agents", "project", lambda: system("jsmark-project", made["project"]),
                   contains("jsmark project agent in project"), {"layer": "project"}),
        PromptCase("agents", "project-shadows-home", lambda: system("jsmark-home", made["project"]),
                   contains("jsmark project shadows home"), {"layer": "project-over-home"}),
        PromptCase("agents", "nested", lambda: system("jsmark-group/jsmark-nested"), contains("jsmark nested agent"),
                   {"layer": "nested"}),
        PromptCase("agents", "model-profile", lambda: system("jsmark-profiled"), contains("jsmark persona prompt"),
                   {"layer": "model-profile"}),
        PromptCase("agents", "large-prompt", lambda: system("jsmark-large"), contains("rule 299"), {"layer": "large"}),
    ]
    return out


def message_cases(px: Prompt, made: dict) -> list[PromptCase]:
    out: list[PromptCase] = []

    def turns(agent: str, prompt: str = "jsmark-p") -> str:
        """Every turn the agent's message files make, expanded as a run
        reaches them, to the control word that ends them."""
        settled = px.settle(agent)
        texts = []
        for exchange in settled.prompt_spec.exchanges:
            if exchange.user is not None:
                text = px.M.expand_user(exchange, settled.config, prompt)
                word = jsapi.control_word(exchange.user, text, prompt)
                texts.append(f"user[{word or ''}]: {text}")
                if word == px.M.PASS:
                    continue
                if word is not None:
                    break
            if exchange.agent is not None:
                texts.append("agent: " + px.M.expand_agent(exchange, settled.config))
        return "\n".join(texts)

    def took_prompt(agent: str, prompt: str = "jsmark-p") -> bool:
        """Whether the agent's message files take the -p prompt, as a run
        learns it (`agent_messages.initialize`): a user file names
        %%PROMPT%% and a model turn follows it. The turn is not run."""
        import asyncio
        from types import SimpleNamespace

        async def no_turn(*_args, **_kwargs) -> None:
            return None

        settled = px.settle(agent)
        done = asyncio.run(px.M.initialize(settled.config, settled.prompt_spec, [],
                                           SimpleNamespace(transcript_log=None), save=False, prompt=prompt,
                                           run_turn=no_turn))
        return done.took_prompt

    out += [
        PromptCase("messages", "exchanges", lambda: turns("jsmark-messages"),
                   contains("jsmark first user turn jsmark-messages", "fabricated answer from-sh",
                            "second user turn with jsmark-p", "assistant-only turn"), {"messages": "exchanges"}),
        PromptCase("messages", "takes-prompt", lambda: str(took_prompt("jsmark-messages")),
                   equals("True"), {"messages": "takes-prompt"}),
    ]
    for word in (px.M.PASS, px.M.LOOP, px.M.HALT):
        after = "jsmark after the control word"
        check = contains(f"user[{word}]", after) if word == px.M.PASS else contains(f"user[{word}]", absent=after)
        out.append(PromptCase("messages", f"control-{word.lower()}", lambda w=word: turns(f"jsmark-control-{w.lower()}"),
                              check, {"control": word}))

    def benchmarks() -> str:
        settled = px.settle("jsmark-bench")
        loaded = px.P.load_benchmarks(settled.config.prompts_dir)
        return "\n".join(f"{b.name} {b.max_tokens} " + px.P.expand_agent_text(b.prompt, settled.config)
                         for b in loaded)

    out += [
        PromptCase("messages", "benchmark-files", benchmarks,
                   contains("02-benchmark 64 jsmark benchmark one jsmark-bench", "benchmark two bench-sh"),
                   {"messages": "benchmarks"}),
        PromptCase("messages", "message-file-read", lambda: px.P.message_file_text(
            made["home"] / "jsmark-messages" / "02-user.md"), contains("first user turn"), {"messages": "file"}),
    ]
    return out


def cases(work: Path) -> list[Case]:
    work.mkdir(parents=True, exist_ok=True)
    px = Prompt(work)
    made = layout(px)
    out = directive_cases(px) + agent_cases(px, made) + message_cases(px, made)
    return [to_case(c) for c in out]


def enumerate_surface() -> dict:
    """What prompt assembly can do, read from js."""
    from js import agent_messages, paths, promptexpand

    escape_groups = [g for g in promptexpand._DIRECTIVE.groupindex
                     if g in ("bs", "ibs", "ebs", "vbs", "itick", "etick", "vtick", "literal_span")]
    return {"subsystems": sorted(promptexpand._SUBSYSTEMS),
            "variables": sorted(promptexpand.session_variables(object())),
            "escapes": escape_groups,
            "controls": [agent_messages.PASS, agent_messages.LOOP, agent_messages.HALT],
            "stock_agents": sorted(p.name for p in (paths.defaults_dir() / "agents").iterdir()
                                   if (p / "agent.yaml").exists())}


def gaps(listing: dict) -> list[str]:
    covers = [c["covers"] for c in listing["cases"]]
    out = []
    for sub in listing["subsystems"]:
        forms = {c.get("form") for c in covers if c.get("subsystem") == sub}
        need = {"inline", "fenced"} | ({"failing", "off"} if sub not in READ_ONLY else set())
        for form in sorted(need - forms):
            out.append(f"subsystem {sub}: no {form} case")
    for name in listing["variables"]:
        if not any(c.get("variable") == name for c in covers):
            out.append(f"built-in %%{name}%%: no case")
    for group in listing["escapes"]:
        if not any(c.get("escape") == group for c in covers):
            out.append(f"escape {group}: no case")
    for word in listing["controls"]:
        if not any(c.get("control") == word for c in covers):
            out.append(f"control word {word}: no case")
    for agent in listing["stock_agents"]:
        if not any(c.get("agent") == agent for c in covers):
            out.append(f"stock agent {agent}: no case")
    return out
