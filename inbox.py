# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""The inbox as the cleanup sees it: senders, protections and a log that can undo every move."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator
from pathlib import Path

from googleapiclient.discovery import Resource
from googleapiclient.errors import HttpError

from gmail import get_header

logger = logging.getLogger(__name__)

# Google lets one user read about 300 emails a minute: a refused call waits and tries again
RETRIES = 7
# Most emails that batchModify takes in one call
MOVE_CHUNK = 1000

# The parsers of email.utils read an odd header in different ways from one Python to the next,
# and a missed address would lose its protection
ADDRESS = re.compile(r'[^\s<>()\[\],;:"]+@[^\s<>()\[\],;:"]+')

# Invoices, payments and contracts, also in Invoice_2024: one subject rules out the trash
PAPERS = re.compile(
    r"(?<![^\W\d_])(?:invoices?|receipts?|bills?|billing|payslips?|payroll|tax(?:es)?|contracts?"
    r"|statements?|payments?|refunds?|fattur[ae]|fatturazione|ricevut[ae]|scontrin[oi]|bollett[ae]"
    r"|contratt[oi]|contrattual[ei]|bust[ae] paga|cedolin[oi]|estratt[oi] conto|rendicont[oi]"
    r"|pagament[oi]|bonific[oi]|addebit[oi]|rimbors[oi]|polizz[ae]|impost[ae]|f24"
    r"|facturas?|facturaci[oó]n|recibos?|contratos?|n[oó]minas?|extractos?|pagos?|transferencias?"
    r"|adeudos?|reembolsos?|p[oó]lizas?|impuestos?)(?![^\W\d_])",
    re.IGNORECASE,
)

MOVES = {
    "archive": {"removeLabelIds": ["INBOX"]},
    "trash": {"addLabelIds": ["TRASH"], "removeLabelIds": ["INBOX"]},
}
UNDO = {
    "archive": {"addLabelIds": ["INBOX"]},
    "trash": {"addLabelIds": ["INBOX"], "removeLabelIds": ["TRASH"]},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail (
    id TEXT PRIMARY KEY, sender TEXT, name TEXT, subject TEXT, date INTEGER, bulk INTEGER,
    unread INTEGER, starred INTEGER DEFAULT 0, attachment INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sent (id TEXT, recipient TEXT);
CREATE TABLE IF NOT EXISTS decisions (sender TEXT PRIMARY KEY, action TEXT);
CREATE TABLE IF NOT EXISTS moves (id TEXT PRIMARY KEY, sender TEXT, action TEXT, state TEXT);
"""

# Left out: senders the owner wrote to, senders with a starred email, senders already decided
CANDIDATES = """
SELECT sender, max(name) AS name, count(*) AS emails, sum(unread) AS unread,
       min(bulk) AS bulk, max(attachment) AS attachment, date(max(date), 'unixepoch') AS latest
FROM mail
WHERE sender != ''
  AND sender NOT IN (SELECT recipient FROM sent)
  AND sender NOT IN (SELECT sender FROM mail WHERE starred)
  AND sender NOT IN (SELECT sender FROM decisions)
GROUP BY sender ORDER BY emails DESC, sender
"""


def printable(text: str) -> str:
    """Drop control characters, which a sender could use against the terminal or the prompt."""
    return "".join(c for c in text if c.isprintable())


class Inbox:
    """Reads the inbox into a local database, and moves emails only through its log."""

    def __init__(self, service: Resource, owner: str, path: Path) -> None:
        self.messages = service.users().messages()
        self.owner = owner.lower()
        path.touch(mode=0o600)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def list_ids(self, label: str, query: str = "") -> set[str]:
        """Return the ids of all the emails with a label."""
        ids, token = set(), None
        while True:
            page = self.messages.list(
                userId="me",
                labelIds=[label],
                q=query,
                maxResults=500,
                pageToken=token,
                includeSpamTrash=label == "TRASH",
            ).execute(num_retries=RETRIES)
            ids.update(m["id"] for m in page.get("messages", []))
            token = page.get("nextPageToken")
            if not token:
                return ids

    def _read(self, ids: Iterable[str], headers: list[str]) -> Iterator[dict]:
        """Yield each email with its labels and these headers, never its text."""
        for done, message_id in enumerate(sorted(ids), 1):
            request = self.messages.get(
                userId="me", id=message_id, format="metadata", metadataHeaders=headers
            )
            try:
                yield request.execute(num_retries=RETRIES)
            except HttpError as e:
                if e.status_code != 404:  # 404: deleted since the list was read
                    raise
            if done % 500 == 0:
                logger.info("%d emails read", done)

    def scan(self) -> None:
        """Bring the local copy up to date; after a stop, it reads only what is missing."""
        inbox, sent = self.list_ids("INBOX"), self.list_ids("SENT")
        known = {row["id"] for row in self.db.execute("SELECT id FROM mail")}
        known_sent = {row["id"] for row in self.db.execute("SELECT id FROM sent")}
        new, new_sent = inbox - known, sent - known_sent
        logger.info("Emails to read: %d received, %d sent", len(new), len(new_sent))

        with self.db:
            self.db.executemany("DELETE FROM mail WHERE id = ?", [(i,) for i in known - inbox])
        for message in self._read(new_sent, ["To", "Cc", "Bcc"]):
            values = " ".join(get_header(message, name) for name in ("to", "cc", "bcc"))
            # an empty recipient marks the email as read
            recipients = set(ADDRESS.findall(values.lower())) or {""}
            with self.db:
                self.db.executemany(
                    "INSERT INTO sent VALUES (?, ?)", [(message["id"], r) for r in recipients]
                )
        for message in self._read(new, ["From", "Subject", "List-Unsubscribe"]):
            origin = printable(get_header(message, "from"))
            address = (ADDRESS.findall(origin.lower()) or [""])[-1]
            row = (
                message["id"],
                address,
                origin.split("<")[0].strip(' "'),
                printable(get_header(message, "subject")),
                int(message["internalDate"]) // 1000,
                bool(get_header(message, "list-unsubscribe")),
                "UNREAD" in message.get("labelIds", []),
            )
            with self.db:
                self.db.execute(
                    "INSERT INTO mail (id, sender, name, subject, date, bulk, unread) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    row,
                )

        starred, attachment = self.list_ids("STARRED"), self.list_ids("INBOX", "has:attachment")
        with self.db:
            self.db.execute("DELETE FROM sent WHERE id = 'owner'")
            self.db.execute("INSERT INTO sent VALUES ('owner', ?)", (self.owner,))
            self.db.executemany(
                "UPDATE mail SET starred = ?, attachment = ? WHERE id = ?",
                [(i in starred, i in attachment, i) for i in inbox],
            )

    def candidates(self, limit: int = -1) -> list[dict]:
        """Return the senders still to decide, the ones with more emails first."""
        senders = [dict(row) for row in self.db.execute(CANDIDATES + "LIMIT ?", (limit,))]
        for sender in senders:
            subjects = self.db.execute(
                "SELECT subject FROM mail WHERE sender = ? GROUP BY subject "
                "ORDER BY max(date) DESC LIMIT 3",
                (sender["sender"],),
            )
            sender["subjects"] = [row["subject"] for row in subjects]
            mails = self.db.execute(
                "SELECT id, subject FROM mail WHERE sender = ?", (sender["sender"],)
            ).fetchall()
            sender["ids"] = [row["id"] for row in mails]
            sender["papers"] = sum(bool(PAPERS.search(row["subject"])) for row in mails)
        return senders

    def decide(self, proposal: list[dict], decisions: dict[str, str]) -> None:
        """Log the approved actions, and only the emails that the list counted."""
        open_senders = {row["sender"] for row in self.db.execute(CANDIDATES)}
        with self.db:
            for sender in proposal:
                address = sender["sender"]
                # no action: another terminal has moved on to the next list
                action = decisions.get(address)
                if action is None or address not in open_senders:
                    continue
                self.db.execute("INSERT INTO decisions VALUES (?, ?)", (address, action))
                if action in MOVES:
                    self.db.executemany(
                        "INSERT OR REPLACE INTO moves VALUES (?, ?, ?, 'planned')",
                        [(email_id, address, action) for email_id in sender["ids"]],
                    )

    def _modify(self, ids: list[str], labels: dict, state: str) -> None:
        """Change the labels and log it; a chunk that a stop left without its log runs again."""
        for start in range(0, len(ids), MOVE_CHUNK):
            chunk = ids[start : start + MOVE_CHUNK]
            self.messages.batchModify(userId="me", body={"ids": chunk, **labels}).execute(
                num_retries=RETRIES
            )
            self._log(chunk, state)

    def _log(self, ids: Iterable[str], state: str) -> None:
        with self.db:
            rows = [(state, email_id) for email_id in ids]
            self.db.executemany("UPDATE moves SET state = ? WHERE id = ?", rows)

    def carry_out(self) -> None:
        """Move the planned emails, as the mailbox is now: without a star and in the inbox."""
        planned = self.db.execute("SELECT id, action FROM moves WHERE state = 'planned'").fetchall()
        if not planned:
            return
        inbox, starred, trash = (self.list_ids(label) for label in ("INBOX", "STARRED", "TRASH"))
        for action, labels in MOVES.items():
            ids = {row["id"] for row in planned if row["action"] == action}
            # out of the inbox: moved before a stop hid it from the log, or filed by the owner
            before = ids & trash if action == "trash" else ids - inbox - trash
            self._log(before, "done")
            self._log(ids - inbox - before, "skipped")
            self._log(ids & inbox & starred, "skipped")
            self._modify(sorted(ids & inbox - starred), labels, "done")

    def moved(self) -> dict[str, int]:
        """Count the emails moved so far, by action."""
        return dict(
            self.db.execute(
                "SELECT action, count(*) FROM moves WHERE state = 'done' GROUP BY action"
            ).fetchall()
        )

    def undo(self, sender: str | None = None) -> int:
        """Put the moved emails back in the inbox, all or of one sender, and cancel the planned."""
        rows = self.db.execute(
            "SELECT id, action, state FROM moves "
            "WHERE state IN ('planned', 'done') AND ? IN (sender, '')",
            ((sender or "").lower(),),
        ).fetchall()
        planned = {row["id"] for row in rows if row["state"] == "planned"}
        trash = self.list_ids("TRASH")
        restored = 0
        for action, labels in UNDO.items():
            ids = {row["id"] for row in rows if row["action"] == action}
            # an email no longer in the Trash was deleted for good, or taken out by the owner
            found = ids & trash if action == "trash" else ids - trash
            self._modify(sorted(found), labels, "undone")
            restored += len(found)
            self._log((ids & planned) - found, "skipped")
        return restored
