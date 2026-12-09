# backend/tests/test_telemetry.py
# Phase 3: one span per agent run inside one trace per job, metrics for runs, guards and escalations, and never any
# patient text, name or id in what is exported. Spans and metrics are read from memory: nothing reaches Azure.
import asyncio
import copy
import json

import pytest
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import telemetry
from app.agents import care_plan, llm, tomi_chat
from app.db import store
from app.services import chat
from tests.test_care_plan import EXPECTED, note
from tests.test_chat import tola
from tests.test_foundry import fake, reply  # noqa: F401  (fake is a fixture)

EXPORTER = InMemorySpanExporter()
READER = InMemoryMetricReader()
PRIVATE = ("Tola", "Adeyemi", "p-tola", "kestrelmail", "amlodipine", "Amlodipine", "dizz")


@pytest.fixture(scope="module", autouse=True)
def in_memory_telemetry():
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(MeterProvider(metric_readers=[READER]))


@pytest.fixture(autouse=True)
def fresh():
    EXPORTER.clear()
    telemetry.RECENT.clear()


def exported() -> str:
    """Everything a span carries out of the process: names, attributes and events."""
    return json.dumps([{"name": span.name, "attributes": dict(span.attributes or {}),
                        "events": [{"name": event.name, "attributes": dict(event.attributes or {})} for event in span.events]}
                       for span in EXPORTER.get_finished_spans()])


def metric_points(name: str) -> list:
    points = []
    for resource in READER.get_metrics_data().resource_metrics:
        for scope in resource.scope_metrics:
            points += [point for metric in scope.metrics if metric.name == name for point in metric.data.data_points]
    return points


@pytest.mark.asyncio
async def test_foundry_agent_run_is_one_span_with_genai_attributes(fake):
    fake.replies = [reply('{"brief": "ok"}', tokens=(120, 30))]

    with telemetry.operation("escalation_brief", "p-tola"):
        await llm.ask_json("careloop-escalation", "", "Tola Adeyemi wrote: I feel dizzy")

    spans = {span.name: span for span in EXPORTER.get_finished_spans()}
    run, parent = spans["invoke_agent careloop-escalation"], spans["careloop escalation_brief"]
    assert run.parent.span_id == parent.context.span_id and run.context.trace_id == parent.context.trace_id
    assert run.kind == trace.SpanKind.CLIENT
    assert {key: run.attributes[key] for key in ("gen_ai.operation.name", "gen_ai.agent.name", "gen_ai.agent.version", "gen_ai.provider.name",
                                                 "gen_ai.request.model", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
                                                 "careloop.status", "careloop.retry_count")} == {
        "gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": "careloop-escalation", "gen_ai.agent.version": "3",
        "gen_ai.provider.name": "azure.ai.foundry", "gen_ai.request.model": "gpt-oss-120b", "gen_ai.usage.input_tokens": 120,
        "gen_ai.usage.output_tokens": 30, "careloop.status": "ok", "careloop.retry_count": 0}
    assert not any(word in exported() for word in PRIVATE)


@pytest.mark.asyncio
async def test_failed_run_records_the_error_class_only(fake):
    fake.replies = [reply("", status="failed")]

    with pytest.raises(llm.ModelError):
        await llm.ask_json("careloop-escalation", "", "Tola Adeyemi wrote: I feel dizzy")

    span = next(span for span in EXPORTER.get_finished_spans() if span.name == "invoke_agent careloop-escalation")
    assert span.status.status_code == trace.StatusCode.ERROR and span.attributes["careloop.reason"] == "ModelError"
    assert not span.events  # no exception message (it could quote the model)
    assert not any(word in exported() for word in PRIVATE)


@pytest.mark.asyncio
async def test_care_plan_retry_shows_as_a_second_attempt(fake):
    fake.replies = [reply("not json"), reply(json.dumps(copy.deepcopy(EXPECTED["tola-adeyemi.txt"]["plan"])))]

    with telemetry.operation("discharge_pipeline", "p-tola"):
        await care_plan.run({"source_note": note("tola-adeyemi.txt"), "patient": {"name": "Tola Adeyemi"}})

    runs = [span for span in EXPORTER.get_finished_spans() if span.name == "invoke_agent careloop-care-plan"]
    assert [(span.attributes["careloop.status"], span.attributes["careloop.retry_count"]) for span in runs] == [("error", 0), ("ok", 1)]
    assert runs[0].attributes["careloop.reason"] == "ValueError"
    assert len({span.context.trace_id for span in EXPORTER.get_finished_spans()}) == 1  # one trace for the whole note


def test_guard_rejection_is_a_span_a_metric_and_a_run_for_the_care_team(client, mailbox, monkeypatch):
    tola(client, mailbox)

    async def fake_run(payload, handlers):
        return "Take 15 tablets of amlodipine tonight."
    monkeypatch.setattr(tomi_chat, "run", fake_run)

    asyncio.run(chat.handle(store().get("patients", "p-tola"), {"original_text": "What does my plan say for tonight?"}))

    guard = next(span for span in EXPORTER.get_finished_spans() if span.name == "guard careloop-tomi-chat")
    assert dict(guard.attributes) == {"gen_ai.agent.name": "careloop-tomi-chat", "careloop.status": "rejected_by_guard",
                                      "careloop.reason": "number not on the plan"}
    assert guard.parent is not None  # inside the patient_message trace
    assert any(point.attributes.get("careloop.reason") == "number not on the plan" for point in metric_points("careloop.guard.rejections"))
    assert telemetry.RECENT[-1]["status"] == "rejected_by_guard" and telemetry.RECENT[-1]["patient_id"] == "p-tola"
    assert not any(word in exported() for word in PRIVATE)


def test_red_flag_escalation_is_counted_without_patient_details(client, mailbox):
    tola(client, mailbox)

    asyncio.run(chat.handle(store().get("patients", "p-tola"), {"original_text": "I have chest pain and I feel dizzy"}))

    points = metric_points("careloop.escalations")
    assert any(point.attributes.get("careloop.severity") == "red" for point in points)
    assert not any(word in json.dumps([dict(point.attributes) for point in points]) for word in PRIVATE)
    assert not any(word in exported() for word in PRIVATE)


def test_agent_runs_endpoint_shows_the_facilitys_runs_without_text(client, mailbox):
    from tests.test_api import staff_sign_in
    telemetry.RECENT.extend([
        {"agent": "careloop-tomi-chat", "version": "2", "status": "ok", "reason": "", "latency_ms": 800, "at": "2026-12-09T10:00:00+00:00", "patient_id": "p-tola"},
        {"agent": "careloop-care-plan", "version": "2", "status": "error", "reason": "ModelError", "latency_ms": 45000, "at": "2026-12-09T10:01:00+00:00", "patient_id": "p-elsewhere"},
    ])
    staff_sign_in(client, mailbox)

    runs = client.get("/api/agent-runs?patient_id=p-tola").json()["runs"]
    assert runs == [{"agent": "careloop-tomi-chat", "version": "2", "status": "ok", "reason": "", "latency_ms": 800, "at": "2026-12-09T10:00:00+00:00"}]
    assert [run["agent"] for run in client.get("/api/agent-runs").json()["runs"]] == ["careloop-tomi-chat"]  # not another facility's
    assert client.get("/api/agent-runs?patient_id=p-elsewhere").status_code == 404


def test_agent_runs_endpoint_is_for_staff_only(client, mailbox):
    tola(client, mailbox)
    assert client.get("/api/agent-runs?patient_id=p-tola").status_code == 401


def test_without_a_connection_string_nothing_is_set_up(monkeypatch):
    monkeypatch.setenv("APPLICATIONINSIGHTS_CONNECTION_STRING", "")
    monkeypatch.setitem(telemetry._state, "configured", False)
    assert telemetry.setup() is False
