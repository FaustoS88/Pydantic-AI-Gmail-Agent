# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Gmail side of the agent: the login, reading messages and building replies."""

from __future__ import annotations

import base64
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build

logger = logging.getLogger(__name__)

# Read, label, draft and send; Google does not allow permanent deletion with this scope
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
CREDENTIALS_FILE = Path("credentials.json")
TOKEN_FILE = Path("token.json")


def load_credentials() -> Credentials:
    """Return the saved Gmail login, refreshed, or ask for a new one in the browser."""
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
        if creds.valid:
            return creds
        try:
            creds.refresh(Request())
        except RefreshError as e:
            logger.warning("The saved login cannot be refreshed, a new one is needed: %s", e)
            creds = None

    if creds is None:
        if not CREDENTIALS_FILE.exists():
            raise FileNotFoundError("credentials.json is missing: see Quick Start in the README")
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
        creds = flow.run_local_server(port=0)

    TOKEN_FILE.touch()
    TOKEN_FILE.chmod(0o600)
    TOKEN_FILE.write_text(creds.to_json())
    return creds


def connect() -> Resource:
    """Open the Gmail API with the owner's login."""
    return build("gmail", "v1", credentials=load_credentials())


def get_header(message: dict, name: str) -> str:
    """Get a header value from a Gmail message (case-insensitive)."""
    for header in message.get("payload", {}).get("headers", []):
        if header.get("name", "").lower() == name.lower():
            return header.get("value", "")
    return ""


def extract_text(message: dict) -> str:
    """Return the plain text of a message up to the first quoted line, or its snippet."""
    payload = message.get("payload", {})
    data = payload.get("body", {}).get("data")
    if not data:
        parts = payload.get("parts", [])
        nested = [sub for part in parts for sub in [part, *part.get("parts", [])]]
        data = next(
            (
                part["body"]["data"]
                for part in nested
                if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data")
            ),
            None,
        )
    if not data:
        return message.get("snippet", "")

    lines = []
    # the extra padding is ignored, and a body that comes without it still decodes
    for line in base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace").split("\n"):
        if line.strip().startswith(">"):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def format_email(message: dict, index: int) -> str:
    """Format a message for the model, with its ids, headers, labels and text."""
    labels = message.get("labelIds", [])
    return (
        f"--- Email {index} ---\n"
        f"ID: {message['id']}\n"
        f"Thread ID: {message.get('threadId', 'unknown')}\n"
        f"From: {get_header(message, 'from')}\n"
        f"To: {get_header(message, 'to')}\n"
        f"Subject: {get_header(message, 'subject')}\n"
        f"Date: {get_header(message, 'date')}\n"
        f"Labels: {', '.join(labels)}\n"
        f"Has UNREAD: {'UNREAD' in labels}\n"
        f"Snippet: {message.get('snippet', '')}\n"
        f"Full content:\n{extract_text(message)}\n"
    )


def format_thread_message(message: dict, index: int) -> str:
    """Format one message of a thread for the model, with its first 500 characters."""
    text = extract_text(message)
    return (
        f"Message {index} in thread:\n"
        f"  From: {get_header(message, 'from')}\n"
        f"  Date: {get_header(message, 'date')}\n"
        f"  Subject: {get_header(message, 'subject')}\n"
        f"  Unread: {'UNREAD' in message.get('labelIds', [])}\n"
        f"  Content: {text[:500]}{'...' if len(text) > 500 else ''}\n"
    )


def resolve_recipient(message: dict) -> str:
    """Return the address to reply to: the sender, or the recipient of a message the owner sent."""
    return get_header(message, "to" if "SENT" in message.get("labelIds", []) else "from")


def build_reply(service: Resource, message_id: str, text: str) -> dict:
    """Build a reply in the thread of a message, as a Gmail API message."""
    original = service.users().messages().get(userId="me", id=message_id, format="full").execute()
    subject = get_header(original, "subject")
    original_id = get_header(original, "message-id")
    references = get_header(original, "references")

    mime = MIMEMultipart()
    mime["to"] = resolve_recipient(original)
    mime["subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if original_id:
        mime["In-Reply-To"] = original_id
        mime["References"] = f"{references} {original_id}" if references else original_id
    mime.attach(MIMEText(text, "plain"))

    raw = base64.urlsafe_b64encode(mime.as_bytes()).decode()
    return {"raw": raw, "threadId": original["threadId"]}
