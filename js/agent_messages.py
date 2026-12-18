"""Initialize a conversation from an agent's user/agent message files."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from . import memory, messages as msgs, persona, runtime

# The control words of a user file. One of them as the last line of the file's
# expanded text makes the file a control step: nothing of it is sent.
PASS, LOOP, HALT = "PASS", "LOOP", "HALT"
_CONTROL_LINE = re.compile(rf"%%({PASS}|{LOOP}|{HALT})%%")


@dataclass(frozen=True)
class Initialization:
    control: str | None = None
    took_prompt: bool = False


def control_word(text: str, prompt_spans: list[tuple[int, int]] | None = None) -> str | None:
    """The final control word from the agent file or its directives."""
    if prompt_spans:
        # Judge the line breaks and control word without the operator's text.
        parts = []
        previous = 0
        for start, end in prompt_spans:
            parts.extend((text[previous:start], "x" if start < end else ""))
            previous = end
        parts.append(text[previous:])
        text = "".join(parts)
    last_line = text.rstrip().rsplit("\n", 1)[-1]
    match = _CONTROL_LINE.fullmatch(last_line.strip())
    return match[1] if match else None


def expand_user(exchange, cfg, prompt: str, *, trace: list | None = None,
                variable_spans: dict[str, list[tuple[int, int]]] | None = None) -> str:
    """The user file of ``exchange`` expanded, its PROMPT built-in ``prompt``."""
    return persona.expand_agent_text(
        exchange.user, cfg, {"PROMPT": prompt}, trace=trace, variable_spans=variable_spans,
        parts=_parts(exchange.user_file, exchange.user),
    )


def _parts(file, text: str) -> tuple:
    """An exchange file's text as the one part it is, for `expand_agent_text`."""
    return () if file is None else (persona.PromptPart(str(file), text),)


def expand_agent(exchange, cfg, *, trace: list | None = None) -> str:
    """The agent file of ``exchange`` expanded."""
    return persona.expand_agent_text(exchange.agent, cfg, trace=trace,
                                     parts=_parts(exchange.agent_file, exchange.agent))


async def initialize(cfg, spec, messages: list[dict], telemetry, *,
                     system: str | None = None, save: bool = True,
                     echo_user: Callable[[str], None] | None = None, prompt: str = "",
                     run_turn: Callable | None = None, **turn_kwargs) -> Initialization:
    """Append startup exchanges to a fresh conversation, persisting each step.

    Paired exchanges and assistant-only entries are synthetic. An unpaired user
    entry runs a normal model turn, shown through `echo_user` ahead of the
    reply the turn streams. Expansion happens when each entry is reached.
    Existing conversation history already contains its initialization.

    A user entry that ends in a control word from the agent file or its
    directives sends nothing. PASS goes on to the next exchange. LOOP and
    HALT end the exchanges there and are returned to the caller.

    ``prompt`` is the PROMPT built-in of the user files: the run's `-p` text.
    """
    if messages:
        return Initialization()
    # Stamp what the turn runs with: the same override-or-cfg rule as
    # runtime._turn_request.
    model = turn_kwargs.get("model_override") or cfg.model
    provider_id = turn_kwargs.get("provider_id_override")
    if provider_id is None:
        provider_id = cfg.provider_id
    reasoning = turn_kwargs.get("reasoning_effort_override", cfg.reasoning_effort)
    stamp = memory.stamp_for(model, provider_id, reasoning)
    sink = telemetry.transcript_log
    took_prompt = False
    prompt_in_history = False
    for exchange in spec.exchanges:
        user_text = None
        if exchange.user is not None:
            variable_spans = {}
            user_text = expand_user(exchange, cfg, prompt, variable_spans=variable_spans)
            prompt_spans = variable_spans.get("PROMPT", [])
            word = control_word(user_text, prompt_spans)
            if word is not None:
                msgs.warn(msgs.EXCHANGE_CONTROL_WORD, number=exchange.number, word=word)
                if word == PASS:
                    continue
                return Initialization(word, took_prompt)
            prompt_in_history = prompt_in_history or bool(prompt_spans)
            message = {"role": "user", "content": user_text}
            messages.append(message)
            if save:
                memory.append_message(cfg.session_file, message)
            if sink is not None:
                sink.write_user(user_text)
        if exchange.agent is not None:
            text = expand_agent(exchange, cfg)
            message = {"role": "assistant", "content": text}
            messages.append(message)
            if save:
                memory.append_message(cfg.session_file, message, stamp=stamp)
            if sink is not None:
                sink.write_assistant(text)
        elif user_text is not None:
            took_prompt = prompt_in_history
            if echo_user is not None:
                echo_user(user_text)
            try:
                await (run_turn or runtime.run_turn_async)(
                    cfg, spec.system if system is None else system, messages, telemetry, **turn_kwargs,
                )
            finally:
                if save:
                    memory.persist_messages(cfg.session_file, messages, stamp=stamp)
    return Initialization(took_prompt=took_prompt)
