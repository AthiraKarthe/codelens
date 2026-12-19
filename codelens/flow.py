"""Interactive code-flow diagram: one self-contained HTML file (no network, no CDN).

The Python side only collects facts from the index. Layout and interaction
are in flow_template.html. The page embeds a few levels more than it first
shows, so nodes can be expanded without re-running the command.
"""
from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime
from pathlib import Path

from . import store
from .query import STRONG, WEAK, CodeIndex

TEMPLATE = Path(__file__).with_name("flow_template.html")
MAX_SOURCE_LINES = 400


def _label(qname: str, namespace: str) -> str:
    """Drop the namespace so nodes stay short: cvlite::Resize::apply -> Resize::apply."""
    if namespace and qname.startswith(namespace + "::"):
        return qname[len(namespace) + 2:]
    return qname


def build_flow(ix: CodeIndex, root: int, depth: int = 3, up: bool = False,
               extra_levels: int = 3, max_nodes: int = 500, weak: bool = False) -> dict:
    """Collect the subgraph around `root`.

    depth        levels expanded when the page opens
    extra_levels levels embedded beyond that, available by clicking
    up          follow callers instead of callees
    weak        start with likely/ambiguous edges shown (the page can toggle them)
    """
    adj = ix._graph()[1 if up else 0]
    allowed = STRONG + WEAK
    embed_depth = depth + extra_levels

    dist = {root: 0}
    dq = deque([root])
    capped = False
    while dq:
        u = dq.popleft()
        if dist[u] >= embed_depth:
            continue
        for v, _line, res in sorted(adj.get(u, []), key=lambda e: e[1]):
            if res not in allowed or v in dist:
                continue
            if len(dist) >= max_nodes:
                capped = True
                continue
            dist[v] = dist[u] + 1
            dq.append(v)

    ids = set(dist)
    # Neighbours that exist in the index but were not embedded (depth or size cap).
    beyond = {u: len({v for v, _, r in adj.get(u, []) if r in allowed and v not in ids}) for u in ids}

    # Edges between embedded nodes, always stored caller -> callee; one edge per pair.
    edges: dict[tuple[int, int], dict] = {}
    rows = ix.conn.execute(
        "SELECT c.caller_id, t.callee_id, c.line, c.resolution, c.text, c.via FROM calls c"
        " JOIN call_targets t ON t.call_id = c.id ORDER BY c.line").fetchall()
    for caller, callee, line, res, text, via in rows:
        if caller not in ids or callee not in ids or res not in allowed:
            continue
        e = edges.setdefault((caller, callee), {"from": caller, "to": callee, "sites": [], "res": res})
        e["sites"].append({"line": line, "text": text, "res": res, "via": via or ""})
        if res in STRONG and e["res"] not in STRONG:
            e["res"] = res  # edge is as strong as its strongest call site

    nodes = []
    file_cache: dict[str, list[str]] = {}
    for fid in sorted(ids, key=lambda i: (dist[i], i)):
        row = ix.conn.execute(ix._SELECT + "WHERE f.id = ?", (fid,)).fetchone()
        path = row["path"]
        if path not in file_cache:
            try:
                file_cache[path] = (ix.root / path).read_text(errors="replace").splitlines()
            except OSError:
                file_cache[path] = []
        lines = file_cache[path]
        lo, hi = row["start_line"], row["end_line"]
        src = lines[lo - 1:min(hi, lo - 1 + MAX_SOURCE_LINES)]
        calls = []
        for c in ix.callees(fid):
            calls.append({"line": c["line"], "text": c["text"], "res": c["resolution"],
                          "via": c["via"],
                          "targets": [{"id": t["id"], "qname": t["qname"],
                                       "loc": f"{t['file']}:{t['line']}"} for t in c["targets"]]})
        nodes.append({
            "id": fid,
            "qname": row["qname"],
            "label": row["name"] if "test" in json.loads(row["specifiers"]) else _label(row["qname"], row["namespace"]),
            "namespace": row["namespace"],
            "signature": row["signature"],
            "file": path, "line": lo, "end_line": hi,
            "doc": row["doc"] or "",
            "doc_source": row["doc_source"] or "",
            "specifiers": json.loads(row["specifiers"]),
            "returns": json.loads(row["returns"]),
            "throws": [[t["line"], t["text"]] for t in ix.conn.execute(
                "SELECT line, text FROM throws WHERE function_id = ? ORDER BY line", (fid,))],
            "signals": [[s["line"], s["category"], s["evidence"]] for s in ix.conn.execute(
                "SELECT line, category, evidence FROM signals WHERE function_id = ? ORDER BY line", (fid,))],
            "calls": calls,
            "callers": len(ix.conn.execute(
                "SELECT DISTINCT c.caller_id FROM call_targets t JOIN calls c ON c.id = t.call_id"
                " WHERE t.callee_id = ?", (fid,)).fetchall()),
            "source": src,
            "source_truncated": hi - lo + 1 > len(src),
            "dist": dist[fid],
            "beyond": beyond[fid],
        })

    return {
        "root": root,
        "mode": "up" if up else "down",
        "depth": depth,
        "embed_depth": embed_depth,
        "weak": weak,
        "capped": capped,
        "max_nodes": max_nodes,
        "repo": str(ix.root),
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "indexed_at": store.get_meta(ix.conn, "indexed_at"),
        "nodes": nodes,
        "edges": list(edges.values()),
    }


def render_html(data: dict) -> str:
    payload = json.dumps(data, separators=(",", ":"))
    # Safe inside <script type="application/json">: no "</script>" or "<!--" can appear.
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    title = f"codelens flow: {next(n['label'] for n in data['nodes'] if n['id'] == data['root'])}"
    html = TEMPLATE.read_text()
    html = html.replace("__TITLE__", title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    return html.replace("__DATA__", payload)


def default_output(db_path: Path, qname: str, up: bool) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", qname).strip("_")[:80] or "flow"
    return db_path.parent / "flow" / f"{safe}{'.callers' if up else ''}.html"
