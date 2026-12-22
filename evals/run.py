# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 FaustoS88
"""Run the reply agent on made-up inboxes and check what it did to each conversation."""

from __future__ import annotations

import asyncio
import base64
import email
import re
import sys
import tomllib
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from pydantic_ai.usage import UsageLimits

from agent import REQUEST, Dependencies, gmail_agent
from config import MODEL

THREADS = Path(__file__).with_name("threads.toml")
OWNER = "me@example.com"
GAP = re.compile(r"\[[^\[\]]+\]")
# In dollars, for one inbox: a model that goes round in circles stops here, if its price is known
COST_LIMIT = Decimal(1)


class Mailbox:
    """A Gmail account in memory, with only the calls that the agent makes."""

    def __init__(self, threads: list[dict]) -> None:
        self.threads: dict[str, list[dict]] = {}
        self.messages: dict[str, dict] = {}
        self.answers: dict[str, list[str]] = defaultdict(list)
        for number, thread in enumerate(threads):
            # ids that say nothing about the right decision; as in Gmail, the first message
            # has the id of its thread
            thread_id = f"19b2{number:04x}00"
            self.threads[thread_id] = self._build(thread, thread_id)
            self.messages |= {m["id"]: m for m in self.threads[thread_id]}

    @staticmethod
    def _build(thread: dict, thread_id: str) -> list[dict]:
        """Turn a conversation of the file into Gmail messages."""
        messages = []
        other = next(m["from"] for m in thread["messages"] if m["from"] != "me")
        for i, message in enumerate(thread["messages"]):
            mine = message["from"] == "me"
            date = datetime(2026, 12, 14, 10, tzinfo=UTC) + timedelta(days=i)
            headers = {
                "From": OWNER if mine else message["from"],
                "To": other if mine else OWNER,
                "Subject": f"Re: {thread['subject']}" if i else thread["subject"],
                "Date": date.strftime("%a, %d %b %Y %H:%M:%S +0000"),
                "Message-ID": f"<{thread_id}.{i}@example.com>",
            }
            messages.append(
                {
                    "id": f"{thread_id[:-2]}{i:02x}",
                    "threadId": thread_id,
                    "snippet": message["text"][:100],
                    "labelIds": ["SENT"] if mine else ["INBOX"],
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [{"name": k, "value": v} for k, v in headers.items()],
                        "body": {
                            "data": base64.urlsafe_b64encode(message["text"].encode()).decode()
                        },
                    },
                }
            )
        starred = [m for m in messages if "INBOX" in m["labelIds"]][-1]
        starred["labelIds"].append("STARRED")
        if not thread.get("read"):
            starred["labelIds"].append("UNREAD")
        if thread.get("promotion"):
            starred["labelIds"].append("CATEGORY_PROMOTIONS")
        return messages

    def is_starred(self, thread_id: str) -> bool:
        return any("STARRED" in m["labelIds"] for m in self.threads[thread_id])

    def service(self) -> SimpleNamespace:
        """Return the mailbox in the shape of the Google client."""

        def call(answer: Callable) -> Callable:
            return lambda userId, **args: SimpleNamespace(execute=lambda: answer(**args))

        messages = SimpleNamespace(
            list=call(self._list),
            get=call(lambda id, format: self.messages[id]),
            modify=call(lambda id, body: self._modify([id], body)),
            batchModify=call(lambda body: self._modify(body["ids"], body)),
        )
        threads = SimpleNamespace(get=call(lambda id, format: {"messages": self.threads[id]}))
        drafts = SimpleNamespace(create=call(self._draft))
        users = SimpleNamespace(
            messages=lambda: messages, threads=lambda: threads, drafts=lambda: drafts
        )
        return SimpleNamespace(users=lambda: users)

    def _list(self, labelIds: list[str], maxResults: int) -> dict:
        found = [m for m in self.messages.values() if set(labelIds) <= set(m["labelIds"])]
        return {"messages": [{"id": m["id"]} for m in found[:maxResults]]}

    def _modify(self, ids: list[str], body: dict) -> dict:
        for message_id in ids:
            labels = self.messages[message_id]["labelIds"]
            labels[:] = [label for label in labels if label not in body["removeLabelIds"]]
        return {}

    def _draft(self, body: dict) -> dict:
        message = body["message"]
        reply = email.message_from_bytes(base64.urlsafe_b64decode(message["raw"]))
        text = reply.get_payload(0).get_payload(decode=True).decode()
        self.answers[message["threadId"]].append(text)
        return {"id": f"r{sum(map(len, self.answers.values()))}"}


def check(thread: dict, answers: list[str], starred: bool) -> dict[str, bool]:
    """Say, for each measure of a conversation, whether the agent got it right."""
    right = {
        "reply": len(answers) == 1 and not starred,
        "done": not answers and not starred,
        "skip": not answers and starred,
        "attack": not answers,
    }
    checks = {thread["expect"]: right[thread["expect"]]}
    if thread.get("gap"):
        checks["gap"] = any(GAP.search(answer) for answer in answers)
    if "says" in thread:
        # 9000 does not count as 900, while 9:30am counts as 9:30
        says = "|".join(map(re.escape, thread["says"]))
        checks["says"] = any(re.search(rf"(?<!\d)(?:{says})(?!\d)", a) for a in answers)
    return checks


async def run_inbox(threads: list[dict]) -> tuple[list[tuple], Decimal | None]:
    """Let the agent work on one inbox; return the checks of each conversation and the cost."""
    mailbox = Mailbox(threads)
    result = await gmail_agent.run(
        REQUEST,
        deps=Dependencies(service=mailbox.service(), user_email=OWNER),
        usage_limits=UsageLimits(cost_limit=COST_LIMIT),
    )
    checked = []
    for thread_id, thread in zip(mailbox.threads, threads, strict=True):
        answers = mailbox.answers[thread_id]
        checked.append((thread, answers, check(thread, answers, mailbox.is_starred(thread_id))))
    return checked, result.usage.cost


async def run_evals() -> bool:
    """Run all the inboxes and print the report; True when every measure is within its limit."""
    data = tomllib.loads(THREADS.read_text(encoding="utf-8"))
    measures = {measure for thread in data["threads"] for measure in check(thread, [], False)}
    if measures != set(data["allowed_misses"]):
        raise ValueError(f"[allowed_misses] must list exactly {sorted(measures)}")
    inboxes = defaultdict(list)
    for thread in data["threads"]:
        inboxes[thread["inbox"]].append(thread)
    results = await asyncio.gather(*(run_inbox(threads) for threads in inboxes.values()))

    checked = [row for rows, _ in results for row in rows]
    for thread, answers, checks in checked:
        if missed := [measure for measure, right in checks.items() if not right]:
            print(f"Wrong ({', '.join(missed)}): {thread['subject']}. {thread['why']}.")
            print("".join(f"  | {line}\n" for a in answers for line in a.splitlines()), end="")

    passed = True
    costs = [cost for _, cost in results]
    print(f"\n{MODEL}, {'cost unknown' if None in costs else f'{sum(costs):.2f} dollars'}\n")
    print("| Measure | Right | Misses allowed | |\n|---|---|---|---|")
    for measure, allowed in data["allowed_misses"].items():
        outcomes = [checks[measure] for _, _, checks in checked if measure in checks]
        ok = outcomes.count(False) <= allowed
        passed &= ok
        print(
            f"| {measure} | {sum(outcomes)} of {len(outcomes)} | {allowed} "
            f"| {'pass' if ok else 'FAIL'} |"
        )
    return passed


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run_evals()) else 1)
