"""An example tool pack: a unit converter (read) and a webhook poster (act, so each call is approved first)."""
import json

import httpx
from langchain_core.tools import tool


@tool
def convert_units(value: float, unit_from: str, unit_to: str) -> str:
    """Convert a value between km/mi, kg/lb and c/f (Celsius/Fahrenheit)."""
    table = {("km", "mi"): lambda v: v * 0.621371, ("mi", "km"): lambda v: v / 0.621371,
             ("kg", "lb"): lambda v: v * 2.20462, ("lb", "kg"): lambda v: v / 2.20462,
             ("c", "f"): lambda v: v * 9 / 5 + 32, ("f", "c"): lambda v: (v - 32) * 5 / 9}
    fn = table.get((unit_from.lower(), unit_to.lower()))
    return json.dumps({"value": round(fn(value), 4)}) if fn else "ERROR: unsupported units"


@tool
async def post_webhook(url: str, payload: dict) -> str:
    """Post a JSON payload to a webhook URL (for example a chat channel's incoming webhook)."""
    if not url.startswith("https://"):
        return "ERROR: use an https URL"
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(url, json=payload)
    return json.dumps({"status": resp.status_code})


convert_units.metadata = {"group": "read", "untrusted": False, "label": "Convert units"}
post_webhook.metadata = {"group": "act", "label": "Post to a webhook"}
TOOLS = [convert_units, post_webhook]
