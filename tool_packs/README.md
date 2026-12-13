# Tool packs

Each `.py` file here (or folder with `__init__.py`) adds tools to Agent Teams. It is loaded at start and stays
off until the owner turns it on in Settings → Tool packs.

A pack defines `TOOLS`, a list of LangChain tools. Each tool's `metadata` sets its group:

| group      | what it means                                                                  |
|------------|--------------------------------------------------------------------------------|
| `read`     | reads data; runs freely                                                        |
| `research` | reads outside content (web); runs freely, results labelled untrusted           |
| `report`   | saves results inside this app; runs freely ("manual" workspaces ask first)     |
| `act`      | changes something outside this app; follows the workspace's rule (ask by default) |

Add `"risk": "high"` to an `act` tool to flag it: its cards warn that it may not be reversible.
Set `"untrusted": False` only for tools whose results never contain outside text.

Packs are code that runs inside the app with its permissions: only the deployment's administrator puts files
here. See `example_pack.py`.
