"""Walk a repo, store per-file facts, then resolve calls across the whole repo.

Every call edge gets a `resolution` label so nobody has to guess how much to trust it:

  exact       one definition, found via declared type / scope / qualification
  overloaded  several same-named definitions survive the argument-count filter
  virtual     typed receiver, method is virtual: targets = the method + every override
  likely      receiver type unknown, but name matches one repo method / one override family
  ambiguous   receiver type unknown, several unrelated repo functions share the name
  declared    declared in the repo but no definition was indexed
  local       call to a local lambda / functor
  external    not defined in the repo (std, third-party, system)
  indirect    call through an expression (function pointer, returned callable...)
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .model import FileFacts
from .parser_cpp import PARSER_VERSION, normalize_type, parse_cpp

CPP_EXTENSIONS = {".c", ".cc", ".cpp", ".cxx", ".c++", ".h", ".hh", ".hpp", ".hxx", ".h++",
                  ".ipp", ".inl", ".tpp", ".cu", ".cuh"}
DEFAULT_EXCLUDES = [".git", ".codelens", "build", "build-*", "cmake-build-*", ".cache",
                    "node_modules", "_deps", ".venv", "venv"]


@dataclass
class IndexReport:
    root: str
    db: str
    files_seen: int = 0
    files_parsed: int = 0
    files_unchanged: int = 0
    files_removed: int = 0
    functions: int = 0
    calls: int = 0
    resolution: dict[str, int] = field(default_factory=dict)
    seconds: float = 0.0


def default_db_path(root: str | Path) -> Path:
    return Path(root) / ".codelens" / "index.db"


def iter_source_files(root: Path, excludes: list[str]):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames
                             if not any(fnmatch.fnmatch(d, pat) for pat in excludes))
        for fn in sorted(filenames):
            if Path(fn).suffix.lower() in CPP_EXTENSIONS and \
                    not any(fnmatch.fnmatch(fn, pat) for pat in excludes):
                yield Path(dirpath) / fn


def index_repo(root: str | Path, db_path: str | Path | None = None,
               excludes: list[str] | None = None, strip_macros: list[str] | None = None,
               log=lambda msg: None) -> IndexReport:
    t0 = time.time()
    root = Path(root).resolve()
    db_path = Path(db_path) if db_path else default_db_path(root)
    excludes = DEFAULT_EXCLUDES + (excludes or [])
    conn = store.connect(db_path)
    store.set_meta(conn, "root", str(root))
    report = IndexReport(root=str(root), db=str(db_path))

    # strip-macros are remembered so a plain `codelens index .` later keeps using them
    if strip_macros is None:
        strip_macros = json.loads(store.get_meta(conn, "strip_macros", "[]"))
    strip_macros = sorted(set(strip_macros))
    version = PARSER_VERSION + ":" + ",".join(strip_macros)
    if store.get_meta(conn, "parser_version") != version:
        conn.execute("DELETE FROM files")  # extraction changed: stored facts are stale
        store.set_meta(conn, "parser_version", version)
        store.set_meta(conn, "strip_macros", json.dumps(strip_macros))
    existing = {r["path"]: (r["id"], r["sha1"]) for r in conn.execute("SELECT id, path, sha1 FROM files")}
    seen: set[str] = set()
    for path in iter_source_files(root, excludes):
        rel = path.relative_to(root).as_posix()
        seen.add(rel)
        report.files_seen += 1
        try:
            data = path.read_bytes()
        except OSError as e:
            log(f"skip {rel}: {e}")
            continue
        sha = hashlib.sha1(data).hexdigest()
        if rel in existing:
            if existing[rel][1] == sha:
                report.files_unchanged += 1
                continue
            conn.execute("DELETE FROM files WHERE id = ?", (existing[rel][0],))
        _store_file(conn, rel, sha, data, parse_cpp(data, rel, tuple(strip_macros)))
        report.files_parsed += 1
        if report.files_parsed % 200 == 0:
            log(f"parsed {report.files_parsed} files...")

    for rel, (fid, _) in existing.items():
        if rel not in seen:
            conn.execute("DELETE FROM files WHERE id = ?", (fid,))
            report.files_removed += 1

    log("resolving calls...")
    report.resolution = Resolver(conn).run()
    report.functions = conn.execute("SELECT COUNT(*) FROM functions WHERE is_definition = 1").fetchone()[0]
    report.calls = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
    store.set_meta(conn, "indexed_at", time.strftime("%Y-%m-%dT%H:%M:%S"))
    conn.commit()
    conn.close()
    report.seconds = round(time.time() - t0, 2)
    return report


def _store_file(conn, rel: str, sha: str, data: bytes, ff: FileFacts) -> None:
    cur = conn.execute(
        "INSERT INTO files (path, sha1, lines, includes, parse_errors, conditionals_merged)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (rel, sha, data.count(b"\n") + 1, json.dumps(ff.includes), ff.parse_errors,
         int(ff.conditionals_merged)))
    file_id = cur.lastrowid
    for c in ff.classes:
        conn.execute(
            "INSERT INTO classes (file_id, qname, name, kind, bases, fields, start_line, end_line, doc)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (file_id, c.qname, c.name, c.kind, json.dumps(c.bases), json.dumps(c.fields),
             c.start_line, c.end_line, c.doc))
    for f in ff.functions:
        fid = conn.execute(
            "INSERT INTO functions (file_id, qname, name, owner, namespace, signature, params,"
            " min_args, max_args, start_line, end_line, is_definition, doc, doc_source, body_hash,"
            " specifiers, returns) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (file_id, f.qname, f.name, f.owner, f.namespace, f.signature, f.params, f.min_args,
             f.max_args, f.start_line, f.end_line, int(f.is_definition), f.doc,
             f"{rel}:{f.start_line}" if f.doc else None, f.body_hash, json.dumps(f.specifiers),
             json.dumps(f.returns))).lastrowid
        conn.executemany(
            "INSERT INTO calls (caller_id, line, text, name, kind, qualifier, receiver, receiver_type,"
            " n_args, is_local_callable) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(fid, c.line, c.text, c.name, c.kind, c.qualifier, c.receiver, c.receiver_type,
              c.n_args, int(c.is_local_callable)) for c in f.calls])
        conn.executemany("INSERT INTO throws VALUES (?,?,?)", [(fid, ln, t) for ln, t in f.throws])
        conn.executemany("INSERT INTO signals VALUES (?,?,?,?)",
                         [(fid, s.category, s.evidence, s.line) for s in f.signals])


def _join(*parts: str) -> str:
    return "::".join(p for p in parts if p)


def _prefixes(qname: str) -> list[str]:
    """'a::b::c' -> ['a::b::c', 'a::b', 'a', '']"""
    parts = qname.split("::") if qname else []
    return ["::".join(parts[:i]) for i in range(len(parts), -1, -1)]


_SIMPLE_CHAIN = re.compile(r"^[A-Za-z_]\w*((\.|->)[A-Za-z_]\w*)*$")
_PRIMITIVES = {"int", "char", "bool", "float", "double", "long", "short", "unsigned", "size_t", "void"}


def _is_known_external(norm_type: str) -> bool:
    """Types we can confidently say are not repo classes."""
    return norm_type.startswith("std::") or norm_type in _PRIMITIVES


def _element_type(container: str) -> str:
    """First template argument: 'std::vector<std::unique_ptr<Stage>>' -> 'std::unique_ptr<Stage>'."""
    container = " ".join(container.split())
    start = container.find("<")
    if start < 0 or not container.rstrip("&* ").endswith(">"):
        return ""
    depth, buf = 0, []
    for ch in container[start + 1:]:
        if ch == "<":
            depth += 1
        elif ch == ">":
            if depth == 0:
                break
            depth -= 1
        elif ch == "," and depth == 0:
            break
        buf.append(ch)
    return "".join(buf).strip()


class Resolver:
    """Global pass: canonicalise owners, merge docs, then resolve every call."""

    def __init__(self, conn):
        self.conn = conn

    # ------------------------------------------------------------- loading
    def _load(self) -> None:
        self.classes: dict[str, dict] = {}
        self.class_by_name: dict[str, list[str]] = defaultdict(list)
        for r in self.conn.execute("SELECT qname, name, bases, fields FROM classes ORDER BY id"):
            c = self.classes.setdefault(r["qname"], {"bases": [], "fields": {}})
            c["bases"] += json.loads(r["bases"])
            c["fields"].update(json.loads(r["fields"]))
            if r["qname"] not in self.class_by_name[r["name"]]:
                self.class_by_name[r["name"]].append(r["qname"])

        self.funcs: dict[int, dict] = {}
        for r in self.conn.execute(
                "SELECT f.id, f.qname, f.name, f.owner, f.namespace, f.min_args, f.max_args,"
                " f.is_definition, f.doc, f.specifiers, f.start_line, p.path"
                " FROM functions f JOIN files p ON p.id = f.file_id"):
            d = dict(r)
            d["specifiers"] = json.loads(d["specifiers"])
            self.funcs[d["id"]] = d

    def resolve_class(self, name: str, chain: list[str]) -> str | None:
        if not name:
            return None
        for prefix in chain:
            q = _join(prefix, name)
            if q in self.classes:
                return q
        last = name.split("::")[-1]
        hits = [q for q in self.class_by_name.get(last, []) if q == name or q.endswith("::" + name)]
        return hits[0] if len(hits) == 1 else None

    # ------------------------------------------------------- preparation
    def _canonicalise_functions(self) -> None:
        updates = []
        for f in self.funcs.values():
            cls = None
            if f["owner"]:
                cls = f["owner"] if f["owner"] in self.classes else \
                    self.resolve_class(f["owner"], _prefixes(f["namespace"]))
            f["class_qname"] = cls
            if cls:
                f["qname"] = _join(cls, f["name"])
            updates.append((f["qname"], cls, f["id"]))
        self.conn.executemany("UPDATE functions SET qname = ?, class_qname = ? WHERE id = ?", updates)

        # base classes, resolved relative to the deriving class's scope
        self.parents: dict[str, list[str]] = {}
        self.children: dict[str, list[str]] = defaultdict(list)
        for q, c in self.classes.items():
            chain = _prefixes(q.rpartition("::")[0])
            resolved = [b for b in (self.resolve_class(b, chain) for b in c["bases"]) if b]
            self.parents[q] = resolved
            for b in resolved:
                self.children[b].append(q)

        self.by_qname: dict[str, list[dict]] = defaultdict(list)
        self.methods: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
        self.free_by_name: dict[str, list[dict]] = defaultdict(list)
        self.methods_by_name: dict[str, list[dict]] = defaultdict(list)
        for f in self.funcs.values():
            self.by_qname[f["qname"]].append(f)
            if f["class_qname"]:
                self.methods[f["class_qname"]][f["name"]].append(f)
                self.methods_by_name[f["name"]].append(f)
            else:
                self.free_by_name[f["name"]].append(f)

    def _merge_declarations(self) -> None:
        """Definitions inherit doc comments and virtual/static from their declarations."""
        updates = []
        for q, group in self.by_qname.items():
            decls = [f for f in group if not f["is_definition"]]
            if not decls:
                continue
            inherited = {s for d in decls for s in d["specifiers"]
                         if s in ("virtual", "override", "final", "static", "pure")}
            doc_decl = next((d for d in decls if d["doc"]), None)
            decl_min = min(d["min_args"] for d in decls)
            for f in group:
                if not f["is_definition"]:
                    continue
                # default arguments are written on the declaration, not the definition
                f["min_args"] = min(f["min_args"], decl_min)
                specs = f["specifiers"] + sorted(inherited - set(f["specifiers"]) - {"pure"})
                f["specifiers"] = specs
                doc, src = f["doc"], None
                if not doc and doc_decl:
                    doc, src = doc_decl["doc"], f"{doc_decl['path']}:{doc_decl['start_line']}"
                    f["doc"] = doc
                updates.append((json.dumps(specs), doc, src, f["min_args"], f["id"]))
        self.conn.executemany(
            "UPDATE functions SET specifiers = ?, doc = ?, doc_source = COALESCE(?, doc_source),"
            " min_args = ? WHERE id = ?", updates)

    # ---------------------------------------------------- class hierarchy
    def ancestors(self, cls: str) -> list[str]:
        out, todo, seen = [], [cls], {cls}
        while todo:
            c = todo.pop(0)
            out.append(c)
            for p in self.parents.get(c, []):
                if p not in seen:
                    seen.add(p)
                    todo.append(p)
        return out

    def descendants(self, cls: str) -> list[str]:
        out, todo, seen = [], list(self.children.get(cls, [])), {cls}
        while todo:
            c = todo.pop(0)
            if c in seen:
                continue
            seen.add(c)
            out.append(c)
            todo.extend(self.children.get(c, []))
        return out

    def lookup_method(self, cls: str, name: str) -> tuple[str, list[dict]] | None:
        for c in self.ancestors(cls):
            rows = self.methods.get(c, {}).get(name)
            if rows:
                return c, rows
        return None

    def family_root(self, cls: str, name: str) -> str:
        """Top-most ancestor that declares `name` (the 'interface' method)."""
        root = cls
        for c in self.ancestors(cls):
            if self.methods.get(c, {}).get(name):
                root = c
        return root

    # ------------------------------------------------------------ dispatch
    @staticmethod
    def _arity_filter(rows: list[dict], n_args: int) -> list[dict]:
        ok = [r for r in rows if r["min_args"] <= n_args and (r["max_args"] == -1 or n_args <= r["max_args"])]
        return ok or rows

    def _dispatch(self, cls: str, name: str, rows: list[dict], n_args: int,
                  allow_virtual: bool) -> tuple[str, list[int], str]:
        rows = self._arity_filter(rows, n_args)
        defs = [r["id"] for r in rows if r["is_definition"]]
        is_virtual = any(s in r["specifiers"] for r in rows for s in ("virtual", "override", "pure"))
        via = _join(cls, name)
        if allow_virtual and is_virtual:
            for d in self.descendants(cls):
                for r in self._arity_filter(self.methods.get(d, {}).get(name, []), n_args):
                    if r["is_definition"] and r["id"] not in defs:
                        defs.append(r["id"])
            if len(defs) > 1 or not any(r["is_definition"] for r in rows):
                return ("virtual" if defs else "declared"), defs, via
        if len(defs) == 1:
            return "exact", defs, via
        if len(defs) > 1:
            return "overloaded", defs, via
        decl = rows[0]
        return "declared", [], f"{via} (declared at {decl['path']}:{decl['start_line']}, no definition indexed)"

    def _free_lookup(self, name: str, chain: list[str], n_args: int, caller_path: str = ""):
        for prefix in chain:
            rows = [r for r in self.by_qname.get(_join(prefix, name), []) if not r["class_qname"]]
            # anonymous-namespace members are visible from the enclosing scope, same file only
            rows += [r for r in self.by_qname.get(_join(prefix, "(anonymous)", name), [])
                     if r["path"] == caller_path]
            if rows:
                return self._dispatch("", "", rows, n_args, False)[:2] + (rows[0]["qname"],)
        return None

    def _receiver_type(self, call: dict, caller: dict, chain: list[str]) -> tuple[str | None, str]:
        """(repo class qname, normalised type) of a member call's receiver.

        Returns (None, "") when the type is unknown (auto, complex expression, template
        parameter...), so the caller falls back to name matching and labels the edge as such.
        Returns (None, type) only when the type is known to be non-repo (std::, primitive).
        """
        raw = self._type_of_chain(call["receiver"] or "", call["receiver_type"] or "", caller, chain)
        if not raw:
            return None, ""
        norm = normalize_type(raw)
        cls = self.resolve_class(norm, chain)
        if cls:
            return cls, norm
        return None, norm if _is_known_external(norm) else ""

    def _type_of_chain(self, expr: str, head_type: str, caller: dict, chain: list[str],
                       _depth: int = 0) -> str:
        """Raw declared type of `a`, `a.b`, `a->b.c` using local, field and element types."""
        if not _SIMPLE_CHAIN.match(expr) or _depth > 3:
            return ""
        parts = re.split(r"\.|->", expr)
        t = head_type
        if not t and caller["class_qname"]:
            for c in self.ancestors(caller["class_qname"]):
                t = self.classes.get(c, {}).get("fields", {}).get(parts[0], "")
                if t:
                    break
        if t.startswith("@elemexpr:"):
            t = _element_type(self._type_of_chain(t[10:], "", caller, chain, _depth + 1))
        elif t.startswith("@elemtype:"):
            t = _element_type(t[10:])
        for p in parts[1:]:
            if not t:
                return ""
            cls = self.resolve_class(normalize_type(t), chain)
            if not cls:
                return t  # e.g. std::vector: chain leaves the repo here
            t = next((self.classes[c]["fields"][p] for c in self.ancestors(cls)
                      if p in self.classes.get(c, {}).get("fields", {})), "")
        return t

    def resolve_call(self, call: dict, caller: dict) -> tuple[str, list[int], str]:
        kind, name, n = call["kind"], call["name"], call["n_args"] or 0
        cls = caller["class_qname"]
        chain = ([cls] if cls else []) + _prefixes(caller["namespace"])
        if cls:
            chain += [p for p in _prefixes(cls.rpartition("::")[0]) if p not in chain]

        if call["is_local_callable"]:
            return "local", [], "local variable (lambda/functor)"
        if kind == "indirect":
            return "indirect", [], ""

        if kind in ("this", "free") and cls:
            hit = self.lookup_method(cls, name)
            if hit:
                return self._dispatch(hit[0], name, hit[1], n, allow_virtual=True)

        if kind == "free":
            hit = self._free_lookup(name, chain, n, caller["path"])
            if hit:
                return hit
            ctor = self.resolve_class(name, chain)
            if ctor:
                rows = self.methods.get(ctor, {}).get(ctor.split("::")[-1], [])
                return self._dispatch(ctor, ctor.split("::")[-1], rows, n, False) if rows \
                    else ("exact", [], f"{ctor} (implicit constructor)")
            rows = [r for r in self.free_by_name.get(name, []) if r["is_definition"]]
            if len(rows) == 1:
                return "likely", [rows[0]["id"]], "name match outside caller's namespaces"
            if rows:
                return "ambiguous", [r["id"] for r in rows], f"{len(rows)} free functions named {name}"
            return "external", [], ""

        if kind in ("qualified", "construct"):
            q = call["qualifier"] or ""
            if q == "std" or q.startswith("std::"):
                return "external", [], ""
            full = _join(q, name)
            target_cls = self.resolve_class(full, chain)  # `new Foo` / `Foo::Foo` / `ns::Foo(...)`
            if target_cls:
                rows = self.methods.get(target_cls, {}).get(target_cls.split("::")[-1], [])
                if rows:
                    return self._dispatch(target_cls, name, rows, n, False)
                return "exact", [], f"{target_cls} (implicit constructor)"
            owner = self.resolve_class(q, chain) if q else None
            if owner:
                hit = self.lookup_method(owner, name)
                if hit:  # Class::method() is a static or explicitly non-virtual call
                    return self._dispatch(hit[0], name, hit[1], n, allow_virtual=False)
            hit = self._free_lookup(full, chain, n, caller["path"]) if q else None
            if hit:
                return hit
            suffix = "::" + full
            rows = [r for r in self.funcs.values() if r["is_definition"] and r["name"] == name
                    and r["qname"].endswith(suffix)] if q else []
            if len(rows) == 1:
                return "likely", [rows[0]["id"]], "suffix match"
            if rows:
                return "ambiguous", [r["id"] for r in rows], f"{len(rows)} matches for {full}"
            return "external", [], ""

        if kind in ("member", "this"):
            rcls, rtype = (cls, cls) if kind == "this" else self._receiver_type(call, caller, chain)
            if rcls:
                hit = self.lookup_method(rcls, name)
                if hit:
                    return self._dispatch(hit[0], name, hit[1], n, allow_virtual=True)
                return "external", [], f"receiver type {rcls}; method not in repo (inherited from external base?)"
            if rtype:  # only set when the type is known to be non-repo (std::, primitive)
                return "external", [], f"receiver type {rtype}"
            cands = self._arity_filter(self.methods_by_name.get(name, []), n)
            if not cands:
                return "external", [], "receiver type unknown; no repo method with this name"
            roots = {self.family_root(c["class_qname"], name) for c in cands}
            defs = [c["id"] for c in cands if c["is_definition"]]
            if len(roots) == 1:
                root = _join(next(iter(roots)), name)
                return "likely", defs, f"receiver type unknown; all candidates are {root} or its overrides"
            if len(defs) == 1:
                return "likely", defs, "receiver type unknown; single repo method with this name"
            return "ambiguous", defs, f"receiver type unknown; {len(defs)} unrelated methods named {name}"

        return "external", [], ""

    # ---------------------------------------------------------------- run
    def run(self) -> dict[str, int]:
        self._load()
        self._canonicalise_functions()
        self._merge_declarations()
        self.conn.execute("DELETE FROM call_targets")
        counts: Counter = Counter()
        updates, targets = [], []
        for call in self.conn.execute("SELECT * FROM calls").fetchall():
            call = dict(call)
            caller = self.funcs[call["caller_id"]]
            resolution, ids, via = self.resolve_call(call, caller)
            counts[resolution] += 1
            updates.append((resolution, via, call["id"]))
            targets.extend((call["id"], i) for i in ids)
        self.conn.executemany("UPDATE calls SET resolution = ?, via = ? WHERE id = ?", updates)
        self.conn.executemany("INSERT OR IGNORE INTO call_targets VALUES (?, ?)", targets)
        return dict(counts.most_common())
