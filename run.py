#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Command line for the Gmail agent: reply to the starred emails, or clean up the inbox."""

import argparse
import asyncio
import logging
from pathlib import Path

from agent import run_agent
from cleanup import run_cleanup
from gmail import connect
from inbox import Inbox

CLEANUP_FILE = Path("cleanup.db")


def reply() -> None:
    result = asyncio.run(run_agent())
    print(f"\nEmails processed: {result.processed_emails}")
    print(f"Replies created:  {result.replies_created}")
    print(f"Emails archived:  {result.emails_archived}")
    print(f"\n{result.summary}")


def open_inbox() -> Inbox:
    service = connect()
    owner = service.users().getProfile(userId="me").execute()["emailAddress"]
    return Inbox(service, owner, CLEANUP_FILE)


def cleanup() -> None:
    inbox = open_inbox()
    inbox.scan()
    finished = run_cleanup(inbox, CLEANUP_FILE)
    moved = inbox.moved()
    print(f"\nArchived: {moved.get('archive', 0)}, in the Trash: {moved.get('trash', 0)}.")
    print(
        "No sender left to decide."
        if finished
        else f"Senders left: {len(inbox.candidates())}. Run the command again to go on from here."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("reply", help="prepare replies to the starred emails (default)")
    commands.add_parser("cleanup", help="decide, sender by sender, what leaves the inbox")
    undo = commands.add_parser("undo", help="put the emails moved by the cleanup back in the inbox")
    undo.add_argument("sender", nargs="?", help="only the emails of this address")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    if args.command == "cleanup":
        cleanup()
    elif args.command == "undo":
        print(f"Emails put back in the inbox: {open_inbox().undo(args.sender)}")
    else:
        reply()


if __name__ == "__main__":
    main()
