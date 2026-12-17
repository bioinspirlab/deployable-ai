#!/usr/bin/env python3
"""Check an edited app_cfg.yaml against its committed version; exit 1 on findings.

Usage: .venv/bin/python scripts/check_cfg.py [file] [git ref, default HEAD]
Each finding gives file:line, and a sed fix when restoring a committed line is certain.
"""

from __future__ import annotations

import difflib
import shlex
import subprocess
import sys
from pathlib import Path

import yaml

DEFAULT_CFG = Path(__file__).resolve().parents[1] / 'backseat_app' / 'config' / 'app_cfg.yaml'


class UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that fails on duplicate keys, which PyYAML otherwise overwrites silently."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        keys = []
        for k, _ in node.value:
            key = self.construct_object(k, deep=deep)
            if key in keys:             # point at the second one
                first = node.value[keys.index(key)][0].start_mark.line + 1
                raise yaml.constructor.ConstructorError(
                    None, None, f'duplicate key {key!r} (first at line {first})', k.start_mark
                )
            keys.append(key)
        return super().construct_mapping(node, deep=deep)


def flatten(node: dict, prefix: str = '') -> dict:
    """Map each dotted key path to its leaf value."""
    out = {}
    for key, value in node.items():
        nested = isinstance(value, dict) and value
        out.update(flatten(value, f'{prefix}{key}.') if nested else {f'{prefix}{key}': value})
    return out


def kind(value: object) -> str | None:
    """Return the type name; None matches any type and int matches float."""
    if value is None:
        return None
    return 'number' if type(value) in (int, float) else type(value).__name__


def guess(word: object, choices: list) -> str:
    """Return " (did you mean 'X'?)" for the closest choice, or ''."""
    close = difflib.get_close_matches(str(word), [str(c) for c in choices], n=1, cutoff=0.6)
    return f' (did you mean {close[0]!r}?)' if close else ''


def find_problems(cfg: dict, ref: dict) -> list[str]:
    """Report moved, missing, new and retyped keys, unknown class names and bad conf values."""
    return [problem for _, problem, _ in locate_problems(cfg, ref)]


def locate_problems(cfg: dict, ref: dict) -> list:
    """Return (key path, problem, bad value) for each finding."""
    new, old = flatten(cfg), flatten(ref)
    gone, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
    leaf = {p: p.rsplit('.', 1)[-1] for p in gone + added}
    problems, missing = [], []
    for p in gone:
        dest = [q for q in added if leaf[q] == leaf[p]]
        if dest:
            problems.append((dest[0], f'moved {p} -> {", ".join(dest)}', False))
        else:
            problems.append((p, f'missing {p}', False))
            missing.append(p)
    problems += [(q, f'new {q}{guess(q, missing)}', False)
                 for q in added if all(leaf[q] != leaf[p] for p in gone)]
    for p in sorted(set(old) & set(new)):
        a, b = kind(old[p]), kind(new[p])
        if a and b and a != b:
            problems.append((p, f'type {p}: {a} -> {b} ({new[p]!r})', True))
    # Without status_class_names the detector uses its built-in list, so there is nothing to check.
    names = (cfg.get('detection') or {}).get('status_class_names')
    for t in cfg.get('target_priorities') or []:
        if names and t not in names:
            problems.append((f'target_priorities[{t}]', f'target_priorities: {t!r} not in '
                             f'detection.status_class_names{guess(t, names)}', False))
    # A class_conf name typo falls back to detection.conf. A value outside (0, 1] drops
    # every box of that class (8.5 typed for 0.85) or keeps every box (0).
    det = cfg.get('detection') or {}
    class_conf = det.get('class_conf')
    if class_conf is None:          # absent or empty: no per-class floors
        class_conf = {}
    elif not isinstance(class_conf, dict):
        problems.append(('detection.class_conf', 'detection.class_conf must be "class name: conf" '
                         f'lines, got {class_conf!r}', False))
        class_conf = {}
    for c in class_conf:
        if names and c not in names:
            problems.append((f'detection.class_conf.{c}', f'detection.class_conf: {c!r} not in '
                             f'detection.status_class_names{guess(c, names)}', False))
    confs = [('detection.conf', det.get('conf'))] if 'conf' in det else []
    confs += [(f'detection.class_conf.{c}', v) for c, v in class_conf.items()]
    for key, value in confs:
        if type(value) not in (int, float) or not 0 < value <= 1:
            problems.append((key, f'{key} must be a number in (0, 1], got {value!r}', True))
    return problems


def key_lines(text: str) -> dict:
    """Map each dotted key path (list items as path[item]) to (line, value is on that line alone).

    A path that two keys share (a literal 'a.b' and a nested a: b:) maps to None.
    """
    out = {}

    def put(path, where):
        out[path] = None if path in out else where

    def walk(node, prefix):
        if isinstance(node, yaml.MappingNode):
            for k, v in node.value:
                line = k.start_mark.line + 1
                alone = isinstance(v, yaml.ScalarNode) and not node.flow_style \
                    and v.end_mark.line + 1 == line
                put(prefix + str(k.value), (line, alone))
                walk(v, f'{prefix}{k.value}.')
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                if isinstance(item, yaml.ScalarNode):
                    put(f'{prefix[:-1]}[{item.value}]', (item.start_mark.line + 1, False))

    walk(yaml.compose(text, Loader=yaml.SafeLoader), '')
    return out


def lf_only(text: str) -> bool:
    """True if '\\n' is the only line break; YAML also breaks on \\r, U+2028 and others, sed does not."""
    parts = text.split('\n')
    return text.splitlines() == (parts[:-1] if parts[-1] == '' else parts)


def has_alias(text: str) -> bool:
    """True if the YAML uses an alias (*name) before any syntax error."""
    seen = False
    try:
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            seen = seen or isinstance(event, yaml.AliasEvent)
    except yaml.YAMLError:
        pass
    return seen


def whitespace_edits(lines: list, head: list) -> list:
    """Return (line, committed text) for edited lines that equal their committed line minus whitespace."""
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, head, lines, False).get_opcodes():
        if op == 'replace' and i2 - i1 == j2 - j1:
            out += [(j + 1, a) for a, j in zip(head[i1:i2], range(j1, j2))
                    if a != lines[j] and ''.join(a.split()) == ''.join(lines[j].split())]
    return out


def sed_fix(path: str, line: int, text: str) -> str:
    """Return a bash command that replaces line `line` of path with text."""
    text = text.replace('\\', '\\\\').replace('/', '\\/').replace('&', '\\&')
    script = f'{line}s/.*/{text}/'.replace("'", "'\\''")
    return f"sed -i '{script}' {shlex.quote(path)}"


def findings(path: str, text: str, head: str, base: dict, sure: bool) -> list:
    """Return (line or None, column or None, problem, fix or None) for each finding.

    sure=False (CRLF or YAML aliases) gives no sed fixes.
    """
    lines, head_lines = text.splitlines(), head.splitlines()
    try:
        cfg = yaml.load(text, Loader=UniqueKeyLoader) or {}
    except yaml.YAMLError as e:
        # Tabs and a missing space after ':' show up here; restore those lines from HEAD.
        mark, ctx = getattr(e, 'problem_mark', None), getattr(e, 'context_mark', None)
        problem = getattr(e, 'problem', None) or str(e)
        if getattr(e, 'context', None):
            # A scanner context marks the token's start (a key); a parser context is just the block.
            near = ctx and mark and ctx.line != mark.line and e.context.startswith('while scanning')
            at = f' at line {ctx.line + 1}' if near else ''
            problem += f' ({e.context}{at})'
        out = [(mark.line + 1, mark.column + 1, problem, None)] if mark else [(None, None, problem, None)]
        for n, committed in whitespace_edits(lines, head_lines) if sure else []:
            fix = f'fix (whitespace only): {sed_fix(path, n, committed)}'
            if n == out[0][0]:
                out[0] = out[0][:3] + (fix,)
            else:
                out.append((n, None, 'only whitespace differs from the committed line', fix))
        return out
    here, there = key_lines(text), key_lines(head)
    valid = {p for p, _, _ in locate_problems(base, base)}
    out = []
    for key, problem, bad_value in locate_problems(cfg, base):
        if not here.get(key):           # a missing or ambiguous key
            committed = f' (committed at line {there[key][0]})' if there.get(key) else ''
            out.append((None, None, problem + committed, None))
            continue
        fix = None
        if sure and bad_value and there.get(key) and key not in valid and here[key][1] and there[key][1]:
            n = there[key][0]
            fix = f'fix (restores committed line {n}): {sed_fix(path, here[key][0], head_lines[n - 1])}'
        out.append((here[key][0], None, problem, fix))
    return out


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CFG).resolve()
    ref = sys.argv[2] if len(sys.argv) > 2 else 'HEAD'
    try:
        # Bytes, not text mode, which would turn CRLF into LF and hide it.
        text = path.read_bytes().decode('utf-8')
        git = ['git', '-C', str(path.parent), 'show', f'{ref}:./{path.name}']
        head = subprocess.run(git, check=True, stdout=subprocess.PIPE).stdout.decode('utf-8')
        base = yaml.load(head, Loader=UniqueKeyLoader) or {}
    except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError) as e:
        print(f'check_cfg: FAIL {e}')
        return 1
    lines = text.splitlines()
    try:
        sure = all(lf_only(t) and not has_alias(t) for t in (text, head))
        found = findings(str(path), text, head, base, sure)
    except Exception as e:              # an odd shape such as `detection: 7`
        found = [(None, None, f'could not check: {type(e).__name__}: {e}', None)]
    for line, col, problem, fix in found:
        where = f'{path}:{line}:' + (f'{col}:' if col else '') if line else f'{path}:'
        print(f'check_cfg: {where} {problem}')
        if line and line <= len(lines):
            print('    ' + lines[line - 1].replace('\t', '\\t')[:100])
        if fix:
            print(f'    {fix}')
    print(f'check_cfg: {"FAIL" if found else "OK"} {path} vs {ref}')
    if found:
        undo = ['git', '-C', str(path.parent), 'checkout', '--', path.name]
        print('check_cfg: undo all edits: ' + ' '.join(map(shlex.quote, undo)))
    return 1 if found else 0


if __name__ == '__main__':
    sys.exit(main())
