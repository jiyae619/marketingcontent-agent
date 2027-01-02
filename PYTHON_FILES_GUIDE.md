# Python files, in plain language

You only ever start one yourself: `python3 server.py`. It uses the rest.

## The app

| File | What it does |
|---|---|
| `server.py` | Starts the app and sends each request to the right file in `routes/`. Runs on your computer only. |
| `routes/generate.py` | Writes posts, from the event form or free text. |
| `routes/judging.py` | Scores posts and runs the writer/judge steps. |
| `routes/reviews.py` | Saves your reviews and shows what was learned. |
| `routes/voice.py` | Learns your writing voice from approved posts. |
| `routes/prompts.py` | Reads each platform's writing instructions from `docs/`. |
| `routes/accounts.py`, `routes/publishing.py` | Connect LinkedIn and Instagram, and send approved posts. |
| `brief_fields.py` | Checks what you typed in the event form. |
| `scripts/schema_gen.py` | Writes event-form posts. The model does the wording; code adds the facts. Builds on `scripts/prototype_schema_gen.py`. |
| `agreement.py` | Runs the back-and-forth between writer and judge. |
| `judge.py` | Asks the judge what is wrong with a draft, and checks its answers. |
| `learning.py` | Turns your reviews into suggested changes, and tests them. |
| `generators.py` | Lists the models that can write. |
| `providers.py` | Talks to the models, and refuses paid ones when `LOCAL_ONLY=true`. |
| `feedback_db/` | Saves posts, checks, reviews and learned changes, one file per topic. `core.py` holds the tables. |
| `oauth_providers.py`, `oauth_crypto.py` | Connect social accounts and protect their tokens. |

## Tools you can run

| Command | When to use it |
|---|---|
| `python3 scripts/preflight.py` | Before generating: shows which models will really run. |
| `python3 scripts/judge_bench.py --help` | To see how many mistakes the judge catches. |
| `python3 scripts/voice_gate.py --help` | To see whether your learned voice helps. |
| `python3 -m feedback_db stats` | To see totals for each platform. |
| `python3 scripts/scores.py` | To look at saved scores. |
| `python3 tools/bughunt/bughunt.py` | To run every automatic check, as GitHub does. |

## Tests

Each `scripts/test_*.py` tests one area and needs no model. Quality rules for each
platform live in `testing/core/evaluators.py`; see [`TESTING_GUIDE.md`](TESTING_GUIDE.md).
