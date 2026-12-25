"""Initialize a conversation from an agent's user/agent message files."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from . import config, memory, messages as msgs, persona, promptexpand, runtime

# The control words of a user file. One of them as the last line of the file's
# expanded text makes the file a control step: nothing of it is sent.
PASS, LOOP, HALT = "PASS", "LOOP", "HALT"
_CONTROL_LINE = re.compile(rf"%%({PASS}|{LOOP}|{HALT})%%")


@dataclass(frozen=True)
class Initialization:
    control: str | None = None
    took_prompt: bool = False


def _last_word(text: str) -> str | None:
    match = _CONTROL_LINE.fullmatch(text.rstrip().rsplit("\n", 1)[-1].strip())
    return match[1] if match else None


def takes_prompt(user: str, text: str, prompt: str) -> bool:
    """Whether user file text ``user``, expanded to ``text``, carries the
    run's ``prompt`` to the model: %%PROMPT%% stands in its prose, or in code
    of it and ``text`` holds the prompt, not as a piece of a longer word. In
    doubt it does not: a prompt sent twice does no harm, one never sent does."""
    if promptexpand.names_variable(user, "PROMPT", prose=True):
        return True
    held = rf"(?<!\w){re.escape(prompt.strip())}(?!\w)"
    return promptexpand.names_variable(user, "PROMPT") and (not prompt.strip() or re.search(held, text) is not None)


def control_word(user: str, text: str, prompt: str = "") -> str | None:
    """The control word that user file text ``user``, expanded to ``text``,
    ends in, written there or printed by its directives. A word that ends
    ``prompt`` and stands nowhere in a file that names %%PROMPT%% is the
    operator's text, not a control word."""
    word = _last_word(text)
    if (word is not None and word == _last_word(prompt) and f"%%{word}%%" not in user
            and promptexpand.names_variable(user, "PROMPT")):
        return None
    return word


def expand_user(exchange, cfg, prompt: str, *, trace: list | None = None) -> str:
    """The user file of ``exchange`` expanded, its PROMPT built-in ``prompt``."""
    return persona.expand_agent_text(exchange.user, cfg, {"PROMPT": prompt}, trace=trace,
                                     parts=_parts(exchange.user_file, exchange.user))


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

    def stamp() -> dict:
        """What a turn runs with, as runtime._turn_request has it."""
        now = memory.config_stamp(config.on_live_entry(cfg))
        return {**now, "reasoning": turn_kwargs.get("reasoning_effort_override", now["reasoning"])}

    took_prompt = False
    prompt_in_history = False
    for exchange in spec.exchanges:
        user_text = None
        if exchange.user is not None:
            user_text = expand_user(exchange, cfg, prompt)
            word = control_word(exchange.user, user_text, prompt)
            if word is not None:
                msgs.warn(msgs.EXCHANGE_CONTROL_WORD, number=exchange.number, word=word)
                if word == PASS:
                    continue
                return Initialization(word, took_prompt)
            carries = takes_prompt(exchange.user, user_text, prompt)
            prompt_in_history = prompt_in_history or carries
            # What the user typed of it (`memory.user_wrote`).
            message = {"role": "user", "content": user_text, "typed": prompt if carries and prompt else None}
            messages.append(message)
            if save:
                memory.append_message(cfg.session_file, message)
        if exchange.agent is not None:
            text = expand_agent(exchange, cfg)
            message = {"role": "assistant", "content": text}
            messages.append(message)
            if save:
                memory.append_message(cfg.session_file, message, stamp=stamp())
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
                    memory.persist_messages(cfg.session_file, messages, stamp=stamp())
    return Initialization(took_prompt=took_prompt)
