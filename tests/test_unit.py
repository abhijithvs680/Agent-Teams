"""Checks that need no database: record field rules, secret redaction, the web fetch guard, MCP names, tool groups."""
import asyncio
import os
import unittest

os.environ.setdefault("GEMINI_API_KEY", "dummy-key-for-tests")
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789")

from app import records, vault  # noqa: E402
from app.tools import api_packs, mcp_client, registry, web  # noqa: E402


class RecordRules(unittest.TestCase):
    def setUp(self):
        self.s = {"slug": "findings", "fields": records.clean_fields([
            {"name": "Title", "type": "text", "required": True},
            {"name": "severity", "type": "choice", "options": ["Low", "Medium", "High"], "required": True},
            {"name": "score", "type": "number"}, {"name": "count", "type": "integer"},
            {"name": "due", "type": "date"}, {"name": "source", "type": "url"}, {"name": "tags", "type": "tags"},
            {"name": "ok", "type": "boolean"}])}

    def test_field_names_are_slugs(self):
        self.assertEqual(self.s["fields"][0]["name"], "title")

    def test_valid_row_is_normalised(self):
        row = records.check_row(self.s, {"title": "Consent log missing", "severity": "high", "score": "7.5", "count": 3,
                                         "due": "2027-01-31", "source": "https://example.com/a", "tags": "consent, logs",
                                         "ok": "no"})
        self.assertEqual(row["severity"], "High")
        self.assertEqual(row["score"], 7.5)
        self.assertEqual(row["tags"], ["consent", "logs"])
        self.assertIs(row["ok"], False)

    def test_bad_values_are_refused(self):
        for bad in ({"title": "x", "severity": "urgent"}, {"title": "x", "severity": "Low", "due": "31/01/2027"},
                    {"title": "x", "severity": "Low", "source": "javascript:alert(1)"},
                    {"title": "x", "severity": "Low", "count": 1.5}, {"severity": "Low"},
                    {"title": "x", "severity": "Low", "nope": 1}):
            with self.assertRaises(records.Invalid, msg=bad):
                records.check_row(self.s, bad)

    def test_partial_update_skips_required(self):
        self.assertEqual(records.check_row(self.s, {"score": 1}, partial=True), {"score": 1.0})

    def test_field_definitions_are_checked(self):
        with self.assertRaises(records.Invalid):
            records.clean_fields([{"name": "a", "type": "money"}])
        with self.assertRaises(records.Invalid):
            records.clean_fields([{"name": "a"}, {"name": "A"}])
        with self.assertRaises(records.Invalid):
            records.clean_fields([{"name": "a", "type": "choice"}])

    def test_csv_cells_cannot_be_formulas(self):
        self.assertEqual(records._csv("=HYPERLINK(1)"), "'=HYPERLINK(1)")
        self.assertEqual(records._csv("plain"), "plain")


class Secrets(unittest.TestCase):
    def test_seal_round_trip(self):
        self.assertTrue(vault.can_seal())
        token = vault.seal("hello")
        self.assertNotIn("hello", token)
        self.assertEqual(vault.unseal(token), "hello")

    def test_redaction(self):
        vault.remember("my-very-private-value-123")
        text = vault.redact("key my-very-private-value-123 and sk-abcdefghijklmnopqrstuv and "
                            "postgresql://user:pw@host/db")
        self.assertNotIn("my-very-private-value-123", text)
        self.assertNotIn("sk-abcdefghijklmnopqrstuv", text)
        self.assertNotIn(":pw@", text)


class FetchGuard(unittest.TestCase):
    def test_private_addresses_are_refused(self):
        for url in ("http://127.0.0.1/", "http://10.0.0.5/x", "http://169.254.169.254/latest/meta-data",
                    "http://[::1]/", "file:///etc/passwd", "http://localhost:8080/"):
            with self.assertRaises(web.Refused, msg=url):
                asyncio.run(web._public(url))


class Names(unittest.TestCase):
    def test_mcp_tool_names(self):
        name = mcp_client.tool_name("shop", "create refund/now")
        self.assertTrue(name.startswith("mcp_shop__"))
        self.assertLessEqual(len(mcp_client.tool_name("x" * 24, "y" * 80)), 64)
        self.assertNotIn("/", name)

    def test_groups(self):
        self.assertEqual(registry.clean_groups(["act", "bogus"]), ["act"])
        self.assertEqual(registry.clean_groups([]), ["read"])
        self.assertEqual(registry.clean_groups(["act", "read"], parent=["read"]), ["read"])


class ApiPacks(unittest.TestCase):
    def test_endpoints_are_checked_and_filled_in(self):
        eps = api_packs.clean_endpoints([
            {"name": "Get Order", "method": "get", "path": "/orders/{order_id}", "params": [{"name": "fields"}]},
            {"name": "refund", "method": "POST", "path": "/refunds", "kind": "high",
             "params": [{"name": "amount", "type": "number", "required": True}]}])
        get, refund = eps
        self.assertEqual((get["name"], get["method"], get["kind"]), ("get_order", "GET", "read"))
        self.assertEqual([(p["name"], p["in"], p["required"]) for p in get["params"]],
                         [("fields", "query", False), ("order_id", "path", True)])
        self.assertEqual((refund["kind"], refund["params"][0]["in"]), ("high", "body"))
        self.assertEqual(api_packs.clean_endpoints([{"name": "x", "method": "DELETE", "path": "/x"}])[0]["kind"], "act")
        self.assertEqual(api_packs._schema(refund)["required"], ["amount"])
        for bad in ([], [{"name": "", "path": "/x"}], [{"name": "a", "path": "x"}], [{"name": "a", "path": "https://evil/x"}],
                    [{"name": "a", "path": "/a"}, {"name": "A", "path": "/b"}], [{"name": "a", "path": "/a", "method": "TRACE"}]):
            with self.assertRaises(ValueError, msg=bad):
                api_packs.clean_endpoints(bad)

    def test_base_address_and_hosts(self):
        self.assertEqual(api_packs.check_base("https://api.example.com/v1/"), "https://api.example.com/v1")
        for bad in ("ftp://x", "https://user:pw@x.com", "https://x.com/?key=1", "not a url"):
            with self.assertRaises(ValueError, msg=bad):
                api_packs.check_base(bad)
        for host in ("127.0.0.1", "localhost", "169.254.169.254", "::1", "0.0.0.0"):
            with self.assertRaises(PermissionError, msg=host):
                api_packs._host_allowed(host)
        api_packs._host_allowed("10.0.0.5")  # the company network is allowed

    def test_tool_names_fit(self):
        self.assertLessEqual(len(api_packs.tool_name("x" * 20, "y" * 40)), 64)


if __name__ == "__main__":
    unittest.main()
