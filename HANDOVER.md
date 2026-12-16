# Handover prompt: Agent Teams

Paste everything below the line into a new agent session to continue this project.

---

You are continuing work on **Agent Teams**, a standalone FastAPI app where teams of AI agents work toward a goal
the owner sets. A Leader plans and coordinates, members do the work, and the owner approves what matters, on the
page or over WhatsApp. Results stay in the app as **records** (structured rows) and **artifacts** (documents).
Other apps read them through this app's REST API or its own MCP server.

## Where things are

- Repo: `D:\RND\vizru-rnd-on-zeos-ai\agent-teams` (branch `main`).
- Remotes (push to both when asked):
  - `origin` is https://github.com/abhijithvs680/Agent-Teams.git
  - `gitlab` is git@gitlab-tunnel.vizru.com:abhijith/agent-teams.git
- Running stack: `docker compose up -d --build` in the repo. The app is at http://localhost:7845 with its own
  Postgres (service `db`). The image's working directory is `/srv`, not `/app`.
- `.env` (git-ignored) holds the real settings. Read key names only and never print values.
- `private/` (git-ignored) holds a test login for a throwaway UI instance. It is not needed.
- Background: this harness was taken out of Zeos Builder's "Zeos Teams"
  (`D:\RND\vizru-rnd-on-zeos-ai\Vizru-Docker\vizru-docker-php8.3\zeos-builder`). The two apps are now separate
  and share no code or connection. Do not change zeos-builder for Agent Teams work.

## Layout

| Path | What it holds |
|---|---|
| `app/main.py` | the app, lifespan (DB pools, tables, workers), CSRF and security middleware, settings endpoints, `resolve_tools` (a member's tools, with the workspace's action rules), the action log |
| `app/auth.py` | accounts: the first account is the owner, who adds people; sessions; API keys `at_…`, which cannot manage keys or people |
| `app/db.py` | psycopg pools with `?` placeholders; the schema (default `agent_teams`) is the search_path |
| `app/engine/graph.py` | the LangGraph agent with nodes agent, approval, tools and report; approvals use `interrupt()` |
| `app/engine/models.py` | model profiles; `openai:` models run on the OpenAI-compatible provider |
| `app/engine/runner.py` | threads, SSE streams, attachments |
| `app/teams/` | workspaces and store, the run queue (`runs.py`, leases with SKIP LOCKED), the API (`api.py`, including `decide_card`, `new_workspace`, `set_rule`, `act_tools`), Leader guidance (`context.py`), team tools, claims, WhatsApp (`remote.py`, `waview.py`) |
| `app/teams/triggers.py` | connectors (webhooks at `/hooks/{token}`, HMAC, dedupe, rate limit, the connector guide), schedules (croniter, a scheduler loop claiming due rows with SKIP LOCKED), ongoing jobs, plans from the jobs card, workspace keys `atw_…` |
| `app/records.py` | record sets: REST, agent tools, history, CSV |
| `app/mcp_server.py` | this app as an MCP server at `POST /mcp`, Bearer API key |
| `app/tools/` | tool registry (groups read/research/report/act/subagents, plus coordinate/always); web research with an SSRF guard; MCP client (mcp SDK 2.x, with 1.x fallbacks; servers belong to a workspace); API packs (`api_packs.py`: a workspace's REST endpoints as tools, set up on the page); tool packs (`tool_packs/*.py`, turned on per workspace) |
| `static/` | `index.html` (conversation shell), `teams.js` (workspaces UI), `app.js` (sign-in and Settings), `app.css`, `teams.css` |
| `genui/` | the OpenUI renderer, built by the Dockerfile into `static/genui` |
| `tests/` | `test_unit.py` and `test_e2e.py` (the whole flow with a scripted model) |

## How the product behaves (keep it this way)

- Members read, research and save records and artifacts freely. "Manual" mode also asks before saving.
- Tools that act outside the app follow per-workspace **action rules**:
  - *ask*: a card before each call; this is the default.
  - *allow*: runs without asking, still logged, with `approved_by` set to "the workspace's rule".
  - *block*: never offered to members.
  - Each tool can have its own rule; `*` is the default for the rest.
  - Rules are set on the workspace's Overview ("Outside actions") or from WhatsApp.
- **WhatsApp controls everything.** Once a phone is linked (linking starts on the page with a code), it can:
  - message the Leader and answer every card. Outside actions, high-risk ones included, need a second *confirm*.
  - run commands: `new: goal`, `workspaces`, `use 2`, `remote on|off`, `pause`/`resume`, `mode auto|manual`,
    `rules`, `allow|ask|block <n|all>`, `approvals on|off`, `status`, `waiting`, `stop`/`start`, `unlink`, `help`.
  - Note: a bare "new …" (no colon) is a message to the Leader, not a command.
- **Model:** Salient 2.0 (`openai:salient-2.0` on `OPENAI_COMPAT_BASE_URL`) is the default for everything: Leader,
  members, subagents, titles. Gemini is a fallback only when the OpenAI-compatible provider is not set up.
- Every run acts as the workspace owner; no page needs to be open.
- **A workspace's phase** is held in `team_workspaces.phase`:
  - `setup`: nothing runs.
  - `proposing`: only the Leader runs (the gate is in `runs.CLAIM`).
  - `live`: everything runs.
  - Workspaces from before this change are `live`.
- **Start:** `api.start_team` is refused while a team or jobs card is open, or while the team is only the Leader.
- **WhatsApp:** `new:` skips setup and asks the Leader straight away; `start team` starts the team.
- **Job runs** are `team_runs.kind='job'`:
  - A burst of events merges into the job's queued run, and the daily cap skips the rest.
  - The member ends each run with `job_report`.
  - The Leader is told only of notable reports and failures, so ongoing work does not spend Leader tokens.
- **Connector payloads** are outside data. They reach the member under the `UNTRUSTED` label, never as
  instructions.

## Testing

Run in the image against a throwaway Postgres. The model is scripted, so no tokens are spent:

```
docker network create at-test
docker run -d --name at-test-db --network at-test -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t postgres:16
docker build -t agent-teams:dev .
docker run --rm --network at-test -e DATABASE_URL=postgresql://t:t@at-test-db:5432/t -e GEMINI_API_KEY=dummy -e SECRET_KEY=test-secret-key-0123456789 agent-teams:dev python -m unittest tests.test_unit tests.test_e2e
docker rm -f at-test-db; docker network rm at-test
```

- On Windows Git Bash, set `MSYS_NO_PATHCONV=1` before `docker run -w`/`-v`.
- The local `.venv` cannot import psycopg (Windows Application Control), so run Python in Docker.
- When mounting source into a container for quick runs, mount into `/srv/...`, not `/app/...`.
- All 12 tests passed at handover.

## Rules from the owner (follow exactly)

- Commit or push only when the owner asks in so many words, and then push to **both** remotes.
- **Never mention Claude or any AI in commits:** no Co-Authored-By lines, no "Generated with".
- Never print, type or ask for API keys, passwords, tokens or `.env` values. Read key names only.
- Tests use a throwaway Postgres with dummy keys, never a real database.
- Do not start a real team run, which spends model tokens, without the owner's OK.
- Before deleting anything, ask: say what will go and whether it can be undone. Prefer moving to a backup.
- Other people's uncommitted changes may sit in neighbouring checkouts (zeos-builder, Vizru-Docker). Leave them
  alone.

## Open ideas, not started

- A real end-to-end run with Salient 2.0 on a sample goal (for example the DPDP compliance team), once the
  owner says go.
- Automated tests for WhatsApp card answers (high-risk confirm path) and the MCP client against a live server.
- Templates for recurring team setups (a compliance team, a research team).

Start by reading `README.md`, then `app/main.py` and `app/teams/api.py`. Ask the owner what to work on next.
