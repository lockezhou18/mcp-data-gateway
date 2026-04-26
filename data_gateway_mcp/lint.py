"""Source linter — catches the bugs we caught twice in phase 1.

Static + property-style checks on any module that defines
``@register_source``-decorated classes. The bugs this catches are the
exact two QA found in phase 1:

1. **Non-stable ``source_id``** — ``yfinance.live`` baked a fetch-time
   stamp into ``source_id`` so every URI was dead-on-arrival.
2. **Non-deterministic ``created_at``** — ``fin.fomc`` regenerated
   ``created_at = now()`` on every fetch; the duplicates were masked by
   ``signals.jsonl`` dedup but broke ``since=...`` filters and ``latest``
   sorts at the gateway boundary.

Plus a few cheap-to-add checks:

3. **Missing ``content_schema()``** — agents can't introspect Item shape.
4. **Missing ``required_creds()``** — credentials resolve mysteriously.
5. **Credential leakage in ``__repr__``** — class repr exposes
   ``credential`` field.

Usage::

    dgw lint <file>
    dgw lint <directory>           # walks .py files
    dgw lint                       # default: walks all known source dirs

Static analysis is AST-based; we don't import or instantiate the source
class (avoid side effects + dependency requirements). The checks are
pattern-based; an adapter that ships a clean stable source_id but
constructs it with an unusual idiom may still get flagged. Read the
reason and decide.

Known limit: variable-assignment indirection is NOT traced. If a
source builds the bad value into a local first
(``sid = dt.datetime.now(); ... source_id=sid``), the linter won't
catch it. Phase-1 bugs were all inline; if a future bug uses
indirection, add data-flow analysis here.
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path
from typing import Any, Iterator


# ── Findings ────────────────────────────────────────────────────────────────


class Finding:
    """One linter complaint about a specific class in a specific file."""

    SEVERITY = ("info", "warn", "error")

    def __init__(
        self, severity: str, code: str, file: Path, lineno: int,
        cls: str, message: str,
    ):
        assert severity in self.SEVERITY, severity
        self.severity = severity
        self.code = code
        self.file = file
        self.lineno = lineno
        self.cls = cls
        self.message = message

    def render(self) -> str:
        return (
            f"{self.file}:{self.lineno}: {self.severity.upper()} "
            f"[{self.code}] {self.cls}: {self.message}"
        )


# ── Detectors ───────────────────────────────────────────────────────────────


_TIMESTAMP_CALL_PATTERNS = (
    # Common ways to obtain a fresh-now timestamp
    "datetime.now",
    "datetime.utcnow",
    "datetime.datetime.now",
    "datetime.datetime.utcnow",
    "dt.datetime.now",
    "dt.datetime.utcnow",
    "dt.now",
    "dt.utcnow",
    "time.time",
    "time.monotonic",
    "time.time_ns",
    "Signal.now_iso",
)

_NONDETERMINISTIC_PATTERNS = (
    "uuid.uuid1",
    "uuid.uuid4",
    "random.random",
    "random.randint",
    "secrets.token",
)


def _attr_chain(node: ast.AST) -> str:
    """Render an Attribute/Name chain as a dotted string for matching."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _calls_in(node: ast.AST) -> Iterator[ast.Call]:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            yield child


def _is_register_source(decorator: ast.expr) -> bool:
    """True if a decorator looks like ``@register_source(...)``."""
    if isinstance(decorator, ast.Call):
        decorator = decorator.func
    chain = _attr_chain(decorator)
    return chain.endswith("register_source")


def _find_method(cls: ast.ClassDef, name: str) -> ast.FunctionDef | None:
    for stmt in cls.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == name:
            return stmt
    return None


def _find_keyword_assignments(node: ast.AST, target_name: str) -> list[ast.expr]:
    """Find ``target_name=<value>`` keyword args on any Call inside ``node``.

    Used for: looking inside fetch() bodies for ``source_id=...`` and
    ``created_at=...`` arguments to ``Signal(...)`` / ``Item(...)``.
    """
    out: list[ast.expr] = []
    for call in _calls_in(node):
        for kw in call.keywords:
            if kw.arg == target_name:
                out.append(kw.value)
    return out


def _expr_has_call_matching(expr: ast.expr, patterns: tuple[str, ...]) -> str | None:
    """Walk ``expr`` looking for a Call whose chain matches a pattern.

    Returns the matching pattern if found, else None.
    """
    for call in _calls_in(expr):
        chain = _attr_chain(call.func)
        for pattern in patterns:
            if chain == pattern or chain.endswith("." + pattern):
                return pattern
    return None


# ── Lint a single file ──────────────────────────────────────────────────────


def lint_file(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        return [Finding(
            "error", "L000", path, exc.lineno or 1, "<file>",
            f"syntax error: {exc.msg}",
        )]

    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        if not any(_is_register_source(d) for d in node.decorator_list):
            # Also lint classes named ``*Source`` even without the
            # decorator — many adapters in info_intel are registered
            # via gateway_adapter.py rather than per-class decorator.
            if not node.name.endswith("Source") and node.name != "SourceBase":
                continue
        if node.name == "SourceBase":
            continue  # skip the base class itself

        findings.extend(_lint_class(path, node))
    return findings


def _lint_class(path: Path, cls: ast.ClassDef) -> list[Finding]:
    out: list[Finding] = []

    # L001 — content_schema present
    if _find_method(cls, "content_schema") is None:
        out.append(Finding(
            "warn", "L001", path, cls.lineno, cls.name,
            "missing content_schema() — agents can't introspect Item shape",
        ))

    # L002 — required_creds present (warn only; SourceBase provides default)
    if _find_method(cls, "required_creds") is None:
        out.append(Finding(
            "info", "L002", path, cls.lineno, cls.name,
            "missing required_creds() — relying on SourceBase default (empty list)",
        ))

    # L003 / L004 — fetch() body checks
    fetch = _find_method(cls, "fetch")
    if fetch is None:
        out.append(Finding(
            "error", "L010", path, cls.lineno, cls.name,
            "missing fetch() — Source Protocol requires it",
        ))
        return out

    for sid_expr in _find_keyword_assignments(fetch, "source_id"):
        bad = _expr_has_call_matching(sid_expr, _TIMESTAMP_CALL_PATTERNS + _NONDETERMINISTIC_PATTERNS)
        if bad is not None:
            out.append(Finding(
                "error", "L003", path, sid_expr.lineno, cls.name,
                f"source_id includes a non-stable call ({bad!r}) — IDs must "
                f"be reproducible across fetches; bake from upstream IDs only",
            ))

    for ca_expr in _find_keyword_assignments(fetch, "created_at"):
        bad = _expr_has_call_matching(ca_expr, _TIMESTAMP_CALL_PATTERNS)
        if bad is not None:
            out.append(Finding(
                "error", "L004", path, ca_expr.lineno, cls.name,
                f"created_at uses a fresh-now timestamp ({bad!r}) — must be "
                f"the upstream event's own timestamp, not fetch-time",
            ))

    # L005 — credential exposure in __repr__
    repr_method = _find_method(cls, "__repr__")
    if repr_method is not None:
        body_src = ast.unparse(repr_method)
        if "credential" in body_src or "creds" in body_src:
            out.append(Finding(
                "warn", "L005", path, repr_method.lineno, cls.name,
                "__repr__ references credential/creds — risk of leaking "
                "secrets via debug logs",
            ))

    return out


# ── Walk inputs ─────────────────────────────────────────────────────────────


_DEFAULT_PATHS: tuple = ()  # Override via CLI args; no project-specific defaults.


def _iter_py_files(target: Path) -> Iterator[Path]:
    if target.is_file():
        if target.suffix == ".py":
            yield target
    elif target.is_dir():
        for p in sorted(target.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            yield p


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dgw lint", description=__doc__.split("\n")[0])
    parser.add_argument(
        "paths", nargs="*",
        help="Files or directories to lint (default: known source dirs).",
    )
    parser.add_argument(
        "--strict", action="store_true",
        help="Treat warnings as errors (non-zero exit on any warning).",
    )
    args = parser.parse_args(argv)

    targets: list[Path] = []
    if args.paths:
        targets = [Path(p) for p in args.paths]
    else:
        targets = [p for p in _DEFAULT_PATHS if p.exists()]

    all_findings: list[Finding] = []
    for target in targets:
        for f in _iter_py_files(target):
            all_findings.extend(lint_file(f))

    for finding in all_findings:
        print(finding.render())

    errors = sum(1 for f in all_findings if f.severity == "error")
    warns = sum(1 for f in all_findings if f.severity == "warn")
    print(
        f"\n{len(all_findings)} finding(s): {errors} error, {warns} warn, "
        f"{len(all_findings) - errors - warns} info",
        file=sys.stderr,
    )

    if errors:
        return 2
    if warns and args.strict:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
