# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Tests for agent.py: what the model sees, and what the tools change in the mailbox."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from agent import Dependencies, archive_unwanted, gmail_agent

_MODEL_VIEW = """
import asyncio, json
from unittest.mock import MagicMock
import dotenv
dotenv.load_dotenv = lambda *a, **k: False  # a local .env must not set the mode
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from agent import Dependencies, gmail_agent

seen = {}

def model(messages, info):
    seen["tools"] = sorted(t.name for t in info.function_tools)
    seen["instructions"] = messages[-1].instructions or ""
    args = {"processed_emails": 0, "replies_created": 0, "emails_archived": 0, "summary": ""}
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, args)])

async def main():
    deps = Dependencies(service=MagicMock(), user_email="me@example.com")
    with gmail_agent.override(model=FunctionModel(model)):
        await gmail_agent.run("Process my starred emails.", deps=deps)

asyncio.run(main())
print(json.dumps(seen))
"""


def _model_view(**settings: str) -> dict:
    """Tools and instructions the model receives; a new interpreter, because config reads once."""
    env = {k: v for k, v in os.environ.items() if k not in ("OPERATION_MODE", "REPLY_NAME")}
    env |= settings
    out = subprocess.run(
        [sys.executable, "-c", _MODEL_VIEW],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout.splitlines()[-1])


class TestModelView:
    @pytest.mark.parametrize("settings", [{}, {"OPERATION_MODE": "draft"}])
    def test_draft_mode_has_no_send_tool(self, settings):
        res = _model_view(**settings)
        assert "create_reply_draft" in res["tools"]
        assert "create_reply_draft" in res["instructions"]
        assert "send_reply" not in res["tools"]
        assert "send_reply" not in res["instructions"]
        assert "leave a gap in square brackets" in res["instructions"]

    def test_auto_mode_has_send_tool(self):
        res = _model_view(OPERATION_MODE="auto")
        assert "send_reply" in res["tools"]
        assert "send_reply" in res["instructions"]
        assert "square brackets" not in res["instructions"]

    def test_replies_are_signed_with_the_name_in_the_settings(self):
        assert "sign-off from Sofia" in _model_view()["instructions"]
        res = _model_view(REPLY_NAME="Marta")
        assert "sign-off from Marta" in res["instructions"]
        assert "Sofia" not in res["instructions"]

    def test_model_knows_the_address_of_the_owner(self):
        assert "The account owner is me@example.com." in _model_view()["instructions"]


def test_tools_use_gmail_one_at_a_time():
    running, most = 0, 0

    def slow_call(**kwargs):
        nonlocal running, most
        running += 1
        most = max(most, running)
        time.sleep(0.05)
        running -= 1
        return MagicMock()

    def model(messages, info):
        if len(messages) == 1:
            calls = [ToolCallPart("remove_star", {"message_id": i}) for i in ("a", "b", "c")]
            return ModelResponse(parts=calls)
        result = {"processed_emails": 3, "replies_created": 0, "emails_archived": 0, "summary": ""}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, result)])

    service = MagicMock()
    modify = service.users.return_value.messages.return_value.modify
    modify.side_effect = slow_call
    deps = Dependencies(service=service, user_email="me@example.com")
    with gmail_agent.override(model=FunctionModel(model)):
        gmail_agent.run_sync("Process my starred emails.", deps=deps)

    assert modify.call_count == 3
    assert most == 1


class TestArchiveUnwanted:
    def _run(self, listed):
        service = MagicMock()
        messages = service.users.return_value.messages.return_value
        messages.list.return_value.execute.return_value = listed
        out = archive_unwanted(MagicMock(deps=MagicMock(service=service)))
        return messages, out

    def test_removes_inbox_from_inbox_promotions_only(self):
        messages, out = self._run({"messages": [{"id": "a"}, {"id": "b"}]})
        messages.list.assert_called_once_with(
            userId="me", labelIds=["INBOX", "CATEGORY_PROMOTIONS"], maxResults=100
        )
        messages.batchModify.assert_called_once_with(
            userId="me", body={"ids": ["a", "b"], "removeLabelIds": ["INBOX"]}
        )
        messages.modify.assert_not_called()
        assert "Archived 2 " in out

    def test_no_promotions_makes_no_change(self):
        messages, out = self._run({})
        messages.list.assert_called_once()
        messages.batchModify.assert_not_called()
        assert "Archived 0 " in out
