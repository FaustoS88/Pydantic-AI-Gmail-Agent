# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Tests for the cleanup: what can move, when it moves, and how it comes back."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from cleanup import ask_owner, cleanup_agent, run_cleanup
from inbox import PAPERS, Inbox

ME = "me@example.com"


class Stopped(Exception):
    """The process dies here, or the network does."""


class FakeGmail:
    """The messages resource of the Gmail API, over a dictionary of emails."""

    def __init__(self):
        self.emails: dict[str, dict] = {}
        self.writes: list[dict] = []
        self.reads = 0
        self.stop_before_write: int | None = None
        self.stop_after_write: int | None = None
        self.offline = False

    def add(self, sender="", *labels, to=ME, cc="", bulk=False, attachment=False, subject=""):
        subject = subject or f"Subject {len(self.emails)}"
        headers = {"From": sender, "To": to, "Subject": subject}
        headers |= {"Cc": cc} if cc else {}
        headers |= {"List-Unsubscribe": "<https://example.com>"} if bulk else {}
        email_id = f"m{len(self.emails)}"
        self.emails[email_id] = {
            "id": email_id,
            "internalDate": str(1765700000000 + 1000 * len(self.emails)),
            "labels": set(labels or ["INBOX", "UNREAD"]),
            "attachment": attachment,
            "payload": {"headers": [{"name": k, "value": v} for k, v in headers.items()]},
        }
        return email_id

    def users(self):
        return self

    def messages(self):
        return self

    def _answer(self, value):
        return MagicMock(execute=lambda num_retries=0: value)

    def list(self, labelIds, q, includeSpamTrash, pageToken, **kwargs):
        if self.offline:
            raise Stopped
        found = [
            {"id": e["id"]}
            for e in self.emails.values()
            if set(labelIds) <= e["labels"]
            and (includeSpamTrash or "TRASH" not in e["labels"])
            and (not q or e["attachment"])
        ]
        start = pageToken or 0
        more = {"nextPageToken": start + 2} if len(found) > start + 2 else {}
        return self._answer({"messages": found[start : start + 2], **more})

    def get(self, id, **kwargs):
        self.reads += 1
        return self._answer({**self.emails[id], "labelIds": sorted(self.emails[id]["labels"])})

    def batchModify(self, body, **kwargs):
        def execute(num_retries=0):
            if len(self.writes) + 1 == self.stop_before_write:
                raise Stopped
            self.writes.append(body)
            for email_id in body["ids"]:
                labels = self.emails[email_id]["labels"]
                labels |= set(body.get("addLabelIds", []))
                labels -= set(body.get("removeLabelIds", []))
            if len(self.writes) == self.stop_after_write:
                raise Stopped

        return MagicMock(execute=execute)

    def where(self, email_id):
        return self.emails[email_id]["labels"] & {"INBOX", "TRASH"}


@pytest.fixture
def gmail():
    return FakeGmail()


@pytest.fixture
def sitting(gmail, tmp_path):
    """One run of the cleanup command, with its own connections as in a new process."""
    path = tmp_path / "cleanup.db"

    def run(ask, verdict="trash"):
        prompts = []

        def model(messages, info):
            prompts.append(messages[0].parts[-1].content)
            numbers = range(1, prompts[-1].count("last 20") + 1)
            verdicts = [{"number": n, "action": verdict, "reason": "why"} for n in numbers]
            call = ToolCallPart(info.output_tools[0].name, {"response": verdicts})
            return ModelResponse(parts=[call])

        inbox = Inbox(gmail, ME, path)
        inbox.scan()
        with cleanup_agent.override(model=FunctionModel(model)):
            finished = run_cleanup(inbox, path, ask)
        return inbox, finished, prompts

    return run


def approve(proposal):
    return {sender["sender"]: sender["action"] for sender in proposal}


def test_nothing_moves_before_the_approval(gmail, sitting):
    gmail.add("Shop <news@shop.example>", bulk=True)
    _, finished, _ = sitting(lambda proposal: None)
    assert not finished
    assert gmail.writes == []


def test_approved_emails_move_and_undo_puts_them_back(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    notice = gmail.add("Orders <orders@shop.example>")
    inbox, finished, _ = sitting(approve)
    assert finished
    assert (gmail.where(news), gmail.where(notice)) == ({"TRASH"}, set())
    assert inbox.moved() == {"archive": 1, "trash": 1}

    assert inbox.undo("news@shop.example") == 1
    assert (gmail.where(news), gmail.where(notice)) == ({"INBOX"}, set())
    assert inbox.undo() == 1
    assert gmail.where(notice) == {"INBOX"}
    assert inbox.moved() == {}
    assert sitting(approve)[2] == []  # a sender put back is not proposed again


def test_undo_leaves_alone_what_the_owner_moved_later(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    inbox, _, _ = sitting(approve)
    gmail.emails[news]["labels"] = {"Receipts"}
    assert inbox.undo() == 0
    assert gmail.emails[news]["labels"] == {"Receipts"}


def test_only_bulk_mail_without_attachments_is_proposed_for_the_trash(gmail, sitting):
    gmail.add("Shop <news@shop.example>", bulk=True)
    gmail.add("Bank <mail@bank.example>", bulk=True, attachment=True)
    gmail.add("Anna <anna@example.com>")
    gmail.add("Energy <mail@energy.example>", bulk=True)
    gmail.add("Energy <mail@energy.example>")
    seen = []
    sitting(lambda proposal: seen.extend(proposal))
    assert approve(seen) == {
        "news@shop.example": "trash",
        "mail@bank.example": "archive",
        "anna@example.com": "archive",
        "mail@energy.example": "archive",
    }


def test_one_invoice_among_the_newsletters_keeps_a_sender_out_of_the_trash(gmail, sitting):
    gmail.add("Phone <mail@phone.example>", bulk=True, subject="La tua FATTURA di marzo")
    for _ in range(4):
        gmail.add("Phone <mail@phone.example>", bulk=True)
    gmail.add("Shop <news@shop.example>", bulk=True, subject="Hai ricevuto uno sconto")
    seen = []
    _, _, prompts = sitting(lambda proposal: seen.extend(proposal))
    assert approve(seen) == {"mail@phone.example": "archive", "news@shop.example": "trash"}
    assert "FATTURA" not in prompts[0]  # an old one, the model sees only the latest subjects
    assert prompts[0].count("1 about payments or contracts") == 1


@pytest.mark.parametrize(
    ("subject", "found"),
    [
        ("Invoice_2024.pdf", True),
        ("2024_invoice.pdf", True),
        ("Fattura123 del 3/4", True),
        ("Tu nómina de marzo", True),
        ("Busta paga di aprile", True),
        ("Hai ricevuto un messaggio", False),
        ("Syntax for taxis", False),
    ],
)
def test_papers_are_recognized_by_the_words_of_the_subject(subject, found):
    assert bool(PAPERS.search(subject)) == found


def test_protected_senders_stay_out_whatever_is_approved(gmail, sitting):
    gmail.add(ME, "SENT", to="Marco <Marco@example.com>, lucia@example.com")
    gmail.add(ME, "SENT", to="lucia@example.com", cc="Anna <anna@example.com>")
    wrote_to = gmail.add("Rossi, Marco [Acme] <marco@example.com>", bulk=True)
    in_copy = gmail.add("anna@example.com", bulk=True)
    starred = gmail.add("Bank <mail@bank.example>", "INBOX", "STARRED", bulk=True)
    same_sender = gmail.add("Bank <mail@bank.example>", bulk=True)
    myself = gmail.add(f"Me <{ME}>")
    news = gmail.add("Shop <news@shop.example>", bulk=True)

    def approve_everything(proposal):
        assert [sender["sender"] for sender in proposal] == ["news@shop.example"]
        everyone = ["news@shop.example", "marco@example.com", "mail@bank.example", ME]
        return dict.fromkeys(everyone, "trash")

    _, _, prompts = sitting(approve_everything)
    assert gmail.where(news) == {"TRASH"}
    assert all("INBOX" in gmail.where(i) for i in (wrote_to, in_copy, starred, same_sender, myself))
    assert "marco" not in "".join(prompts) and "bank" not in "".join(prompts)


def test_an_email_starred_or_filed_during_the_wait_stays(gmail, sitting):
    ids = [gmail.add("Shop <news@shop.example>", bulk=True) for _ in range(3)]

    def approve_later(proposal):
        gmail.emails[ids[0]]["labels"].add("STARRED")
        gmail.emails[ids[1]]["labels"] = {"Receipts"}
        return approve(proposal)

    sitting(approve_later)
    assert [gmail.where(i) for i in ids] == [{"INBOX"}, set(), {"TRASH"}]


def test_an_email_that_arrives_during_the_wait_stays(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    sitting(lambda proposal: None)
    contract = gmail.add("Shop <news@shop.example>", attachment=True)
    sitting(approve)
    assert (gmail.where(news), gmail.where(contract)) == ({"TRASH"}, {"INBOX"})


def test_keep_moves_nothing(gmail, sitting):
    gmail.add("Shop <news@shop.example>", bulk=True)
    _, finished, _ = sitting(lambda proposal: dict.fromkeys(approve(proposal), "keep"))
    assert finished
    assert gmail.writes == []


def test_next_sitting_shows_the_same_list_without_a_new_model_call(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    lists = []
    sitting(lambda proposal: lists.append(proposal))
    reads = gmail.reads
    _, finished, prompts = sitting(lambda proposal: lists.append(proposal) or approve(proposal))
    assert finished
    assert lists[0] == lists[1]
    assert prompts == []
    assert gmail.reads == reads
    assert gmail.where(news) == {"TRASH"}


def test_a_stop_in_the_middle_of_the_moves_is_finished_by_the_next_sitting(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    notice = gmail.add("Orders <orders@shop.example>")
    gmail.stop_after_write = 1  # Gmail has moved the first group, the log does not know it yet
    with pytest.raises(Stopped):
        sitting(approve)

    inbox, finished, prompts = sitting(lambda proposal: pytest.fail("already approved"))
    assert finished
    assert prompts == []
    assert (gmail.where(news), gmail.where(notice)) == ({"TRASH"}, set())
    assert inbox.moved() == {"archive": 1, "trash": 1}
    assert inbox.undo() == 2


@pytest.fixture
def stopped_after_ok(gmail, sitting):
    """Two approved emails, and no network to move them."""
    ids = [gmail.add("Shop <news@shop.example>", bulk=True) for _ in range(2)]

    def approve_and_lose_the_network(proposal):
        gmail.offline = True
        return approve(proposal)

    with pytest.raises(Stopped):
        sitting(approve_and_lose_the_network)
    gmail.offline = False
    return ids


def test_undo_cancels_the_moves_still_waiting(gmail, sitting, stopped_after_ok, tmp_path):
    Inbox(gmail, ME, tmp_path / "cleanup.db").undo()
    sitting(lambda proposal: pytest.fail("already decided"))
    assert [gmail.where(i) for i in stopped_after_ok] == [{"INBOX"}, {"INBOX"}]


def test_undo_stopped_before_a_move_finds_the_email_again(gmail, sitting, tmp_path):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    gmail.stop_after_write = 1  # in the Trash, and the log does not know it yet
    with pytest.raises(Stopped):
        sitting(approve)
    inbox = Inbox(gmail, ME, tmp_path / "cleanup.db")
    gmail.stop_before_write = 2
    with pytest.raises(Stopped):
        inbox.undo()
    gmail.stop_before_write = None
    assert inbox.undo() == 1
    assert gmail.where(news) == {"INBOX"}


def test_a_list_approved_after_another_terminal_moved_on_is_ignored(gmail, sitting, monkeypatch):
    monkeypatch.setattr("cleanup.LIST_SIZE", 1)
    first, second = (gmail.add(f"{n} <{n}@shop.example>", bulk=True) for n in "ab")
    elsewhere = iter([approve, lambda proposal: None])

    def approve_late(proposal):
        if proposal[0]["sender"] == "a@shop.example":
            sitting(lambda proposal: next(elsewhere)(proposal))
        return approve(proposal)

    assert sitting(approve_late)[1]
    assert (gmail.where(first), gmail.where(second)) == ({"TRASH"}, {"TRASH"})
    assert len(gmail.writes) == 2


def test_a_sender_the_owner_writes_to_during_the_wait_stays(gmail, sitting):
    news = gmail.add("Shop <news@shop.example>", bulk=True)
    sitting(lambda proposal: None)
    gmail.add(ME, "SENT", to="Shop <news@shop.example>")
    sitting(approve)
    assert gmail.where(news) == {"INBOX"}


def test_an_email_starred_after_a_stop_stays(gmail, sitting, stopped_after_ok):
    gmail.emails[stopped_after_ok[0]]["labels"].add("STARRED")
    sitting(lambda proposal: pytest.fail("already approved"))
    assert [gmail.where(i) for i in stopped_after_ok] == [{"INBOX"}, {"TRASH"}]


def test_the_model_answers_again_until_each_sender_has_one_verdict():
    answers = iter([[1, 1], [1], [1, 2]])

    def model(messages, info):
        verdicts = [{"number": n, "action": "keep", "reason": ""} for n in next(answers)]
        call = ToolCallPart(info.output_tools[0].name, {"response": verdicts})
        return ModelResponse(parts=[call])

    result = cleanup_agent.run_sync("two senders", deps=2, model=FunctionModel(model))
    assert [verdict.number for verdict in result.output] == [1, 2]


def test_terminal_changes_the_list_before_the_approval(monkeypatch, capsys):
    proposal = [
        {"sender": f"{n}@x.example", "name": n, "action": "trash", "reason": "why"}
        | {"emails": 1, "unread": 1, "latest": "2026-12-01", "subjects": ["Hi"]}
        | {"bulk": 1, "attachment": 0, "papers": 0}
        for n in "abc"
    ]
    answers = iter(["", "keep 9", "keep 1 3", "archive 2", "ok"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert ask_owner(proposal) == {
        "a@x.example": "keep",
        "b@x.example": "archive",
        "c@x.example": "keep",
    }
    assert capsys.readouterr().out.count("Nothing changed") == 2
    monkeypatch.setattr("builtins.input", lambda prompt: "q")
    assert ask_owner(proposal) is None
