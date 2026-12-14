# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Gmail side of the agent: the login, reading messages and building replies."""

from __future__ import annotations

import base64
import html
import logging
import re
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, getaddresses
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

# About 5,000 tokens per message: whole emails pass, a huge one does not fill the context
MAX_TEXT_CHARS = 20_000

# Each pattern stops at the next tag or takes the rest, so a malformed body costs no extra time
HTML_HIDDEN = re.compile(
    r"<!--.*?(?:-->|\Z)|<(script|style|title)(?=[\s/>]).*?(?:</\1(?=[\s/>])[^<>]*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)
HTML_BLOCK = re.compile(
    r"</?(?:br|p|div|table|tr|td|th|ul|ol|li|h[1-6]|hr|pre|blockquote|section|article|header|footer)"
    r"(?=[\s/>])[^<>]*>",
    re.IGNORECASE,
)
HTML_TAG = re.compile(r"</?[a-z!?][^<>]*>", re.IGNORECASE)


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


def html_to_text(source: str) -> str:
    """Return the visible text of an HTML body, with a line for each block."""
    text = re.sub(r"\s+", " ", HTML_HIDDEN.sub("", source))
    text = HTML_TAG.sub("", HTML_BLOCK.sub("\n", text))
    # html.unescape raises on a character number of thousands of digits
    text = html.unescape(re.sub(r"&#\d{9,};?", "\ufffd", text))
    lines = (line.strip() for line in text.split("\n"))
    return "\n".join(line for line in lines if line)


def part_text(part: dict) -> str:
    """Return the text of a MIME part: one version of an alternative, or all the pieces in order."""
    kind = part.get("mimeType")
    if part.get("filename") or kind == "message/rfc822":  # attachments
        return ""
    texts = [text for sub in part.get("parts", []) if (text := part_text(sub).strip())]
    if texts:
        return texts[0] if kind == "multipart/alternative" else "\n".join(texts)
    data = part.get("body", {}).get("data")
    if not data or kind not in ("text/plain", "text/html"):
        return ""
    # the extra padding is ignored, and a body that comes without it still decodes
    text = base64.urlsafe_b64decode(data + "==").decode("utf-8", errors="replace")
    return html_to_text(text) if kind == "text/html" else text


def extract_text(message: dict) -> str:
    """Return the text of a message without the quoted lines, or its snippet when it has none."""
    lines = part_text(message.get("payload", {})).splitlines()
    text = "\n".join(line for line in lines if not line.lstrip().startswith(">")).strip()
    if not text:
        return message.get("snippet", "")
    return text if len(text) <= MAX_TEXT_CHARS else text[:MAX_TEXT_CHARS] + " [text cut here]"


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
    """Format one message of a thread for the model."""
    return (
        f"Message {index} in thread:\n"
        f"  From: {get_header(message, 'from')}\n"
        f"  Date: {get_header(message, 'date')}\n"
        f"  Subject: {get_header(message, 'subject')}\n"
        f"  Unread: {'UNREAD' in message.get('labelIds', [])}\n"
        f"  Content: {extract_text(message)}\n"
    )


def resolve_recipient(message: dict) -> str:
    """Return who gets the reply: the sender, or the recipient of a message the owner sent."""
    names = ("to",) if "SENT" in message.get("labelIds", []) else ("reply-to", "from")
    for name in names:
        addresses = getaddresses([get_header(message, name)])
        # formataddr encodes an accented name and leaves the address as it is
        found = [formataddr(a) for a in addresses if "@" in a[1] and a[1].isascii()]
        if found:
            return ", ".join(found)
    return get_header(message, names[-1])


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
