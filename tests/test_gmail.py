# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Tests for gmail.py: the login, reading messages and building replies."""

from __future__ import annotations

import base64
import email
from unittest.mock import MagicMock

import pytest
from google.auth.exceptions import RefreshError

import gmail
from gmail import (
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


class TestExtractText:
    def test_extracts_and_strips_quoted_reply(self, sample_message):
        content = extract_text(sample_message)
        assert "Hello Sofia," in content
        assert "I have a question about the project." in content
        assert "Quoted reply to strip" not in content

    def test_fallback_to_snippet_if_no_body(self):
        msg = {"snippet": "Fallback snippet"}
        assert extract_text(msg) == "Fallback snippet"


class TestResolveRecipient:
    def test_resolves_from_for_received_message(self, sample_message):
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

    def test_thread_message_is_cut_at_500_characters(self, sample_message):
        sample_message["payload"]["body"]["data"] = base64.urlsafe_b64encode(b"a" * 501).decode()
        formatted = format_thread_message(sample_message, 2)
        assert "Message 2 in thread:" in formatted
        assert f"Content: {'a' * 500}...\n" in formatted


class TestBuildReply:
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
