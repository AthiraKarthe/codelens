"""C++ fact extraction with tree-sitter.

One file in, `FileFacts` out. No type checking and no include resolution: we only
record what the syntax proves, plus the declared types of locals/params so the
indexer can resolve `obj.method()` calls without a compiler.

Known blind spots (by design, reported rather than guessed):
  * macros that expand to function definitions (e.g. gtest TEST()) are skipped
  * `auto` receivers have unknown type
  * overloads are separated only by argument count
"""
from __future__ import annotations

import hashlib
import re

import tree_sitter_cpp
from tree_sitter import Language, Node, Parser

from . import signals
from .model import CallSite, ClassFacts, FileFacts, FunctionFacts, Signal

# Bump whenever extraction logic changes: forces a full re-parse of existing indexes.
PARSER_VERSION = "cpp-5"

LANGUAGE = Language(tree_sitter_cpp.language())
_PARSER = Parser(LANGUAGE)

CLASS_NODES = {"class_specifier", "struct_specifier", "union_specifier"}
DECLARATOR_WRAPPERS = {
    "pointer_declarator", "reference_declarator", "parenthesized_declarator",
    "attributed_declarator", "init_declarator", "array_declarator",
}
CASTS = {"static_cast", "dynamic_cast", "reinterpret_cast", "const_cast"}
CONTAINER_NODES = {
    "translation_unit", "declaration_list", "linkage_specification", "preproc_if",
    "preproc_ifdef", "preproc_else", "preproc_elif", "preproc_elifdef", "ERROR",
    "export_declaration",
}

_TEMPLATE_ARGS = re.compile(r"<[^<>]*>")
_WS = re.compile(r"\s+")
_SMART_PTR = re.compile(
    r"^(?:std::)?(?:unique_ptr|shared_ptr|weak_ptr|optional|reference_wrapper)<(.*)>$"
)


# Export/visibility macros (`class LEVELDB_EXPORT Slice {`, `MYLIB_API void f();`) make
# tree-sitter misparse whole classes. We blank them with spaces before parsing, so byte
# offsets and line numbers are unchanged.
_CLASS_HEAD_MACRO = re.compile(
    rb"\b(?:class|struct)\s+([A-Z][A-Z0-9_]{2,})\s+(?=[A-Za-z_][\w:]*\s*(?:final\s*)?[:{<])")
_DECL_MACRO = re.compile(rb"^[ \t]*([A-Z][A-Z0-9_]*_(?:EXPORT|API|DLL|PUBLIC|EXTERN))\b", re.M)
GTEST_MACROS = {"TEST", "TEST_F", "TEST_P", "TYPED_TEST", "TYPED_TEST_P"}
GTEST_FIXTURE_MACROS = {"TEST_F", "TEST_P", "TYPED_TEST", "TYPED_TEST_P"}


# Clang/Abseil thread-safety annotations: `std::deque<W*> q_ GUARDED_BY(mu_);`
_ANNOTATION_MACRO = re.compile(
    rb"\b(?:[A-Z][A-Z0-9]*_)?(?:GUARDED_BY|PT_GUARDED_BY|ACQUIRED_AFTER|ACQUIRED_BEFORE|REQUIRES"
    rb"|REQUIRES_SHARED|ACQUIRE|ACQUIRE_SHARED|RELEASE|RELEASE_SHARED|TRY_ACQUIRE|EXCLUDES"
    rb"|ASSERT_CAPABILITY|RETURN_CAPABILITY|NO_THREAD_SAFETY_ANALYSIS|EXCLUSIVE_LOCKS_REQUIRED"
    rb"|SHARED_LOCKS_REQUIRED|LOCKS_EXCLUDED|LOCK_RETURNED|LOCKABLE|SCOPED_LOCKABLE|CAPABILITY"
    rb"|SCOPED_CAPABILITY|EXCLUSIVE_LOCK_FUNCTION|SHARED_LOCK_FUNCTION|UNLOCK_FUNCTION"
    rb"|EXCLUSIVE_TRYLOCK_FUNCTION|SHARED_TRYLOCK_FUNCTION)\b"
    rb"(?:\s*\((?:[^()]|\([^()]*\))*\))?")
_CONDITIONAL_DIRECTIVE = re.compile(rb"^[ \t]*#[ \t]*(?:if|ifdef|ifndef|elif|else|endif)\b.*$", re.M)


def _blank(src: bytes, spans) -> bytes:
    buf = bytearray(src)
    for a, b in spans:
        buf[a:b] = bytes(32 if ch != 10 else 10 for ch in buf[a:b])  # keep newlines
    return bytes(buf)


def neutralize_macros(src: bytes, extra: tuple[str, ...] = ()) -> bytes:
    spans = [m.span(1) for m in _CLASS_HEAD_MACRO.finditer(src)]
    spans += [m.span(1) for m in _DECL_MACRO.finditer(src)]
    spans += [m.span() for m in _ANNOTATION_MACRO.finditer(src)]
    for name in extra:
        pat = rb"\b" + re.escape(name.encode()) + rb"\b(?:\s*\((?:[^()]|\([^()]*\))*\))?"
        spans += [m.span() for m in re.finditer(pat, src)]
    return _blank(src, spans)


def without_conditionals(src: bytes) -> bytes:
    """Blank #if/#else/#endif lines, keeping every branch's code (same offsets)."""
    return _blank(src, [m.span() for m in _CONDITIONAL_DIRECTIVE.finditer(src)])


def count_errors(node: Node) -> int:
    if not node.has_error:
        return 0
    n = 1 if (node.type == "ERROR" or node.is_missing) else 0
    return n + sum(count_errors(c) for c in node.children if c.has_error)


def text(n: Node | None) -> str:
    return n.text.decode("utf8", "replace") if n is not None else ""


def collapse(s: str) -> str:
    return _WS.sub(" ", s).strip()


def strip_templates(s: str) -> str:
    prev = None
    while prev != s:
        prev, s = s, _TEMPLATE_ARGS.sub("", s)
    return s


def norm_name(s: str) -> str:
    """'::cvlite::Foo<int>::bar' -> 'cvlite::Foo::bar'"""
    s = strip_templates(collapse(s)).replace(" ", "")
    return s[2:] if s.startswith("::") else s


def normalize_type(t: str) -> str:
    """Reduce a declared type to the class name we would look up.

    'const std::unique_ptr<cvlite::Stage>&' -> 'cvlite::Stage'
    'std::lock_guard<std::mutex>'           -> 'std::lock_guard'
    """
    t = collapse(t)
    for word in ("const ", "volatile ", "struct ", "class ", "typename ", "mutable "):
        t = t.replace(word, "")
    t = t.replace("&", "").replace("*", "").strip()
    if t.startswith("::"):
        t = t[2:]
    m = _SMART_PTR.match(t)
    if m:
        return normalize_type(m.group(1))
    return norm_name(t)


def _inner(n: Node) -> Node | None:
    # reference_declarator has no "declarator" field; its target is the last named child
    inner = n.child_by_field_name("declarator")
    if inner is None and n.named_children:
        inner = n.named_children[-1]
    return inner


def unwrap_declarator(n: Node | None) -> Node | None:
    """Peel pointer/reference/init wrappers until we reach the core declarator."""
    while n is not None and n.type in DECLARATOR_WRAPPERS:
        n = _inner(n)
    return n


def find_function_declarator(n: Node | None) -> Node | None:
    while n is not None and n.type != "function_declarator":
        if n.type not in DECLARATOR_WRAPPERS:
            return None
        n = _inner(n)
    return n


def declared_name(n: Node | None) -> str:
    """Identifier introduced by a (variable) declarator, or ''."""
    n = unwrap_declarator(n)
    if n is not None and n.type == "function_declarator":  # most vexing parse: `T x(args);`
        n = unwrap_declarator(n.child_by_field_name("declarator"))
    if n is not None and n.type in ("identifier", "field_identifier"):
        return text(n)
    return ""


def clean_comment(c: str) -> str:
    c = c.strip()
    if c.startswith("/*"):
        c = c[2:-2] if c.endswith("*/") else c[2:]
        lines = [ln.strip().lstrip("*").strip() for ln in c.splitlines()]
    else:
        lines = [c.lstrip("/").lstrip("!").strip()]
    return "\n".join(ln for ln in lines if ln)


def leading_doc(node: Node) -> str:
    """Comments immediately above `node` (no blank line, not trailing another statement)."""
    out: list[str] = []
    expected = node.start_point.row
    prev = node.prev_sibling
    while prev is not None and prev.type == "comment" and prev.end_point.row >= expected - 1:
        before = prev.prev_sibling
        if before is not None and before.end_point.row == prev.start_point.row:
            break  # trailing comment of the previous line, e.g. `}  // namespace foo`
        out.insert(0, clean_comment(text(prev)))
        expected = prev.start_point.row
        prev = before
    return "\n".join(out)


class _Scope:
    """Lexical scope stack of ('ns' | 'class', name)."""

    def __init__(self, parts: tuple[tuple[str, str], ...] = ()):
        self.parts = parts

    def push(self, kind: str, name: str) -> "_Scope":
        add = tuple((kind, p) for p in name.split("::") if p)
        return _Scope(self.parts + add)

    @property
    def prefix(self) -> str:
        return "::".join(p for _, p in self.parts)

    @property
    def namespace(self) -> str:
        out = []
        for kind, p in self.parts:
            if kind != "ns":
                break
            out.append(p)
        return "::".join(out)

    @property
    def in_class(self) -> bool:
        return bool(self.parts) and self.parts[-1][0] == "class"


def _join(*parts: str) -> str:
    return "::".join(p for p in parts if p)


class _CppFileParser:
    def __init__(self, src: bytes, path: str, extra_macros: tuple[str, ...] = ()):
        self.src = src
        self.extra_macros = extra_macros
        self.facts = FileFacts(path=path)
        self.classes: dict[str, ClassFacts] = {}

    # ---------------------------------------------------------------- walk
    def run(self) -> FileFacts:
        self.src = neutralize_macros(self.src, self.extra_macros)
        tree = _PARSER.parse(self.src)
        errors = count_errors(tree.root_node)
        if errors and _CONDITIONAL_DIRECTIVE.search(self.src):
            # `#if` splitting a construct (e.g. an initializer list) derails tree-sitter;
            # parsing all branches together is often cleaner. Keep whichever is better.
            alt_src = without_conditionals(self.src)
            alt = _PARSER.parse(alt_src)
            alt_errors = count_errors(alt.root_node)
            if alt_errors < errors:
                self.src, tree, errors = alt_src, alt, alt_errors
                self.facts.conditionals_merged = True
        self.facts.parse_errors = errors
        self._walk(tree.root_node, _Scope())
        return self.facts

    def _walk(self, node: Node, scope: _Scope) -> None:
        for child in node.named_children:
            self._visit(child, scope, template=None)

    def _visit(self, n: Node, scope: _Scope, template: Node | None) -> None:
        t = n.type
        if t == "preproc_include":
            path = n.child_by_field_name("path")
            if path is not None:
                self.facts.includes.append(text(path).strip('"<>'))
        elif t == "namespace_definition":
            name = n.child_by_field_name("name")
            body = n.child_by_field_name("body")
            if body is not None:
                self._walk(body, scope.push("ns", text(name) if name else "(anonymous)"))
        elif t in CLASS_NODES:
            self._class(n, scope, template)
        elif t == "function_definition":
            fd = find_function_declarator(n.child_by_field_name("declarator"))
            if fd is not None:
                self._function(n, fd, scope, template, is_definition=True)
        elif t == "template_declaration":
            for c in n.named_children:
                if c.type not in ("template_parameter_list", "comment"):
                    self._visit(c, scope, template=n)
        elif t in ("declaration", "field_declaration"):
            self._declaration(n, scope, template)
        elif t in CONTAINER_NODES or t == "field_declaration_list":
            self._walk(n, scope)

    # --------------------------------------------------------------- classes
    def _class(self, n: Node, scope: _Scope, template: Node | None) -> None:
        body = n.child_by_field_name("body")
        if body is None:
            return  # forward declaration / elaborated type
        name_node = n.child_by_field_name("name")
        name = norm_name(text(name_node)) if name_node else "(anonymous)"
        qname = _join(scope.prefix, name)
        bases = []
        for c in n.named_children:
            if c.type == "base_class_clause":
                for b in c.named_children:
                    if b.type in ("type_identifier", "qualified_identifier", "template_type"):
                        bases.append(norm_name(text(b)))
        outer = template or n
        if outer.parent is not None and outer.parent.type == "declaration":
            outer = outer.parent
        cf = ClassFacts(
            qname=qname, name=name.split("::")[-1], kind=n.type.split("_")[0], bases=bases,
            start_line=outer.start_point.row + 1, end_line=n.end_point.row + 1,
            doc=leading_doc(outer),
        )
        self.facts.classes.append(cf)
        self.classes[qname] = cf
        self._walk(body, scope.push("class", name))

    # ------------------------------------------------------ declarations
    def _declaration(self, n: Node, scope: _Scope, template: Node | None) -> None:
        typ = n.child_by_field_name("type")
        if typ is not None and typ.type in CLASS_NODES:
            self._class(typ, scope, template)
        for d in n.children_by_field_name("declarator"):
            fd = find_function_declarator(d)
            if fd is not None:
                self._function(n, fd, scope, template, is_definition=False)
            elif n.type == "field_declaration" and scope.in_class:
                field = declared_name(d)
                cls = self.classes.get(scope.prefix)
                if field and cls is not None and typ is not None:
                    cls.fields[field] = text(typ)

    # ------------------------------------------------------------ functions
    def _function(self, n: Node, fd: Node, scope: _Scope, template: Node | None,
                  is_definition: bool) -> None:
        name_node = fd.child_by_field_name("declarator")
        raw = norm_name(text(name_node))
        qual, _, short = raw.rpartition("::")
        if scope.in_class:
            owner = scope.prefix
        else:
            owner = _join(scope.prefix, qual) if qual else ""
        params_node = fd.child_by_field_name("parameters")
        min_args, max_args = _arg_range(params_node)
        specs: list[str] = []

        if not qual and short in GTEST_MACROS and n.child_by_field_name("type") is None \
                and params_node is not None and len(params_node.named_children) == 2:
            # TEST_F(Fixture, Name) { ... }: a test body that runs as a method of Fixture
            fixture, test = (collapse(text(p)) for p in params_node.named_children)
            if short in GTEST_FIXTURE_MACROS:
                owner = _join(scope.prefix, fixture)
            short = f"{short}({fixture}, {test})"
            min_args = max_args = 0
            specs.append("test")
        qname = _join(scope.prefix, qual, short)
        if "test" in specs and owner:
            qname = _join(owner, short)

        if template is not None:
            specs.append("template")
        for c in n.children:
            ct = c.type
            if ct == "virtual":
                specs.append("virtual")
            elif ct == "storage_class_specifier":
                specs.append(text(c))
            elif ct == "explicit_function_specifier":
                specs.append("explicit")
            elif ct == "default_method_clause":
                specs.append("default")
            elif ct == "delete_method_clause":
                specs.append("deleted")
            elif ct == "number_literal" and text(c) == "0":
                specs.append("pure")
        for c in fd.children:
            if c.type == "type_qualifier":
                specs.append(text(c))
            elif c.type in ("virtual_specifier", "noexcept"):
                specs.append(text(c).split("(")[0])

        outer = template or n
        sig = collapse(self.src[n.start_byte:fd.end_byte].decode("utf8", "replace"))
        if not is_definition and sig.endswith(";"):
            sig = sig[:-1]
        ff = FunctionFacts(
            qname=qname, name=short, owner=owner, owner_is_class=scope.in_class,
            namespace=scope.namespace, signature=sig, params=collapse(text(params_node)),
            min_args=min_args, max_args=max_args,
            start_line=outer.start_point.row + 1, end_line=n.end_point.row + 1,
            is_definition=is_definition, doc=leading_doc(outer), specifiers=specs,
        )
        body = n.child_by_field_name("body") if is_definition else None
        if body is not None:
            ff.body_hash = hashlib.sha1(collapse(text(body)).encode()).hexdigest()[:16]
            _BodyScanner(ff, params_node).scan(body)
        self.facts.functions.append(ff)


def _arg_range(params: Node | None) -> tuple[int, int]:
    if params is None:
        return 0, 0
    lo = hi = 0
    for p in params.named_children:
        if p.type == "parameter_declaration":
            if collapse(text(p)) == "void":
                continue
            lo += 1
            hi += 1
        elif p.type == "optional_parameter_declaration":
            hi += 1
        elif p.type in ("variadic_parameter_declaration", "variadic_parameter"):
            return lo, -1
    if any(c.type == "..." for c in params.children):
        return lo, -1
    return lo, hi


class _BodyScanner:
    """Collect calls, throws, returns and side-effect signals from one function body."""

    def __init__(self, ff: FunctionFacts, params: Node | None):
        self.ff = ff
        self.locals: dict[str, str] = {}
        self.seen_signals: set[tuple[str, str, int]] = set()
        if params is not None:
            for p in params.named_children:
                typ = p.child_by_field_name("type")
                name = declared_name(p.child_by_field_name("declarator"))
                if name and typ is not None:
                    self.locals[name] = text(typ)

    def signal(self, cat: str | None, evidence: str, line: int) -> None:
        if cat is None:
            return
        key = (cat, evidence, line)
        if key not in self.seen_signals:
            self.seen_signals.add(key)
            self.ff.signals.append(Signal(cat, evidence, line))

    def scan(self, body: Node) -> None:
        # (node, inside_lambda): calls/signals in a lambda belong to the enclosing
        # function, but its `return`s do not.
        stack: list[tuple[Node, bool]] = [(body, False)]
        while stack:
            n, in_lambda = stack.pop()
            t = n.type
            line = n.start_point.row + 1
            if t in ("function_definition", "class_specifier", "struct_specifier"):
                continue  # local classes: not this function's code
            if t in ("declaration", "for_range_loop", "condition_declaration"):
                self._declaration(n, line)
            elif t == "call_expression":
                self._call(n, line)
            elif t == "new_expression":
                typ = normalize_type(text(n.child_by_field_name("type")))
                self.ff.calls.append(CallSite(line=line, text="new " + typ, name=typ.split("::")[-1],
                                              kind="construct", qualifier=typ.rpartition("::")[0]))
                self.signal("alloc", "new " + typ, line)
            elif t == "delete_expression":
                self.signal("alloc", "delete", line)
            elif t == "throw_statement":
                expr = [c for c in n.named_children if c.type != "comment"]
                self.ff.throws.append((line, collapse(text(expr[0]))[:160] if expr else "(rethrow)"))
            elif t == "return_statement" and not in_lambda:
                self.ff.returns.append(line)
            elif t == "qualified_identifier":
                self.signal(signals.match_identifier(norm_name(text(n))), norm_name(text(n)), line)
            child_in_lambda = in_lambda or t == "lambda_expression"
            stack.extend((c, child_in_lambda) for c in reversed(n.named_children))

    def _declaration(self, n: Node, line: int) -> None:
        typ = n.child_by_field_name("type")
        if typ is None:
            return
        type_text = text(typ)
        norm = normalize_type(type_text)
        self.signal(signals.match_type(norm), norm, line)
        if n.type == "for_range_loop" and "auto" in type_text:
            # `for (auto& s : stages_)`: remember the element comes from the range expression;
            # the resolver derives the element type from the container's declared type.
            rng = collapse(text(n.child_by_field_name("right")))
            if rng in self.locals:
                type_text = "@elemtype:" + self.locals[rng]
            else:
                type_text = "@elemexpr:" + rng
        for d in n.children_by_field_name("declarator"):
            name = declared_name(d)
            if name:
                self.locals[name] = type_text

    def _call(self, n: Node, line: int) -> None:
        fn = n.child_by_field_name("function")
        args = n.child_by_field_name("arguments")
        n_args = len([a for a in args.named_children if a.type != "comment"]) if args else 0
        if fn is not None and fn.type == "template_function":
            fn = fn.child_by_field_name("name") or fn
        if fn is not None and text(fn) in CASTS:
            return
        cs = CallSite(line=line, text="", name="", kind="indirect", n_args=n_args)
        ft = fn.type if fn is not None else ""
        if ft == "identifier":
            cs.text = cs.name = text(fn)
            cs.kind = "free"
            cs.is_local_callable = cs.name in self.locals
        elif ft in ("qualified_identifier", "template_function"):
            cs.text = norm_name(text(fn))
            cs.qualifier, _, cs.name = cs.text.rpartition("::")
            cs.kind = "qualified"
        elif ft == "field_expression":
            arg = fn.child_by_field_name("argument")
            fld = fn.child_by_field_name("field")
            cs.name = norm_name(text(fld))
            if arg is not None and arg.type == "this":
                cs.kind = "this"
                cs.text = "this->" + cs.name
            else:
                cs.kind = "member"
                recv = collapse(text(arg))
                if arg is not None and arg.type == "field_expression" and \
                        (arg.child_by_field_name("argument") or arg).type == "this":
                    recv = text(arg.child_by_field_name("field"))  # this->member_ -> member_
                cs.receiver = recv
                # type of the head identifier; the resolver walks `.field` chains from there
                head = re.split(r"\.|->", recv, maxsplit=1)[0].strip()
                cs.receiver_type = self.locals.get(head, "")
                cs.text = collapse(text(fn))
        else:
            cs.text = collapse(text(fn))[:80]
        self.signal(signals.match_call(cs.kind, cs.text, cs.name, cs.qualifier),
                    cs.text, line)
        self.ff.calls.append(cs)


def parse_cpp(src: bytes, path: str, extra_macros: tuple[str, ...] = ()) -> FileFacts:
    return _CppFileParser(src, path, tuple(extra_macros)).run()
