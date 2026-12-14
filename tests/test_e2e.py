"""The whole app on a throwaway Postgres (DATABASE_URL), with a scripted model instead of a real one:

sign-up of the owner, a workspace whose Leader proposes a record set on a card, the user approves it, the Leader
saves rows and asks to run a tool that acts outside the app, the user approves that step, the action is logged,
and another app reads the rows over REST and MCP with an API key. Also: a cross-site write is refused, an API key
cannot make more keys, a second user cannot see the first user's workspace.
"""
import json
import os
import time
import unittest

os.environ.setdefault("GEMINI_API_KEY", "dummy-key-for-tests")
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789")
os.environ.setdefault("DB_SCHEMA", "agent_teams_test")
os.environ.setdefault("DATA_DIR", "/tmp/agent-teams-test")

from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage  # noqa: E402
from langchain_core.tools import tool  # noqa: E402

from app import main  # noqa: E402
from app.engine import graph as engine, models  # noqa: E402
from app.teams import remote, store  # noqa: E402
from app.tools import api_packs, packs, registry  # noqa: E402

PINGS: list[str] = []


@tool
async def ping_outside(note: str) -> str:
    """Tell an outside system something (a test tool in the act group)."""
    PINGS.append(note)
    return json.dumps({"delivered": True})


registry.add(ping_outside, "act", label="Ping outside")


def _text(m) -> str:
    return engine._text(m.content)


class Scripted:
    """A chat model that plays the Leader's part by looking at the conversation."""
    calls = 0

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages, config=None):
        Scripted.calls += 1
        human = [m for m in messages if isinstance(m, HumanMessage)]
        last_human = _text(human[-1]) if human else ""
        if "Write a title" in last_human:
            return AIMessage("Data Review Test")
        system = _text(messages[0]) if messages and isinstance(messages[0], SystemMessage) else ""
        start = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
        done = [m.name for m in messages[start:] if isinstance(m, ToolMessage)]
        n = Scripted.calls

        def call(name, args):
            return AIMessage("", tool_calls=[{"id": f"c{n}", "name": name, "args": args}])

        if "Team Leader" not in system:
            return AIMessage("Done.")
        if "team_reply" in done:
            return AIMessage("")
        if "ping again" in last_human:
            if "ping_outside" not in done:
                return call("ping_outside", {"note": "again"})
            return call("team_reply", {"text": "Pinged again."})
        if "approved the record set" in last_human:
            if "records_add" not in done:
                return call("records_add", {"record_set": "findings", "rows": [
                    {"title": "No consent log", "severity": "High", "source": "https://example.com/policy"},
                    {"title": "Retention undefined", "severity": "Medium"}]})
            if "ping_outside" not in done:
                return call("ping_outside", {"note": "two findings saved"})
            return call("team_reply", {"text": "Saved 2 findings and told the outside system."})
        if "records_propose_set" not in done:
            return call("records_propose_set", {
                "name": "Findings", "reason": "Each gap is one row",
                "fields": [{"name": "title", "type": "text", "required": True},
                           {"name": "severity", "type": "choice", "options": ["Low", "Medium", "High"], "required": True},
                           {"name": "source", "type": "url"}]})
        return call("team_reply", {"text": "I proposed a record set for the findings."})


FAKE = Scripted()
models.build_llm = lambda model: FAKE
main.state["graph_kwargs"] = {"plain": {m: FAKE for p in models.PROFILES.values() for m in p.values()}}


def wait_for(fn, timeout=60, what="condition"):
    end = time.time() + timeout
    while time.time() < end:
        out = fn()
        if out:
            return out
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


class EndToEnd(unittest.TestCase):
    def test_team_flow(self):
        with TestClient(main.app, base_url="https://testserver") as c:
            # the first account becomes the owner; a second sign-up is closed
            self.assertTrue(c.get("/api/auth/state").json()["needs_owner"])
            r = c.post("/api/auth/setup", json={"email": "owner@example.test", "password": "correct horse battery", "name": "Owner"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(c.post("/api/auth/setup", json={"email": "x@example.test", "password": "another password 1"}).status_code, 409)
            me = c.get("/api/me").json()
            self.assertTrue(me["is_owner"])

            # a write from another site is refused
            bad = c.post("/api/teams/workspaces", json={"goal": "x"}, headers={"Origin": "https://evil.example"})
            self.assertEqual(bad.status_code, 403)

            ws_id = c.post("/api/teams/workspaces", json={"goal": "Review our data practices"}).json()["id"]
            view = lambda: c.get(f"/api/teams/workspaces/{ws_id}").json()  # noqa: E731
            lead = next(m for m in view()["members"] if m["is_lead"])
            # the Leader may act outside the app in this test (the act group)
            c.portal.call(store.run, "UPDATE team_members SET groups=? WHERE id=?", (json.dumps(["read", "report", "act"]), lead["id"]))

            card = wait_for(lambda: next((a for a in view()["approvals"] if a["kind"] == "records" and a["status"] == "open"), None),
                            what="the record set card")
            self.assertEqual(json.loads(card["detail"])["name"] if isinstance(card["detail"], str) else card["detail"]["name"], "Findings")
            r = c.post(f"/api/teams/workspaces/{ws_id}/approvals/{card['id']}", json={"approve": True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(view()["records"][0]["slug"], "findings")

            # the Leader saves rows, then asks before acting outside the app
            step = wait_for(lambda: next((a for a in view()["approvals"] if a["kind"] == "approval" and a["status"] == "open"), None),
                            what="the approval card")
            self.assertEqual(PINGS, [])
            r = c.post(f"/api/teams/workspaces/{ws_id}/approvals/{step['id']}", json={"approve": True})
            self.assertEqual(r.status_code, 200, r.text)
            wait_for(lambda: any(m["kind"] == "leader" and "2 findings" in m["body"] for m in view()["messages"]), what="the reply")
            self.assertEqual(PINGS, ["two findings saved"])

            actions = c.get(f"/api/teams/workspaces/{ws_id}/actions").json()
            self.assertEqual([a["tool"] for a in actions], ["ping_outside"])
            self.assertTrue(actions[0]["ok"])

            rows = c.get(f"/api/workspaces/{ws_id}/records/findings/rows").json()
            self.assertEqual(rows["total"], 2)
            self.assertEqual({r["severity"] for r in rows["rows"]}, {"High", "Medium"})
            self.assertEqual(rows["rows"][0]["_meta"]["created_by"], "Leader")
            csv = c.get(f"/api/workspaces/{ws_id}/records/findings/export.csv")
            self.assertIn("No consent log", csv.text)

            # another app reads it over MCP with an API key; the key cannot make more keys
            key = c.post("/api/keys", json={"label": "dashboard"}).json()["key"]
            other = TestClient(main.app, base_url="https://testserver")
            auth = {"Authorization": f"Bearer {key}"}
            rpc = lambda method, params=None: other.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).json()  # noqa: E731
            self.assertEqual(rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"], "agent-teams")
            names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
            self.assertIn("query_records", names)
            out = rpc("tools/call", {"name": "query_records", "arguments": {"workspace_id": ws_id, "record_set": "findings", "where": {"severity": "high"}}})
            self.assertEqual(out["result"]["structuredContent"]["total"], 1)
            self.assertEqual(other.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code, 401)
            self.assertEqual(other.post("/api/keys", headers=auth, json={"label": "more"}).status_code, 403)

            # the workspace's rules: allowed, the outside action runs without a card; blocked, it is not offered
            r = c.put(f"/api/teams/workspaces/{ws_id}/rules", json={"tool": "ping_outside", "rule": "allow"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(c.put(f"/api/teams/workspaces/{ws_id}/rules", json={"tool": "nope", "rule": "allow"}).status_code, 400)
            acts = {t["name"]: t for t in view()["acts"]}
            self.assertEqual((acts["ping_outside"]["rule"], acts["ping_outside"]["own"]), ("allow", True))
            cards_before = len(view()["approvals"])
            self.assertEqual(c.post(f"/api/teams/workspaces/{ws_id}/messages", json={"text": "ping again"}).status_code, 200)
            wait_for(lambda: any(m["kind"] == "leader" and "Pinged again" in m["body"] for m in view()["messages"]), what="the second reply")
            self.assertEqual(PINGS, ["two findings saved", "again"])
            self.assertEqual(len(view()["approvals"]), cards_before)
            self.assertEqual(c.get(f"/api/teams/workspaces/{ws_id}/actions").json()[0]["approved_by"], "the workspace's rule")
            team = {"groups": ["read", "report", "act"], "lead": True, "ws": ws_id}
            names = lambda: {t.name for t, _ in c.portal.call(main.resolve_tools, {"configurable": {"team": team}})}  # noqa: E731
            self.assertIn("ping_outside", names())
            c.put(f"/api/teams/workspaces/{ws_id}/rules", json={"tool": "*", "rule": "block"})
            c.put(f"/api/teams/workspaces/{ws_id}/rules", json={"tool": "ping_outside", "rule": None})
            self.assertNotIn("ping_outside", names())
            c.put(f"/api/teams/workspaces/{ws_id}/rules", json={"tool": "*", "rule": "ask"})

            # WhatsApp runs the same controls
            sent = []

            async def fake_reply(r, body, w=None):
                sent.append(body)
            remote.reply = fake_reply
            uid = me["uid"]
            c.portal.call(store.run, "INSERT INTO team_remote (uid, phone, linked, default_ws) VALUES (?,?,?,?)",
                          (uid, "+15550001", time.time(), ws_id))
            c.portal.call(store.run, "UPDATE team_workspaces SET remote=TRUE WHERE id=?", (ws_id,))

            def wa(text):
                r = c.portal.call(remote.remote_of, uid)
                c.portal.call(remote._command, r, {}, {"Body": text}, text, None)
                return sent[-1]
            self.assertIn("Ping outside", wa("rules"))
            self.assertIn("never used", wa("block 1"))
            self.assertEqual(c.portal.call(store.action_rules, ws_id).get("ping_outside"), "block")
            self.assertIn("runs without asking", wa("allow all"))
            self.assertIn("manual mode", wa("mode manual"))
            self.assertEqual(view()["ws"]["mode"], "manual")
            self.assertIn("off", wa("approvals off"))
            self.assertFalse(c.portal.call(remote.remote_of, uid)["settings"]["approvals"])
            wa("approvals on")
            before = len(c.get("/api/teams/workspaces").json())
            self.assertIn("Started a workspace", wa("new: Track our vendor contracts"))
            self.assertEqual(len(c.get("/api/teams/workspaces").json()), before + 1)
            self.assertNotEqual(c.portal.call(remote.remote_of, uid)["default_ws"], ws_id)
            c.portal.call(remote._command, c.portal.call(remote.remote_of, uid), {}, {"Body": "new vendors came in"},
                          "new vendors came in", None)  # a plain message, not a command
            self.assertEqual(len(c.get("/api/teams/workspaces").json()), before + 1)

            # a second person sees none of it
            self.assertEqual(c.post("/api/users", json={"email": "member@example.test", "password": "member password 1"}).status_code, 201)
            m = TestClient(main.app, base_url="https://testserver")
            self.assertEqual(m.post("/api/auth/login", json={"email": "member@example.test", "password": "member password 1"}).status_code, 200)
            self.assertEqual(m.get(f"/api/teams/workspaces/{ws_id}").status_code, 404)
            self.assertEqual(m.get(f"/api/workspaces/{ws_id}/records/findings/rows").status_code, 404)
            self.assertEqual(m.post(f"/api/teams/workspaces/{ws_id}/apis", json={}).status_code, 404)
            self.assertEqual(m.post(f"/api/teams/workspaces/{ws_id}/servers", json={"name": "x", "url": "https://example.com/mcp"}).status_code, 404)
            self.assertEqual(m.put(f"/api/teams/workspaces/{ws_id}/packs/example_pack", json={"enabled": True}).status_code, 404)

            # a workspace's own tools: an API pack, a tool pack turned on here only
            api = {"name": "Shop API", "base_url": "https://shop.example.test/v1", "headers": {"Authorization": "Bearer test-token-123"},
                   "endpoints": [{"name": "get_order", "method": "GET", "path": "/orders/{order_id}", "description": "Read one order"},
                                 {"name": "refund", "method": "POST", "path": "/refunds", "kind": "high",
                                  "params": [{"name": "amount", "type": "number", "required": True}]}]}
            r = c.post(f"/api/teams/workspaces/{ws_id}/apis", json=api)
            self.assertEqual(r.status_code, 201, r.text)
            pack = r.json()
            self.assertEqual(pack["header_names"], ["Authorization"])
            self.assertNotIn("test-token-123", r.text)
            self.assertEqual(c.post(f"/api/teams/workspaces/{ws_id}/apis", json={**api, "endpoints": [{"name": "x", "path": "nope"}]}).status_code, 400)
            got = c.get(f"/api/teams/workspaces/{ws_id}/tools").json()
            self.assertNotIn("test-token-123", json.dumps(got))
            self.assertEqual([a["name"] for a in got["apis"]], ["Shop API"])
            get_name, refund_name = (api_packs.tool_name(pack["slug"], n) for n in ("get_order", "refund"))
            self.assertIn(get_name, names())
            self.assertIn(refund_name, names())
            acts = {a["name"]: a for a in got["acts"]}
            self.assertEqual(acts[refund_name]["risk"], "high")
            self.assertNotIn(get_name, acts)  # a GET reads: no rule, runs freely
            self.assertNotIn(get_name, {t.name for t, _ in c.portal.call(main.resolve_tools, {"configurable": {"team": {**team, "groups": ["report"]}}})})
            other_ws = c.get("/api/teams/workspaces").json()[0]["id"]
            other_ws = other_ws if other_ws != ws_id else c.get("/api/teams/workspaces").json()[1]["id"]
            other = {"groups": ["read", "act"], "lead": False, "ws": other_ws}
            self.assertNotIn(get_name, {t.name for t, _ in c.portal.call(main.resolve_tools, {"configurable": {"team": other}})})
            self.assertEqual(c.patch(f"/api/teams/workspaces/{ws_id}/apis/{pack['id']}", json={"enabled": False}).status_code, 200)
            self.assertNotIn(get_name, names())
            out = c.portal.call(api_packs.call, pack["id"], {"params": [], "path": "/x", "method": "GET"}, {})
            self.assertIn("turned off", out)
            self.assertEqual(c.delete(f"/api/teams/workspaces/{ws_id}/apis/{pack['id']}").status_code, 200)
            self.assertEqual(c.get(f"/api/teams/workspaces/{ws_id}/tools").json()["apis"], [])
            if "example_pack" in packs.LOADED and not packs.LOADED["example_pack"]["error"]:
                self.assertEqual(c.put(f"/api/teams/workspaces/{ws_id}/packs/example_pack", json={"enabled": True}).status_code, 200)
                self.assertTrue(c.portal.call(packs.enabled, ws_id) == {"example_pack"})
                self.assertEqual(c.portal.call(packs.enabled, other_ws), set())


if __name__ == "__main__":
    unittest.main()
