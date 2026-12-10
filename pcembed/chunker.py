"""Cut PeopleCode (parsed with ANTLR) and SQL into embeddable chunks with metadata."""

import re
from dataclasses import dataclass, field
from pathlib import Path

from antlr4 import CommonTokenStream, InputStream, Token
from antlr4.atn.PredictionMode import PredictionMode
from antlr4.error.ErrorStrategy import BailErrorStrategy, DefaultErrorStrategy
from antlr4.error.ErrorListener import ErrorListener
from antlr4.error.Errors import ParseCancellationException
from peoplecodeparser.PeopleCodeLexer import PeopleCodeLexer
from peoplecodeparser.PeopleCodeParser import PeopleCodeParser as P

MAX_CHARS = 6000

# `Record.JOB`, `Scroll.JOB` etc. name a definition; they are not RECORD.FIELD.
DEFINITION_PREFIXES = {
    p.lower(): p
    for p in (
        "Record Field Scroll Page Component Panel PanelGroup Menu MenuName BarName "
        "ItemName SQL HTML Image Message Operation Node CompIntfc FileLayout Interlink "
        "StyleSheet Portal ContentRef"
    ).split()
}


@dataclass
class Chunk:
    path: str
    location: str
    kind: str  # function | method | getter | setter | class | main | raw
    name: str
    start_line: int
    end_line: int
    code: str
    refs: dict = field(default_factory=dict)
    parse_ok: bool = True

    def header(self) -> str:
        lines = [f"Location: {self.location}", f"Unit: {self.kind} {self.name}".rstrip()]
        for label, key in (("Class", "class"), ("Class calls", "class_calls"), ("Reads", "reads"), ("Writes", "writes"), ("SQL reads", "tables"), ("SQL writes", "table_writes"),
                           ("SQL objects", "sql_objects"), ("Sets state", "state_set"), ("Binds", "binds"),
                           ("Definitions", "definitions"), ("Calls", "calls")):
            if self.refs.get(key):
                lines.append(f"{label}: {', '.join(self.refs[key][:25])}")
        return "\n".join(lines)

    def embed_text(self) -> str:
        return f"{self.header()}\n---\n{self.code}"


class _Errors(ErrorListener):
    def __init__(self):
        self.errors = []

    def syntaxError(self, recognizer, symbol, line, column, msg, e):
        self.errors.append(f"{line}:{column} {msg}")


def _parse(text: str, is_class: bool):
    errors = _Errors()
    lexer = PeopleCodeLexer(InputStream(text))
    lexer.removeErrorListeners()
    lexer.addErrorListener(errors)
    tokens = CommonTokenStream(lexer)
    parser = P(tokens)
    parser.removeErrorListeners()
    entry = parser.appClass if is_class else parser.program
    # SLL is much faster in the Python runtime; fall back to full LL only if it fails.
    parser._interp.predictionMode = PredictionMode.SLL
    parser._errHandler = BailErrorStrategy()
    try:
        tree = entry()
    except ParseCancellationException:
        tokens.seek(0)
        parser.reset()
        parser._errHandler = DefaultErrorStrategy()
        parser._interp.predictionMode = PredictionMode.LL
        parser.addErrorListener(errors)
        tree = entry()
    return tree, tokens, errors.errors


def _mask(text: str) -> str:
    """Hide two valid constructs the grammar rejects, keeping every character offset.

    `create ShortName()` becomes a plain call, and instance variables in a `protected`
    section are blanked. Only the parser sees this; chunks are cut from the original.
    """
    def blank(m):
        return re.sub(r"[^\n]", " ", m.group())

    text = re.sub(r"\bcreate(?=\s+\w+\s*\()", blank, text, flags=re.I)
    section = re.search(r"^\s*protected\b(.*?)^\s*(?:private\b|end-class\b)", text, re.I | re.M | re.S)
    if section:
        start, end = section.span(1)
        body = re.sub(r"^[ \t]*instance\b[^;]*;", blank, text[start:end], flags=re.I | re.M)
        text = text[:start] + body + text[end:]
    return text


def _walk(node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        stack.extend(reversed(getattr(n, "children", None) or []))


def _add(refs, key, value):
    bucket = refs.setdefault(key, [])
    if value not in bucket:
        bucket.append(value)


def _record_field(expr, record_vars):
    """'JOB.EMPLID' if expr is a RECORD.FIELD access (directly or via a record variable)."""
    if not isinstance(expr, P.DotAccessExprContext):
        return None
    base, access = expr.expression(), expr.dotAccess()[0]
    if access.LPAREN() or not isinstance(base, P.IdentifierExprContext):
        return None
    ident, member = base.ident(), access.genericID().getText()
    if isinstance(ident, P.IdentUserVariableContext):
        record = record_vars.get(ident.getText().lower())
        return f"{record}.{member.upper()}" if record else None
    if isinstance(ident, P.IdentGenericIDContext):
        record = ident.getText()
        if record.lower() not in DEFINITION_PREFIXES:
            return f"{record.upper()}.{member.upper()}"
    return None


def sql_references(sql: str) -> dict:
    """Tables read/written, SQL objects used and state-record fields in SQL or meta-SQL."""
    refs = {}
    sql = re.sub(r"/\*.*?\*/|--[^\n]*", " ", sql, flags=re.S)
    sql = re.sub(r"'(?:[^']|'')*'", "''", sql)
    sql = re.sub(r"%Table\(\s*(\w+)\s*\)", r"PS_\1", sql, flags=re.I)
    for name in re.findall(r"%SQL\(\s*(\w+)", sql, re.I):
        _add(refs, "sql_objects", name.upper())
    for names in re.findall(r"%Select(?:Init)?\(([^)]*)\)", sql, re.I):
        for name in names.split(","):
            _add(refs, "state_set", name.strip().upper())
    for name in re.findall(r"%Bind\(\s*([\w.]+)", sql, re.I):
        _add(refs, "binds", name.upper())

    write = r"\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM|MERGE\s+INTO)\s+(?:SYSADM\.)?([A-Z][\w$#]*)|%TruncateTable\(\s*([\w$#]+)"
    for match in re.finditer(write, sql, re.I):
        _add(refs, "table_writes", (match.group(1) or match.group(2)).upper())
    reads = re.sub(r"\bDELETE\s+FROM\b", "DELETE", sql, flags=re.I)
    alias = r"(?:\s+(?!(?:WHERE|ORDER|GROUP|ON|SET|INNER|LEFT|RIGHT|FULL|JOIN|UNION|AND)\b)[A-Z]\w*)?"
    table = r"(?:SYSADM\.)?[A-Z][\w$#]*" + alias
    for match in re.finditer(rf"\b(?:FROM|JOIN)\s+({table}(?:\s*,\s*{table})*)", reads, re.I):
        for item in match.group(1).split(","):
            _add(refs, "tables", item.split()[0].upper().removeprefix("SYSADM."))
    return refs


def chunk_sql(text: str, rel_path: str):
    return _make(rel_path, "sql", "", 1, text, sql_references(text), True)


def _variable_types(node, imports, skip=()):
    """{'&var': 'PKG:Class'} for variables and parameters declared with a class type."""
    types = {}
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, skip):
            continue
        stack.extend(getattr(n, "children", None) or [])
        if hasattr(n, "typeT") and hasattr(n, "USER_VARIABLE"):
            kind, names = n.typeT(), n.USER_VARIABLE()
            if kind is None or isinstance(kind, list) or names is None:
                continue
            name = kind.getText()
            name = imports.get(name.lower(), name)
            if ":" in name:
                for var in names if isinstance(names, list) else [names]:
                    types[var.getText().lower()] = name
    return types


def _class_info(tree, rel_path):
    """Name, parents and imports of an application class or interface."""
    imports, parents, extends = {}, [], None
    for n in _walk(tree):
        if isinstance(n, P.ImportDeclarationContext) and n.appClassPath():
            path = n.appClassPath().getText()
            imports[path.rsplit(":", 1)[-1].lower()] = path
    for n in _walk(tree):
        if isinstance(n, (P.ClassDeclarationExtensionContext, P.InterfaceDeclarationExtensionContext)):
            extends = n.superclass().getText()
            extends = imports.get(extends.lower(), extends)
            parents.append(f"extends {extends}")
        elif isinstance(n, P.ClassDeclarationImplementationContext):
            path = n.appClassPath().getText()
            parents.append(f"implements {imports.get(path.lower(), path)}")
    name = ":".join(Path(rel_path).with_suffix("").parts[1:])
    return {"name": name, "parents": parents, "extends": extends, "imports": imports}


def _class_calls(node, info, types):
    """Method calls whose target class is known, as 'PKG:Class.Method'."""
    calls = []
    for n in _walk(node):
        if not (isinstance(n, P.DotAccessExprContext) and n.dotAccess()[0].LPAREN()):
            continue
        base = n.expression().getText().lower()
        target = {"%this": info["name"], "%super": info["extends"]}.get(base, types.get(base))
        if target:
            calls.append(f"{target}.{n.dotAccess()[0].genericID().getText()}")
    return calls


def _references(node):
    refs, record_vars, written = {}, {}, set()
    nodes = list(_walk(node))

    # First pass: record variables and assignment targets.
    for n in nodes:
        if isinstance(n, (P.ExpressionStmtContext, P.LocalVariableDeclAssignmentContext)):
            text = n.getText()
            m = re.search(r"(&\w+)=(?:CreateRecord|GetRecord)\(Record\.(\w+)\)", text, re.I)
            if m:
                record_vars[m.group(1).lower()] = m.group(2).upper()
        # PeopleCode uses `=` for both; at statement level it is an assignment.
        if isinstance(n, P.ExpressionStmtContext) and isinstance(n.expression(), P.EqualityExprContext):
            if n.expression().EQ():
                written.add(id(n.expression().expression(0)))

    # &rec.Insert() and friends write the record's table without any SQL text.
    for var, record in record_vars.items():
        if re.search(rf"{re.escape(var)}\.(Insert|Update|Delete)\(", node.getText(), re.I):
            _add(refs, "table_writes", f"PS_{record}")

    for n in nodes:
        if isinstance(n, P.DotAccessExprContext):
            name = _record_field(n, record_vars)
            base = n.expression()
            if name:
                _add(refs, "writes" if id(n) in written else "reads", name)
            elif isinstance(base, P.IdentifierExprContext) and not n.dotAccess()[0].LPAREN():
                prefix = DEFINITION_PREFIXES.get(base.getText().lower())
                if prefix:
                    _add(refs, "definitions", f"{prefix}.{n.dotAccess()[0].genericID().getText()}")
            for access in n.dotAccess():
                if access.LPAREN():
                    _add(refs, "calls", access.genericID().getText())
        elif isinstance(n, P.SimpleFunctionCallContext):
            _add(refs, "calls", n.genericID().getText())
        elif isinstance(n, P.ObjectCreateContext):
            _add(refs, "calls", n.appClassPath().getText())
        elif isinstance(n, P.LiteralContext) and n.StringLiteral():
            literal = n.getText()[1:-1]
            if re.match(r"\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|%)", literal, re.I):
                for key, values in sql_references(literal.replace('""', '"')).items():
                    for value in values:
                        _add(refs, key, value)
    return refs


def _start_with_comments(ctx, tokens) -> int:
    """Character offset of ctx, extended back over the comments that precede it."""
    start = ctx.start.start
    for i in range(ctx.start.tokenIndex - 1, -1, -1):
        tok = tokens.tokens[i]
        if tok.channel == Token.DEFAULT_CHANNEL:
            break
        if tok.text.strip():
            start = tok.start
    return start


def _split(code: str, first_line: int):
    """Split oversized code on line boundaries, preferring blank lines."""
    parts, buf, line, begin = [], [], first_line, first_line
    size = 0
    for text in code.splitlines(keepends=True):
        buf.append(text)
        size += len(text)
        if size >= MAX_CHARS or (size >= MAX_CHARS * 0.7 and not text.strip()):
            parts.append((begin, line, "".join(buf)))
            buf, size, begin = [], 0, line + 1
        line += 1
    if "".join(buf).strip():
        parts.append((begin, line - 1, "".join(buf)))
    return parts


def describe_location(rel_path: str) -> str:
    """'record/JOB/EMPLID/FieldChange.pcode' -> 'record JOB > field EMPLID > event FieldChange'."""
    kind, *keys = Path(rel_path).with_suffix("").parts
    labels = {
        "record": ("record", "field", "event"),
        "component": ("component", "market", "event"),
        "page": ("page", "event"),
        "appengine": ("program", "section", "step", "action"),
    }.get(kind)
    if kind in ("sql", "view"):
        return f"{'SQL object' if kind == 'sql' else 'view'} {keys[-1]}"
    if kind == "apppackage":
        return f"application class {':'.join(keys)}"
    if labels and len(keys) == len(labels):
        return " > ".join(f"{label} {key}" for label, key in zip(labels, keys))
    return f"{kind} {' > '.join(keys)}"


def _make(path, kind, name, start_line, code, refs, ok):
    location = describe_location(path)
    return [
        Chunk(path, location, kind, name, first, last, part, refs, ok)
        for first, last, part in _split(code, start_line)
    ]


def chunk_source(text: str, rel_path: str):
    """Return (chunks, errors) for one program."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return [], []
    if rel_path.endswith(".sql"):
        return chunk_sql(text, rel_path), []
    is_class = Path(rel_path).parts[0] == "apppackage"
    tree, tokens, errors = _parse(text, is_class)
    if errors and (masked := _mask(text)) != text:
        tree, tokens, errors = _parse(masked, is_class)
    if errors:  # keep the code searchable even when the parse fails
        return _make(rel_path, "raw", "", 1, text, {}, False), errors

    units = {
        P.FunctionDefinitionContext: ("function", lambda c: c.allowableFunctionName().getText()),
        P.MethodContext: ("method", lambda c: c.genericID().getText()),
        P.GetterContext: ("getter", lambda c: c.genericID().getText()),
        P.SetterContext: ("setter", lambda c: c.genericID().getText()),
    }
    info = _class_info(tree, rel_path)
    shared = _variable_types(tree, info["imports"], skip=tuple(units))
    # Read from the original text so blanked `protected` declarations still count.
    for kind, var in re.findall(r"^\s*instance\s+([\w:]+)\s+(&\w+)", text, re.I | re.M):
        shared[var.lower()] = info["imports"].get(kind.lower(), kind) if ":" not in kind else kind

    def references(node):
        refs = _references(node)
        if "calls" in refs:  # expand short class names from `create Name()`
            refs["calls"] = [info["imports"].get(c.lower(), c) for c in refs["calls"]]
        types = {**shared, **_variable_types(node, info["imports"])}
        for call in _class_calls(node, info, types):
            _add(refs, "class_calls", call)
        if is_class:
            refs["class"] = [" ".join([info["name"], *info["parents"]])]
        return refs

    chunks, spans = [], []
    for node in _walk(tree):
        if type(node) in units:
            kind, namer = units[type(node)]
            start, stop = _start_with_comments(node, tokens), node.stop.stop + 1
            spans.append((start, stop))
            chunks += _make(rel_path, kind, namer(node), text.count("\n", 0, start) + 1,
                            text[start:stop], references(node), True)

    # Everything outside functions/methods: event body or class declaration.
    rest, pos = [], 0
    for start, stop in sorted(spans):
        rest.append(text[pos:start])
        pos = stop
    rest.append(text[pos:])
    remainder = re.sub(r"\n\s*;?\s*(?=\n)", "\n", "".join(rest)).strip(" \n;")
    if remainder:
        refs = {}
        for node in _outside_units(tree, tuple(units)):
            for key, values in references(node).items():
                for value in values:
                    _add(refs, key, value)
        first = text.find(remainder.split("\n", 1)[0])
        chunks += _make(rel_path, "class" if is_class else "main", "",
                        text.count("\n", 0, max(first, 0)) + 1, remainder, refs, True)
    return chunks, []


def _outside_units(node, unit_types):
    """Largest subtrees that contain no function/method."""
    if isinstance(node, unit_types):
        return
    if not any(isinstance(n, unit_types) for n in _walk(node)):
        if hasattr(node, "children"):
            yield node
        return
    for child in node.children or []:
        yield from _outside_units(child, unit_types)
