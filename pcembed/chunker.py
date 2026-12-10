"""Cut PeopleCode (parsed with ANTLR) and SQL into embeddable chunks with metadata."""

import re
import sys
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
# The parser and ANTLR's getText() recurse once per term of a long expression.
sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))
# Strings and comments, matched together so whichever starts first wins.
PCODE_SKIP = r'"(?:[^"]|"")*"|/\*.*?\*/|<\*.*?\*>|/\+.*?\+/|\brem\b[^;]*;'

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
        for label, key in (("Class", "class"), ("Class calls", "class_calls"), ("Reads", "reads"), ("Writes", "writes"), ("Sets properties", "property_writes"), ("SQL reads", "tables"), ("SQL writes", "table_writes"),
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


def _mask(text: str):
    """Hide valid constructs the grammar rejects, keeping every character offset.

    `+=`, `-=` and `|=` become `=`, `create ShortName()` becomes a plain call, and instance
    variables in a `protected` section are blanked. Only the parser sees this; chunks are
    cut from the original. Returns the masked text and the offsets of compound `=` signs.
    """
    def blank(m):
        return re.sub(r"[^\n]", " ", m.group())

    compound = set()

    def rewrite(m):
        if m.group("op"):
            compound.add(m.start() + 1)
            return " ="
        return blank(m) if m.group("create") else m.group()

    text = re.sub(rf"(?P<skip>{PCODE_SKIP})|(?P<op>[+\-|]=)|(?P<create>\bcreate(?=\s+\w+\s*\())",
                  rewrite, text, flags=re.I | re.S)
    section = re.search(r"^\s*protected\b(.*?)^\s*(?:private\b|end-class\b)", text, re.I | re.M | re.S)
    if section:
        start, end = section.span(1)
        body = re.sub(r"^[ \t]*instance\b[^;]*;", blank, text[start:end], flags=re.I | re.M)
        text = text[:start] + body + text[end:]
    return text, compound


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
    sql = re.sub(r"'(?:[^']|'')*'|/\*.*?\*/|--[^\n]*",
                 lambda m: "''" if m.group().startswith("'") else " ", sql, flags=re.S)
    sql = re.sub(r"%Table\(\s*(\w+)\s*\)", r"PS_\1", sql, flags=re.I)
    for name in re.findall(r"%SQL\(\s*(\w+)", sql, re.I):
        _add(refs, "sql_objects", name.upper())
    for names in re.findall(r"%Select(?:Init)?\(([^)]*)\)", sql, re.I):
        for name in names.split(","):
            _add(refs, "state_set", name.strip().upper())
    for name in re.findall(r"%Bind\(\s*([\w.]+)", sql, re.I):
        _add(refs, "binds", name.upper())
    for name in re.findall(r"%InsertSelect(?:WithLongs)?\(\s*(?:DISTINCT\s*,\s*)?(\w+)", sql, re.I):
        _add(refs, "table_writes", f"PS_{name.upper()}")

    # "WHEN MATCHED THEN UPDATE SET" and "FOR UPDATE OF" do not name a table.
    sql = re.sub(r"\b(THEN|FOR)\s+UPDATE\b", r"\1", sql, flags=re.I)
    write = (r"\b(?:INSERT\s+INTO|UPDATE|DELETE(?:\s+FROM)?|MERGE\s+INTO)\s+(?:SYSADM\.)?"
             r"(?!(?:SET|OF|FROM|WHERE|CASCADE)\b)([A-Z][\w$#]*)|%TruncateTable\(\s*([\w$#]+)")
    for match in re.finditer(write, sql, re.I):
        _add(refs, "table_writes", (match.group(1) or match.group(2)).upper())
    reads = re.sub(r"\bDELETE\s+FROM\b", "DELETE", sql, flags=re.I)
    alias = r"(?:\s+(?!(?:WHERE|ORDER|GROUP|ON|SET|INNER|LEFT|RIGHT|FULL|JOIN|UNION|AND)\b)[A-Z]\w*)?"
    table = r"(?:SYSADM\.)?[A-Z][\w$#]*" + alias
    for match in re.finditer(rf"\b(?:FROM|JOIN)\s+({table}(?:\s*,\s*{table})*)", reads, re.I):
        for item in match.group(1).split(","):
            _add(refs, "tables", item.split()[0].upper().removeprefix("SYSADM."))
    return refs


def _looks_like_sql(text: str) -> bool:
    """Tell SQL held in a PeopleCode string apart from messages that start with 'Update', etc."""
    table = r"(?:%Table\(|SYSADM\.|PS)"
    statements = (
        rf"\s*SELECT\b.*\bFROM\s+(?:{table}|[\w$#]+(?:\s+\w{{1,3}})?\s*(?:$|,|WHERE\b|ORDER\b|GROUP\b))",
        r"\s*INSERT\s+INTO\s+\S+",
        r"\s*UPDATE\s+[\w$#.%()]+(?:\s+\w{1,3})?\s+SET\b",
        rf"\s*DELETE(?:\s+FROM)?\s+{table}",
        r"\s*MERGE\s+INTO\b",
        r"\s*%(?:Select|Insert|Update|Delete|Truncate|SQL)",
    )
    if any(re.match(p, text, re.I | re.S) for p in statements):
        return True
    # Fragments such as "FROM PS_JOB J": upper case only, so prose does not match.
    return re.search(rf"\b(?:FROM|JOIN)\s+{table}", text) is not None


def chunk_sql(text: str, rel_path: str):
    return _make(rel_path, "sql", "", _numbered(text, 1), sql_references(text), True)


def _variable_types(node, imports, skip=()):
    """{'&var': 'PKG:Class'} for variables and parameters declared with an application class."""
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
            if ":" in name and not name.lower().startswith("arrayof"):
                for var in names if isinstance(names, list) else [names]:
                    types[var.getText().lower()] = name
    return types


def _record_vars(text: str) -> dict:
    """{'&var': 'RECORD'} from CreateRecord/GetRecord assignments; ambiguous names are dropped."""
    found = {}
    pattern = r"(&\w+)\s*=\s*(?:[^=;]*?\.\s*)?(?:CreateRecord|GetRecord)\s*\(\s*Record\.(\w+)\s*\)"
    for var, record in re.findall(pattern, text, re.I):
        found.setdefault(var.lower(), set()).add(record.upper())
    return {var: records.pop() for var, records in found.items() if len(records) == 1}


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


def _references(node, shared_records, compound):
    refs, written, both = {}, set(), set()
    nodes = list(_walk(node))
    text = node.getText()
    record_vars = {**shared_records, **_record_vars(";".join(
        n.getText() for n in nodes
        if isinstance(n, (P.ExpressionStmtContext, P.LocalVariableDeclAssignmentContext))))}

    # PeopleCode uses `=` for both; at statement level it is an assignment.
    for n in nodes:
        if isinstance(n, P.ExpressionStmtContext) and isinstance(n.expression(), P.EqualityExprContext):
            if n.expression().EQ():
                target = id(n.expression().expression(0))
                written.add(target)
                if n.expression().EQ().getSymbol().start in compound:
                    both.add(target)

    # &rec.Insert() and friends write the record's table without any SQL text.
    for var, record in record_vars.items():
        if re.search(rf"{re.escape(var)}\.(Insert|Update|Delete)\(", text, re.I):
            _add(refs, "table_writes", f"PS_{record}")

    consumed = set()  # literals already scanned as part of a concatenation
    for n in nodes:
        if isinstance(n, P.ConcatenationExprContext) and id(n) not in consumed:
            pieces, stack = [], [n]
            while stack:
                part = stack.pop()
                consumed.add(id(part))
                if isinstance(part, P.ConcatenationExprContext):
                    stack.extend(reversed(part.expression()))
                elif isinstance(part, P.LiteralExprContext) and part.literal().StringLiteral():
                    consumed.add(id(part.literal()))
                    pieces.append(part.literal().getText()[1:-1])
                else:
                    pieces.append(" ? ")
            _add_sql(refs, "".join(pieces))
    for n in nodes:
        if isinstance(n, P.DotAccessExprContext):
            name = _record_field(n, record_vars)
            base = n.expression()
            if name:
                props = [a.genericID().getText() for a in n.dotAccess()[1:]]
                if id(n) not in written:
                    _add(refs, "reads", name)
                elif [x.lower() for x in props] in ([], ["value"]):
                    _add(refs, "writes", name)
                    if id(n) in both:
                        _add(refs, "reads", name)
                else:  # e.g. .Visible or .Enabled: the field's value does not change
                    _add(refs, "property_writes", ".".join([name, *props]))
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
        elif isinstance(n, P.LiteralContext) and n.StringLiteral() and id(n) not in consumed:
            _add_sql(refs, n.getText()[1:-1])
    return refs


def _add_sql(refs, literal: str):
    literal = literal.replace('""', '"')
    if _looks_like_sql(literal):
        for key, values in sql_references(literal).items():
            for value in values:
                _add(refs, key, value)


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


def _split(lines):
    """Split [(line_number, text)] into (first, last, code) parts, preferring blank lines."""
    parts, buf, size = [], [], 0

    def flush():
        code = "".join(text for _, text in buf)
        if code.strip():
            parts.append((buf[0][0], buf[-1][0], code))

    for number, text in lines:
        buf.append((number, text))
        size += len(text)
        if size >= MAX_CHARS or (size >= MAX_CHARS * 0.7 and not text.strip()):
            flush()
            buf, size = [], 0
    if buf:
        flush()
    return parts


def _numbered(code: str, first_line: int):
    return list(enumerate(code.splitlines(keepends=True), first_line))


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


def _make(path, kind, name, lines, refs, ok):
    location = describe_location(path)
    return [
        Chunk(path, location, kind, name, first, last, part, refs, ok)
        for first, last, part in _split(lines)
    ]


def _remainder(text: str, spans):
    """Numbered lines left after cutting out `spans`, so line numbers stay true."""
    kept = list(text)
    for start, stop in spans:
        for i in range(start, stop):
            if kept[i] != "\n":
                kept[i] = "\0"
    lines = []
    for number, line in enumerate("".join(kept).split("\n"), 1):
        cut = "\0" in line
        line = line.replace("\0", "")
        if line.strip() == ";" or (cut and not line.strip(" \t;")):
            continue
        if line.strip() or (lines and lines[-1][1].strip()):
            lines.append((number, line + "\n"))
    while lines and not lines[-1][1].strip():
        lines.pop()
    return lines


def chunk_source(text: str, rel_path: str):
    """Return (chunks, errors) for one program."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return [], []
    if rel_path.endswith(".sql"):
        return chunk_sql(text, rel_path), []
    is_class = Path(rel_path).parts[0] == "apppackage"
    compound = set()
    try:
        tree, tokens, errors = _parse(text, is_class)
        if errors:
            masked, offsets = _mask(text)
            if masked != text:
                tree, tokens, errors = _parse(masked, is_class)
                compound = offsets
        if not errors:
            return _chunk_tree(tree, tokens, text, rel_path, is_class, compound), []
    except RecursionError:
        errors = ["expression too deeply nested to parse"]
    # Keep the code searchable even when the parse fails.
    return _make(rel_path, "raw", "", _numbered(text, 1), {}, False), errors


def _chunk_tree(tree, tokens, text, rel_path, is_class, compound):
    units = {
        P.FunctionDefinitionContext: ("function", lambda c: c.allowableFunctionName().getText()),
        P.MethodContext: ("method", lambda c: c.genericID().getText()),
        P.GetterContext: ("getter", lambda c: c.genericID().getText()),
        P.SetterContext: ("setter", lambda c: c.genericID().getText()),
    }
    info = _class_info(tree, rel_path)
    # Instance and component variables are visible everywhere; parameters only in their method.
    shared = _variable_types(tree, info["imports"], skip=(*units, P.MethodHeaderContext))
    parameters = {
        n.genericID().getText().lower(): _variable_types(n, info["imports"])
        for n in _walk(tree) if isinstance(n, P.MethodHeaderContext)
    }
    # Read from the original text so blanked `protected` declarations still count.
    for kind, var in re.findall(r"^\s*instance\s+([\w:]+)\s+(&\w+)", text, re.I | re.M):
        kind = info["imports"].get(kind.lower(), kind)
        if ":" in kind:
            shared[var.lower()] = kind
    declared = {
        var.lower()
        for names in re.findall(r"^\s*(?:instance|component|global)\s+record\s+([^;]+)", text, re.I | re.M)
        for var in re.findall(r"&\w+", names)
    }
    shared_records = {var: record for var, record in _record_vars(text).items() if var in declared}

    def references(node, unit=""):
        refs = _references(node, shared_records, compound)
        if "calls" in refs:  # expand short class names from `create Name()`
            refs["calls"] = [info["imports"].get(c.lower(), c) for c in refs["calls"]]
        types = {**shared, **parameters.get(unit.lower(), {}), **_variable_types(node, info["imports"])}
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
            name = namer(node)
            lines = _numbered(text[start:stop], text.count("\n", 0, start) + 1)
            unit = name if kind == "method" else ""
            chunks += _make(rel_path, kind, name, lines, references(node, unit), True)

    # Everything outside functions/methods: event body or class declaration.
    remainder = _remainder(text, spans)
    if remainder:
        refs = {}
        for node in _outside_units(tree, tuple(units)):
            for key, values in references(node).items():
                for value in values:
                    _add(refs, key, value)
        chunks += _make(rel_path, "class" if is_class else "main", "", remainder, refs, True)
    return chunks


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
