"""Plain data records produced by language parsers.

Parsers only see one file at a time, so everything here is *syntactic*:
names are as written in the source. Cross-file resolution (which function a
call actually lands in) happens later in `indexer.py`.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CallSite:
    line: int
    text: str            # callee expression as written, e.g. "loader.load", "std::getenv"
    name: str            # last identifier, e.g. "load"
    kind: str            # free | qualified | this | member | construct | indirect
    qualifier: str = ""  # for qualified calls: "std", "cvlite::Resize"
    receiver: str = ""   # for member calls: "loader", "s", "out.pixels"
    receiver_type: str = ""  # declared type of receiver if it is a local/param, else ""
    n_args: int = 0
    is_local_callable: bool = False  # callee is a local variable (lambda / functor)


@dataclass
class Signal:
    category: str   # file_io, network, locking, env, process, alloc, stdio, abort ...
    evidence: str   # the exact token that triggered the rule
    line: int


@dataclass
class FunctionFacts:
    qname: str                 # fully qualified as far as syntax tells us
    name: str
    owner: str                 # enclosing class (qualified) or qualifier from out-of-line def; "" for free
    owner_is_class: bool       # True when defined lexically inside a class body
    namespace: str             # enclosing namespaces, e.g. "cvlite::(anonymous)"
    signature: str
    params: str
    min_args: int
    max_args: int              # -1 means variadic
    start_line: int
    end_line: int
    is_definition: bool
    doc: str = ""
    body_hash: str = ""
    specifiers: list[str] = field(default_factory=list)  # virtual, static, const, override, pure, template...
    calls: list[CallSite] = field(default_factory=list)
    throws: list[tuple[int, str]] = field(default_factory=list)
    returns: list[int] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)


@dataclass
class ClassFacts:
    qname: str
    name: str
    kind: str                  # class | struct | union
    bases: list[str]
    start_line: int
    end_line: int
    doc: str = ""
    fields: dict[str, str] = field(default_factory=dict)  # member name -> declared type


@dataclass
class FileFacts:
    path: str
    functions: list[FunctionFacts] = field(default_factory=list)
    classes: list[ClassFacts] = field(default_factory=list)
    includes: list[str] = field(default_factory=list)
    parse_errors: int = 0            # tree-sitter ERROR/MISSING nodes after recovery
    conditionals_merged: bool = False  # True if #if branches were parsed together
