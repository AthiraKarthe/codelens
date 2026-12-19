"""Read-side API over an index. Used by the CLI now and by the agent tools later.

Every result carries file:line so any claim built on it can be checked.
"""
from __future__ import annotations

import json
from collections import defaultdict, deque
from pathlib import Path

from . import store

STRONG = ("exact", "virtual", "overloaded")          # edges we trust for traversal by default
WEAK = ("likely", "ambiguous")


def find_db(start: str | Path = ".") -> Path | None:
    p = Path(start).resolve()
    for d in [p, *p.parents]:
        cand = d / ".codelens" / "index.db"
        if cand.exists():
            return cand
    return None


class CodeIndex:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.conn = store.connect(self.db_path)
        self.root = Path(store.get_meta(self.conn, "root", str(self.db_path.parent.parent)))
        self._adj: dict[int, list[tuple[int, int, str]]] | None = None
        self._radj: dict[int, list[tuple[int, int, str]]] | None = None

    # ------------------------------------------------------------- basics
    def _brief(self, row) -> dict:
        return {
            "id": row["id"], "qname": row["qname"], "signature": row["signature"],
            "file": row["path"], "line": row["start_line"], "end_line": row["end_line"],
            "is_definition": bool(row["is_definition"]),
        }

    _SELECT = ("SELECT f.*, p.path FROM functions f JOIN files p ON p.id = f.file_id ")

    def function(self, fid: int) -> dict:
        row = self.conn.execute(self._SELECT + "WHERE f.id = ?", (fid,)).fetchone()
        if row is None:
            raise KeyError(fid)
        return self._brief(row)

    def find(self, name: str, include_declarations: bool = False) -> list[dict]:
        """Exact qname > qualified suffix (`Resize::apply`) > bare name > substring."""
        name = name.strip().lstrip(":")
        defs = "" if include_declarations else "AND f.is_definition = 1 "
        q = self._SELECT + "WHERE {} " + defs + "ORDER BY p.path, f.start_line"
        for where, arg in (("f.qname = ?", name),
                           ("f.qname LIKE ?", "%::" + name),
                           ("f.name = ?", name),
                           ("f.qname LIKE ?", f"%{name}%")):
            rows = self.conn.execute(q.format(where), (arg,)).fetchall()
            if rows:
                return [self._brief(r) for r in rows]
        return []

    def at(self, file: str, line: int) -> dict | None:
        """Innermost function definition containing file:line (file may be a path suffix,
        as it appears in a stack trace)."""
        file = file.replace("\\", "/").lstrip("./")
        rows = self.conn.execute(
            self._SELECT + "WHERE f.is_definition = 1 AND f.start_line <= ? AND f.end_line >= ?"
            " AND (p.path = ? OR ? LIKE '%/' || p.path OR p.path LIKE '%/' || ?)"
            " ORDER BY (f.end_line - f.start_line) LIMIT 1", (line, line, file, file, file)).fetchone()
        return self._brief(rows) if rows else None

    def search(self, text: str, limit: int = 30) -> list[dict]:
        like = f"%{text}%"
        rows = self.conn.execute(
            self._SELECT + "WHERE f.is_definition = 1 AND (f.qname LIKE ? OR f.doc LIKE ? OR f.signature LIKE ?)"
            " ORDER BY p.path, f.start_line LIMIT ?", (like, like, like, limit)).fetchall()
        return [self._brief(r) for r in rows]

    def source(self, fid: int, context: int = 0) -> str:
        f = self.function(fid)
        lines = (self.root / f["file"]).read_text(errors="replace").splitlines()
        lo, hi = max(1, f["line"] - context), min(len(lines), f["end_line"] + context)
        return "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(lo, hi + 1))

    # ------------------------------------------------------------ edges
    def callees(self, fid: int) -> list[dict]:
        out = []
        for c in self.conn.execute("SELECT * FROM calls WHERE caller_id = ? ORDER BY line, id", (fid,)):
            targets = [self.function(t["callee_id"]) for t in self.conn.execute(
                "SELECT callee_id FROM call_targets WHERE call_id = ?", (c["id"],))]
            out.append({"line": c["line"], "text": c["text"], "kind": c["kind"],
                        "resolution": c["resolution"], "via": c["via"] or "", "targets": targets})
        return out

    def callers(self, fid: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT c.line, c.text, c.resolution, c.via, c.caller_id FROM call_targets t"
            " JOIN calls c ON c.id = t.call_id WHERE t.callee_id = ? ORDER BY c.caller_id, c.line",
            (fid,)).fetchall()
        return [{"line": r["line"], "text": r["text"], "resolution": r["resolution"],
                 "via": r["via"] or "", "caller": self.function(r["caller_id"])} for r in rows]

    def _graph(self):
        if self._adj is None:
            self._adj, self._radj = defaultdict(list), defaultdict(list)
            for r in self.conn.execute(
                    "SELECT c.caller_id, t.callee_id, c.line, c.resolution FROM calls c"
                    " JOIN call_targets t ON t.call_id = c.id"):
                self._adj[r[0]].append((r[1], r[2], r[3]))
                self._radj[r[1]].append((r[0], r[2], r[3]))
        return self._adj, self._radj

    def _bfs(self, start: int, max_depth: int, allowed: tuple[str, ...], reverse: bool = False):
        """Shortest-path tree from `start`: {fid: (parent fid, call line, resolution)}."""
        adj = self._graph()[1 if reverse else 0]
        prev: dict[int, tuple[int | None, int, str]] = {start: (None, 0, "")}
        depth = {start: 0}
        dq = deque([start])
        while dq:
            u = dq.popleft()
            if depth[u] >= max_depth:
                continue
            for v, line, res in adj.get(u, []):
                if res in allowed and v not in prev:
                    prev[v] = (u, line, res)
                    depth[v] = depth[u] + 1
                    dq.append(v)
        return prev

    @staticmethod
    def _unwind(prev, node) -> list[tuple[int, int, str]]:
        """[(fid, line_of_call_into_this_fid, resolution), ...] from start to node."""
        path = []
        while node is not None:
            parent, line, res = prev[node]
            path.append((node, line, res))
            node = parent
        return path[::-1]

    def path(self, src: int, dst: int, max_depth: int = 12, include_weak: bool = False) -> list[dict]:
        """Shortest call chain src -> dst. Each hop says how it was resolved."""
        allowed = STRONG + (WEAK if include_weak else ())
        prev = self._bfs(src, max_depth, allowed)
        if dst not in prev:
            return []
        hops = []
        for fid, line, res in self._unwind(prev, dst):
            hops.append({"function": self.function(fid), "called_at_line": line or None,
                         "resolution": res or None})
        return hops

    def tree(self, fid: int, depth: int = 3, up: bool = False, include_weak: bool = False) -> dict:
        allowed = STRONG + (WEAK if include_weak else ())
        adj = self._graph()[1 if up else 0]

        def build(u: int, d: int, seen: frozenset) -> dict:
            node = {"function": self.function(u), "children": []}
            if d == 0:
                node["truncated"] = bool(adj.get(u))
                return node
            done = set()
            for v, line, res in sorted(adj.get(u, []), key=lambda e: e[1]):
                if res not in allowed or (v, line) in done:
                    continue
                done.add((v, line))
                if v in seen:
                    node["children"].append({"function": self.function(v), "line": line,
                                             "resolution": res, "cycle": True, "children": []})
                    continue
                child = build(v, d - 1, seen | {v})
                child.update(line=line, resolution=res)
                node["children"].append(child)
            return node

        return build(fid, depth, frozenset({fid}))

    # ------------------------------------------------ reachable facts
    def reachable_effects(self, fid: int, max_depth: int = 8, include_weak: bool = False) -> dict:
        """Throws and side-effect signals in `fid` or anything it (transitively) calls.

        Not try/catch aware: a throw listed here *can* be reached, it may still be caught.
        """
        allowed = STRONG + (WEAK if include_weak else ())
        prev = self._bfs(fid, max_depth, allowed)
        ids = list(prev)
        marks = ",".join("?" * len(ids))
        throws = self.conn.execute(
            f"SELECT function_id, line, text FROM throws WHERE function_id IN ({marks})", ids).fetchall()
        sigs = self.conn.execute(
            f"SELECT function_id, category, evidence, line FROM signals WHERE function_id IN ({marks})",
            ids).fetchall()

        def chain(target: int) -> list[str]:
            return [self.function(f)["qname"] for f, _, _ in self._unwind(prev, target)]

        def where(target: int, line: int) -> str:
            return f"{self.function(target)['file']}:{line}"

        return {
            "throws": [{"text": t["text"], "at": where(t["function_id"], t["line"]),
                        "in": self.function(t["function_id"])["qname"], "path": chain(t["function_id"])}
                       for t in throws],
            "signals": [{"category": s["category"], "evidence": s["evidence"],
                         "at": where(s["function_id"], s["line"]),
                         "in": self.function(s["function_id"])["qname"], "path": chain(s["function_id"])}
                        for s in sigs],
            "functions_searched": len(ids),
            "edges_used": list(allowed),
        }

    # -------------------------------------------------------------- card
    def card(self, fid: int) -> dict:
        row = self.conn.execute(self._SELECT + "WHERE f.id = ?", (fid,)).fetchone()
        brief = self._brief(row)
        cls = None
        if row["class_qname"]:
            c = self.conn.execute(
                "SELECT c.*, p.path FROM classes c JOIN files p ON p.id = c.file_id WHERE c.qname = ?",
                (row["class_qname"],)).fetchone()
            if c:
                cls = {"qname": c["qname"], "bases": json.loads(c["bases"]),
                       "file": c["path"], "line": c["start_line"]}
        decls = [self._brief(r) for r in self.conn.execute(
            self._SELECT + "WHERE f.qname = ? AND f.is_definition = 0", (row["qname"],))]
        eff = self.reachable_effects(fid)
        return {
            **brief,
            "class": cls,
            "declarations": decls,
            "doc": row["doc"] or "",
            "doc_source": row["doc_source"] or "",
            "specifiers": json.loads(row["specifiers"]),
            "returns_at": json.loads(row["returns"]),
            "throws": [dict(r) for r in self.conn.execute(
                "SELECT line, text FROM throws WHERE function_id = ? ORDER BY line", (fid,))],
            "signals": [dict(r) for r in self.conn.execute(
                "SELECT category, evidence, line FROM signals WHERE function_id = ? ORDER BY line", (fid,))],
            "calls": self.callees(fid),
            "callers": self.callers(fid),
            "reachable_throws": [t for t in eff["throws"] if t["in"] != row["qname"]],
            "reachable_signal_categories": sorted({s["category"] for s in eff["signals"]}),
            "body_hash": row["body_hash"],
        }

    def stats(self) -> dict:
        one = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "root": str(self.root),
            "indexed_at": store.get_meta(self.conn, "indexed_at"),
            "files": one("SELECT COUNT(*) FROM files"),
            "lines": one("SELECT COALESCE(SUM(lines), 0) FROM files"),
            "classes": one("SELECT COUNT(DISTINCT qname) FROM classes"),
            "functions": one("SELECT COUNT(*) FROM functions WHERE is_definition = 1"),
            "calls": one("SELECT COUNT(*) FROM calls"),
            "resolution": dict(self.conn.execute(
                "SELECT resolution, COUNT(*) FROM calls GROUP BY resolution ORDER BY 2 DESC").fetchall()),
            "files_with_parse_errors": [dict(r) for r in self.conn.execute(
                "SELECT path, parse_errors, conditionals_merged FROM files WHERE parse_errors > 0"
                " ORDER BY parse_errors DESC LIMIT 15")],
            "strip_macros": json.loads(store.get_meta(self.conn, "strip_macros", "[]")),
        }
