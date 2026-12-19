"""codelens command line.

  codelens index  <repo>                 build / incrementally update the index
  codelens show   <fn | file:line>       fact card for one function
  codelens callers / callees <fn>        direct edges
  codelens tree   <fn> [--up] [--depth]  call tree (down = what it calls, up = who reaches it)
  codelens path   <from> <to>            shortest call chain between two functions
  codelens effects <fn>                  throws / side effects reachable below a function
  codelens code   <fn>                   print the source of a function
  codelens flow   <fn> [--up] [--open]   interactive call-flow diagram (self-contained HTML)
  codelens search <text>                 substring search over names, signatures, docs
  codelens stats                         index summary, incl. how well calls resolved

Every command takes --json for machine (agent) consumption.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .indexer import index_repo
from .query import CodeIndex, find_db

RES_NOTE = {
    "exact": "", "virtual": "virtual", "overloaded": "overloaded", "likely": "LIKELY",
    "ambiguous": "AMBIGUOUS", "declared": "declared-only", "local": "local", "external": "",
    "indirect": "indirect",
}


class UserError(Exception):
    pass


def _open(args) -> CodeIndex:
    db = Path(args.db) if args.db else find_db(".")
    if db is None or not db.exists():
        raise UserError("no index found here. Run `codelens index <repo>` first, or pass --db.")
    return CodeIndex(db)


def _resolve(ix: CodeIndex, ref: str, pick: int | None) -> dict:
    m = re.match(r"^(.+):(\d+)$", ref)
    if m and "::" not in m.group(1):
        hit = ix.at(m.group(1), int(m.group(2)))
        if not hit:
            raise UserError(f"no indexed function contains {ref}")
        return hit
    hits = ix.find(ref)
    if not hits:
        raise UserError(f"no function matches '{ref}'. Try `codelens search {ref}`.")
    if len(hits) > 1 and pick is None:
        lines = [f"'{ref}' matches {len(hits)} functions; re-run with --pick N:"]
        lines += [f"  [{i}] {h['qname']}  {h['file']}:{h['line']}" for i, h in enumerate(hits)]
        raise UserError("\n".join(lines))
    return hits[pick or 0]


def _loc(f: dict) -> str:
    return f"{f['file']}:{f['line']}"


# ----------------------------------------------------------------- renderers
def render_card(c: dict) -> str:
    out = [c["qname"] + ("   [" + " ".join(c["specifiers"]) + "]" if c["specifiers"] else ""),
           f"  {c['signature']}",
           f"  {c['file']}:{c['line']}-{c['end_line']}  ({c['end_line'] - c['line'] + 1} lines)"]
    if c["class"]:
        bases = f" : {', '.join(c['class']['bases'])}" if c["class"]["bases"] else ""
        out.append(f"  member of {c['class']['qname']}{bases}  ({c['class']['file']}:{c['class']['line']})")
    for d in c["declarations"]:
        out.append(f"  declared at {_loc(d)}")
    if c["doc"]:
        src = f"  (from {c['doc_source']})" if c["doc_source"] and not c["doc_source"].startswith(c["file"]) else ""
        out.append("  doc: " + c["doc"].replace("\n", "\n       ") + src)

    internal = [x for x in c["calls"] if x["resolution"] != "external"]
    external = [x for x in c["calls"] if x["resolution"] == "external"]
    out.append(f"\n  calls ({len(internal)} in repo, {len(external)} external)")
    w = max([len(x["text"]) for x in internal] + [10])
    for x in internal:
        note = RES_NOTE.get(x["resolution"], x["resolution"])
        tag = f"  [{note}]" if note else ""
        if not x["targets"]:
            out.append(f"    L{x['line']:<5} {x['text']:<{w}}  -> {x['via'] or '?'}{tag}")
        for i, t in enumerate(x["targets"]):
            lhs = f"L{x['line']:<5} {x['text']:<{w}}" if i == 0 else " " * (w + 7)
            out.append(f"    {lhs}  -> {t['qname']}  {_loc(t)}{tag if i == 0 else ''}")
        if x["resolution"] in ("virtual", "likely", "ambiguous") and x["via"]:
            out.append(f"    {'':<{w + 7}}     ({x['via']})")
    if external:
        names = sorted({x["text"] for x in external})
        out.append("    external: " + ", ".join(names))

    out.append(f"\n  called by ({len(c['callers'])})")
    for x in c["callers"]:
        note = RES_NOTE.get(x["resolution"], x["resolution"])
        out.append(f"    {x['caller']['qname']}  {x['caller']['file']}:{x['line']}" + (f"  [{note}]" if note else ""))
    if not c["callers"]:
        out.append("    (none found: entry point, callback, or called via pointer/macro)")

    out.append("\n  throws")
    for t in c["throws"]:
        out.append(f"    L{t['line']:<5} {t['text']}")
    if not c["throws"]:
        out.append("    (no throw in this body)")
    if c["reachable_throws"]:
        out.append("  may propagate from callees (not try/catch-aware):")
        for t in c["reachable_throws"]:
            out.append(f"    {t['text']}  at {t['at']}  via {' -> '.join(t['path'][1:])}")

    out.append("\n  side effects (rule-based, see signals.py)")
    for s in c["signals"]:
        out.append(f"    L{s['line']:<5} {s['category']:<9} {s['evidence']}")
    if not c["signals"]:
        out.append("    (none in this body)")
    below = [k for k in c["reachable_signal_categories"]]
    if below:
        out.append(f"  reachable below: {', '.join(below)}   (codelens effects for paths)")
    if c["returns_at"]:
        out.append("\n  returns at: " + ", ".join(f"L{r}" for r in c["returns_at"]))
    return "\n".join(out)


def render_tree(node: dict, up: bool, indent: str = "", last: bool = True, root: bool = True) -> list[str]:
    f = node["function"]
    if root:
        lines = [f"{f['qname']}  {_loc(f)}"]
    else:
        branch = "└─ " if last else "├─ "
        note = RES_NOTE.get(node.get("resolution", ""), "")
        extra = (f"  [{note}]" if note else "") + ("  (cycle)" if node.get("cycle") else "") + \
            ("  ..." if node.get("truncated") else "")
        where = f"{f['file']}:{node['line']}" if up else _loc(f)
        lines = [f"{indent}{branch}L{node['line']} {f['qname']}  {where}{extra}"] if not up else \
            [f"{indent}{branch}{f['qname']}  calls at {where}{extra}"]
        indent += "   " if last else "│  "
    kids = node["children"]
    for i, k in enumerate(kids):
        lines += render_tree(k, up, indent, i == len(kids) - 1, False)
    return lines


def _brief_line(f: dict) -> str:
    return f"{f['qname']}  {_loc(f)}\n    {f['signature']}"


# ----------------------------------------------------------------- commands
def cmd_index(args):
    rep = index_repo(args.repo, args.db, args.exclude, args.strip_macro or None,
                     log=(lambda m: print(m, file=sys.stderr)) if not args.json else (lambda m: None))
    if args.json:
        return rep.__dict__
    total = sum(rep.resolution.values()) or 1
    res = "  ".join(f"{k} {v} ({100 * v / total:.0f}%)" for k, v in rep.resolution.items())
    return (f"indexed {rep.root}\n  db: {rep.db}\n"
            f"  files: {rep.files_seen} seen, {rep.files_parsed} parsed, {rep.files_unchanged} unchanged,"
            f" {rep.files_removed} removed\n  functions: {rep.functions}   calls: {rep.calls}\n"
            f"  call resolution: {res}\n  took {rep.seconds}s")


def cmd_show(args):
    ix = _open(args)
    c = ix.card(_resolve(ix, args.name, args.pick)["id"])
    return c if args.json else render_card(c)


def cmd_callers(args):
    ix = _open(args)
    rows = ix.callers(_resolve(ix, args.name, args.pick)["id"])
    if args.json:
        return rows
    return "\n".join(f"{r['caller']['qname']}  {r['caller']['file']}:{r['line']}  {r['resolution']}"
                     for r in rows) or "(no callers found)"


def cmd_callees(args):
    ix = _open(args)
    rows = ix.callees(_resolve(ix, args.name, args.pick)["id"])
    if args.json:
        return rows
    out = []
    for r in rows:
        tgt = ", ".join(f"{t['qname']} ({_loc(t)})" for t in r["targets"]) or r["via"] or "-"
        out.append(f"L{r['line']:<5} {r['text']:<30} {r['resolution']:<10} {tgt}")
    return "\n".join(out)


def cmd_tree(args):
    ix = _open(args)
    t = ix.tree(_resolve(ix, args.name, args.pick)["id"], args.depth, args.up, args.weak)
    return t if args.json else "\n".join(render_tree(t, args.up))


def cmd_path(args):
    ix = _open(args)
    a, b = _resolve(ix, args.src, args.pick), _resolve(ix, args.dst, args.pick_to)
    hops = ix.path(a["id"], b["id"], args.depth, args.weak)
    if args.json:
        return hops
    if not hops:
        hint = "" if args.weak else " (try --weak to also follow likely/ambiguous edges)"
        return f"no call path from {a['qname']} to {b['qname']} within depth {args.depth}{hint}"
    out = []
    for i, h in enumerate(hops):
        f = h["function"]
        if i == 0:
            out.append(f"{f['qname']}  {_loc(f)}")
        else:
            prev = hops[i - 1]["function"]
            note = RES_NOTE.get(h["resolution"], "")
            out.append(f"  └─ calls at {prev['file']}:{h['called_at_line']}" + (f" [{note}]" if note else ""))
            out.append(f"{'   ' * 0}{f['qname']}  {_loc(f)}")
    return "\n".join(out)


def cmd_effects(args):
    ix = _open(args)
    f = _resolve(ix, args.name, args.pick)
    e = ix.reachable_effects(f["id"], args.depth, args.weak)
    if args.json:
        return e
    out = [f"reachable from {f['qname']} ({e['functions_searched']} functions, depth <= {args.depth},"
           f" edges: {', '.join(e['edges_used'])})", "", "throws (not try/catch-aware):"]
    for t in e["throws"]:
        out.append(f"  {t['text']}\n    at {t['at']}   path: {' -> '.join(t['path'])}")
    if not e["throws"]:
        out.append("  (none)")
    out.append("\nside effects:")
    for cat in sorted({s["category"] for s in e["signals"]}):
        out.append(f"  {cat}")
        for s in (s for s in e["signals"] if s["category"] == cat):
            out.append(f"    {s['evidence']}  at {s['at']}   path: {' -> '.join(s['path'])}")
    if not e["signals"]:
        out.append("  (none)")
    return "\n".join(out)


def cmd_code(args):
    ix = _open(args)
    f = _resolve(ix, args.name, args.pick)
    src = ix.source(f["id"], args.context)
    return {"function": f, "source": src} if args.json else f"// {_loc(f)}\n{src}"


def cmd_flow(args):
    import webbrowser

    from .flow import build_flow, default_output, render_html
    ix = _open(args)
    f = _resolve(ix, args.name, args.pick)
    data = build_flow(ix, f["id"], depth=args.depth, up=args.up, extra_levels=args.extra,
                      max_nodes=args.max_nodes, weak=args.weak)
    if args.json:
        return data
    out = Path(args.output) if args.output else default_output(ix.db_path, f["qname"], args.up)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(data))
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    note = f" (capped at {args.max_nodes}; raise --max-nodes)" if data["capped"] else ""
    return (f"wrote {out}\n  {len(data['nodes'])} functions, {len(data['edges'])} edges embedded{note};"
            f" opens at depth {args.depth}, expandable to {data['embed_depth']}")


def cmd_search(args):
    ix = _open(args)
    rows = ix.search(args.text, args.limit)
    return rows if args.json else ("\n".join(_brief_line(r) for r in rows) or "(no matches)")


def cmd_stats(args):
    s = _open(args).stats()
    if args.json:
        return s
    total = sum(s["resolution"].values()) or 1
    res = "\n".join(f"    {k:<11} {v:>7}  {100 * v / total:5.1f}%" for k, v in s["resolution"].items())
    out = (f"root: {s['root']}\nindexed at: {s['indexed_at']}\nfiles: {s['files']}  lines: {s['lines']}\n"
           f"classes: {s['classes']}  functions: {s['functions']}  calls: {s['calls']}\n"
           f"  call resolution:\n{res}")
    if s["strip_macros"]:
        out += "\nstripped macros: " + ", ".join(s["strip_macros"])
    if s["files_with_parse_errors"]:
        out += "\nfiles with parse errors (facts there may be incomplete):"
        for f in s["files_with_parse_errors"]:
            out += f"\n    {f['parse_errors']:>4}  {f['path']}" + ("  (#if branches merged)" if f["conditionals_merged"] else "")
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="codelens", description="Function-level facts for C++ repos.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="index database (default: nearest .codelens/index.db)")
    common.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help_):
        sp = sub.add_parser(name, parents=[common], help=help_)
        sp.set_defaults(fn=fn)
        return sp

    sp = add("index", cmd_index, "build or update the index")
    sp.add_argument("repo")
    sp.add_argument("--exclude", action="append", default=[], help="glob of dirs/files to skip (repeatable)")
    sp.add_argument("--strip-macro", action="append", metavar="NAME",
                    help="macro to blank before parsing, e.g. MYLIB_API or MY_ANNOTATION (repeatable, remembered)")

    for name, fn, help_ in (("show", cmd_show, "fact card"), ("callers", cmd_callers, "direct callers"),
                            ("callees", cmd_callees, "direct callees"), ("code", cmd_code, "print source"),
                            ("tree", cmd_tree, "call tree"), ("effects", cmd_effects, "reachable throws/effects")):
        sp = add(name, fn, help_)
        sp.add_argument("name", help="function name, Class::method, qualified name, or file:line")
        sp.add_argument("--pick", type=int, help="choose among multiple matches")
        if name in ("tree", "effects"):
            sp.add_argument("--depth", type=int, default=3 if name == "tree" else 8)
            sp.add_argument("--weak", action="store_true", help="also follow likely/ambiguous edges")
        if name == "tree":
            sp.add_argument("--up", action="store_true", help="show callers instead of callees")
        if name == "code":
            sp.add_argument("--context", type=int, default=0)

    sp = add("path", cmd_path, "shortest call chain between two functions")
    sp.add_argument("src")
    sp.add_argument("dst")
    sp.add_argument("--depth", type=int, default=12)
    sp.add_argument("--weak", action="store_true")
    sp.add_argument("--pick", type=int)
    sp.add_argument("--pick-to", type=int)

    sp = add("flow", cmd_flow, "interactive call-flow diagram (HTML)")
    sp.add_argument("name", help="function name, Class::method, qualified name, or file:line")
    sp.add_argument("--pick", type=int)
    sp.add_argument("--up", action="store_true", help="who calls it, instead of what it calls")
    sp.add_argument("--depth", type=int, default=3, help="levels expanded when the page opens")
    sp.add_argument("--extra", type=int, default=3, help="further levels embedded, expandable by click")
    sp.add_argument("--max-nodes", type=int, default=500)
    sp.add_argument("--weak", action="store_true", help="start with guessed edges shown")
    sp.add_argument("-o", "--output", help="HTML path (default: .codelens/flow/<function>.html)")
    sp.add_argument("--open", action="store_true", help="open in the default browser")

    sp = add("search", cmd_search, "search names/signatures/docs")
    sp.add_argument("text")
    sp.add_argument("--limit", type=int, default=30)

    add("stats", cmd_stats, "index summary")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = args.fn(args)
    except UserError as e:
        print(str(e), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
