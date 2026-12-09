"""Test settings: a fresh SQLite file per test, no scheduler, no real email, LiveKit, Groq or Foundry calls."""

import os
import re

import pytest

# Set before app.main loads .env, which never overrides variables that already exist.
os.environ.update({
    "CARELOOP_SCHEDULER": "0", "CARELOOP_DEMO": "1", "CARELOOP_DISABLE_RATE_LIMITS": "1", "EMAIL_PROVIDER": "console",
    "VOICE_SERVICE_TOKEN": "test-worker-token", "GROQ_API_KEY": "mock_key_for_testing", "APP_URL": "http://localhost:5173",
    "LIVEKIT_URL": "", "LIVEKIT_API_KEY": "", "LIVEKIT_API_SECRET": "", "LIVEKIT_SIP_TRUNK_ID": "",
    # Tests use Groq settings with the client switched off (below); Foundry tests set their own fake client.
    "LLM_PROVIDER": "groq", "AZURE_AI_PROJECT_ENDPOINT": "", "AZURE_AI_MODEL_DEPLOYMENT_NAME": "", "AZURE_AI_LANGUAGE_DEPLOYMENT_NAME": "",
    "APPLICATIONINSIGHTS_CONNECTION_STRING": "", "CARELOOP_TELEMETRY": "0",  # traces stay in memory
})


class Mailbox:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, to, subject, text):
        from app.adapters import SendResult
        self.sent.append({"to": to, "subject": subject, "text": text})
        return SendResult(ok=True, provider_id=f"<m{len(self.sent)}@test>")

    def last_code(self, to: str | None = None) -> str:
        for mail in reversed(self.sent):
            if to is None or mail["to"] == to:
                return re.search(r"\b(\d{6})\b", mail["text"]).group(1)
        raise AssertionError(f"no email to {to}")


@pytest.fixture(autouse=True)
def no_real_model_calls(monkeypatch):
    """Any model call a test does not mock fails fast instead of reaching Groq or Foundry (agents then use their
    fallbacks). Nothing in the test suite may reach the cloud."""
    from app.agents import foundry, llm

    def offline():
        raise llm.ModelError("model calls are off in tests")

    async def foundry_offline():
        raise llm.ModelError("Foundry calls are off in tests")

    monkeypatch.setattr(llm, "groq_client", offline)
    monkeypatch.setattr(foundry, "_openai_client", foundry_offline)


@pytest.fixture
def mailbox(monkeypatch):
    box = Mailbox()
    from app.adapters import email
    from app.services import escalations, identity, notifications
    for module in (email, identity, notifications, escalations):
        monkeypatch.setattr(module, "send_email", box.send)
    return box


@pytest.fixture
def client(tmp_path, monkeypatch, mailbox):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as test_client:
        yield test_client
