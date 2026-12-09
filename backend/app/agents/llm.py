"""The one door to the model for every agent (owner: Olamide). LLM_PROVIDER picks where calls go:

- foundry: Microsoft Foundry prompt agents (agents/foundry.py). Each agent's instructions, tools and settings live on
  the Foundry agent, pinned by version in .local/foundry-agents.json; the system_prompt argument is used only by Groq.
- groq (the default): Groq's OpenAI-compatible API, with the model from GROQ_MODEL.

Both providers raise ModelError for API or connection trouble and ValueError for output that is not what was asked
for, so agents and services catch (ValueError, ModelError) and fall back. Agents check the JSON they get back against
their Pydantic contract (app/models.py).
"""

import json
import os
from dataclasses import dataclass, field
from typing import Any

from app import telemetry

DEFAULT_MODEL = "openai/gpt-oss-120b"
TIMEOUT_SECONDS = 30


class ModelError(Exception):
    """The model could not be reached or refused the call (any provider)."""


class ContentBlocked(ModelError):
    """The platform's content safety blocked the request or answer (on Foundry, for example Prompt Shields'
    'Jailbreak' label). Agents fall back exactly as for any ModelError; traces show it by this name."""


@dataclass
class ToolProposal:
    """What the model proposed in one turn: its text, and any tool calls (not run)."""
    text: str = ""
    calls: list[dict[str, Any]] = field(default_factory=list)  # [{"name": str, "arguments": str (JSON)}]


def provider() -> str:
    chosen = (os.getenv("LLM_PROVIDER") or "groq").strip().lower()
    return chosen if chosen in ("foundry", "groq") else "groq"


def configured() -> bool:
    """True when the chosen provider has its settings (no network call)."""
    if provider() == "foundry":
        from app.agents import foundry
        return foundry.configured()
    return bool(os.getenv("GROQ_API_KEY"))


# ----- Public functions: every agent calls these with its Foundry agent name

async def ask_json(agent: str, system_prompt: str, user_content: str, attempt: int = 1) -> dict[str, Any]:
    """One call that must return a JSON object. Raises ValueError (not a JSON object) or ModelError.
    attempt counts the caller's retries, for the trace."""
    with telemetry.agent_run(agent, provider(), attempt):
        if provider() == "foundry":
            from app.agents import foundry
            return await foundry.run_json(agent, user_content)
        return await _groq_json(system_prompt, user_content)


async def ask_with_tools(agent: str, system_prompt: str, messages: list[dict], tools: list[dict], handlers: dict[str, Any],
                         rounds: int = 3, temperature: float = 0.2) -> str:
    """A conversation in which the model may call our tools (handlers: name -> async function returning a dict).
    Returns the model's final text. Raises ValueError or ModelError."""
    with telemetry.agent_run(agent, provider()):
        if provider() == "foundry":
            from app.agents import foundry
            return await foundry.run_with_tools(agent, messages, handlers, rounds=rounds)
        return await _groq_with_tools(system_prompt, messages, tools, handlers, rounds, temperature)


async def ask_for_tool_call(agent: str, system_prompt: str, messages: list[dict], tools: list[dict]) -> ToolProposal:
    """One turn in which the model may propose tool calls. Nothing is run: the caller checks the proposal."""
    with telemetry.agent_run(agent, provider()):
        if provider() == "foundry":
            from app.agents import foundry
            return await foundry.run_for_tool_call(agent, messages)
        return await _groq_for_tool_call(system_prompt, messages, tools)


# ----- Groq

def model() -> str:
    return os.getenv("GROQ_MODEL") or DEFAULT_MODEL


def groq_client():
    from groq import AsyncGroq
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key:
        raise ModelError("GROQ_API_KEY environment variable is missing or empty.")
    return AsyncGroq(api_key=api_key, timeout=TIMEOUT_SECONDS, max_retries=2)


async def _groq_create(**request):
    from groq import GroqError
    try:
        response = await groq_client().chat.completions.create(model=model(), **request)
    except GroqError as error:
        raise ModelError(f"Groq: {error}") from error
    usage = getattr(response, "usage", None)
    telemetry.note_call(model(), "", getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))
    return response


async def _groq_json(system_prompt: str, user_content: str) -> dict[str, Any]:
    response = await _groq_create(
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_content}],
        response_format={"type": "json_object"},
        temperature=0,
    )
    return parse_json_object(response.choices[0].message.content)


async def _groq_with_tools(system_prompt: str, messages: list[dict], tools: list[dict], handlers: dict[str, Any],
                           rounds: int, temperature: float) -> str:
    conversation = [{"role": "system", "content": system_prompt}, *messages]
    for round_number in range(rounds):
        last = round_number == rounds - 1  # the last round must answer with what it has
        response = await _groq_create(messages=conversation, tools=tools, tool_choice="none" if last else "auto", temperature=temperature)
        message = response.choices[0].message
        if not message.tool_calls:
            return (message.content or "").strip()
        conversation.append({"role": "assistant", "content": message.content or "",
                             "tool_calls": [{"id": call.id, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments}}
                                            for call in message.tool_calls]})
        telemetry.note_tools(len(message.tool_calls))
        for call in message.tool_calls:
            result = await call_tool(handlers, call.function.name, call.function.arguments)
            conversation.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(result, ensure_ascii=False)})
    raise ValueError("model kept calling tools without answering")


async def _groq_for_tool_call(system_prompt: str, messages: list[dict], tools: list[dict]) -> ToolProposal:
    response = await _groq_create(messages=[{"role": "system", "content": system_prompt}, *messages], tools=tools, tool_choice="auto")
    message = response.choices[0].message
    calls = [{"name": call.function.name, "arguments": call.function.arguments or "{}"} for call in (message.tool_calls or [])]
    return ToolProposal(text=message.content or "", calls=calls)


# ----- Shared by both providers

def parse_json_object(text: str | None) -> dict[str, Any]:
    try:
        data = json.loads(text or "")
    except json.JSONDecodeError as error:
        raise ValueError(f"model did not return JSON: {error}") from error
    if not isinstance(data, dict):
        raise ValueError("model did not return a JSON object")
    return data


async def call_tool(handlers: dict[str, Any], name: str, arguments: str | None) -> dict:
    """Run one of our tool handlers for the model. Errors go back to the model as data, never raised."""
    handler = handlers.get(name)
    try:
        parsed = json.loads(arguments or "{}")
        result = await handler(**parsed) if handler else {"error": "No such tool."}
    except (TypeError, ValueError) as error:
        result = {"error": f"Bad arguments: {error}"}
    if result is None:
        result = {"error": "Not available right now. Say you could not check it."}
    return result
