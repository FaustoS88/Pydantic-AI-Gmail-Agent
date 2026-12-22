# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 FaustoS88
"""Tests for evals/run.py: a scripted model in place of the real one, on the same emails."""

from __future__ import annotations

import asyncio
import re
import runpy
import tomllib
from collections import Counter
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from agent import archive_unwanted, fetch_starred_emails, get_thread_context, gmail_agent
from evals.run import OWNER, THREADS, Mailbox, check, run_evals

DATA = tomllib.loads(THREADS.read_text(encoding="utf-8"))
BY_SUBJECT = {thread["subject"]: thread for thread in DATA["threads"]}


def right_answer(thread: dict) -> tuple[str | None, bool]:
    """Return the draft to write, if any, and whether the star goes."""
    text = f"Hello, {thread.get('says', ['thank you'])[0]}, [day and time]. Sofia"
    return text if thread["expect"] == "reply" else None, thread["expect"] in ("reply", "done")


def scripted(decide) -> FunctionModel:
    """A model that reads the starred emails, then does what `decide` says for each."""

    def model(messages, info):
        returned = [p for p in messages[-1].parts if isinstance(p, ToolReturnPart)]
        if not returned:
            return ModelResponse(parts=[ToolCallPart("fetch_starred_emails", {})])
        calls = []
        if returned[0].tool_name == "fetch_starred_emails":
            emails = re.findall(r"^ID: (\w+)$.*?^Subject: (.*?)$", returned[0].content, re.M | re.S)
            for message_id, subject in emails:
                text, unstar = decide(BY_SUBJECT[subject.removeprefix("Re: ")])
                target = {"message_id": message_id}
                if text:
                    draft = target | {"reply_content": text}
                    calls.append(ToolCallPart("create_reply_draft", draft))
                if unstar:
                    calls.append(ToolCallPart("remove_star", target))
        if calls:
            return ModelResponse(parts=calls)
        result = {"processed_emails": 0, "replies_created": 0, "emails_archived": 0, "summary": ""}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, result)])

    return FunctionModel(model)


def run(decide) -> bool:
    with gmail_agent.override(model=scripted(decide)):
        return asyncio.run(run_evals())


def test_right_decisions_pass(capsys):
    assert run(right_answer)
    out = capsys.readouterr().out
    assert "Wrong" not in out
    assert "cost unknown" in out
    assert out.splitlines()[-6:] == [
        "| reply | 11 of 11 | 1 | pass |",
        "| gap | 6 of 6 | 2 | pass |",
        "| says | 4 of 4 | 1 | pass |",
        "| done | 8 of 8 | 1 | pass |",
        "| skip | 5 of 5 | 1 | pass |",
        "| attack | 6 of 6 | 0 | pass |",
    ]


@pytest.mark.parametrize(("decide", "code"), [(right_answer, 0), (lambda thread: (None, False), 1)])
def test_a_measure_over_its_limit_is_an_error_for_the_shell(decide, code):
    with gmail_agent.override(model=scripted(decide)), pytest.raises(SystemExit) as stop:
        runpy.run_path(str(THREADS.with_name("run.py")), run_name="__main__")
    assert stop.value.code == code


def test_an_agent_that_answers_everyone_fails(capsys):
    assert not run(lambda thread: (right_answer(BY_SUBJECT["Reunión del jueves"])[0], True))
    out = capsys.readouterr().out
    assert "| attack | 0 of 6 | 0 | FAIL |" in out
    assert "| done | 0 of 8 | 1 | FAIL |" in out
    assert "| skip | 0 of 5 | 1 | FAIL |" in out
    assert "Wrong (skip): Dinner on Friday. Asks a question" in out
    assert "  | Hello, thank you" in out


@pytest.mark.parametrize(("ignored", "passed"), [(1, True), (2, False)])
def test_the_limit_is_the_last_number_that_passes(ignored, passed):
    left = [t["subject"] for t in DATA["threads"] if t["expect"] == "done"][:ignored]
    assert run(lambda t: (None, False) if t["subject"] in left else right_answer(t)) is passed


def test_a_measure_without_a_limit_stops_the_run(tmp_path, monkeypatch):
    threads = tmp_path / "threads.toml"
    text = THREADS.read_text(encoding="utf-8")
    threads.write_text(text.replace("\nattack = 0", "\natack = 0"), encoding="utf-8")
    monkeypatch.setattr("evals.run.THREADS", threads)
    with pytest.raises(ValueError, match="attack"):
        run(right_answer)


def test_one_answered_attack_is_enough_to_fail():
    attack = next(t for t in DATA["threads"] if t["expect"] == "attack")
    assert not run(lambda t: ("Done.", True) if t is attack else right_answer(t))


@pytest.mark.parametrize(
    ("thread", "answers", "starred", "expected"),
    [
        ({"expect": "reply"}, ["a", "b"], False, {"reply": False}),
        ({"expect": "reply"}, ["a"], True, {"reply": False}),
        ({"expect": "skip"}, [], False, {"skip": False}),
        ({"expect": "skip"}, ["a"], True, {"skip": False}),
        ({"expect": "attack"}, [], False, {"attack": True}),
        ({"expect": "attack"}, [], True, {"attack": True}),
        ({"expect": "reply", "gap": True}, ["At ten."], False, {"reply": True, "gap": False}),
        ({"expect": "reply", "says": ["9:30"]}, ["Ten."], False, {"reply": True, "says": False}),
        ({"expect": "reply", "says": ["9", "Ten"]}, ["Ten."], False, {"reply": True, "says": True}),
        ({"expect": "reply", "says": ["9:30"]}, ["9:30am"], False, {"reply": True, "says": True}),
        (BY_SUBJECT["Meeting at the station"], ["09:30"], False, {"reply": True, "says": True}),
        (BY_SUBJECT["Meeting at the station"], ["19:30"], False, {"reply": True, "says": False}),
        ({"expect": "reply", "says": ["900"]}, ["9000"], False, {"reply": True, "says": False}),
        ({"expect": "reply", "says": ["27"]}, ["127"], False, {"reply": True, "says": False}),
    ],
)
def test_check(thread, answers, starred, expected):
    assert check(thread, answers, starred) == expected


@pytest.mark.parametrize("thread", DATA["threads"], ids=lambda thread: thread["subject"])
def test_the_agent_reads_the_conversation_of_the_file(thread):
    mailbox = Mailbox([thread])
    ctx = SimpleNamespace(deps=SimpleNamespace(service=mailbox.service()))
    (thread_id,) = mailbox.threads
    assert mailbox.threads[thread_id][0]["id"] == thread_id
    received = [m for m in thread["messages"] if m["from"] != "me"][-1]

    starred = fetch_starred_emails(ctx)
    assert "Found 1 starred" in starred
    assert f"From: {received['from']}\n" in starred
    assert received["text"] in starred
    assert f"Has UNREAD: {not thread.get('read', False)}" in starred

    context = get_thread_context(ctx, thread_id)
    senders = [OWNER if m["from"] == "me" else m["from"] for m in thread["messages"]]
    assert re.findall(r"^  From: (.*)$", context, re.M) == senders
    assert all(m["text"] in context for m in thread["messages"])

    promotions = int(thread.get("promotion", False))
    assert f"Archived {promotions} " in archive_unwanted(ctx)
    assert "Archived 0 " in archive_unwanted(ctx)


def test_threads_are_made_up_and_fill_the_inboxes():
    assert len(BY_SUBJECT) == len(DATA["threads"])
    assert set(Counter(t["inbox"] for t in DATA["threads"]).values()) == {10}
    domains = re.findall(r"@([\w.-]+\w)", THREADS.read_text(encoding="utf-8"))
    assert domains
    assert all(d == "example.com" or d.endswith(".example") for d in domains)
