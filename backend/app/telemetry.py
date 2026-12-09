"""Traces and metrics for CareLoop's agents (build plan, Phase 3: observability).

One span per agent run (`invoke_agent <name>`), inside a parent span for the job it belongs to (a discharge note,
a patient message, an escalation brief). Attributes follow the OpenTelemetry GenAI names, so Foundry's Tracing view
can read them: agent, version, model, time, tokens, status (ok, error, rejected_by_guard) and retry count.

Never in a span or metric: patient or clinician text, names, phone numbers, email addresses or record ids. Errors
are recorded by class name only (an error message can quote the model or the patient).

Export goes to Application Insights when APPLICATIONINSIGHTS_CONNECTION_STRING is set (CARELOOP_TELEMETRY=0 turns
it off). Automatic request, HTTP and log capture is switched off: request paths hold patient ids, and logs can hold
error text. Without a connection string the OpenTelemetry API does nothing, and tests read spans from memory.

RECENT keeps the latest runs in this process for GET /api/agent-runs (with the patient id, so staff see only their
facility's patients). It is never exported.
"""

import contextvars
import os
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator

from opentelemetry import metrics, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

SERVICE_NAME = "careloop-api"
PROVIDERS = {"foundry": "azure.ai.foundry", "groq": "groq"}
AUTO_CAPTURE = ("azure_sdk", "django", "fastapi", "flask", "httpx", "httpx2", "psycopg2", "requests", "urllib", "urllib3")

_tracer = trace.get_tracer("careloop")
_meter = metrics.get_meter("careloop")
RUNS = _meter.create_counter("careloop.agent.runs", unit="{run}", description="Agent runs, by agent and status")
GUARD_REJECTIONS = _meter.create_counter("careloop.guard.rejections", unit="{rejection}", description="Agent outputs stopped by a guard")
ESCALATIONS = _meter.create_counter("careloop.escalations", unit="{escalation}", description="Escalations opened, by severity and rule")
DURATION = _meter.create_histogram("gen_ai.client.operation.duration", unit="s", description="Time for one agent run")
TOKENS = _meter.create_histogram("gen_ai.client.token.usage", unit="{token}", description="Tokens per agent run")

RECENT: deque[dict[str, Any]] = deque(maxlen=1000)
_patient: contextvars.ContextVar[str | None] = contextvars.ContextVar("careloop_patient", default=None)
_run: contextvars.ContextVar["Run | None"] = contextvars.ContextVar("careloop_run", default=None)
_state = {"configured": False}


@dataclass
class Run:
    agent: str
    provider: str
    attempt: int = 1
    model: str = ""
    version: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    status: str = "ok"
    reason: str = ""


def setup() -> bool:
    """Send traces and metrics to Application Insights, if a connection string is set. Safe to call twice."""
    if _state["configured"]:
        return True
    connection = (os.getenv("APPLICATIONINSIGHTS_CONNECTION_STRING") or "").strip()
    if not connection or os.getenv("CARELOOP_TELEMETRY", "1") == "0":
        return False
    from azure.monitor.opentelemetry import configure_azure_monitor
    from opentelemetry.sdk.resources import Resource
    configure_azure_monitor(connection_string=connection, resource=Resource.create({"service.name": SERVICE_NAME}),
                            disable_logging=True, enable_live_metrics=False, enable_performance_counters=False,
                            instrumentation_options={name: {"enabled": False} for name in AUTO_CAPTURE})
    _state["configured"] = True
    return True


def flush() -> None:
    """Send what is waiting (the CLI calls this before it exits)."""
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        if hasattr(provider, "force_flush"):
            provider.force_flush()


@contextmanager
def operation(name: str, patient_id: str | None = None) -> Iterator[None]:
    """The parent span for one job (careloop <name>). The patient id is kept for /api/agent-runs, never exported."""
    token = _patient.set(patient_id if patient_id is not None else _patient.get())
    try:
        with _tracer.start_as_current_span(f"careloop {name}", record_exception=False, set_status_on_exception=False) as span:
            span.set_attribute("careloop.operation", name)
            yield
    finally:
        _patient.reset(token)


@contextmanager
def agent_run(agent: str, provider: str, attempt: int = 1) -> Iterator[Run]:
    """One agent run: one span, its metrics and a RECENT entry. Model calls inside add their version and tokens."""
    run = Run(agent=agent, provider=PROVIDERS.get(provider, provider), attempt=attempt)
    token = _run.set(run)
    started = time.perf_counter()
    with _tracer.start_as_current_span(f"invoke_agent {agent}", kind=SpanKind.CLIENT,
                                       record_exception=False, set_status_on_exception=False) as span:
        try:
            yield run
        except Exception as error:
            run.status, run.reason = "error", type(error).__name__
            span.set_status(Status(StatusCode.ERROR, run.reason))
            raise
        finally:
            _run.reset(token)
            seconds = time.perf_counter() - started
            span.set_attributes(_attributes(run))
            _measure(run, seconds)


def note_call(model: str = "", version: str = "", input_tokens: int | None = None, output_tokens: int | None = None) -> None:
    """Called after each model call inside agent_run."""
    run = _run.get()
    if run is None:
        return
    run.model_calls += 1
    run.model = model or run.model
    run.version = str(version or run.version)
    run.input_tokens += input_tokens or 0
    run.output_tokens += output_tokens or 0


def note_tools(count: int) -> None:
    run = _run.get()
    if run is not None:
        run.tool_calls += count


def guard_rejected(agent: str, reason: str) -> None:
    """A guard stopped an agent's output. reason is one of our fixed phrases, never the text."""
    GUARD_REJECTIONS.add(1, {"gen_ai.agent.name": agent, "careloop.reason": reason})
    with _tracer.start_as_current_span(f"guard {agent}", record_exception=False) as span:
        span.set_attributes({"gen_ai.agent.name": agent, "careloop.status": "rejected_by_guard", "careloop.reason": reason})
    _remember(agent, "", "rejected_by_guard", reason, None, 0, 0)


def escalation_opened(severity: str, rule_id: str, channel: str) -> None:
    ESCALATIONS.add(1, {"careloop.severity": severity, "careloop.rule": rule_id, "careloop.channel": channel})
    span = trace.get_current_span()
    span.add_event("escalation opened", {"careloop.severity": severity, "careloop.rule": rule_id})


def recent_runs(patient_ids: set[str], patient_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Newest first: runs for these patients (one patient if patient_id is given). No text, no ids."""
    wanted = {patient_id} if patient_id else patient_ids
    rows = [{key: value for key, value in item.items() if key != "patient_id"} for item in reversed(RECENT) if item["patient_id"] in wanted]
    return rows[:max(1, min(limit, 200))]


def _attributes(run: Run) -> dict[str, Any]:
    attributes = {
        "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": run.agent, "gen_ai.provider.name": run.provider,
        "gen_ai.system": run.provider, "careloop.status": run.status, "careloop.retry_count": run.attempt - 1,
        "careloop.model_calls": run.model_calls, "careloop.tool_calls": run.tool_calls,
        "gen_ai.usage.input_tokens": run.input_tokens, "gen_ai.usage.output_tokens": run.output_tokens,
    }
    if run.model:
        attributes["gen_ai.request.model"] = run.model
    if run.version:
        attributes["gen_ai.agent.version"] = run.version
    if run.reason:
        attributes["careloop.reason"] = run.reason
    return attributes


def _measure(run: Run, seconds: float) -> None:
    labels = {"gen_ai.agent.name": run.agent, "gen_ai.provider.name": run.provider, "gen_ai.operation.name": "invoke_agent"}
    RUNS.add(1, {**labels, "careloop.status": run.status})
    DURATION.record(seconds, {**labels, **({"error.type": run.reason} if run.status == "error" else {})})
    for kind, count in (("input", run.input_tokens), ("output", run.output_tokens)):
        if count:
            TOKENS.record(count, {**labels, "gen_ai.token.type": kind})
    _remember(run.agent, run.version, run.status, run.reason, round(seconds * 1000), run.input_tokens, run.output_tokens)


def _remember(agent: str, version: str, status: str, reason: str, latency_ms: int | None, input_tokens: int, output_tokens: int) -> None:
    RECENT.append({"agent": agent, "version": version, "status": status, "reason": reason, "latency_ms": latency_ms,
                   "input_tokens": input_tokens, "output_tokens": output_tokens,
                   "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "patient_id": _patient.get()})
