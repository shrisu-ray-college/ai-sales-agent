"""Shared test helpers: a fresh database per test, a scripted fake model and a clock reset.

Tests run on in-memory SQLite by default. To run the same suite on Postgres (what the
deploy uses), point TEST_DATABASE_URL at a scratch database with the vector extension:

    TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/sales_test pytest -q
"""
import json
import os

import pytest

from app import clock, llm
from app.db import init_db, make_engine, reset_db

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "sqlite://")


def fresh_engine():
    """An engine on an empty database with the schema created."""
    eng = make_engine(TEST_DATABASE_URL)
    if TEST_DATABASE_URL.startswith("sqlite"):
        init_db(eng)          # in-memory: new database every time
    else:
        reset_db(eng)         # shared server: drop and recreate the tables
    return eng


@pytest.fixture(autouse=True)
def _reset_clock(monkeypatch):
    monkeypatch.setattr(clock, "_offset", clock.timedelta(0))


class FakeRouter:
    """Returns scripted chat results; slot extraction returns a fixed JSON."""

    def __init__(self, script=(), slots=None, sentiment="neutral", json_replies=None):
        self.json_replies = json_replies or {}
        self.script = list(script)
        self.slots = slots or {}
        self.sentiment = sentiment
        self.chat_calls = 0

    def chat(self, session, messages, *, purpose, conversation_id=None, tools=None, json_mode=False, tool_choice=None,
             prompt_version=None):
        if purpose == "slots":
            return llm.LLMResult(content=json.dumps({"slots": self.slots, "contradictions": [], "sentiment": self.sentiment}), model="fake")
        if purpose in self.json_replies:
            reply = self.json_replies[purpose]
            if isinstance(reply, Exception):
                raise reply
            return llm.LLMResult(content=json.dumps(reply), model="fake")
        self.chat_calls += 1
        if not self.script:
            raise llm.LLMUnavailable("script exhausted")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def say(text):
    return llm.LLMResult(content=text, model="fake")


def call(name, **args):
    return llm.LLMResult(content=None, tool_calls=[llm.ToolCall(id=f"c-{name}", name=name, arguments=args)], model="fake")
