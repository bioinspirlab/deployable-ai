"""Tests for scripts/new_bs_log.sh (timestamped backseat log rotation)."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "new_bs_log.sh"
START = ROOT / "scripts" / "start_app.sh"
NAME_RE = re.compile(r"^bs_\d{8}T\d{6}Z(_\d+)?\.log$")


def run(repo):
    return subprocess.run(
        ["bash", str(SCRIPT), str(repo)],
        capture_output=True, text=True, timeout=30, check=True,
    )


def test_script_exists_and_executable():
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK)


def test_fresh_dir_creates_log_and_relative_symlink(tmp_path):
    res = run(tmp_path)
    out = res.stdout.strip()
    assert res.stdout == out + "\n"  # exactly one line on stdout
    new = Path(out)
    assert new.is_absolute() and new.is_file()
    assert new.parent == tmp_path / "bs_logs"
    assert NAME_RE.match(new.name)
    assert new.read_text() == ""
    link = tmp_path / "bs.log"
    assert link.is_symlink()
    target = os.readlink(link)
    assert not os.path.isabs(target)
    assert target == f"bs_logs/{new.name}"
    assert link.resolve() == new.resolve()


def test_legacy_regular_file_is_moved_not_lost(tmp_path):
    legacy = tmp_path / "bs.log"
    legacy.write_text("precious dive data\n")
    os.utime(legacy, (1700000000, 1700000000))  # 2023-11-14T22:13:20Z
    new = Path(run(tmp_path).stdout.strip())
    moved = list((tmp_path / "bs_logs").glob("*_legacy*.log"))
    assert len(moved) == 1
    assert moved[0].read_text() == "precious dive data\n"
    assert moved[0].name.startswith("bs_20231114T221320Z_legacy")
    assert (tmp_path / "bs.log").is_symlink()
    assert new != moved[0]
    assert new.read_text() == ""
    assert (tmp_path / "bs.log").resolve() == new.resolve()


def test_legacy_name_collision_gets_suffix(tmp_path):
    logs = tmp_path / "bs_logs"
    logs.mkdir()
    (logs / "bs_20231114T221320Z_legacy.log").write_text("older\n")
    legacy = tmp_path / "bs.log"
    legacy.write_text("newer\n")
    os.utime(legacy, (1700000000, 1700000000))
    run(tmp_path)
    assert (logs / "bs_20231114T221320Z_legacy.log").read_text() == "older\n"
    contents = sorted(p.read_text() for p in logs.glob("*_legacy*.log"))
    assert contents == ["newer\n", "older\n"]


def test_second_run_makes_distinct_file_and_repoints(tmp_path):
    first = Path(run(tmp_path).stdout.strip())
    first.write_text("first run output\n")
    second = Path(run(tmp_path).stdout.strip())
    assert second != first
    assert first.read_text() == "first run output\n"
    assert second.read_text() == ""
    assert (tmp_path / "bs.log").resolve() == second.resolve()
    assert (tmp_path / "bs.log").is_symlink()
    # symlink replaced, not followed: first file still a regular file
    assert first.is_file() and not first.is_symlink()


def test_many_rapid_runs_never_truncate_or_collide(tmp_path):
    seen = {}
    for i in range(5):  # most land in the same second
        p = Path(run(tmp_path).stdout.strip())
        assert p not in seen
        p.write_text(f"run {i}\n")
        seen[p] = f"run {i}\n"
    for p, text in seen.items():
        assert p.read_text() == text


def test_existing_file_in_bs_logs_not_truncated(tmp_path):
    # Pre-create the files the next runs would pick; none may be clobbered.
    logs = tmp_path / "bs_logs"
    logs.mkdir()
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    names = []
    for delta in range(-1, 4):
        t = now + datetime.timedelta(seconds=delta)
        n = logs / t.strftime("bs_%Y%m%dT%H%M%SZ.log")
        n.write_text("KEEP\n")
        names.append(n)
    new = Path(run(tmp_path).stdout.strip())
    assert new not in names
    assert new.read_text() == ""
    for n in names:
        assert n.read_text() == "KEEP\n"


def test_start_app_uses_helper_with_fallback():
    text = START.read_text()
    assert "new_bs_log.sh" in text
    assert "BS_LOG" in text
    # the normal path must not append to the shared bs.log any more
    normal = [l for l in text.splitlines() if "tee" in l]
    assert any("tee -i $BS_LOG" in l for l in normal), normal
    # fallback path exists
    assert "tee -i -a" in text
    # tee ignores Ctrl-C so the backseat's shutdown messages still reach the log
    assert all("tee -i" in l for l in normal if "TEE_CMD=" in l), normal


@pytest.mark.parametrize("path", [START, SCRIPT])
def test_bash_syntax(path):
    subprocess.run(["bash", "-n", str(path)], check=True, timeout=30)


def _run_with_fake_mv(repo, tmp_path, script=SCRIPT):
    # A mv that "succeeds" without moving: GNU mv -n on older coreutils when
    # the destination appears between the name check and the move.
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    (fake_bin / "mv").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "mv").chmod(0o755)
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}")
    return subprocess.run(["bash", str(script), str(repo)],
                          capture_output=True, text=True, timeout=30, env=env)


def test_legacy_not_replaced_when_mv_silently_does_nothing(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = repo / "bs.log"
    legacy.write_text("irreplaceable dive log\n")
    res = _run_with_fake_mv(repo, tmp_path)
    assert res.returncode != 0          # caller falls back to appending
    assert res.stdout == ""
    assert not legacy.is_symlink()
    assert legacy.read_text() == "irreplaceable dive log\n"


def test_directory_bs_log_fails_instead_of_linking_inside(tmp_path):
    (tmp_path / "bs.log").mkdir()
    res = subprocess.run(["bash", str(SCRIPT), str(tmp_path)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode != 0
    assert list((tmp_path / "bs.log").iterdir()) == []
