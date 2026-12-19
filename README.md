# codelens

Function-level facts for C++ repos, so you can debug code you didn't write line by line
(including AI-generated code) without relying on an LLM's prose about it.

**Principle:** the tool states *facts with `file:line` evidence* and labels how sure it is.
Your debugging technique decides what to ask; the code only does the bookkeeping.

## Setup

```bash
conda activate codelens          # Python 3.11 env created for this project
pip install -e ".[dev]"
```

## Use

```bash
codelens index ~/code/myrepo                      # first run parses everything; later runs only changed files
cd ~/code/myrepo
codelens show Pipeline::run                       # fact card
codelens show src/image.cpp:10                    # same, from a stack-trace location
codelens tree main --depth 4                      # what it calls
codelens tree ImageLoader::load --up              # who reaches it
codelens path main ImageLoader::validate          # shortest call chain, each hop labelled
codelens effects run_default                      # throws / file IO / locks / env reachable below
codelens code Blur::apply --context 3             # the source itself
codelens flow main --open                         # interactive call-flow diagram (HTML)
codelens flow ImageLoader::load --up              # ... of everything that reaches it
codelens search cache
codelens stats                                    # how well calls resolved + files that parsed badly
```

Every command accepts `--json`; Phase 2 agent tools will be built on that.

A fact card (`codelens show Pipeline::run` on the test fixture):

```
cvlite::Pipeline::run
  Image run(const std::string& path)
  src/pipeline.cpp:14-23  (10 lines)
  member of cvlite::Pipeline  (src/pipeline.cpp:9)
  doc: Runs every stage in order. Returns an empty image if loading failed.

  calls (3 in repo, 0 external)
    L17    loader.load  -> cvlite::ImageLoader::load  src/image.cpp:7
    L18    img.empty    -> cvlite::Image::empty  include/image.h:12
    L20    s->apply     -> cvlite::Resize::apply  src/stages.cpp:15  [virtual]
                        -> cvlite::Blur::apply  src/stages.cpp:26
                           (cvlite::Stage::apply)
  called by (1)
    run_default  src/pipeline.cpp:38

  throws
    (no throw in this body)
  may propagate from callees (not try/catch-aware):
    std::runtime_error("cannot open " + path)  at src/image.cpp:10  via cvlite::ImageLoader::load
    std::invalid_argument("kernel must be positive")  at src/stages.cpp:28  via cvlite::Blur::apply
  side effects (rule-based, see signals.py)
    L15    locking   std::lock_guard
  reachable below: file_io, locking
  returns at: L18, L22
```

## Interactive flow diagram

`codelens flow <fn | file:line>` writes one self-contained HTML file to `.codelens/flow/`.
It needs no server and no network, so you can open it offline or attach it to a ticket.

- **Layout:** callers on the left, callees on the right. Edge style shows how each call was resolved (same table as below).
- **Expand and collapse:** click `+N` on a box. The file embeds `--extra` levels beyond `--depth`; `…` means more exists than was embedded.
- **Big graphs:** these open partly, about 40 functions. Use `+N` or the depth buttons to see more.
- **Click a function:** the side panel shows signature, doc, calls with their resolution, throws and side effects. It also shows the shortest path from the root and the source, where call lines are highlighted and clickable.
- **Effect chips** (`throws`, `file_io`, `locking`, …): highlight functions with that effect in red, and everything that can reach them in amber. This answers "where can this exception or blocking I/O come from below here?"
- **Search** (`/`), **Focus here** (re-root on a function), and **guessed edges** (show the `likely`/`ambiguous` guesses).

Options: `--up`, `--depth 3`, `--extra 3`, `--max-nodes 500`, `--weak`, `-o file.html`, `--open`, and `--json` for the raw graph.

## How sure is each edge?

| resolution | meaning |
|---|---|
| `exact` | one definition, found via declared type, scope, or qualification |
| `virtual` | typed receiver, virtual method: the method plus all overrides in the repo |
| `overloaded` | several same-named definitions survive the argument-count filter |
| `likely` | receiver type unknown; the name matches one method or one override family |
| `ambiguous` | receiver type unknown; unrelated methods share the name (all listed) |
| `declared` | declared in the repo, no definition indexed |
| `local` / `indirect` | lambda or functor / call through an expression |
| `external` | not defined in the repo (std, libc, third-party, macros) |

`tree`, `path` and `effects` follow only `exact`/`virtual`/`overloaded` by default. Pass `--weak` to include guesses.

## Layout

```
codelens/parser_cpp.py   tree-sitter -> per-file facts (syntax only; no global knowledge)
codelens/signals.py      side-effect rules. Add your codebase's logging/RPC/DB wrappers here
codelens/indexer.py      incremental indexing + global call resolution
codelens/flow.py         subgraph + facts -> flow_template.html (layout and interaction in plain JS)
codelens/query.py        read API (CLI now, agent tools later)
codelens/store.py        SQLite schema; index is a cache at <repo>/.codelens/index.db
tests/fixtures/mini_pipeline   hand-checked ground truth; add a case for every pattern you fix
```

## Handled real-world C++ patterns
Out-of-line methods (doc and default args merged from the header), anonymous namespaces,
templates, range-for over `vector<unique_ptr<Base>>` (virtual dispatch), `this->field.method()`
chains, export macros (`class FOO_API X`), thread-safety annotations (`GUARDED_BY`),
`#if` splitting a construct (re-parsed with all branches merged), gtest `TEST`/`TEST_F` bodies.
Use `--strip-macro NAME` for other macros in your codebase that confuse the parser (it's remembered).

## Known limits (reported, not hidden)
- No compiler: `auto x = f();` receivers, call-result receivers (`a().b()`), and typedef/alias types fall back to `likely`/`ambiguous`.
- Overloads are separated only by argument count.
- Function-defining macros other than gtest are skipped.
- Reachable throws ignore `try/catch`.
- Upgrade path for exact resolution: libclang/clangd with `compile_commands.json`.

Benchmark: leveldb (28k lines, 133 files) indexes in about 0.7s, and an unchanged re-index parses 0 files.
Edges: 50% exact, 9% virtual, 3% overloaded, 4% likely or ambiguous, 34% external (mostly assert/gtest macros and std).

## Roadmap
- **Phase 1 (RAG):** embed each fact card plus its code; use hybrid BM25 + vector search; evaluate on 30–50 hand-written questions with known answers.
- **Phase 2 (agent):** expose `query.py` as tools; input is a stack trace or log line, output is a call path where every claim cites `file:line`, checked by a verifier.
