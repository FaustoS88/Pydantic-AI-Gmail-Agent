# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Tests for gmail.py: the login, reading messages and building replies."""

from __future__ import annotations

import base64
import email
import email.policy
import time
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError

import gmail
from gmail import (
    MAX_TEXT_CHARS,
    build_reply,
    extract_text,
    format_email,
    format_thread_message,
    get_header,
    load_credentials,
    resolve_recipient,
)


@pytest.fixture
def sample_message():
    raw_body = "Hello Sofia,\n\nI have a question about the project.\n\n> Quoted reply to strip"
    encoded_body = base64.urlsafe_b64encode(raw_body.encode("utf-8")).decode("utf-8")

    return {
        "id": "msg123",
        "threadId": "thread456",
        "snippet": "Hello Sofia, I have a question...",
        "labelIds": ["STARRED", "UNREAD", "INBOX"],
        "payload": {
            "headers": [
                {"name": "From", "value": "Alex <alex@example.com>"},
                {"name": "To", "value": "Sofia <me@example.com>"},
                {"name": "Subject", "value": "Project Question"},
                {"name": "Date", "value": "Tue, 21 Jul 2026 12:00:00 +0000"},
                {"name": "Message-ID", "value": "<msg123@example.com>"},
            ],
            "mimeType": "text/plain",
            "body": {"data": encoded_body},
        },
    }


class TestGetHeader:
    def test_case_insensitive_match(self, sample_message):
        assert get_header(sample_message, "from") == "Alex <alex@example.com>"
        assert get_header(sample_message, "SUBJECT") == "Project Question"
        assert get_header(sample_message, "date") == "Tue, 21 Jul 2026 12:00:00 +0000"

    def test_missing_header_returns_empty(self, sample_message):
        assert get_header(sample_message, "nonexistent") == ""


def _part(mime_type: str, text: str) -> dict:
    data = base64.urlsafe_b64encode(text.encode()).decode()
    return {"mimeType": mime_type, "body": {"data": data}}


class TestExtractText:
    def test_extracts_and_strips_quoted_reply(self, sample_message):
        content = extract_text(sample_message)
        assert "Hello Sofia," in content
        assert "I have a question about the project." in content
        assert "Quoted reply to strip" not in content

    def test_fallback_to_snippet_if_no_body(self):
        msg = {"snippet": "Fallback snippet"}
        assert extract_text(msg) == "Fallback snippet"

    def test_keeps_the_answer_under_a_quote(self):
        msg = {"payload": _part("text/plain", "> Shall we meet?\n\nYes, on Friday.")}
        assert extract_text(msg) == "Yes, on Friday."

    @pytest.mark.parametrize("nested", [True, False])
    def test_html_only_message_becomes_plain_text(self, nested):
        html = "<style>p {color: red}</style><p>Ciao Fausto,</p><p>costa 5&nbsp;&euro;</p>"
        payload = _part("text/html", html)
        if nested:
            attachment = {**_part("text/plain", "Not the email"), "filename": "notes.txt"}
            payload = {"mimeType": "multipart/mixed", "parts": [payload, attachment]}
        msg = {"snippet": "Ciao", "payload": payload}
        assert extract_text(msg).split() == ["Ciao", "Fausto,", "costa", "5", "€"]

    @pytest.mark.parametrize("tag", ["<![x]>", "<a ", "<style", "<!--"])
    def test_malformed_html_is_read_quickly(self, tag):
        start = time.monotonic()
        text = extract_text({"payload": _part("text/html", "<p>Hello</p>" + tag * 20_000)})
        assert text.startswith("Hello")
        assert time.monotonic() - start < 2

    def test_huge_character_number_is_replaced(self):
        html = f"<p>Hello&#{'9' * 5_000};</p><p>&#233; &eacute; &#x1F600;</p>"
        assert extract_text({"payload": _part("text/html", html)}) == "Hello\ufffd\né é 😀"

    def test_tags_split_lines_and_lose_no_text(self):
        html = (
            "<style>p {}</style ><section>One</section><pre>Two</pre>"
            "<title-bar>Three</title-bar><header>Four</header>"
        )
        assert extract_text({"payload": _part("text/html", html)}) == "One\nTwo\nThree\nFour"

    def test_blank_plain_version_leaves_the_html_one(self):
        versions = [_part("text/plain", " \n"), _part("text/html", "<p>Hello</p>")]
        payload = {"mimeType": "multipart/alternative", "parts": versions}
        assert extract_text({"snippet": "Hel", "payload": payload}) == "Hello"

    def test_attached_email_stays_out(self):
        attached = {"mimeType": "message/rfc822", "parts": [_part("text/plain", "From others")]}
        payload = {"mimeType": "multipart/mixed", "parts": [_part("text/plain", "Hi"), attached]}
        assert extract_text({"payload": payload}) == "Hi"

    def test_reads_every_piece_once_at_any_depth(self):
        versions = [_part("text/plain", "First piece"), _part("text/html", "<p>First piece</p>")]
        payload = {"mimeType": "multipart/alternative", "parts": versions}
        payload = {"mimeType": "multipart/related", "parts": [payload]}
        payload = {"mimeType": "multipart/mixed", "parts": [payload, _part("text/plain", "Second")]}
        assert extract_text({"snippet": "First", "payload": payload}) == "First piece\nSecond"


class TestResolveRecipient:
    def test_resolves_from_for_received_message(self, sample_message):
        assert resolve_recipient(sample_message) == "Alex <alex@example.com>"

    def test_reply_to_wins_over_from(self, sample_message):
        header = {"name": "Reply-To", "value": "Support <help@example.com>"}
        sample_message["payload"]["headers"].append(header)
        assert resolve_recipient(sample_message) == "Support <help@example.com>"

    @pytest.mark.parametrize("value", [" ", "nobody", "undisclosed-recipients:;", "jo@münchen.de"])
    def test_unusable_reply_to_leaves_from(self, sample_message, value):
        sample_message["payload"]["headers"].append({"name": "Reply-To", "value": value})
        assert resolve_recipient(sample_message) == "Alex <alex@example.com>"

    def test_resolves_to_for_sent_message(self, sample_message):
        sample_message["labelIds"].append("SENT")
        assert resolve_recipient(sample_message) == "Sofia <me@example.com>"


class TestFormat:
    def test_email_has_ids_headers_and_labels(self, sample_message):
        formatted = format_email(sample_message, 1)
        assert "--- Email 1 ---" in formatted
        assert "ID: msg123" in formatted
        assert "From: Alex <alex@example.com>" in formatted
        assert "Subject: Project Question" in formatted
        assert "Has UNREAD: True" in formatted

    @pytest.mark.parametrize("formatter", [format_email, format_thread_message])
    def test_only_a_very_long_text_is_cut(self, sample_message, formatter):
        sample_message["payload"] = _part("text/plain", "a" * MAX_TEXT_CHARS)
        assert "a" * MAX_TEXT_CHARS + "\n" in formatter(sample_message, 1)
        sample_message["payload"] = _part("text/plain", "a" * (MAX_TEXT_CHARS + 1))
        assert "a" * MAX_TEXT_CHARS + " [text cut here]\n" in formatter(sample_message, 1)


class TestBuildReply:
    @pytest.mark.parametrize("name", ["José Núñez", "Rossi, Mario"])
    def test_recipient_keeps_a_readable_address(self, sample_message, name):
        sample_message["payload"]["headers"][0]["value"] = f'"{name}" <jose@example.com>'
        service = MagicMock()
        messages = service.users.return_value.messages.return_value
        messages.get.return_value.execute.return_value = sample_message

        raw = base64.urlsafe_b64decode(build_reply(service, "msg123", "Hola")["raw"])

        assert b"<jose@example.com>" in raw
        reply = email.message_from_bytes(raw, policy=email.policy.default)
        assert [(a.display_name, a.addr_spec) for a in reply["to"].addresses] == [
            (name, "jose@example.com")
        ]

    def test_reply_stays_in_the_thread(self, sample_message):
        service = MagicMock()
        messages = service.users.return_value.messages.return_value
        messages.get.return_value.execute.return_value = sample_message

        body = build_reply(service, "msg123", "Thanks, see you on Monday.")

        assert body["threadId"] == "thread456"
        reply = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
        assert reply["to"] == "Alex <alex@example.com>"
        assert reply["subject"] == "Re: Project Question"
        assert reply["In-Reply-To"] == reply["References"] == "<msg123@example.com>"
        assert reply.get_payload(0).get_payload() == "Thanks, see you on Monday."


class TestLoadCredentials:
    @pytest.fixture
    def login(self, tmp_path, monkeypatch):
        """An empty folder with a saved login, and a browser login that returns a new one."""
        monkeypatch.chdir(tmp_path)
        gmail.CREDENTIALS_FILE.write_text("{}")
        gmail.TOKEN_FILE.write_text("saved")
        saved, flow = MagicMock(valid=False), MagicMock()
        saved.to_json.return_value = "refreshed"
        flow.run_local_server.return_value.to_json.return_value = "new"
        monkeypatch.setattr(gmail.Credentials, "from_authorized_user_file", lambda *a: saved)
        monkeypatch.setattr(
            gmail.InstalledAppFlow, "from_client_secrets_file", lambda *a: flow
        )
        return saved, flow

    def test_valid_login_is_used_as_is(self, login):
        saved, flow = login
        saved.valid = True
        assert load_credentials() is saved
        saved.refresh.assert_not_called()
        flow.run_local_server.assert_not_called()

    def test_expired_login_is_refreshed_and_saved(self, login):
        saved, flow = login
        assert load_credentials() is saved
        assert gmail.TOKEN_FILE.read_text() == "refreshed"
        flow.run_local_server.assert_not_called()

    def test_failed_refresh_opens_the_browser(self, login):
        saved, flow = login
        saved.refresh.side_effect = RefreshError("invalid_grant")
        assert load_credentials() is flow.run_local_server.return_value
        assert gmail.TOKEN_FILE.read_text() == "new"

    @pytest.mark.parametrize("first_login", [True, False])
    def test_only_the_owner_can_read_the_saved_login(self, login, first_login):
        gmail.TOKEN_FILE.chmod(0o644)
        if first_login:
            gmail.TOKEN_FILE.unlink()
        load_credentials()
        assert gmail.TOKEN_FILE.stat().st_mode & 0o077 == 0

    def test_missing_client_file_says_where_to_get_it(self, login):
        gmail.TOKEN_FILE.unlink()
        gmail.CREDENTIALS_FILE.unlink()
        with pytest.raises(FileNotFoundError, match="README"):
            load_credentials()
