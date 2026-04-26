"""Tests for the source linter.

Each test seeds a fixture file with a deliberately bad pattern and
asserts the linter raises the expected finding code.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from data_gateway_mcp.lint import lint_file, main


def _seed(tmp_path: Path, content: str, name: str = "fake_source.py") -> Path:
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return p


# ── L001 — missing content_schema ───────────────────────────────────────────


def test_l001_missing_content_schema(tmp_path):
    src = '''
from xmcp.platform.source import SourceContext

class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [], ctx.state
    def required_creds(self):
        return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    codes = {f.code for f in findings}
    assert "L001" in codes, f"missing L001 in {codes}"


def test_l001_quiet_when_present(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx): return [], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    codes = {f.code for f in findings}
    assert "L001" not in codes, f"L001 fired when content_schema is present: {codes}"


# ── L003 — non-stable source_id ─────────────────────────────────────────────


def test_l003_now_in_source_id(tmp_path):
    """L003 catches inline now() in source_id keyword arg.

    Phase-1 bugs (yfinance.live, fin.fomc) both built the bad value
    inline at the call site — same shape as this test. Local-variable
    indirection (`sid = now(); ... source_id=sid`) is NOT caught by
    this AST-only walker; that requires data-flow analysis. Document
    in the linter docstring; treat it as a known limit.
    """
    src = '''
import datetime as dt
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(
            source=self.name,
            source_id=f"{dt.datetime.now().isoformat()}-x",
        )], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    l003 = [f for f in findings if f.code == "L003"]
    assert l003, f"L003 should fire on inline dt.datetime.now() in source_id: {findings}"


def test_l003_uuid_in_source_id(tmp_path):
    src = '''
import uuid
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(source=self.name, source_id=str(uuid.uuid4()))], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    l003 = [f for f in findings if f.code == "L003"]
    assert l003, "L003 should fire on uuid.uuid4() in source_id"


def test_l003_quiet_on_stable_id(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(source=self.name, source_id=row["accession"] + row["cik"])], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    assert not [f for f in findings if f.code == "L003"], (
        f"L003 false-positive on a stable source_id: {findings}"
    )


# ── L004 — non-deterministic created_at ────────────────────────────────────


def test_l004_now_in_created_at(tmp_path):
    src = '''
import datetime as dt
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(
            source=self.name,
            source_id="abc",
            created_at=dt.datetime.now().isoformat(),
        )], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    l004 = [f for f in findings if f.code == "L004"]
    assert l004, f"L004 should fire on dt.datetime.now() in created_at: {findings}"


def test_l004_signal_now_iso_in_created_at(tmp_path):
    """The Signal.now_iso() helper is convenient but breaks determinism."""
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(
            source=self.name,
            source_id="abc",
            created_at=Signal.now_iso(),
        )], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    l004 = [f for f in findings if f.code == "L004"]
    assert l004, "L004 should fire on Signal.now_iso() in created_at"


def test_l004_quiet_on_upstream_timestamp(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(
            source=self.name,
            source_id=row["id"],
            created_at=row["filing_date"],
        )], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    assert not [f for f in findings if f.code == "L004"], (
        "L004 false-positive on upstream timestamp"
    )


# ── L005 — credential exposure in __repr__ ─────────────────────────────────


def test_l005_credential_in_repr(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx): return [], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
    def __repr__(self):
        return f"FooSource(credential={self._credential!r})"
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    l005 = [f for f in findings if f.code == "L005"]
    assert l005, f"L005 should fire on credential in repr: {findings}"


# ── L010 — missing fetch ───────────────────────────────────────────────────


def test_l010_missing_fetch(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    findings = lint_file(p)
    assert any(f.code == "L010" for f in findings)


# ── CLI exit codes ──────────────────────────────────────────────────────────


def test_cli_exit_zero_on_clean_file(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(source=self.name, source_id=row["id"], created_at=row["ts"])], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    rc = main([str(p)])
    assert rc == 0, "clean file should exit 0"


def test_cli_exit_two_on_error_finding(tmp_path):
    src = '''
import datetime as dt
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(source=self.name, source_id="x", created_at=dt.datetime.now())], ctx.state
    def content_schema(self): return {}
    def required_creds(self): return []
'''
    p = _seed(tmp_path, src)
    rc = main([str(p)])
    assert rc == 2, "L004 error should produce exit 2"


def test_cli_strict_promotes_warns(tmp_path):
    src = '''
class FooSource:
    name = "foo.bar"
    domain = "intel"
    def fetch(self, ctx):
        return [Signal(source=self.name, source_id="x", created_at="2026-01-01")], ctx.state
'''  # no content_schema → L001 warn
    p = _seed(tmp_path, src)
    assert main([str(p)]) == 0, "warn alone should exit 0 without --strict"
    assert main([str(p), "--strict"]) == 1, "warn with --strict should exit 1"
