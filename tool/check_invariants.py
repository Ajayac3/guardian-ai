#!/usr/bin/env python3
"""Enforce Guardian AI architecture, safety, security, and compliance invariants.

Uses Python 3 standard library only. Exits 0 when all checks pass (warnings do
not fail unless --strict-ios is passed for iOS Xcode wiring), and exits 1 on
any violation.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

SKIP_DIRS = frozenset(
    {
        '.dart_tool',
        '.git',
        '.symlinks',
        'Pods',
        'build',
        'ephemeral',
        'node_modules',
    }
)

SERVICES_FORBIDDEN_DEPS = (
    'flutter',
    'flutter_test',
    'supabase_flutter',
    'livekit_client',
    'firebase_*',
    'geolocator',
    'cryptography',
    'http',
    'guardian_services_*',
)

FEATURES_FORBIDDEN_DEPS = (
    'guardian_services_*',
    'supabase_flutter',
    'livekit_client',
    'firebase_*',
    'geolocator',
)

APP_SWAP_SEAM_FORBIDDEN = (
    'guardian_services_*',
    'supabase_flutter',
    'livekit_client',
    'firebase_*',
    'geolocator',
)

# ADR D3 exact baseline ratchet: pre-existing direct backend SDK imports outside
# app/lib/bootstrap.dart. Never add new entries; remove entries once migrated.
APP_SWAP_SEAM_ALLOWLIST: dict[str, frozenset[str]] = {
    'app/lib/account_api.dart': frozenset({'supabase_flutter'}),
    'app/lib/settings_screen.dart': frozenset({'supabase_flutter'}),
}

# Pre-existing non-exhaustive TriggerKind equality checks on HEAD. Never add new
# entries — branch on TriggerKind with an exhaustive Dart 3 `switch`.
TRIGGER_KIND_NON_EXHAUSTIVE_BASELINE: dict[str, int] = {
    'app/lib/home_screen.dart': 2,
}

STREAM_SUB_LISTEN_RE = re.compile(
    r'\b([A-Za-z_]\w*)\s*=\s*[^;{}]*?\.listen\s*\(',
)
TRIGGER_KIND_EQ_RE = re.compile(
    r'(?:==|!=)\s*TriggerKind\.\w+|\bTriggerKind\.\w+\s*(?:==|!=)',
)

BANNED_DEPS = (
    'sqlcipher_flutter_libs',
    'sqlite3_flutter_libs',
    'sodium_libs',
    'drift',
)

FORBIDDEN_SESSION_METHODS = frozenset(
    {
        'end',
        'endSession',
        'terminate',
        'terminateSession',
        'closeSession',
    }
)

SENSITIVE_LOG_IDENTIFIERS = (
    'masterKey',
    'secret',
    'key.bytes',
    'plaintext',
    'publisherJwt',
    'contactToken',
)
SENSITIVE_LOG_RE = re.compile(
    r'(?<!\w)(?:'
    + '|'.join(re.escape(ident) for ident in SENSITIVE_LOG_IDENTIFIERS)
    + r')(?!\w)'
)

REQUIRED_ANDROID_PERMS = (
    'android.permission.FOREGROUND_SERVICE_MICROPHONE',
    'android.permission.FOREGROUND_SERVICE_CAMERA',
    'android.permission.FOREGROUND_SERVICE_LOCATION',
)
FORBIDDEN_ANDROID_PERMS = ('android.permission.SEND_SMS',)
REQUIRED_FGS_TYPE = 'microphone|camera|location'
ANDROID_NS = 'http://schemas.android.com/apk/res/android'

DART_DIRECTIVE_RE = re.compile(
    r'\b(?:import|export)\s+[\'"]([^\'"]+)[\'"]',
)
DART_CLASS_RE = re.compile(
    r'\b(?:(?:abstract|base|interface|final|sealed|mixin)\s+)*'
    r'(?:class|mixin)\s+([A-Za-z_]\w*)(?:<[^>{]*>)?([^{;]*)\{',
)
ANNOTATION_RE = re.compile(
    r'^\s*@[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*',
)
PRINT_CALL_RE = re.compile(r'(?<![.\w$])print\s*\(')
LOG_CALL_RE = re.compile(
    r'(?:(?<![.\w$])_log\s*\.\s*[A-Za-z_]\w*'
    r'|\bdeveloper\s*\.\s*log'
    r'|(?<![.\w$])debugPrint)\s*\(',
)
UPDATE_OR_RPC_RE = re.compile(
    r'\.\s*(update|rpc)\s*(?:<[^>()]*>)?\s*\(',
)
ENDED_VALUE_RE = re.compile(
    r'''(?:['"]ended['"]|\bSessionStatus\.ended\b)''',
)
TS_IMPORT_FROM_RE = re.compile(
    r'(?:^|[;\n])\s*(import|export)\s+[^;\n]*?\bfrom\s*[\'"]([^\'"]+)[\'"]',
)
TS_IMPORT_FROM_MULTILINE_RE = re.compile(
    r'(?:^|[;\n])\s*(import|export)\s+(?:type\s+)?\{[^};]*\}\s*from\s*[\'"]([^\'"]+)[\'"]',
)
TS_SIDE_EFFECT_IMPORT_RE = re.compile(
    r'(?:^|[;\n])\s*(import)\s*[\'"]([^\'"]+)[\'"]',
)
TS_DYNAMIC_IMPORT_RE = re.compile(
    r'\b(import|require)\s*\(\s*[\'"`]([^\'"`]+)[\'"`]\s*\)',
)
SQL_CREATE_TABLE_RE = re.compile(
    r'\bcreate\s+table\s+(?:if\s+not\s+exists\s+)?'
    r'"?public"?\s*\.\s*"?([A-Za-z_][A-Za-z0-9_]*)"?\b',
    re.IGNORECASE,
)
SQL_ENABLE_RLS_RE = re.compile(
    r'\balter\s+table\s+(?:if\s+exists\s+)?(?:only\s+)?'
    r'"?public"?\s*\.\s*"?([A-Za-z_][A-Za-z0-9_]*)"?\s+'
    r'enable\s+row\s+level\s+security\b',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Finding:
    check: str
    path: str
    line: int | None
    message: str

    def format(self, severity: str = 'FAIL') -> str:
        loc = f'{self.path}:{self.line}' if self.line is not None else self.path
        return f'{severity} [{self.check}] {loc}: {self.message}'


def rel_posix(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def line_of(text: str, index: int) -> int:
    return text.count('\n', 0, index) + 1


def matches_any(name: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def iter_files(root: Path, base: Path, suffix: str) -> list[Path]:
    if not base.exists():
        return []
    out: list[Path] = []
    for path in sorted(base.rglob(f'*{suffix}')):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        out.append(path)
    return out


def list_dart_lib_files(root: Path) -> list[Path]:
    """List tracked (and new non-ignored) Dart files under app/lib or packages/**/lib."""
    candidates: list[Path] = []
    if (root / '.git').exists():
        proc = subprocess.run(
            [
                'git',
                '-C',
                str(root),
                'ls-files',
                '--cached',
                '--others',
                '--exclude-standard',
                '--',
                '*.dart',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            for rel in sorted(set(proc.stdout.splitlines())):
                if not rel:
                    continue
                p = root / rel
                if not p.is_file():
                    continue
                parts = Path(rel).parts
                if any(part in SKIP_DIRS for part in parts):
                    continue
                if is_dart_lib_path(parts):
                    candidates.append(p)
            return candidates

    for top in ('app', 'packages'):
        for p in iter_files(root, root / top, '.dart'):
            if is_dart_lib_path(p.relative_to(root).parts):
                candidates.append(p)
    return sorted(set(candidates))


def is_dart_lib_path(parts: tuple[str, ...]) -> bool:
    if len(parts) < 3:
        return False
    if parts[0] == 'app' and parts[1] == 'lib':
        return True
    if parts[0] == 'packages' and 'lib' in parts[2:]:
        # Avoid matching test/ fixtures named lib/.
        lib_idx = parts.index('lib')
        return 'test' not in parts[:lib_idx]
    return False


def strip_c_like(text: str, *, allow_backticks: bool = False) -> tuple[str, str]:
    """Return (no_comments, no_comments_or_strings) preserving length & newlines."""
    n = len(text)
    no_comments = list(text)
    masked = list(text)

    def blank(target: list[str], start: int, end: int) -> None:
        for idx in range(start, end):
            if target[idx] != '\n':
                target[idx] = ' '

    def scan(pos: int, *, stop_on_rbrace: bool = False) -> int:
        brace_depth = 0
        while pos < n:
            ch = text[pos]
            nxt = text[pos + 1] if pos + 1 < n else ''

            if stop_on_rbrace:
                if ch == '{':
                    brace_depth += 1
                    pos += 1
                    continue
                if ch == '}':
                    if brace_depth == 0:
                        return pos
                    brace_depth -= 1
                    pos += 1
                    continue

            # Line comment
            if ch == '/' and nxt == '/':
                end = text.find('\n', pos + 2)
                if end == -1:
                    end = n
                blank(no_comments, pos, end)
                blank(masked, pos, end)
                pos = end
                continue

            # Block comment
            if ch == '/' and nxt == '*':
                end = text.find('*/', pos + 2)
                end = n if end == -1 else end + 2
                blank(no_comments, pos, end)
                blank(masked, pos, end)
                pos = end
                continue

            # Dart raw string literal: r'...', r"...", r'''...''', r"""..."""
            if (
                not allow_backticks
                and ch == 'r'
                and nxt in ("'", '"')
                and (pos == 0 or not (text[pos - 1].isalnum() or text[pos - 1] in '_$'))
            ):
                q = nxt
                delim = q * 3 if text[pos + 1 : pos + 4] == q * 3 else q
                end = text.find(delim, pos + 1 + len(delim))
                end = n if end == -1 else end + len(delim)
                blank(masked, pos, end)
                pos = end
                continue

            # Triple-quoted Dart string literal
            if not allow_backticks and ch in ("'", '"') and text[pos : pos + 3] == ch * 3:
                pos = scan_string(pos, ch * 3, allow_interp=True)
                continue

            # Single-line string literal
            if ch in ("'", '"'):
                pos = scan_string(pos, ch, allow_interp=not allow_backticks)
                continue

            # JS/TS template literal
            if allow_backticks and ch == '`':
                pos = scan_string(pos, '`', allow_interp=True)
                continue

            pos += 1
        return pos

    def scan_string(start: int, delim: str, *, allow_interp: bool) -> int:
        dlen = len(delim)
        blank(masked, start, min(start + dlen, n))
        pos = start + dlen
        while pos < n:
            if text.startswith(delim, pos):
                blank(masked, pos, pos + dlen)
                return pos + dlen
            ch = text[pos]
            if ch == '\\' and pos + 1 < n:
                blank(masked, pos, pos + 2)
                pos += 2
                continue
            if allow_interp and ch == '$' and pos + 1 < n and text[pos + 1] == '{':
                blank(masked, pos, pos + 2)
                pos = scan(pos + 2, stop_on_rbrace=True)
                if pos < n and text[pos] == '}':
                    blank(masked, pos, pos + 1)
                    pos += 1
                continue
            if ch != '\n':
                masked[pos] = ' '
            pos += 1
        return pos

    scan(0)
    return ''.join(no_comments), ''.join(masked)


def strip_sql_comments(text: str) -> str:
    """Strip SQL -- and /* */ comments while preserving string literals & newlines."""
    n = len(text)
    out = list(text)
    pos = 0
    while pos < n:
        ch = text[pos]
        nxt = text[pos + 1] if pos + 1 < n else ''
        if ch == '-' and nxt == '-':
            end = text.find('\n', pos + 2)
            if end == -1:
                end = n
            for idx in range(pos, end):
                out[idx] = ' '
            pos = end
            continue
        if ch == '/' and nxt == '*':
            end = text.find('*/', pos + 2)
            end = n if end == -1 else end + 2
            for idx in range(pos, end):
                if out[idx] != '\n':
                    out[idx] = ' '
            pos = end
            continue
        if ch == "'":
            pos += 1
            while pos < n:
                if text[pos] == "'":
                    if pos + 1 < n and text[pos + 1] == "'":
                        pos += 2
                        continue
                    pos += 1
                    break
                pos += 1
            continue
        if ch == '$' and (pos + 1 < n):
            m = re.match(r'\$[A-Za-z_0-9]*\$', text[pos:])
            if m:
                tag = m.group(0)
                end = text.find(tag, pos + len(tag))
                pos = n if end == -1 else end + len(tag)
                continue
        pos += 1
    return ''.join(out)


def find_matching(text: str, open_idx: int, open_ch: str, close_ch: str) -> int | None:
    depth = 0
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return None


def strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == '#' and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def parse_pubspec_deps(
    path: Path,
    sections: frozenset[str] = frozenset(
        {'dependencies', 'dev_dependencies', 'dependency_overrides'}
    ),
) -> list[tuple[int, str, str]]:
    """Return (lineno, section, key) for direct entries under dependency sections."""
    results: list[tuple[int, str, str]] = []
    current_section: str | None = None
    entry_indent: int | None = None

    for lineno, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
        cleaned = strip_yaml_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(' '))
        stripped = cleaned.lstrip(' ')
        if indent == 0:
            m = re.match(r'^([A-Za-z0-9_-]+)\s*:', stripped)
            if m and m.group(1) in sections:
                current_section = m.group(1)
                entry_indent = None
            else:
                current_section = None
                entry_indent = None
            continue
        if current_section is None:
            continue
        if stripped.startswith('-'):
            continue
        if entry_indent is None:
            entry_indent = indent
        if indent < entry_indent:
            entry_indent = indent
        if indent == entry_indent:
            m = re.match(r'^["\']?([A-Za-z0-9_]+)["\']?\s*:', stripped)
            if m:
                results.append((lineno, current_section, m.group(1)))
    return results


def extract_dart_package_directives(path: Path) -> list[tuple[int, str, str]]:
    """Return (lineno, uri, package_name_or_empty) for import/export directives."""
    text = path.read_text(encoding='utf-8')
    no_comments, masked = strip_c_like(text)
    out: list[tuple[int, str, str]] = []
    for m in DART_DIRECTIVE_RE.finditer(no_comments):
        # Ensure the import/export keyword itself was not inside a string literal.
        if masked[m.start()] == ' ':
            continue
        uri = m.group(1)
        pkg = ''
        if uri.startswith('package:'):
            pkg = uri[len('package:') :].split('/', 1)[0]
        out.append((line_of(text, m.start()), uri, pkg))
    return out


def check_services_pure_dart(root: Path) -> list[Finding]:
    """(a) packages/services must stay pure Dart (no Flutter / backend SDKs)."""
    findings: list[Finding] = []
    pkg_dir = root / 'packages' / 'services'
    pubspec = pkg_dir / 'pubspec.yaml'
    if pubspec.is_file():
        for lineno, section, dep in parse_pubspec_deps(
            pubspec,
            frozenset(
                {'environment', 'dependencies', 'dev_dependencies', 'dependency_overrides'}
            ),
        ):
            if section == 'environment' and dep == 'flutter':
                findings.append(
                    Finding(
                        'services_pure_dart',
                        rel_posix(root, pubspec),
                        lineno,
                        'packages/services must be pure Dart (forbidden environment key: flutter)',
                    )
                )
            elif section != 'environment' and matches_any(dep, SERVICES_FORBIDDEN_DEPS):
                findings.append(
                    Finding(
                        'services_pure_dart',
                        rel_posix(root, pubspec),
                        lineno,
                        f'forbidden dependency `{dep}` in {section} (packages/services is pure Dart)',
                    )
                )

    for dart_file in iter_files(root, pkg_dir / 'lib', '.dart'):
        for lineno, uri, pkg in extract_dart_package_directives(dart_file):
            if uri == 'dart:ui' or (pkg and matches_any(pkg, SERVICES_FORBIDDEN_DEPS)):
                findings.append(
                    Finding(
                        'services_pure_dart',
                        rel_posix(root, dart_file),
                        lineno,
                        f'forbidden import/export `{uri}` in pure-Dart packages/services',
                    )
                )
    return findings


def check_features_boundaries(root: Path) -> list[Finding]:
    """(b) packages/features/* must not depend on impl packages or backend SDKs."""
    findings: list[Finding] = []
    features_root = root / 'packages' / 'features'
    if not features_root.is_dir():
        return findings
    for feature_dir in sorted(p for p in features_root.iterdir() if p.is_dir()):
        pubspec = feature_dir / 'pubspec.yaml'
        if pubspec.is_file():
            for lineno, section, dep in parse_pubspec_deps(pubspec):
                if matches_any(dep, FEATURES_FORBIDDEN_DEPS):
                    findings.append(
                        Finding(
                            'features_boundaries',
                            rel_posix(root, pubspec),
                            lineno,
                            f'forbidden dependency `{dep}` in {section}',
                        )
                    )
        for dart_file in iter_files(root, feature_dir / 'lib', '.dart'):
            for lineno, uri, pkg in extract_dart_package_directives(dart_file):
                if pkg and matches_any(pkg, FEATURES_FORBIDDEN_DEPS):
                    findings.append(
                        Finding(
                            'features_boundaries',
                            rel_posix(root, dart_file),
                            lineno,
                            f'forbidden import/export `{uri}` in feature package',
                        )
                    )
    return findings


def check_app_swap_seam(root: Path) -> tuple[list[Finding], list[str]]:
    """(c) ADR D3 swap seam: only app/lib/bootstrap.dart binds service impls/SDKs."""
    findings: list[Finding] = []
    notes: list[str] = []
    seen_allowlisted: dict[str, set[str]] = {
        k: set() for k in APP_SWAP_SEAM_ALLOWLIST
    }

    for dart_file in iter_files(root, root / 'app' / 'lib', '.dart'):
        rel = rel_posix(root, dart_file)
        if rel == 'app/lib/bootstrap.dart':
            continue
        allowed = APP_SWAP_SEAM_ALLOWLIST.get(rel, frozenset())
        for lineno, uri, pkg in extract_dart_package_directives(dart_file):
            if pkg and matches_any(pkg, APP_SWAP_SEAM_FORBIDDEN):
                if pkg in allowed:
                    seen_allowlisted[rel].add(pkg)
                else:
                    findings.append(
                        Finding(
                            'swap_seam',
                            rel,
                            lineno,
                            f'forbidden import/export `{uri}` outside app/lib/bootstrap.dart (ADR D3)',
                        )
                    )

    for rel, allowed_pkgs in sorted(APP_SWAP_SEAM_ALLOWLIST.items()):
        if not (root / rel).is_file():
            continue
        unused = sorted(allowed_pkgs - seen_allowlisted[rel])
        if unused:
            notes.append(
                f'NOTE [swap_seam] {rel}: allowlisted import(s) {unused} no longer present; tighten APP_SWAP_SEAM_ALLOWLIST.'
            )
    return findings, notes


def strip_leading_annotations(header: str) -> tuple[str, int]:
    """Strip leading Dart @annotations from a class member header, returning (rest, offset)."""
    offset = 0
    n = len(header)
    while offset < n:
        while offset < n and header[offset].isspace():
            offset += 1
        m = ANNOTATION_RE.match(header[offset:])
        if not m:
            break
        offset += m.end()
        while offset < n and header[offset].isspace():
            offset += 1
        if offset < n and header[offset] == '(':
            end = find_matching(header, offset, '(', ')')
            if end is None:
                break
            offset = end + 1
    return header[offset:], offset


def extract_member_name(header: str) -> tuple[str, int] | None:
    """Return (member_name, relative_index) from a masked top-level Dart member header."""
    rest, base_offset = strip_leading_annotations(header)
    arrow = rest.find('=>')
    if arrow != -1:
        rest = rest[:arrow]

    # Find first top-level `(` outside angle brackets `<...>` and `[...]`.
    angle = 0
    bracket = 0
    first_paren = -1
    for idx, ch in enumerate(rest):
        if ch == '<':
            angle += 1
        elif ch == '>' and angle > 0:
            angle -= 1
        elif ch == '[':
            bracket += 1
        elif ch == ']' and bracket > 0:
            bracket -= 1
        elif ch == '(' and angle == 0 and bracket == 0:
            first_paren = idx
            break

    head = rest if first_paren == -1 else rest[:first_paren]

    # Getter / setter declaration: `... get foo` or `... set foo(`
    m_get = re.search(r'\b(?:get|set)\s+([A-Za-z_]\w*)\b', head)
    if m_get:
        return m_get.group(1), base_offset + m_get.start(1)

    if first_paren == -1:
        return None

    prefix = head.rstrip()
    # Strip trailing generic method type parameter list `<T, U>`.
    if prefix.endswith('>'):
        depth = 0
        cut = None
        for idx in range(len(prefix) - 1, -1, -1):
            if prefix[idx] == '>':
                depth += 1
            elif prefix[idx] == '<':
                depth -= 1
                if depth == 0:
                    cut = idx
                    break
        if cut is not None:
            prefix = prefix[:cut].rstrip()

    m_name = re.search(r'([A-Za-z_]\w*)$', prefix)
    if not m_name:
        return None
    return m_name.group(1), base_offset + m_name.start(1)


def iter_top_level_member_headers(masked_body: str, body_start: int) -> list[tuple[str, int]]:
    """Extract (header_text, abs_start_offset) for top-level members in a class body."""
    headers: list[tuple[str, int]] = []
    n = len(masked_body)
    pos = 0
    header_start = 0
    paren = 0
    bracket = 0
    while pos < n:
        ch = masked_body[pos]
        if ch == '(':
            paren += 1
        elif ch == ')' and paren > 0:
            paren -= 1
        elif ch == '[':
            bracket += 1
        elif ch == ']' and bracket > 0:
            bracket -= 1
        elif ch == '{' and paren == 0 and bracket == 0:
            headers.append((masked_body[header_start:pos], body_start + header_start))
            end = find_matching(masked_body, pos, '{', '}')
            if end is None:
                return headers
            pos = end + 1
            header_start = pos
            continue
        elif ch == ';' and paren == 0 and bracket == 0:
            headers.append((masked_body[header_start:pos], body_start + header_start))
            pos += 1
            header_start = pos
            continue
        pos += 1
    return headers


def check_server_authoritative_termination(root: Path) -> list[Finding]:
    """(d) No client-side session end methods or .update()/.rpc() writes of 'ended'."""
    findings: list[Finding] = []
    for dart_file in list_dart_lib_files(root):
        text = dart_file.read_text(encoding='utf-8')
        no_comments, masked = strip_c_like(text)
        rel = rel_posix(root, dart_file)

        # 1. Forbid termination methods on SessionService and its implementations.
        for m in DART_CLASS_RE.finditer(masked):
            cls_name = m.group(1)
            clauses = m.group(2)
            is_session_service = cls_name == 'SessionService' or bool(
                re.search(
                    r'\b(?:implements|extends|with|on)\b[^{;]*\bSessionService\b',
                    clauses,
                )
            )
            if not is_session_service:
                continue
            open_brace = m.end() - 1
            close_brace = find_matching(masked, open_brace, '{', '}')
            if close_brace is None:
                continue
            body_start = open_brace + 1
            body = masked[body_start:close_brace]
            for header, abs_start in iter_top_level_member_headers(body, body_start):
                extracted = extract_member_name(header)
                if extracted is None:
                    continue
                member_name, rel_idx = extracted
                if member_name in FORBIDDEN_SESSION_METHODS:
                    findings.append(
                        Finding(
                            'server_authoritative_termination',
                            rel,
                            line_of(text, abs_start + rel_idx),
                            f'forbidden method `{member_name}` on `{cls_name}` (termination is server-authoritative)',
                        )
                    )

        # 2. Forbid writing 'ended' or SessionStatus.ended inside .update() / .rpc().
        for m in UPDATE_OR_RPC_RE.finditer(masked):
            call_kind = m.group(1)
            open_paren = m.end() - 1
            close_paren = find_matching(masked, open_paren, '(', ')')
            if close_paren is None:
                continue
            args = no_comments[open_paren : close_paren + 1]
            hit = ENDED_VALUE_RE.search(args)
            if hit:
                findings.append(
                    Finding(
                        'server_authoritative_termination',
                        rel,
                        line_of(text, open_paren + hit.start()),
                        f'forbidden `{hit.group(0)}` inside .{call_kind}(...) (device cannot end a session)',
                    )
                )
    return findings


def check_banned_dependencies(root: Path) -> list[Finding]:
    """(e) Forbid EOL/banned packages across all **/pubspec.yaml."""
    findings: list[Finding] = []
    for pubspec in iter_files(root, root, 'pubspec.yaml'):
        if pubspec.name != 'pubspec.yaml':
            continue
        for lineno, section, dep in parse_pubspec_deps(pubspec):
            if dep in BANNED_DEPS:
                findings.append(
                    Finding(
                        'banned_dependencies',
                        rel_posix(root, pubspec),
                        lineno,
                        f'banned/EOL dependency `{dep}` in {section}',
                    )
                )
    return findings


def check_edge_functions_livekit(root: Path) -> list[Finding]:
    """(f) Supabase Edge functions must not import livekit-server-sdk (use jose)."""
    findings: list[Finding] = []
    fn_dir = root / 'supabase' / 'functions'
    patterns = (
        TS_IMPORT_FROM_RE,
        TS_IMPORT_FROM_MULTILINE_RE,
        TS_SIDE_EFFECT_IMPORT_RE,
        TS_DYNAMIC_IMPORT_RE,
    )
    for ts_file in iter_files(root, fn_dir, '.ts'):
        text = ts_file.read_text(encoding='utf-8')
        no_comments, masked = strip_c_like(text, allow_backticks=True)
        seen_lines: set[int] = set()
        for pat in patterns:
            for m in pat.finditer(no_comments):
                if masked[m.start(1)] == ' ':
                    continue
                spec = m.group(2)
                if 'livekit-server-sdk' in spec:
                    lineno = line_of(text, m.start(1))
                    if lineno in seen_lines:
                        continue
                    seen_lines.add(lineno)
                    findings.append(
                        Finding(
                            'edge_functions_no_livekit_sdk',
                            rel_posix(root, ts_file),
                            lineno,
                            f'forbidden import of `{spec}` (Deno Edge functions must mint LiveKit JWTs with `jose`)',
                        )
                    )
    return findings


def check_android_manifest(root: Path) -> list[Finding]:
    """(g) Verify AndroidManifest.xml FGS permissions, service attrs, and SEND_SMS off."""
    manifest = root / 'app' / 'android' / 'app' / 'src' / 'main' / 'AndroidManifest.xml'
    rel = 'app/android/app/src/main/AndroidManifest.xml'
    if not manifest.is_file():
        return [Finding('android_manifest', rel, None, 'AndroidManifest.xml not found')]

    try:
        tree = ET.parse(manifest)
    except ET.ParseError as exc:
        return [Finding('android_manifest', rel, None, f'invalid XML: {exc}')]

    findings: list[Finding] = []
    root_el = tree.getroot()
    name_attr = f'{{{ANDROID_NS}}}name'
    fgs_attr = f'{{{ANDROID_NS}}}foregroundServiceType'
    exp_attr = f'{{{ANDROID_NS}}}exported'

    perms: set[str] = set()
    for tag in ('uses-permission', 'uses-permission-sdk-23'):
        for el in root_el.findall(tag):
            perm = el.attrib.get(name_attr)
            if perm:
                perms.add(perm)

    for req in REQUIRED_ANDROID_PERMS:
        if req not in perms:
            findings.append(
                Finding(
                    'android_manifest',
                    rel,
                    None,
                    f'missing required permission `{req}`',
                )
            )

    for banned in FORBIDDEN_ANDROID_PERMS:
        if banned in perms:
            findings.append(
                Finding(
                    'android_manifest',
                    rel,
                    None,
                    f'forbidden active permission `{banned}` (must remain commented out by default)',
                )
            )

    services = root_el.findall('./application/service')
    matching_service = any(
        svc.attrib.get(fgs_attr) == REQUIRED_FGS_TYPE
        and svc.attrib.get(exp_attr) == 'false'
        for svc in services
    )
    if not matching_service:
        findings.append(
            Finding(
                'android_manifest',
                rel,
                None,
                f'no <service> declares android:foregroundServiceType="{REQUIRED_FGS_TYPE}" and android:exported="false"',
            )
        )
    return findings


def check_logging_hygiene(root: Path) -> list[Finding]:
    """(h) Forbid print() and sensitive identifiers inside log calls in Dart lib/."""
    findings: list[Finding] = []
    for dart_file in list_dart_lib_files(root):
        text = dart_file.read_text(encoding='utf-8')
        no_comments, masked = strip_c_like(text)
        rel = rel_posix(root, dart_file)

        for m in PRINT_CALL_RE.finditer(masked):
            findings.append(
                Finding(
                    'no_print',
                    rel,
                    line_of(text, m.start()),
                    'avoid print() in lib/ code; use Log from guardian_core',
                )
            )

        for m in LOG_CALL_RE.finditer(masked):
            open_paren = m.end() - 1
            close_paren = find_matching(masked, open_paren, '(', ')')
            if close_paren is None:
                continue
            args = no_comments[open_paren : close_paren + 1]
            for hit in SENSITIVE_LOG_RE.finditer(args):
                findings.append(
                    Finding(
                        'no_sensitive_logs',
                        rel,
                        line_of(text, open_paren + hit.start()),
                        f'sensitive identifier `{hit.group(0)}` must not appear in log calls',
                    )
                )
    return findings


def check_trigger_services(root: Path) -> list[Finding]:
    """(i) Every *TriggerService class in packages/features/trigger/lib/ implements TriggerService."""
    findings: list[Finding] = []
    trig_lib = root / 'packages' / 'features' / 'trigger' / 'lib'
    for dart_file in iter_files(root, trig_lib, '.dart'):
        text = dart_file.read_text(encoding='utf-8')
        _, masked = strip_c_like(text)
        rel = rel_posix(root, dart_file)
        for m in DART_CLASS_RE.finditer(masked):
            cls_name = m.group(1)
            clauses = m.group(2)
            if cls_name == 'TriggerService' or not cls_name.endswith('TriggerService'):
                continue
            impl_match = re.search(r'\bimplements\b([^{;]*)$', clauses)
            implements_iface = bool(
                impl_match and re.search(r'\bTriggerService\b', impl_match.group(1))
            )
            if not implements_iface:
                findings.append(
                    Finding(
                        'trigger_service_interface',
                        rel,
                        line_of(text, m.start(1)),
                        f'class `{cls_name}` must `implements TriggerService`',
                    )
                )
    return findings


def check_sql_rls(root: Path) -> list[Finding]:
    """(j) Every `create table public.<name>` in migrations enables RLS."""
    findings: list[Finding] = []
    mig_dir = root / 'supabase' / 'migrations'
    if not mig_dir.is_dir():
        return findings

    created: dict[str, tuple[str, int]] = {}
    rls_enabled: set[str] = set()
    for sql_file in sorted(mig_dir.glob('*.sql')):
        if not sql_file.is_file():
            continue
        raw = sql_file.read_text(encoding='utf-8')
        cleaned = strip_sql_comments(raw)
        rel = rel_posix(root, sql_file)
        for m in SQL_CREATE_TABLE_RE.finditer(cleaned):
            table = m.group(1).lower()
            created.setdefault(table, (rel, line_of(raw, m.start(1))))
        for m in SQL_ENABLE_RLS_RE.finditer(cleaned):
            rls_enabled.add(m.group(1).lower())

    for table, (rel, lineno) in sorted(created.items()):
        if table not in rls_enabled:
            findings.append(
                Finding(
                    'sql_rls',
                    rel,
                    lineno,
                    f'table `public.{table}` has no matching `alter table public.{table} enable row level security`',
                )
            )
    return findings


def check_ios_pbxproj_wiring(root: Path) -> list[Finding]:
    """(k) Warn (or fail under --strict-ios) if Swift files aren't in project.pbxproj."""
    ios_dir = root / 'app' / 'ios'
    pbxproj = ios_dir / 'Runner.xcodeproj' / 'project.pbxproj'
    if not ios_dir.is_dir():
        return []
    if not pbxproj.is_file():
        return [
            Finding(
                'ios_pbxproj_swift_wiring',
                'app/ios/Runner.xcodeproj/project.pbxproj',
                None,
                'project.pbxproj not found',
            )
        ]

    pbx_text = pbxproj.read_text(encoding='utf-8')
    findings: list[Finding] = []
    for swift_file in iter_files(root, ios_dir, '.swift'):
        name = swift_file.name
        if not re.search(rf'(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])', pbx_text):
            findings.append(
                Finding(
                    'ios_pbxproj_swift_wiring',
                    rel_posix(root, swift_file),
                    None,
                    f'`{name}` is not wired into app/ios/Runner.xcodeproj/project.pbxproj (requires Xcode on macOS)',
                )
            )
    return findings


def _extract_balanced_call(text: str, open_paren_idx: int) -> int:
    """Return index of matching ')' for text[open_paren_idx] == '(', or -1."""
    depth = 0
    for idx in range(open_paren_idx, len(text)):
        ch = text[idx]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth == 0:
                return idx
    return -1


def check_sync_stream_sub_self_cancel(root: Path) -> list[Finding]:
    """(l) Catch `_sub = stream.listen((e) { ... _sub?.cancel(); })` sync-emission leak.

    If `stream` is backed by `StreamController(sync: true)` (or emits synchronously
    during `.listen()`), `_sub` is still null inside the callback, so `_sub?.cancel()`
    silently no-ops and leaks the subscription unless a post-assignment cancel guard
    is executed after `.listen(...)` returns.
    """
    findings: list[Finding] = []
    for dart_file in list_dart_lib_files(root):
        raw = dart_file.read_text(encoding='utf-8')
        _, masked = strip_c_like(raw)
        rel = rel_posix(root, dart_file)
        for m in STREAM_SUB_LISTEN_RE.finditer(masked):
            var = m.group(1)
            open_idx = m.end() - 1
            close_idx = _extract_balanced_call(masked, open_idx)
            if close_idx == -1:
                continue
            callback_body = masked[open_idx + 1 : close_idx]
            self_cancel_re = re.compile(rf'(?<![.\w$]){re.escape(var)}\s*\??\s*\.\s*cancel\s*\(')
            if not self_cancel_re.search(callback_body):
                continue
            # Check the next ~350 chars after the `.listen(...)` statement for a post-assign guard
            # cancelling the assigned subscription (e.g. `if (terminatedSync) { _sub?.cancel(); }`).
            after = masked[close_idx + 1 : close_idx + 360]
            if not self_cancel_re.search(after):
                findings.append(
                    Finding(
                        'sync_stream_sub_leak',
                        rel,
                        line_of(raw, m.start(1)),
                        f'`{var} = ...listen(...)` cancels `{var}` inside its own callback without a post-assignment cancel guard (leaks on synchronous stream emission)',
                    )
                )
    return findings


def check_trigger_kind_exhaustive_switch(root: Path) -> tuple[list[Finding], list[str]]:
    """(m) Require exhaustive Dart 3 `switch` instead of `== TriggerKind.x` chains."""
    findings: list[Finding] = []
    notes: list[str] = []
    per_file: dict[str, list[int]] = {}
    for dart_file in list_dart_lib_files(root):
        raw = dart_file.read_text(encoding='utf-8')
        _, masked = strip_c_like(raw)
        rel = rel_posix(root, dart_file)
        lines = [line_of(raw, m.start()) for m in TRIGGER_KIND_EQ_RE.finditer(masked)]
        if lines:
            per_file[rel] = lines

    for rel, lines in sorted(per_file.items()):
        allowed = TRIGGER_KIND_NON_EXHAUSTIVE_BASELINE.get(rel, 0)
        if len(lines) > allowed:
            for ln in lines[allowed:]:
                findings.append(
                    Finding(
                        'exhaustive_trigger_kind',
                        rel,
                        ln,
                        'use an exhaustive Dart 3 `switch` on `TriggerKind` instead of `==`/`!=` branching',
                    )
                )
        elif allowed > 0 and len(lines) < allowed:
            notes.append(
                f'NOTE [exhaustive_trigger_kind] {rel}: debt shrank ({len(lines)} < baseline {allowed}); tighten TRIGGER_KIND_NON_EXHAUSTIVE_BASELINE'
            )

    for rel, allowed in sorted(TRIGGER_KIND_NON_EXHAUSTIVE_BASELINE.items()):
        if (root / rel).is_file() and rel not in per_file and allowed > 0:
            notes.append(
                f'NOTE [exhaustive_trigger_kind] {rel}: 0 hits (baseline {allowed}); remove from TRIGGER_KIND_NON_EXHAUSTIVE_BASELINE'
            )
    return findings, notes


def run_all(root: Path, *, strict_ios: bool = False) -> tuple[list[Finding], list[Finding], list[str]]:
    errors: list[Finding] = []
    warnings: list[Finding] = []
    notes: list[str] = []

    errors.extend(check_services_pure_dart(root))
    errors.extend(check_features_boundaries(root))
    seam_errors, seam_notes = check_app_swap_seam(root)
    errors.extend(seam_errors)
    notes.extend(seam_notes)
    errors.extend(check_server_authoritative_termination(root))
    errors.extend(check_banned_dependencies(root))
    errors.extend(check_edge_functions_livekit(root))
    errors.extend(check_android_manifest(root))
    errors.extend(check_logging_hygiene(root))
    errors.extend(check_trigger_services(root))
    errors.extend(check_sql_rls(root))
    errors.extend(check_sync_stream_sub_self_cancel(root))
    tk_errors, tk_notes = check_trigger_kind_exhaustive_switch(root)
    errors.extend(tk_errors)
    notes.extend(tk_notes)

    ios_findings = check_ios_pbxproj_wiring(root)
    if strict_ios:
        errors.extend(ios_findings)
    else:
        warnings.extend(ios_findings)

    return errors, warnings, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='Check Guardian AI architecture, safety, and compliance invariants.',
    )
    parser.add_argument(
        '--root',
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help='Repository root to inspect (default: parent of tool/).',
    )
    parser.add_argument(
        '--strict-ios',
        action='store_true',
        help='Fail if any app/ios/**/*.swift file is missing from project.pbxproj.',
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    errors, warnings, notes = run_all(root, strict_ios=args.strict_ios)

    for note in notes:
        print(note)
    for w in warnings:
        print(w.format('WARN'))
    for e in errors:
        print(e.format('FAIL'), file=sys.stderr)

    if errors:
        print(
            f'\nInvariant check FAILED: {len(errors)} violation(s), {len(warnings)} warning(s).',
            file=sys.stderr,
        )
        return 1

    print(
        f'Invariant check PASSED (13 checks; 0 violations, {len(warnings)} warning(s)).'
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
