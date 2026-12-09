"""CareLoop's agents on Microsoft Foundry (prompt agents, azure-ai-projects 2.x, Responses API).

Commands, run from backend/:
    python -m app.agents.foundry doctor               settings and packages; no cloud call
    python -m app.agents.foundry bootstrap --dry-run  the agents bootstrap would create; no cloud call
    python -m app.agents.foundry bootstrap            one prompt agent version per agent; pins them in .local/foundry-agents.json
    python -m app.agents.foundry demo --note FILE     one discharge note through Care Plan, Plan Verifier, plan rules and Language

Each agent's instructions, tools, temperature and JSON mode live on the Foundry agent version, built from the same
prompt files the Groq path uses. Calls name the pinned version (agent_reference), so a prompt change only reaches
patients after bootstrap makes a new version. Sign-in is DefaultAzureCredential (az login locally, a managed
identity on Azure); there are no API keys. Our code runs every tool: the agents only ask for them.
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import Any, Callable

from app import telemetry
from app.agents.llm import ContentBlocked, ModelError, ToolProposal, call_tool, parse_json_object

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = REPO_ROOT / ".local" / "foundry-agents.json"
ENDPOINT_SHAPE = re.compile(r"^https://[\w.-]+\.services\.ai\.azure\.com/api/projects/[\w.-]+/?$")
TIMEOUT_SECONDS = 60
# JSON agents answer in plain text that holds one JSON object. Foundry's constrained JSON mode is not used: with
# gpt-oss it leaked the model's "final" channel marker into the JSON (8 Dec 2026). Our code parses and checks the reply.
JSON_REMINDER = "Answer with one JSON object, as your instructions describe."


def _message(role: str, content: str) -> dict:
    """One Responses input message. Foundry needs the explicit type, which OpenAI's API lets you leave out."""
    return {"type": "message", "role": role, "content": content}

# Metadata of the most recent runs (no patient text): Phase 3 turns these into traces and metrics.
RUNS: deque[dict[str, Any]] = deque(maxlen=500)


# ----- Settings

def endpoint() -> str:
    return (os.getenv("AZURE_AI_PROJECT_ENDPOINT") or "").strip().rstrip("/")


def deployment() -> str:
    return (os.getenv("AZURE_AI_MODEL_DEPLOYMENT_NAME") or "").strip()


def language_deployment() -> str:
    return (os.getenv("AZURE_AI_LANGUAGE_DEPLOYMENT_NAME") or "").strip() or deployment()


def configured() -> bool:
    return bool(endpoint() and deployment())


# ----- The agents

@dataclass
class AgentSpec:
    name: str
    job: str
    source: str                          # where the instructions come from, for the portal description
    instructions: Callable[[], str]
    json_output: bool = False          # answers with one JSON object (asked for in the instructions, parsed by our code)
    tools: list[dict] = field(default_factory=list)   # OpenAI chat-style tool definitions, as the Groq path uses
    temperature: float | None = None
    language_model: bool = False

    def model(self) -> str:
        return language_deployment() if self.language_model else deployment()

    def settings(self) -> dict[str, Any]:
        """Everything that defines a version; its hash tells doctor and bootstrap when a version is out of date."""
        plain = {"text_format": "text"} if self.json_output else {}  # JSON agents moved off JSON mode (see JSON_REMINDER)
        return {**plain, "model": self.model(), "instructions": self.instructions(), "json": self.json_output,
                "temperature": self.temperature, "tools": self.tools}

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(self.settings(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _file(path: Path) -> Callable[[], str]:
    return lambda: path.read_text(encoding="utf-8")


def agent_specs() -> list[AgentSpec]:
    """One Foundry prompt agent per model job (build plan, section 1). Imported here to avoid import cycles."""
    from app.agents import assistant, care_plan, checkin, escalation, language, plan_verifier, tomi_chat
    return [
        AgentSpec("careloop-care-plan", "Discharge note to a draft care plan (JSON).", "agents/prompts/care_plan_prompt.md",
                  _file(care_plan.PROMPT_PATH), json_output=True, temperature=0),
        AgentSpec("careloop-plan-verifier", "Checks the draft plan against the discharge note and flags errors (JSON).",
                  "agents/prompts/plan_verifier_prompt.md", _file(plan_verifier.PROMPT_PATH), json_output=True, temperature=0),
        AgentSpec("careloop-language", "Turns approved plan lines and replies into the patient's language, in plain words (JSON).",
                  "agents/language.py SYSTEM_PROMPT", lambda: language.SYSTEM_PROMPT, json_output=True, temperature=0, language_model=True),
        AgentSpec("careloop-checkin", "Reads a patient message: dose taken, missed, barrier or question. Proposes a tool call only.",
                  "agents/prompts/checkin_prompt.md", checkin.load_system_prompt, tools=checkin.CHECKIN_TOOLS),
        AgentSpec("careloop-tomi-chat", "Tomi: answers the patient about their own plan.", "agents/prompts/tomi_chat_prompt.md",
                  _file(tomi_chat.PROMPT_PATH), tools=tomi_chat.TOOLS, temperature=0.2),
        AgentSpec("careloop-escalation", "Writes a short factual brief for the care team (JSON).", "agents/escalation.py SYSTEM_PROMPT",
                  lambda: escalation.SYSTEM_PROMPT, json_output=True, temperature=0),
        AgentSpec("careloop-clinician-assistant", "Turns a clinician's instruction into draft changes (JSON). Nothing is saved until the clinician confirms.",
                  "agents/prompts/assistant_prompt.md", _file(assistant.PROMPT_PATH), json_output=True, temperature=0),
        AgentSpec("careloop-clinician-answers", "Answers a clinician's question from the facility's records, and looks medicines up.",
                  "agents/prompts/assistant_answer_prompt.md", _file(assistant.ANSWER_PROMPT_PATH), tools=[assistant.LOOK_UP_MEDICINE], temperature=0.2),
    ]


def spec(name: str) -> AgentSpec:
    for item in agent_specs():
        if item.name == name:
            return item
    raise ModelError(f"Unknown Foundry agent {name!r}")


# ----- The pinned versions (.local/foundry-agents.json, git-ignored)

def load_registry() -> dict[str, Any]:
    try:
        return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_registry(registry: dict[str, Any]) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(json.dumps(registry, indent=2), encoding="utf-8")


def pinned(name: str) -> dict[str, Any]:
    entry = (load_registry().get("agents") or {}).get(name)
    if not entry or not entry.get("version"):
        raise ModelError(f"Foundry agent {name} is not set up. Run: python -m app.agents.foundry bootstrap")
    return entry


# ----- Calls (Responses API with an agent reference)

_clients: dict[str, Any] = {}


async def _openai_client():
    """The project's AsyncOpenAI client, one per event loop. Tests replace this function with a fake."""
    loop = asyncio.get_running_loop()
    if _clients.get("loop") is not loop:
        from azure.ai.projects.aio import AIProjectClient
        from azure.identity.aio import DefaultAzureCredential
        credential = DefaultAzureCredential()
        project = AIProjectClient(endpoint=endpoint(), credential=credential)
        _clients.update(loop=loop, credential=credential, project=project, openai=project.get_openai_client(timeout=TIMEOUT_SECONDS, max_retries=2))
    return _clients["openai"]


def _input(messages: list[dict]) -> list[dict]:
    """Chat history to Responses input messages: user and assistant text only."""
    return [_message(item["role"], item["content"]) for item in messages
            if item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str) and item["content"]]


async def close() -> None:
    """Close the cached clients (the CLI calls this before its event loop ends)."""
    for key in ("openai", "project", "credential"):
        client = _clients.pop(key, None)
        if client is not None:
            await client.close()
    _clients.pop("loop", None)


def _record(agent: str, version: str, started: float, status: str, response: Any = None, error: str | None = None) -> None:
    usage = getattr(response, "usage", None)
    telemetry.note_call((pinned(agent).get("model") or ""), version, getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None))
    RUNS.append({"agent": agent, "version": version, "status": status, "latency_ms": round((time.perf_counter() - started) * 1000),
                 "input_tokens": getattr(usage, "input_tokens", None), "output_tokens": getattr(usage, "output_tokens", None),
                 "error": error, "at": time.time()})


async def _respond(agent: str, items: list) -> Any:
    entry = pinned(agent)
    version = str(entry["version"])
    started = time.perf_counter()
    try:
        from openai import OpenAIError
        from azure.core.exceptions import AzureError
        expected: tuple = (OpenAIError, AzureError)
    except ImportError as error:
        raise ModelError(f"Foundry packages are missing: {error}. pip install -r backend/requirements.txt") from error
    try:
        client = await _openai_client()
        response = await client.responses.create(
            input=items, extra_body={"agent_reference": {"type": "agent_reference", "name": agent, "version": version}})
    except expected as error:
        blocked = "content blocked" in str(error).lower() or getattr(error, "code", None) == "content_filter"
        _record(agent, version, started, "error", error="ContentBlocked" if blocked else type(error).__name__)
        raise (ContentBlocked if blocked else ModelError)(f"Foundry {agent} v{version}: {type(error).__name__}: {error}") from error
    status = getattr(response, "status", "completed")
    if status in ("failed", "cancelled"):
        _record(agent, version, started, "error", response, error=str(getattr(response, "error", status)))
        raise ModelError(f"Foundry {agent} v{version}: response {status}")
    if status == "incomplete":
        _record(agent, version, started, "incomplete", response)
        raise ValueError(f"Foundry {agent} v{version}: the answer was cut off")
    _record(agent, version, started, "ok", response)
    return response


def json_text(text: str | None) -> str:
    """The JSON object in a plain-text answer: drops code fences and any words around the outermost braces."""
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if 0 <= start < end else text


def _function_calls(response: Any) -> list[Any]:
    return [item for item in getattr(response, "output", None) or [] if getattr(item, "type", None) == "function_call"]


def _as_input(item: Any) -> Any:
    return item.model_dump(exclude_none=True) if hasattr(item, "model_dump") else item


async def run_json(agent: str, content: str) -> dict[str, Any]:
    """One call to a JSON agent. Same contract as llm.ask_json: a dict, or ValueError / ModelError."""
    response = await _respond(agent, [_message("developer", JSON_REMINDER), _message("user", content)])
    return parse_json_object(json_text(getattr(response, "output_text", "")))


async def run_with_tools(agent: str, messages: list[dict], handlers: dict[str, Any], rounds: int = 3) -> str:
    """The function-call loop, run in our backend: the agent asks for a tool, our handler runs it, the result goes back
    as data. At most `rounds` model calls. Same contract as llm.ask_with_tools."""
    items: list = _input(messages)
    for _ in range(rounds):
        response = await _respond(agent, items)
        calls = _function_calls(response)
        if not calls:
            return (getattr(response, "output_text", "") or "").strip()
        items += [_as_input(item) for item in response.output]  # reasoning and the calls themselves
        telemetry.note_tools(len(calls))
        for call in calls:
            result = await call_tool(handlers, call.name, call.arguments)
            items.append({"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(result, ensure_ascii=False)})
    raise ValueError("model kept calling tools without answering")


async def run_for_tool_call(agent: str, messages: list[dict]) -> ToolProposal:
    """One turn in which the agent may propose tool calls. Nothing is run."""
    response = await _respond(agent, _input(messages))
    calls = [{"name": call.name, "arguments": call.arguments or "{}"} for call in _function_calls(response)]
    return ToolProposal(text=getattr(response, "output_text", "") or "", calls=calls)


# ----- bootstrap

def _definition(item: AgentSpec):
    from azure.ai.projects.models import FunctionTool, PromptAgentDefinition, PromptAgentDefinitionTextOptions, TextResponseFormatText
    tools = [FunctionTool(name=tool["function"]["name"], description=tool["function"].get("description"),
                          parameters=tool["function"]["parameters"], strict=False) for tool in item.tools]
    return PromptAgentDefinition(
        model=item.model(), instructions=item.instructions(), temperature=item.temperature, tools=tools or None,
        text=PromptAgentDefinitionTextOptions(format=TextResponseFormatText()) if item.json_output else None)


def bootstrap(dry_run: bool = False, force: bool = False) -> int:
    if not configured():
        print("Set AZURE_AI_PROJECT_ENDPOINT and AZURE_AI_MODEL_DEPLOYMENT_NAME first (python -m app.agents.foundry doctor).")
        return 1
    registry = load_registry()
    # Pinned versions belong to one project: a new endpoint starts from nothing.
    agents = (registry.get("agents") or {}) if registry.get("endpoint") == endpoint() else {}
    plan = []
    for item in agent_specs():
        current = agents.get(item.name) or {}
        action = "create" if force or current.get("fingerprint") != item.fingerprint() else "keep"
        plan.append((item, action, current))

    print(f"Project: {endpoint()}")
    for item, action, current in plan:
        mode = "JSON" if item.json_output else "text"
        tools = ", ".join(tool["function"]["name"] for tool in item.tools) or "none"
        temperature = "default" if item.temperature is None else item.temperature
        kept = f" (v{current.get('version')})" if action == "keep" else ""
        print(f"  {action:6} {item.name:30} model={item.model()} output={mode} temperature={temperature} tools={tools}{kept}")
        print(f"         {item.job}  [instructions: {item.source}]")
    if dry_run:
        print(f"Dry run: nothing created. {sum(action == 'create' for _, action, _ in plan)} agent version(s) would be created.")
        return 0

    from azure.ai.projects import AIProjectClient
    from azure.identity import DefaultAzureCredential
    with DefaultAzureCredential() as credential, AIProjectClient(endpoint=endpoint(), credential=credential) as project:
        for item, action, _ in plan:
            if action == "keep":
                continue
            created = project.agents.create_version(
                agent_name=item.name, definition=_definition(item), description=item.job,
                metadata={"app": "careloop", "instructions": item.source[:120], "fingerprint": item.fingerprint()})
            agents[item.name] = {"version": str(created.version), "model": item.model(), "fingerprint": item.fingerprint()}
            print(f"  created {item.name} v{created.version}")
            save_registry({"endpoint": endpoint(), "agents": agents})  # save as we go, so a failure keeps what worked
    save_registry({"endpoint": endpoint(), "agents": agents})
    print(f"Pinned versions saved to {REGISTRY_PATH}")
    return 0


# ----- doctor

def doctor() -> int:
    problems = 0

    def line(ok: bool | None, label: str, detail: str = "") -> None:
        nonlocal problems
        mark = "ok  " if ok else ("--  " if ok is None else "FAIL")
        problems += ok is False
        print(f"  [{mark}] {label}{': ' + detail if detail else ''}")

    print("Packages")
    for package, wanted in (("azure-ai-projects", "2."), ("azure-identity", ""), ("openai", ""), ("groq", "")):
        try:
            version = metadata.version(package)
            line(version.startswith(wanted), package, version + ("" if version.startswith(wanted) else f" (need {wanted}x)"))
        except metadata.PackageNotFoundError:
            line(package == "groq" and None, package, "not installed")

    print("Settings")
    chosen = (os.getenv("LLM_PROVIDER") or "groq").strip().lower()
    line(chosen in ("foundry", "groq"), "LLM_PROVIDER", chosen + ("" if chosen == "foundry" else " (agents use Groq until this is foundry)"))
    line(bool(ENDPOINT_SHAPE.match(endpoint())), "AZURE_AI_PROJECT_ENDPOINT", endpoint() or "missing")
    line(bool(deployment()), "AZURE_AI_MODEL_DEPLOYMENT_NAME", deployment() or "missing")
    line(None, "AZURE_AI_LANGUAGE_DEPLOYMENT_NAME", os.getenv("AZURE_AI_LANGUAGE_DEPLOYMENT_NAME") or f"not set (Language uses {deployment() or 'the main model'})")
    line(shutil.which("az") is not None or None, "Azure CLI (for az login)", shutil.which("az") or "not found; DefaultAzureCredential needs another sign-in")

    print("Agents (.local/foundry-agents.json)")
    registry = load_registry()
    if registry and registry.get("endpoint") and registry["endpoint"] != endpoint():
        line(False, "registry endpoint", f"{registry['endpoint']} does not match AZURE_AI_PROJECT_ENDPOINT; run bootstrap")
    agents = registry.get("agents") or {}
    for item in agent_specs():
        try:
            fingerprint = item.fingerprint()
        except OSError as error:
            line(False, item.name, f"prompt unreadable: {error}")
            continue
        entry = agents.get(item.name)
        if not entry:
            line(None, item.name, "not bootstrapped yet")
        elif entry.get("fingerprint") != fingerprint:
            line(False, item.name, f"v{entry.get('version')} is out of date (prompt, tools or model changed); run bootstrap")
        else:
            line(True, item.name, f"v{entry['version']} on {entry.get('model')}")
    print(f"{'No problems.' if not problems else f'{problems} problem(s).'} (doctor makes no cloud calls)")
    return 1 if problems else 0


# ----- demo

def _medicine_line(medication: dict) -> str:
    parts = [medication.get("name", ""), medication.get("dose", ""), medication.get("frequency", "")]
    if medication.get("times"):
        parts.append("at " + ", ".join(medication["times"]))
    if medication.get("duration"):
        parts.append("for " + medication["duration"])
    return " ".join(part for part in parts if part).strip() + "."


def _runs_since(start: int) -> str:
    runs = list(RUNS)[start:]
    if not runs:
        return "no model call (code only)"
    return "; ".join(f"{run['agent']} v{run['version']} {run['status']} {run['latency_ms']} ms, "
                     f"tokens in {run['input_tokens']} / out {run['output_tokens']}" for run in runs)


async def demo(note_path: Path, language: str, patient_name: str) -> int:
    """The whole run is one trace (careloop discharge_pipeline), with a span per agent run."""
    from opentelemetry import trace
    with telemetry.operation("discharge_pipeline"):
        trace_id = format(trace.get_current_span().get_span_context().trace_id, "032x")
        result = await _demo(note_path, language, patient_name)
    sent = "sent to Application Insights" if telemetry.setup() else "not exported (APPLICATIONINSIGHTS_CONNECTION_STRING is not set)"
    print()
    print(f"Trace {trace_id}: {sent}")
    return result


async def _demo(note_path: Path, language: str, patient_name: str) -> int:
    from app.agents import care_plan, language as language_agent, plan_rules, plan_verifier
    from app.models import PlanDraft

    os.environ["LLM_PROVIDER"] = "foundry"
    note = note_path.read_text(encoding="utf-8")
    patient = {"name": patient_name} if patient_name else {}
    print(f"Discharge note: {note_path.name}\n{note.strip()}\n")

    start = len(RUNS)
    print("1. Care Plan agent: note to draft plan (then code removes anything the note does not support)")
    drafted = await care_plan.run({"source_note": note, "patient": patient})
    print(f"   {_runs_since(start)}")
    if drafted.get("error"):
        print(f"   Stopped: {drafted['error']}")
        return 1
    print("   " + json.dumps(drafted["plan"], ensure_ascii=False, indent=2).replace("\n", "\n   "))
    print(f"   unresolved: {len(drafted['unresolved'])}")
    for issue in drafted["unresolved"]:
        print(f"   - {issue['field']} ({issue['severity']}): {issue['issue']}")

    start = len(RUNS)
    print("\n2. Plan Verifier agent: checks the draft against the note")
    verified = await plan_verifier.run({"source_note": note, "plan": drafted["plan"], "patient": patient})
    print(f"   {_runs_since(start)}")
    print(f"   verdict={verified['verdict']} deliverable={verified['deliverable']} model_checked={verified['model_checked']}")
    for issue in verified["issues"]:
        quote = f' [note: "{issue["source_text"]}"]' if issue.get("source_text") else ""
        print(f"   - {issue['field']} ({issue['severity']}): {issue['issue']}{quote}")

    start = len(RUNS)
    print("\n3. Plan rules and number check (code, no model)")
    rules = plan_rules.issues(note, PlanDraft.model_validate(drafted["plan"]), patient_name)
    print(f"   {_runs_since(start)}")
    print(f"   {len(rules)} issue(s); blocking={plan_rules.has_blocking(rules)}")
    for issue in rules:
        print(f"   - {issue.field} ({issue.severity}): {issue.issue}")

    print("\n4. Clinician review and approval (human in the loop): in the app, nothing reaches the patient before this.")
    print("   The demo goes on as if the clinician approved the plan as drafted.")

    print(f"\n5. Language agent: approved plan lines in {language} (kept only if numbers and names survive)")
    for medication in drafted["plan"].get("medications", [])[:2]:
        english = _medicine_line(medication)
        start = len(RUNS)
        adapted = await language_agent.run({"text": english, "language": language, "reading_level": "basic",
                                            "protected_terms": [medication.get("name", "")]})
        print(f"   {_runs_since(start)}")
        print(f"   English: {english}")
        print(f"   {adapted['language']}: {adapted['text']}")
        print(f"   adapted={adapted['adapted']} number_check_passed={adapted['number_check_passed']} flags={adapted['uncertainty_flags']}")
    if language != "English":
        print("   Hausa, Yoruba and Igbo are not yet validated by native speakers (Beta).")
    return 0


# ----- CLI

def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv
    load_dotenv(REPO_ROOT / ".env")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Hausa and Yoruba letters on a Windows console
    parser = argparse.ArgumentParser(prog="python -m app.agents.foundry", description="CareLoop agents on Microsoft Foundry")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="check settings and packages (no cloud call)")
    boot = commands.add_parser("bootstrap", help="create one prompt agent version per agent and pin them")
    boot.add_argument("--dry-run", action="store_true", help="show what would be created; no cloud call")
    boot.add_argument("--force", action="store_true", help="create new versions even when nothing changed")
    run = commands.add_parser("demo", help="run one discharge note through the plan flow")
    run.add_argument("--note", required=True, type=Path, help="e.g. ../data/sample_discharges/chidi-okeke.txt")
    run.add_argument("--language", default="Hausa", choices=["Hausa", "Yoruba", "Igbo", "English"])
    run.add_argument("--patient", default="", help="the patient's name, for the name check")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return doctor()
    if args.command == "bootstrap":
        return bootstrap(dry_run=args.dry_run, force=args.force)

    telemetry.setup()

    async def demo_and_close() -> int:
        try:
            return await demo(args.note, args.language, args.patient)
        finally:
            await close()
            telemetry.flush()
    return asyncio.run(demo_and_close())


if __name__ == "__main__":
    # Run the copy the agents import (app.agents.foundry), not this __main__ copy, so they share RUNS and the client.
    from app.agents import foundry as shared
    sys.exit(shared.main())
