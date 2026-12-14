# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 Fausto Saccoccio
"""Shared test setup: a local .env does not reach the tests."""

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False
