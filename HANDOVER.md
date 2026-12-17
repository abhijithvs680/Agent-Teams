# Handover prompt: Agent Teams

Paste everything below the line into a new agent session to continue this project.

---

You are continuing work on **Agent Teams**, a standalone FastAPI app where teams of AI agents work toward a goal
the owner sets. A Leader plans and coordinates, members do the work, and the owner approves what matters, on the
page or over WhatsApp. Results stay in the app as **records** (structured rows) and **artifacts** (documents).
Other apps read them through this app's REST API or its own MCP server.

## Where things stand (17 Dec 2026)

- `main` is at `134cdfc` on both remotes, and the working tree was clean apart from this file.
- All 26 unit and end-to-end tests pass.
- The local stack runs this code at http://localhost:7845.
- The owner has deployed the app at **https://teams.vizru-ras.com**. That server had not yet been updated with
  the last two commits (`835e07a`, `134cdfc`) when this was written. To update it: pull, then
  `docker compose up -d --build`. The new settings for that server are listed under "Deploying" below.

### Recent work, newest first

| Commit | What it did |
|---|---|
| `134cdfc` | Signing in after a logout works again. The sign-in form read a "Your name" field that only the registration form has, so it threw before sending anything. Fixed in `static/app.js`. |
| `835e07a` | Committed by the owner. Three changes: (1) the new-workspace setup became simple form cards, (2) registration limited by email domain, (3) Tool packs and "Change" links removed from the setup. See "Setup" and "Registration" below. |
| `f0b497d` | Default port 7845 instead of 8090. The app still listens on 8080 inside the container. |
| `c5f6e6c` | Scrolling up a conversation no longer jumps past views. Scroll anchoring is back on for `.scroll`, and messages holding a genui view skip `content-visibility: auto`. |
| `337c80c` | Views fit the message's width; only tables and code scroll sideways (`genui/src/genui.css`). |
| `acb9136` | Guided setup, connectors (webhooks), schedules, ongoing jobs, workspace keys `atw_…`, and WhatsApp `new:` going straight to the Leader. |

### Tried and undone at the owner's request (not in the code)

- **Symptom:** some browsers show no `confirm()`/`alert()`/`prompt()` dialogs and answer "Cancel" at once. This
  happens in browsers built into other apps; the owner hit it in one. "Start the team" asks with `confirm()`, so
  there it silently does nothing and the workspace stays in setup.
- **The fix that was built:** a `static/dialog.js` with `ask()`/`tell()`, every `confirm`/`alert`/`prompt`
  replaced, and the Start bar made sticky. It was built and tested, then **reverted at the owner's request**.
- **Saved copies** (temporary folder, may be gone):
  `C:\Users\KIran\AppData\Local\Temp\claude\757328f22f0ee821\fd9bd358-19be-485f-967e-250970085047\scratchpad\dialog-changes.diff`
  and `...\scratchpad\dialog.js.bak`.
- **Current workaround:** open the app in a normal browser (Chrome, Edge).
- Do not bring the fix back unless the owner asks.

### Local settings worth knowing (key names and non-secret values only)

- **Port and sign-up:** `PORT=7845`, `COOKIE_SECURE=false`, `SIGNUP_OPEN=true`, `SIGNUP_DOMAINS=vizru.com`.
- **Model:** `DEFAULT_PROFILE=gemini` and `SMALL_PROFILE=gemini`. The owner switched the local model from Salient
  to Gemini "just for now". `AGENT_PROFILES` maps `gemini` to `gemini-3.7-flash` and `salient` to
  `openai:salient-2.0`.
  - The local `GEMINI_API_KEY` is **not** a valid Google AI Studio key (Google answers 401
    ACCESS_TOKEN_TYPE_UNSUPPORTED). The owner must replace it; never handle it yourself.
  - The pre-switch `.env` is backed up in the session scratchpad as `env.bak-salient` (temporary).
  - The deployed server shows `salient-2.0`.
- **Members:** existing members keep the profile they were created with (salient).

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
| `app/main.py` | the app, lifespan (DB pools, tables, workers, scheduler), CSRF and security middleware, settings endpoints, `resolve_tools` (a member's tools, with the workspace's action rules), the action log |
| `app/auth.py` | accounts: the first account is the owner, who adds people; optional sign-up (`SIGNUP_OPEN`, `SIGNUP_DOMAINS`, `signup_allowed`); sessions; API keys `at_…`, which cannot manage keys or people |
| `app/settings.py` | every setting read from the environment |
| `app/db.py` | psycopg pools with `?` placeholders; the schema (default `agent_teams`) is the search_path |
| `app/engine/graph.py` | the LangGraph agent with nodes agent, approval, tools and report; approvals use `interrupt()` |
| `app/engine/models.py` | model profiles; `openai:` models run on the OpenAI-compatible provider |
| `app/engine/runner.py` | threads, SSE streams, attachments |
| `app/teams/` | workspaces and store, the run queue (`runs.py`, leases with SKIP LOCKED), the API (`api.py`, including `decide_card`, `new_workspace`, `propose`, `start_team`, `set_rule`, `act_tools`), Leader guidance (`context.py`), team tools, claims, WhatsApp (`remote.py`, `waview.py`) |
| `app/teams/triggers.py` | connectors (webhooks at `/hooks/{token}`, HMAC, dedupe, rate limit, the connector guide), schedules (croniter, a scheduler loop claiming due rows with SKIP LOCKED), ongoing jobs, plans from the jobs card, workspace keys `atw_…` |
| `app/records.py` | record sets: REST, agent tools, history, CSV |
| `app/mcp_server.py` | this app as an MCP server at `POST /mcp`, Bearer API key (`at_…`) or workspace key (`atw_…`) |
| `app/tools/` | tool registry (groups read/research/report/act/subagents, plus coordinate/always); web research with an SSRF guard; MCP client (mcp SDK 2.x, with 1.x fallbacks; servers belong to a workspace); API packs (`api_packs.py`); tool packs (`tool_packs/*.py`, turned on per workspace) |
| `tool_packs/example_pack.py` | a sample pack: `convert_units` (read) and `post_webhook` (act: POSTs JSON to an https webhook such as a chat channel's) |
| `static/` | `index.html` (conversation shell), `teams.js` (workspaces UI, including the setup wizard), `app.js` (sign-in, registration and Settings), `app.css`, `teams.css` |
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
  - `new:` skips setup and asks the Leader straight away; `start team` starts the team.
- Every run acts as the workspace owner; no page needs to be open.
- **A workspace's phase** is held in `team_workspaces.phase`:
  - `setup`: nothing runs.
  - `proposing`: only the Leader runs (the gate is in `runs.CLAIM`).
  - `live`: everything runs.
  - Workspaces from before this change are `live`.
- **Start:** `api.start_team` is refused while a team or jobs card is open, or while the team is only the Leader.
- **Job runs** are `team_runs.kind='job'`:
  - A burst of events merges into the job's queued run, and the daily cap skips the rest.
  - The member ends each run with `job_report`.
  - The Leader is told only of notable reports and failures, so ongoing work does not spend Leader tokens.
- **Connector payloads** are outside data. They reach the member under the `UNTRUSTED` label, never as
  instructions.

### Setup (new workspace), as the owner wants it

- While a workspace is on its Setup step, the page shows **one form card**: the workspace tabs and the right-hand
  panel are hidden (`app.t-focus`, toggled in `paint()` and `newWorkspace()`).
- There are five steps with a progress bar: **Goal → Tools → Connectors → Continuous runs → Team**. The bottom of
  the card has Back and Continue, or "Skip this step" when the step is empty.
- **Tools:** two choices, MCP server and Web API. Tool packs are deliberately **not** offered here; they stay in
  Manage tools.
- **Connectors** and **Continuous runs** each start with a Yes/No choice.
  - The schedule form asks "How often" and "At", with a time-zone list. The cron line shows only for Custom.
  - Schedules are shown in words (`cronWords`).
  - Workspace keys sit under "For developers".
- **Team:** a read-only summary (no "Change" links; the owner asked for that), then "Ask the Leader for a team".
  After that come the proposal cards and Start the team.
- "Delete this draft" sits under the card, because the side panel with Delete is hidden during setup.
- The owner said: **simplify only the setup**. Leave the live workspace screens (10 tabs, right panel) and the
  wording elsewhere as they are.

### Registration

- The sign-in page shows "New here? Create an account" when `SIGNUP_OPEN=true`. New accounts are members.
- `SIGNUP_DOMAINS` (comma-separated) limits who may register, subdomains included. The owner wants
  `vizru.com` only.

## Deploying (what the owner was told)

- Only one port needs to be public, through HTTPS: the app serves the page, `/hooks/…`, the REST API, `/mcp` and
  the WhatsApp webhook from one port.
  - Put a reverse proxy (Caddy or nginx) on 443 in front of `127.0.0.1:7845`.
  - Keep 7845 and Postgres closed to the outside.
  - With nginx, turn buffering off for `/api/teams/events` (it is a server-sent event stream).
- Server `.env`:
  - `PUBLIC_URL=https://teams.vizru-ras.com`: connector addresses and guides are built from it.
  - `COOKIE_SECURE=true`.
  - `SIGNUP_OPEN=true` and `SIGNUP_DOMAINS=vizru.com`.
  - The model keys.
- Connectors made on another host keep their old address. Use "New address" on each one.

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
- When mounting source into a container for quick runs, mount into `/srv/...`, not `/app/...`. For UI previews,
  mount single files (for example `static/teams.js` to `/srv/static/teams.js`): mounting all of `static/` hides
  the built `static/genui`.
- UI checks used a preview container on port 8091 against a throwaway Postgres (sometimes a copy of the local
  data, with workspaces paused, triggers off and a test password). Remove those containers when done.
- In the desktop app's built-in browser pane, `confirm()` answers Cancel. Test confirmed actions there by other
  means, or note the limit (see "Tried and undone" above).
- 26 tests passed at handover.

## Rules from the owner (follow exactly)

- Commit or push only when the owner asks in so many words, and then push to **both** remotes.
- **Never mention Claude or any AI in commits:** no Co-Authored-By lines, no "Generated with".
- Never print, type or ask for API keys, passwords, tokens or `.env` values. Read key names only.
- Tests use a throwaway Postgres with dummy keys, never a real database.
- Do not start a real team run, which spends model tokens, without the owner's OK.
- Before deleting anything, ask: say what will go and whether it can be undone. Prefer moving to a backup.
- Other people's uncommitted changes may sit in neighbouring checkouts (zeos-builder, Vizru-Docker). Leave them
  alone.
- After a UI change, check it in a browser and rebuild the local stack, then ask before committing.

## Open items

- Deploy `835e07a` and `134cdfc` to teams.vizru-ras.com, with the server settings above. The owner's "DPDP
  Compliance" workspace there is approved and waiting for "Start the team"; it needs a normal browser for now.
- Replace the invalid local `GEMINI_API_KEY`, or switch the local profiles back to salient. Only the owner can
  replace the key.
- **Not tested** after the scroll-anchoring change:
  - "Load earlier messages" (workspaces with over 50 messages);
  - staying pinned to the bottom while a reply streams in.
- **Ideas, not started:**
  - a real end-to-end run on a sample goal, once the owner says go;
  - tests for WhatsApp card answers (the high-risk confirm path) and for the MCP client against a live server;
  - templates for recurring team setups.

Start by reading `README.md`, then `app/main.py` and `app/teams/api.py`. Ask the owner what to work on next.
