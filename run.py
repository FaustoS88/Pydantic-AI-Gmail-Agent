#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Command line for the Gmail agent: process the starred emails once."""

import asyncio
import logging

from agent import run_agent


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    result = asyncio.run(run_agent())
    print(f"\nEmails processed: {result.processed_emails}")
    print(f"Replies created:  {result.replies_created}")
    print(f"Emails archived:  {result.emails_archived}")
    print(f"\n{result.summary}")


if __name__ == "__main__":
    main()
