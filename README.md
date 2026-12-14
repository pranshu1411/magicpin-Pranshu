# Vera AI Challenge

Python 3.12+ and FastAPI. `bot.py` exposes a standalone offline composer and the Docker entry point. Versioned judge state includes contexts, deduplication, opt-outs, and conversation turns. Local runs default to memory. Set `DATABASE_URL` for shared PostgreSQL storage. Optional LLM assistance chooses merchant CTA wording under a two-second budget.

## Run and verify

```sh
python -m venv .venv
# Activate with .venv\Scripts\Activate.ps1 (PowerShell) or source .venv/bin/activate (POSIX)
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -X utf8 scripts/build_submission.py
python -m uvicorn bot:app --host 0.0.0.0 --port 8080 --workers 1 --no-access-log
curl http://localhost:8080/v1/healthz
```

The export runs the dataset generator into ignored `.generated/` and writes `submission.jsonl`. The judge API starts empty. The tests push a full warmup and use simulated event times.

## Deploy and submit

```sh
docker compose up --build -d
curl http://localhost:8080/v1/healthz
curl https://YOUR-HOST/v1/healthz
curl https://YOUR-HOST/v1/metadata
```

For Docker Compose, set `POSTGRES_PASSWORD` in `.env` to a random hex string. Compose starts PostgreSQL on its internal network and stores its data in a named volume. For Vercel, import the project as FastAPI (`app.py`) and set a managed, SSL-protected Postgres connection string as `DATABASE_URL` in the Production environment. The database role needs permission to create and update the `vera_judge_state` table. Use a separate database or `VERA_STATE_NAMESPACE` for previews. Check the public health and metadata endpoints before submitting the URL and artifacts.

Upload `bot.py`, `submission.jsonl`, and this README. For the §7.4 replay, include `conversation_handlers.py`, `vera/__init__.py`, and `vera/conversation.py`. Construct `ConversationState((merchant_id, None), plan=plan)` from `bot.make_plan` and reuse it across replies.

For optional Groq wording, set `VERA_LLM_PROVIDER=groq`, `GROQ_API_KEY`, and `VERA_LLM_MODEL`. Set `VERA_TEST_DATABASE_URL` to a disposable database to include the cross-instance PostgreSQL test in the test command.

## Tradeoffs and ambiguities

- Equal-version pushes return **409**, following the API examples. Eligibility uses judge timestamps. Call `/v1/teardown` after the test to clear the namespace's session data.
- Every canonical ID is exported. For ineligible customer pairs, the offline export uses an empty body, `cta: "none"`, and a suppression reason because the offline format specifies no skip representation. Hosted ticks omit these actions. Confirm that offline encoding with the assessor.
- Reliable event details, appointment times, consent updates and merchant-specific offer terms would improve coverage. Drafts and availability checks stay within the simulated conversation.
