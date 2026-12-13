"""An OpenUI view (an ```openui-lang program in a chat reply) as plain text, for WhatsApp.

A program is lines of `name = Component(args)`; the arguments are strings, numbers, lists, objects and other
names. That is close enough to Python that `ast` reads it once `$bindings`, `true/false/null` and unquoted
object keys are allowed for. Each component is drawn as text: a header in bold, a table as one bullet per row,
a progress bar as "label: 5 of 17", charts as their numbers. Buttons, icons and separators are left out.
`render` returns the text and whether something could only be seen on the page (a diagram, an unreadable line).
"""
from __future__ import annotations

import ast
import re

MAX_ROWS = 15  # table rows and list items shown; the rest is "… N more"
SKIP = {"Buttons", "Button", "IconButton", "Icon", "Separator", "FollowUpBlock", "FollowUpItem"}
ONLY_IN_ZEOS = {"Diagram", "DiagramNode", "DiagramEdge"}


class _Call:
    def __init__(self, name: str, args: list, kwargs: dict):
        self.name, self.args, self.kwargs = name, args, kwargs


def _value(node, names: dict):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List | ast.Tuple):
        return [_value(x, names) for x in node.elts]
    if isinstance(node, ast.Dict):
        return {(k.id if isinstance(k, ast.Name) else _value(k, names)): _value(v, names)
                for k, v in zip(node.keys, node.values) if k is not None}
    if isinstance(node, ast.Name):
        return {"true": True, "false": False, "null": None}.get(node.id, names.get(node.id, node.id))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return _Call(node.func.id, [_value(a, names) for a in node.args],
                     {k.arg: _value(k.value, names) for k in node.keywords if k.arg})
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        v = _value(node.operand, names)
        return -v if isinstance(v, int | float) else v
    return None


def _parse(program: str) -> tuple[object, bool]:
    """The root of the program, and whether some line could not be read."""
    lines, lost = {}, False
    for raw in program.splitlines():
        m = re.match(r"\s*([A-Za-z_]\w*)\s*=\s*(.+?)\s*$", raw)
        if not m:
            lost = lost or bool(raw.strip())
            continue
        lines[m.group(1)] = re.sub(r"\$(\w+)", r"_b_\1", m.group(2))
    names: dict = {}
    # Lines refer to names defined below them, so evaluate the leaves first: repeat until nothing changes.
    for _ in range(len(lines) + 1):
        changed = False
        for name, expr in lines.items():
            try:
                value = _value(ast.parse(expr, mode="eval").body, names)
            except SyntaxError:
                lost = True
                continue
            if repr_of(value) != repr_of(names.get(name)):
                names[name], changed = value, True
        if not changed:
            break
    root = names.get("root") or (names[next(iter(lines))] if lines else None)
    return root, lost


def repr_of(v) -> str:
    if isinstance(v, _Call):
        return f"{v.name}({','.join(repr_of(a) for a in v.args)})"
    if isinstance(v, list):
        return "[" + ",".join(repr_of(x) for x in v) + "]"
    return repr(v)


def _s(v) -> str:
    return "" if v is None or isinstance(v, _Call | list | dict) else str(v).strip()


def _num(v) -> str:
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return f"{v:,}" if isinstance(v, int) else _s(v)


def _arg(c: _Call, i: int, key: str = ""):
    if key and key in c.kwargs:
        return c.kwargs[key]
    return c.args[i] if len(c.args) > i else None


def _more(items: list, out: list[str]) -> None:
    if len(items) > MAX_ROWS:
        out.append(f"… {len(items) - MAX_ROWS} more")


def _draw(v, out: list[str], state: dict) -> None:
    if isinstance(v, list):
        for x in v:
            _draw(x, out, state)
        return
    if isinstance(v, dict):  # an item given as an object, e.g. {left: "Layer", right: "37 sheets"}
        words = [_num(x) for x in v.values() if _s(x) and not isinstance(x, bool)]
        if words:
            out.append(" — ".join(words))
        return
    if not isinstance(v, _Call):
        if _s(v):
            out.append(_s(v))
        return
    c, n = v, v.name
    if n in SKIP:
        return
    if n in ONLY_IN_ZEOS:
        state["lost"] = True
        out.append("[a diagram: open it on the page]")
        return
    if n in ("Card", "Stack", "SectionBlock", "Tabs"):
        _draw(c.args[0] if c.args else c.kwargs.get("children") or c.kwargs.get("items"), out, state)
    elif n in ("CardHeader", "InlineHeader"):
        title, sub = _s(_arg(c, 0, "title")), _s(_arg(c, 1, "subtitle"))
        out.append("\n".join(x for x in (f"*{title}*" if title else "", sub) if x))
    elif n in ("TextContent", "MarkDownRenderer"):
        out.append(_s(_arg(c, 0, "text")))
    elif n in ("Callout", "TextCallout"):
        strings = [_s(a) for a in c.args if _s(a) and _s(a) not in ("info", "warning", "error", "success", "neutral")]
        if strings:
            out.append(f"*{strings[0]}*" + (f": {' '.join(strings[1:])}" if len(strings) > 1 else ""))
    elif n == "ProgressBar":
        label, value, top, caption = _s(_arg(c, 0, "label")), _arg(c, 1, "value"), _arg(c, 2, "max"), _s(_arg(c, 3, "caption"))
        shown = caption or (f"{_num(value)} of {_num(top)}" if top not in (None, "") else f"{_num(value)}%")
        out.append(f"{label}: {shown}" if label else shown)
    elif n == "Table":
        cols = [x for x in (_arg(c, 0, "columns") or []) if isinstance(x, _Call) and x.name == "Col"]
        cols = [(_s(_arg(x, 0, "label")), _arg(x, 1, "data") or []) for x in cols]
        cols = [(label, data if isinstance(data, list) else []) for label, data in cols]
        if not cols:
            return
        rows = max(len(data) for _, data in cols)
        lines = []
        for i in range(min(rows, MAX_ROWS)):
            cells = [_num(data[i]) if i < len(data) else "" for _, data in cols]
            first, rest = cells[0], [x for x in cells[1:] if x]
            lines.append(f"• {first}" + (f" — {' · '.join(rest)}" if rest else ""))
        if len(cols) > 1:
            lines.insert(0, "_" + " · ".join(label for label, _ in cols) + "_")
        out.append("\n".join(lines))
        if rows > MAX_ROWS:
            out.append(f"… {rows - MAX_ROWS} more rows on the page")
            state["lost"] = True
    elif n in ("PieChart", "HorizontalBarChart", "SingleStackedBarChart"):
        labels, values = _arg(c, 0, "labels") or [], _arg(c, 1, "values") or []
        if isinstance(values, list) and values and isinstance(values[0], _Call):  # series
            values = _arg(values[0], 1, "values") or []
        out.append("\n".join(f"• {_s(l)}: {_num(v)}" for l, v in list(zip(labels, values))[:MAX_ROWS]))
    elif n in ("BarChart", "LineChart", "AreaChart"):
        labels, series = _arg(c, 0, "labels") or [], _arg(c, 1, "series") or []
        series = [(_s(_arg(s, 0, "name")), _arg(s, 1, "values") or []) for s in series if isinstance(s, _Call)]
        lines = []
        for i, label in enumerate(labels[:MAX_ROWS]):
            parts = [f"{name + ' ' if name and len(series) > 1 else ''}{_num(vals[i])}" for name, vals in series if i < len(vals)]
            lines.append(f"• {_s(label)}: {', '.join(parts)}")
        out.append("\n".join(lines))
    elif n == "CodeBlock":
        code = next((a for a in reversed(c.args) if isinstance(a, str)), "")
        out.append(f"```{code.strip()}```" if code.strip() else "")
    elif n in ("TagBlock", "Tag"):
        tags = _arg(c, 0, "tags")
        out.append(" · ".join(_s(t) if not isinstance(t, _Call) else _s(_arg(t, 0)) for t in tags)
                   if isinstance(tags, list) else _s(tags))
    elif n in ("ListBlock", "Steps", "Timeline", "Checklist", "FeatureGrid", "StepFlow", "EntityList", "Tree"):
        items = next((a for a in c.args if isinstance(a, list)), None) or c.kwargs.get("items") or []
        lines = []
        for i, item in enumerate(items[:MAX_ROWS], 1):
            sub: list[str] = []
            _draw(item, sub, state)
            text = " ".join(x for x in sub if x)
            lines.append(f"{i}. {text}" if n in ("Steps", "StepFlow") else f"• {text}")
        out.append("\n".join(lines))
        if len(items) > MAX_ROWS:
            out.append(f"… {len(items) - MAX_ROWS} more")
    elif n == "TimelineItem":
        date, title, desc, status = (_s(_arg(c, i)) for i in range(4))
        mark = {"done": "✓ ", "current": "→ "}.get(status, "")
        out.append(f"{mark}{date + ': ' if date else ''}*{title}*" + (f" — {desc}" if desc else ""))
    elif n == "ChecklistItem":
        strings = [_s(a) for a in c.args if isinstance(a, str)]
        done = any(a is True for a in c.args) or c.kwargs.get("checked") is True
        out.append(("☑ " if done else "☐ ") + " — ".join(strings))
    else:  # ListItem, StepsItem, FeatureItem, SectionItem, TabItem, TreeItem and anything new: its words
        strings = [_s(a) for a in c.args if _s(a)]
        if strings:
            out.append(f"*{strings[0]}*" + (f" — {' '.join(strings[1:])}" if len(strings) > 1 else ""))
        for a in c.args:
            if isinstance(a, _Call | list):
                _draw(a, out, state)


def render(program: str) -> tuple[str, bool]:
    """The view as WhatsApp text, and True when part of it can only be seen on the page."""
    try:
        root, lost = _parse(program)
        state = {"lost": lost}
        out: list[str] = []
        _draw(root, out, state)
        text = "\n\n".join(x for x in out if x.strip())
        if text:
            return text, state["lost"]
    except (RecursionError, ValueError, TypeError, IndexError, KeyError, AttributeError):
        pass
    # Unreadable: its quoted words at least.
    words = [w for w in re.findall(r'"((?:[^"\\]|\\.){3,})"', program) if not re.fullmatch(r"[a-z-]+", w)]
    return ("\n".join(f"• {w}" for w in words[:MAX_ROWS]) or "[a view: open it on the page]"), True
