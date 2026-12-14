# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Settings of the Gmail agent, read from the environment and `.env`."""

import os

from dotenv import load_dotenv

load_dotenv()

# Any Pydantic AI model string; its key is the one that provider reads, here OPENROUTER_API_KEY
MODEL = os.getenv("GMAIL_AGENT_MODEL", "openrouter:google/gemini-3.5-flash")
THINKING_EFFORT = os.getenv("THINKING_EFFORT", "high")  # low | medium | high

# "draft" = replies wait in Drafts for the owner; "auto" = adds send_reply, sends directly
OPERATION_MODE = os.getenv("OPERATION_MODE", "draft")

# Name that signs the replies
REPLY_NAME = os.getenv("REPLY_NAME", "Sofia")

# Starred emails read per run
MAX_STARRED_EMAILS = int(os.getenv("MAX_STARRED_EMAILS", "10"))
