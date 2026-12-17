"""Tests for scripts/get_report_card.sh with a stub ssh on PATH.

The stub ssh runs the remote command locally (cwd = STUB_HOME, the fake remote home), so the real
remote script runs against a local fake report_card tree and emits the real tar stream.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "get_report_card.sh"
STEM_A = "dive_20261125T100000Z"
STEM_B = "dive_20261125T231936Z"
STEM_C = "dive_20261126T010000Z"

SSH_STUB = """#!/bin/bash
# stub ssh: ssh [-o X]... host command
n=$(cat "$STUB_STATE" 2>/dev/null || echo 0); echo $((n+1)) > "$STUB_STATE"
while [ "$1" = "-o" ]; do shift 2; done
shift   # host
if [ "$n" -lt "${STUB_255:-0}" ]; then echo "ssh: connect failed" >&2; exit 255; fi
if [ -n "${STUB_GARBAGE:-}" ]; then echo "garbage, not a tar stream"; exit 0; fi
cd "$STUB_HOME" && exec bash -c "$1"
"""


def card_text(stem):
    return (f"TRITON MISSION REPORT CARD - FINAL\nMission: Triton62\n"
            f"Log file: {stem}.csv (20816 bytes)\n")


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    p = bindir / "ssh"
    p.write_text(SSH_STUB)
    p.chmod(0o755)
    home = tmp_path / "home"
    remote = home / "software/triton-deployable-ai/report_card"
    remote.mkdir(parents=True)
    out = tmp_path / "out"
    e = dict(os.environ)
    e.update(PATH=f"{bindir}:{e['PATH']}", OUT_DIR=str(out), RETRY_PAUSE="0",
             STUB_HOME=str(home), STUB_STATE=str(tmp_path / "state"), REMOTE_DIR=str(remote))
    for k in ("RETRIES", "STUB_255", "STUB_GARBAGE"):
        e.pop(k, None)
    return e, remote, out


def add_card(remote, stem, name=None, png=True, txt=True, stale=False):
    name = name or stem
    if png:
        (remote / f"{name}.png").write_bytes(b"STALE" if stale else b"PNG-" + stem.encode())
    if txt:
        (remote / f"{name}.txt").write_text(card_text(stem))


def run(e, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=e, capture_output=True,
                          text=True, timeout=60)


def calls(e):
    return int(Path(e["STUB_STATE"]).read_text())


def leftovers(out):
    return sorted(p.name for p in out.iterdir()) if out.exists() else []


def test_latest_present_copies_dive_pair_not_latest(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    add_card(remote, STEM_B)
    add_card(remote, STEM_B, "latest", stale=True)
    r = run(e, "triton-bs")
    assert r.returncode == 0, r.stderr
    assert leftovers(out) == [f"{STEM_B}.png", f"{STEM_B}.txt"]
    assert (out / f"{STEM_B}.png").read_bytes() == b"PNG-" + STEM_B.encode()
    assert "TRITON MISSION REPORT CARD" in r.stdout
    assert str(out / f"{STEM_B}.png") in r.stdout


def test_default_remote_dir_is_relative_to_home(env):
    e, remote, out = env
    add_card(remote, STEM_B)
    add_card(remote, STEM_B, "latest")
    e.pop("REMOTE_DIR")
    r = run(e, "triton-bs", "latest")
    assert r.returncode == 0, r.stderr
    assert (out / f"{STEM_B}.png").exists()


def test_latest_names_missing_pair_falls_back(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    add_card(remote, STEM_B, png=False)           # dive_B has only a txt
    add_card(remote, STEM_B, "latest")            # latest.txt names dive_B
    r = run(e, "triton-bs")
    assert r.returncode == 0, r.stderr
    assert "latest.txt" in r.stderr
    assert leftovers(out) == [f"{STEM_A}.png", f"{STEM_A}.txt"]


def test_latest_missing_uses_newest_complete_pair(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    add_card(remote, STEM_B)
    add_card(remote, STEM_C, txt=False)           # newer, png only: skipped
    r = run(e, "triton-bs", "latest")
    assert r.returncode == 0, r.stderr
    assert "missing" in r.stderr and STEM_B in r.stderr
    assert leftovers(out) == [f"{STEM_B}.png", f"{STEM_B}.txt"]


def test_no_cards_at_all(env):
    e, remote, out = env
    r = run(e, "triton-bs")
    assert r.returncode == 3
    assert leftovers(out) == []


def test_explicit_stem(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    add_card(remote, STEM_B)
    r = run(e, "triton-bs", STEM_A)
    assert r.returncode == 0, r.stderr
    assert leftovers(out) == [f"{STEM_A}.png", f"{STEM_A}.txt"]
    assert STEM_A in r.stdout


def test_missing_stem_exit3_no_retry(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    r = run(e, "triton-bs", "dive_19990101T000000Z")
    assert r.returncode == 3
    assert "not found" in r.stderr.lower() and "dive_19990101T000000Z" in r.stderr
    assert calls(e) == 1


def test_missing_dir_exit3(env):
    e, remote, out = env
    e["REMOTE_DIR"] = str(remote / "nope")
    r = run(e, "triton-bs")
    assert r.returncode == 3
    assert calls(e) == 1


def test_injection_is_harmless_and_spaces_work(env, tmp_path):
    e, remote, out = env
    e["REMOTE_DIR"] = "x; touch PWNED"
    assert run(e, "triton-bs").returncode == 3
    assert not (tmp_path / "home" / "PWNED").exists()
    assert run(e, "triton-bs", "latest; touch PWNED").returncode == 1
    assert not (tmp_path / "home" / "PWNED").exists()
    spaced = tmp_path / "home" / "my cards"
    spaced.mkdir()
    add_card(spaced, STEM_B)
    e["REMOTE_DIR"] = "my cards"
    r = run(e, "triton-bs", STEM_B)
    assert r.returncode == 0, r.stderr


def test_ssh_255_twice_then_success(env):
    e, remote, out = env
    add_card(remote, STEM_B)
    e.update(STUB_255="2", RETRIES="5")
    r = run(e, "triton-bs")
    assert r.returncode == 0, r.stderr
    assert calls(e) == 3
    assert leftovers(out) == [f"{STEM_B}.png", f"{STEM_B}.txt"]


def test_always_255_exit2(env):
    e, remote, out = env
    add_card(remote, STEM_B)
    e.update(STUB_255="999", RETRIES="3")
    r = run(e, "triton-bs")
    assert r.returncode == 2
    assert calls(e) == 3
    assert leftovers(out) == []


def test_broken_stream_exit4_leaves_nothing(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    out.mkdir()
    (out / f"{STEM_A}.txt").write_text("older card")
    e.update(STUB_GARBAGE="1", RETRIES="3")
    r = run(e, "triton-bs", STEM_B)
    assert r.returncode == 4
    assert calls(e) == 3
    assert leftovers(out) == [f"{STEM_A}.txt"]


def test_list_newest_first(env):
    e, remote, out = env
    add_card(remote, STEM_A)
    add_card(remote, STEM_B)
    r = run(e, "triton-bs", "list")
    assert r.returncode == 0, r.stderr
    assert r.stdout.index(f"{STEM_B}.png") < r.stdout.index(f"{STEM_A}.png")
    assert leftovers(out) == []


def test_list_no_cards_exit3_and_ssh_failure_exit2(env):
    e, remote, out = env
    assert run(e, "triton-bs", "list").returncode == 3
    e["STUB_255"] = "999"
    assert run(e, "triton-bs", "list").returncode == 2


def test_syntax_and_shellcheck():
    assert subprocess.run(["bash", "-n", str(SCRIPT)]).returncode == 0
    if shutil.which("shellcheck"):
        assert subprocess.run(["shellcheck", str(SCRIPT)]).returncode == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores the read-only folder")
def test_failed_second_move_leaves_no_half_pair(env):
    e, remote, out = env
    add_card(remote, STEM_B)
    # A read-only folder in the way of the .txt makes the second mv fail.
    out.mkdir()
    blocker = out / f"{STEM_B}.txt"
    blocker.mkdir()
    blocker.chmod(0o555)
    try:
        r = run(e, "triton-bs", STEM_B)
    finally:
        blocker.chmod(0o755)
    assert r.returncode == 4, r.stderr
    assert not (out / f"{STEM_B}.png").exists()           # the first move was undone
    assert [n for n in leftovers(out) if n.startswith(".tmp")] == []
