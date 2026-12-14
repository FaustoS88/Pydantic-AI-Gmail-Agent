# Gmail Agent

[![Tests](https://github.com/FaustoS88/Pydantic-AI-Gmail-Agent/actions/workflows/tests.yml/badge.svg)](https://github.com/FaustoS88/Pydantic-AI-Gmail-Agent/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

A [Pydantic AI](https://ai.pydantic.dev/) agent that goes through your unread starred emails, reads each conversation and prepares the replies as Gmail drafts. You review them and send them yourself.

## What it does

For each starred email that is still unread, the agent:

1. reads the thread, and skips it if the last message is yours, or if it is spam or a promotion;
2. writes a reply when the email needs one, in the language and tone of the conversation, and saves it as a draft in the same thread, with a gap such as `[day and time]` where only you know the answer;
3. removes the star from the emails it handled, so the next run does not take them again.

At the end it archives the promotions left in the inbox, up to 100 per run, and prints a summary. Archived emails stay in All Mail.

## What it can change

| | `draft` mode (default) | `auto` mode |
|---|---|---|
| Create drafts | yes | yes |
| Remove stars, archive promotions | yes | yes |
| Send replies without a review | **no** | yes |
| Delete emails for good | **no** | **no** |

- In `draft` mode the send tool is not registered, so the model has no way to send, whatever an email says. The instructions also tell the model to treat emails as data: that is a request to the model, not a block, so keep `auto` for a mailbox whose senders you trust.
- The agent asks Google for the `gmail.modify` scope, which [does not allow permanent deletion](https://developers.google.com/workspace/gmail/api/auth/scopes).
- The text of the starred emails and of their threads goes to the model provider you choose.

## Quick Start

You need Python 3.11 or later, an [OpenRouter](https://openrouter.ai/) API key and a Google Cloud project.

1. **Clone the repository and install the dependencies**

   ```bash
   git clone https://github.com/FaustoS88/Pydantic-AI-Gmail-Agent.git
   cd Pydantic-AI-Gmail-Agent
   python -m venv venv
   source venv/bin/activate  # on Windows: venv\Scripts\activate
   pip install .
   cp -n .env.example .env   # then add your API key
   ```

   `pip install .` installs the dependencies only; the scripts run from this folder.

2. **Create the Google credentials** in the [Google Cloud Console](https://console.cloud.google.com/)

   - Enable the **Gmail API** under *APIs & Services*.
   - Configure the *OAuth consent screen* and add your address to the *Test users*.
   - Create an *OAuth client ID* of type *Desktop app*, download its JSON file and save it as `credentials.json` in this folder.

3. **Star a few unread emails in Gmail and run the agent**

   ```bash
   python run.py
   ```

   The first run opens the browser for the Google login and saves it in `token.json`. While the Google app is in *Testing*, Google [ends the login after 7 days](https://developers.google.com/identity/protocols/oauth2), and the next run opens the browser again.

## Settings

Every variable, with its default and what it does, is in [`.env.example`](.env.example): the model, the mode, the name that signs the replies and the number of starred emails per run. `GMAIL_AGENT_MODEL` takes any [Pydantic AI model string](https://ai.pydantic.dev/models/), with the API key that its provider reads.

## Key Components

- **`agent.py`**: the agent from top to bottom: dependencies, result, agent, instructions, tools and run
- **`gmail.py`**: the Google login, reading messages and building replies
- **`config.py`**: the settings, read from the environment and `.env`
- **`run.py`**: the command line
- **`tests/`**: offline tests, with no Google account and no API key

## Development

```bash
pip install ".[dev]" ruff==0.16.1
ruff check .
pytest tests/
```

The CI runs the same checks on every push and pull request, with the tests on Python 3.11 and 3.12.

## License

AGPL-3.0-or-later, see [`LICENSE`](LICENSE).

Copyright © 2025–2026 Fausto Saccoccio.
