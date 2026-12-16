# Agent Teams

Teams of AI agents that work toward a goal you set, with a Leader that plans and coordinates, members that do the
work, and you approving what matters. What they produce stays in the app as **records** (structured rows) and
**artifacts** (documents), which other apps read through this app's REST API or its MCP server.

Example: a compliance team whose Leader agrees the scope with you, staffs a team (a policy analyst, a data-flow
mapper, a consent auditor), keeps a `findings` record set up to date, and a dashboard reads those findings over MCP.

## How it works

- **Workspace**: one goal, its approved context (goal, scope, audience, requirements, constraints, approach,
  success), a board of tasks, a team, record sets and artifacts.
- **Leader**: your point of contact. It proposes the context, the team, record sets and changes as cards you
  approve, creates and assigns tasks, and replies to you. It can be reached on WhatsApp too.
- **Members**: each has a role, a model profile and tool groups. They pick up tasks, talk to each other, save
  records and artifacts, and report back. They can start short-lived helper subagents.
- **Tool groups** decide what needs you:

  | group        | what                                         | asks you?                                 |
  |--------------|----------------------------------------------|-------------------------------------------|
  | read         | the board, records, artifacts; read-only MCP | no                                        |
  | research     | web search, page reading (untrusted text)    | no                                        |
  | report       | save records and artifacts                   | only in "manual" workspaces               |
  | act          | anything outside this app (MCP, APIs, packs) | your rule per workspace: ask, allow, block |
  | coordinate   | the Leader's planning tools                  | its proposals become cards                |

- **Outside actions**: each workspace has rules for the tools that act outside the app: *ask* (a card before
  each call, the default), *allow* (runs without asking) or *block* (members never get it), with a default for
  the rest. Set them on the workspace's Overview or from WhatsApp.
- **Actions**: every call of an `act` tool is logged on the workspace's Actions tab with its input, result and
  who approved it.
- **Stop**: a workspace can be paused, which stops every run at once until you start it again.
- **Ongoing jobs**: work that does not finish, such as monitoring, research kept current or reacting to events.
  One member holds each job. Connectors and schedules wake only that member; you send no message. A job has a
  daily run cap and keeps the member's notes from run to run. The Leader hears of a job only when a run reports
  something notable or fails.

## Setting up a workspace

Nothing runs until you press **Start the team**. A new workspace opens on its Setup tab:

1. **Goal**: a piece of work to finish, or something to keep doing.
2. **Tools**: MCP servers, APIs and tool packs the team reaches out to. This step can be skipped.
3. **Connectors**: do other systems call this workspace? If they do, each connector gets a secret address
   (`POST /hooks/ath_…`). It can be signed with HMAC-SHA256, sent as `X-Signature-256: sha256=<hex>`.
   - The page shows what the other system must set up, with curl, JavaScript and Python to copy, and a test
     event.
   - The last event received is kept as a sample, so the Leader can see its shape.
   - Repeats with the same `Idempotency-Key` are ignored.
   - Each connector takes up to 60 events a minute, 64 KB each.
4. **Continuous runs**: schedules as cron lines in a time zone, at most every 5 minutes. The page previews the
   next three times.
5. **Team**: the Leader proposes the team, then the ongoing jobs and the first run. Both come as cards you edit
   and approve. The first run may only check that the tools and connectors work, if that fits the goal. Then
   Start.

After the start, the **Jobs** tab lists the jobs, connectors, schedules, workspace keys and the latest events.
Events that arrive before the start, while the workspace is stopped, or while a job is paused are kept and not
run. Test events are never run.

## Run it

```powershell
copy .env.example .env   # then set OPENAI_COMPAT_BASE_URL/_API_KEY (Salient 2.0) and SECRET_KEY
docker compose up -d --build
```

Open http://localhost:7845. The first account you create is the owner. Postgres runs in the compose stack; set
`DATABASE_URL` to use another one (the app keeps its tables in the `agent_teams` schema).

## A workspace's tools

Each workspace has its own tools, set up by its owner: Overview → **Manage tools**.

- **MCP servers**: streamable HTTP or SSE (or a local command, for the app's owner, when `MCP_STDIO_ENABLED`).
  Set per tool whether it is read (runs freely), act (follows Outside actions), high risk, or off.
- **APIs**: tools that call a web API (REST), with no code: a base address, headers sent with every call, and
  endpoints (method, path, parameters, what it does). Each endpoint becomes one tool; GET starts as read, the
  others as act. Calls never follow redirects or reach this machine or link-local addresses.
- **Tool packs**: Python tools the administrator put in `tool_packs/` (see its README), for what an API or MCP
  server cannot do. Each starts off in every workspace.

Headers are stored encrypted (`SECRET_KEY`) and never shown again, only their names.

## Settings

- **API keys**: for other apps and scripts. A key acts as you, and can read and message but cannot manage keys or
  people.
- **Use from other apps**: the MCP client configuration and REST endpoints.
- **People** (owner): add people, reset passwords, turn accounts off. Each person sees only their own workspaces.

## This app's MCP server

`POST /mcp` with `Authorization: Bearer <API key>`. Tools: `list_workspaces`, `get_workspace`,
`list_record_sets`, `query_records`, `record_history`, `list_artifacts`, `read_artifact`, `list_actions`,
`message_leader`.

```json
{ "mcpServers": { "agent-teams": { "type": "http", "url": "https://your-host/mcp",
  "headers": { "Authorization": "Bearer <your API key>" } } } }
```

A **workspace key** (`atw_…`, made on the Jobs tab or in the Connectors step) works for one workspace only.
It gets `list_triggers`, `fire_trigger` and the read tools for that workspace, and nothing else.

## REST (same API key, or the page's session)

```
GET  /api/teams/workspaces
GET  /api/teams/workspaces/{id}
GET  /api/workspaces/{id}/records
GET  /api/workspaces/{id}/records/{set}/rows?search=&where={"field":"value"}&limit=50&offset=0
GET  /api/workspaces/{id}/records/{set}/rows/{row}/history
GET  /api/workspaces/{id}/records/{set}/export.csv
POST /api/teams/workspaces/{id}/triggers/{trigger}/fire   {"payload": {...}, "dedupe": "evt_1"}  (also a workspace key)
POST /hooks/{secret}                                       a connector's own address, no key
```

## WhatsApp

Set the `TWILIO_*` values and `PUBLIC_URL`, point the Twilio WhatsApp webhook at `PUBLIC_URL/api/remote/whatsapp`,
and link your number from the page (Remote control). After that everything can be run from WhatsApp: message the
Leader, answer cards (outside actions need a second *confirm*), start a workspace (`new: goal`: the Leader
proposes a team at once, and `start team` starts it once its cards are approved), switch
(`workspaces`, `use 2`), pause and resume, `mode auto|manual`, the action rules (`rules`, `allow 2`, `ask 2`,
`block 2`, `allow all`), `remote on|off` and `approvals on|off`. Send `help` for the list.

## Tests

Run in the image against a throwaway Postgres; the model is scripted, so no tokens are spent:

```powershell
docker network create at-test
docker run -d --name at-test-db --network at-test -e POSTGRES_USER=t -e POSTGRES_PASSWORD=t -e POSTGRES_DB=t postgres:16
docker run --rm --network at-test -e DATABASE_URL=postgresql://t:t@at-test-db:5432/t -e GEMINI_API_KEY=dummy -e SECRET_KEY=test-secret-key-0123456789 agent-teams:dev python -m unittest tests.test_unit tests.test_e2e
```

## Layout

```
app/main.py          the FastAPI app, middleware, settings endpoints
app/auth.py          accounts, sessions, API keys
app/engine/          the agent graph (LangGraph), models, the conversation runner
app/teams/           workspaces, members, tasks, the run queue, Leader coordination, WhatsApp
app/records.py       record sets: REST, agent tools, history
app/mcp_server.py    this app as an MCP server
app/tools/           tool registry, web research, MCP client, tool packs
static/              the page (index.html, teams.js, app.js)
genui/               the rich-reply renderer (built into static/genui by the Dockerfile)
```
