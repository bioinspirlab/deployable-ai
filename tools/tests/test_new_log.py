"""Tests for scripts/new_log.sh (timestamped per-start logs: cam, detection, bs)
and for the log setup at the top of scripts/run_sensors.sh."""
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "new_log.sh"
BS_WRAPPER = ROOT / "scripts" / "new_bs_log.sh"
SENSORS = ROOT / "scripts" / "run_sensors.sh"
CAM_HOME = "/home/dsbi/triton_cam_running_log.log"
DET_HOME = "/home/dsbi/triton_detection_log.log"


def name_re(name):
    return re.compile(rf"^{name}_\d{{8}}T\d{{6}}Z(_\d+)?\.log$")


def run(repo, name, script=SCRIPT, check=True):
    args = ["bash", str(script), str(repo)] + ([] if name is None else [name])
    return subprocess.run(args, capture_output=True, text=True, timeout=30,
                          check=check)


def test_script_exists_and_executable():
    assert SCRIPT.is_file()
    assert os.access(SCRIPT, os.X_OK)


@pytest.mark.parametrize("name", ["cam", "detection", "bs"])
def test_fresh_dir_creates_log_and_relative_symlink(tmp_path, name):
    res = run(tmp_path, name)
    out = res.stdout.strip()
    assert out
    assert res.stdout == out + "\n"  # exactly one line on stdout
    new = Path(out)
    assert new.is_absolute() and new.is_file()
    assert new.parent == tmp_path / f"{name}_logs"
    assert name_re(name).match(new.name), new.name
    assert new.read_text() == ""
    link = tmp_path / f"{name}.log"
    assert link.is_symlink()
    target = os.readlink(link)
    assert not os.path.isabs(target)
    assert target == f"{name}_logs/{new.name}"
    assert link.resolve() == new.resolve()


@pytest.mark.parametrize("name", ["cam", "detection"])
def test_second_run_makes_distinct_file_and_repoints(tmp_path, name):
    first = Path(run(tmp_path, name).stdout.strip())
    first.write_text("first run output\n")
    second = Path(run(tmp_path, name).stdout.strip())
    assert second != first
    assert first.read_text() == "first run output\n"
    assert second.read_text() == ""
    link = tmp_path / f"{name}.log"
    assert link.is_symlink()
    assert link.resolve() == second.resolve()
    # symlink replaced, not followed: first file still a regular file
    assert first.is_file() and not first.is_symlink()


@pytest.mark.parametrize("name", ["cam", "detection"])
def test_many_rapid_runs_never_truncate_or_collide(tmp_path, name):
    seen = {}
    for i in range(5):  # most land in the same second
        p = Path(run(tmp_path, name).stdout.strip())
        assert p.is_file()
        assert p not in seen
        p.write_text(f"run {i}\n")
        seen[p] = f"run {i}\n"
    assert len(seen) == 5
    for p, text in seen.items():
        assert p.read_text() == text
    assert len(list((tmp_path / f"{name}_logs").iterdir())) == 5


def test_legacy_regular_file_is_moved_not_lost(tmp_path):
    legacy = tmp_path / "cam.log"
    legacy.write_text("precious camera log\n")
    os.utime(legacy, (1700000000, 1700000000))  # 2023-11-14T22:13:20Z
    new = Path(run(tmp_path, "cam").stdout.strip())
    moved = list((tmp_path / "cam_logs").glob("*_legacy*.log"))
    assert len(moved) == 1
    assert moved[0].name.startswith("cam_20231114T221320Z_legacy")
    assert moved[0].read_text() == "precious camera log\n"
    assert new != moved[0]
    assert new.read_text() == ""
    link = tmp_path / "cam.log"
    assert link.is_symlink()
    assert link.resolve() == new.resolve()


def test_directory_named_like_link_fails_instead_of_linking_inside(tmp_path):
    (tmp_path / "cam.log").mkdir()
    res = run(tmp_path, "cam", check=False)
    assert res.returncode != 0
    assert res.stdout == ""
    assert list((tmp_path / "cam.log").iterdir()) == []


@pytest.mark.parametrize("bad", ["../x", "", "Cam", "a/b", "cam1", "-n"])
def test_bad_name_rejected_and_nothing_created(tmp_path, bad):
    res = run(tmp_path, bad, check=False)
    assert res.returncode == 2
    assert res.stdout == ""
    assert "usage" in res.stderr
    assert list(tmp_path.iterdir()) == []
    # "../x" must not escape into the parent either
    assert not (tmp_path.parent / "x_logs").exists()


@pytest.mark.parametrize("extra", [[], ["cam", "extra"]])
def test_wrong_arg_count_rejected(tmp_path, extra):
    args = ["bash", str(SCRIPT)] + ([str(tmp_path)] if extra else []) + extra
    res = subprocess.run(args, capture_output=True, text=True, timeout=30)
    assert res.returncode == 2
    assert res.stdout == ""
    assert "usage" in res.stderr
    assert list(tmp_path.iterdir()) == []


def test_only_repo_arg_rejected(tmp_path):
    res = run(tmp_path, None, check=False)
    assert res.returncode == 2
    assert res.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_bs_wrapper_matches_generic_layout(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    pa = Path(run(a, None, script=BS_WRAPPER).stdout.strip())
    pb = Path(run(b, "bs").stdout.strip())
    for repo, p in ((a, pa), (b, pb)):
        assert p.parent == repo / "bs_logs"
        assert name_re("bs").match(p.name), p.name
        assert os.readlink(repo / "bs.log") == f"bs_logs/{p.name}"
    assert sorted(x.name for x in a.iterdir()) == sorted(x.name for x in b.iterdir())


def test_names_do_not_interfere(tmp_path):
    cam = Path(run(tmp_path, "cam").stdout.strip())
    det = Path(run(tmp_path, "detection").stdout.strip())
    assert (tmp_path / "cam.log").resolve() == cam.resolve()
    assert (tmp_path / "detection.log").resolve() == det.resolve()
    assert cam.parent.name == "cam_logs"
    assert det.parent.name == "detection_logs"
    assert sorted(x.name for x in tmp_path.iterdir()) == [
        "cam.log", "cam_logs", "detection.log", "detection_logs"]


def test_run_sensors_uses_helper_with_fallback():
    text = SENSORS.read_text()
    assert re.search(r'new_log\.sh"\s+"\$REPO"\s+cam\)', text)
    assert re.search(r'new_log\.sh"\s+"\$REPO"\s+detection\)', text)
    # home-path fallbacks still present, but only inside the fallback branch
    assert CAM_HOME in text and DET_HOME in text
    lines = text.splitlines()
    assert not any(re.match(r"^(RUNNING_LOG|DETECTION_LOG)=/home/", l) for l in lines)
    assert any(re.match(r"^\s+RUNNING_LOG=" + re.escape(CAM_HOME) + r"$", l) for l in lines)
    assert any(re.match(r"^\s+DETECTION_LOG=" + re.escape(DET_HOME) + r"$", l) for l in lines)
    # all redirections to the logs are quoted
    assert not re.search(r">>\s*\$(RUNNING_LOG|DETECTION_LOG)", text)
    assert '>> "$RUNNING_LOG"' in text and '>> "$DETECTION_LOG"' in text


@pytest.mark.parametrize("path", [SENSORS, SCRIPT, BS_WRAPPER])
def test_bash_syntax(path):
    subprocess.run(["bash", "-n", str(path)], check=True, timeout=30)


def _sensors_log_block(repo, cam_home, det_home):
    """The log setup of run_sensors.sh (from REPO= up to `source .bashrc`),
    with REPO and the home fallback paths pointed into a temp dir."""
    lines = SENSORS.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("REPO="))
    end = next(i for i, l in enumerate(lines) if l.startswith("source /home/dsbi/.bashrc"))
    assert end - start > 2
    block = "\n".join(lines[start + 1:end])
    assert CAM_HOME in block and DET_HOME in block
    block = block.replace(CAM_HOME, str(cam_home)).replace(DET_HOME, str(det_home))
    return f'REPO={repo}\n{block}\nprintf "%s\\n%s\\n" "$RUNNING_LOG" "$DETECTION_LOG"\n'


def _fake_repo(tmp_path, helper_body):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    helper = repo / "scripts" / "new_log.sh"
    helper.write_text(helper_body)
    helper.chmod(0o755)
    return repo


def test_run_sensors_falls_back_when_helper_fails(tmp_path):
    calls = tmp_path / "calls"
    repo = _fake_repo(tmp_path, f'#!/bin/sh\necho "$@" >> {calls}\nexit 1\n')
    cam_home = tmp_path / "home_cam.log"
    det_home = tmp_path / "home_det.log"
    cam_home.write_text("old cam\n")
    res = subprocess.run(["bash", "-c", _sensors_log_block(repo, cam_home, det_home)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert calls.read_text().splitlines() == [f"{repo} cam", f"{repo} detection"]
    assert res.stdout.splitlines() == [str(cam_home), str(det_home)]
    assert cam_home.read_text() == "old cam\nnew_log.sh cam failed; appending to %s\n" % cam_home
    assert det_home.read_text() == "new_log.sh detection failed; appending to %s\n" % det_home


def test_run_sensors_falls_back_when_helper_prints_nothing(tmp_path):
    # Exit 0 with empty stdout must not leave RUNNING_LOG empty (">> ''" fails).
    calls = tmp_path / "calls"
    repo = _fake_repo(tmp_path, f'#!/bin/sh\necho "$@" >> {calls}\nexit 0\n')
    cam_home = tmp_path / "home_cam.log"
    det_home = tmp_path / "home_det.log"
    res = subprocess.run(["bash", "-c", _sensors_log_block(repo, cam_home, det_home)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert calls.read_text().splitlines() == [f"{repo} cam", f"{repo} detection"]
    assert res.stdout.splitlines() == [str(cam_home), str(det_home)]
    assert "new_log.sh cam failed" in cam_home.read_text()
    assert "new_log.sh detection failed" in det_home.read_text()


def test_run_sensors_uses_new_files_when_helper_works(tmp_path):
    repo = _fake_repo(tmp_path, SCRIPT.read_text())
    cam_home = tmp_path / "home_cam.log"
    det_home = tmp_path / "home_det.log"
    res = subprocess.run(["bash", "-c", _sensors_log_block(repo, cam_home, det_home)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    cam, det = (Path(p) for p in res.stdout.splitlines())
    assert cam.parent == repo / "cam_logs" and name_re("cam").match(cam.name)
    assert det.parent == repo / "detection_logs" and name_re("detection").match(det.name)
    assert (repo / "cam.log").resolve() == cam.resolve()
    assert (repo / "detection.log").resolve() == det.resolve()
    assert not cam_home.exists() and not det_home.exists()


@pytest.mark.parametrize("locale", ["C", "C.UTF-8", "en_US.UTF-8"])
@pytest.mark.parametrize("bad", ["é", "camé"])
def test_non_ascii_name_rejected_in_any_locale(tmp_path, locale, bad):
    # A [a-z] range can match non-ASCII letters in a UTF-8 locale.
    env = dict(os.environ, LC_ALL=locale, LANG=locale)
    res = subprocess.run(["bash", str(SCRIPT), str(tmp_path), bad],
                         capture_output=True, text=True, timeout=30, env=env)
    assert res.returncode == 2
    assert res.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_bs_wrapper_works_through_symlink_elsewhere(tmp_path):
    # e.g. /usr/local/bin/new_bs_log.sh -> <repo>/scripts/new_bs_log.sh
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "new_bs_log.sh").symlink_to(BS_WRAPPER)
    repo = tmp_path / "repo"
    repo.mkdir()
    res = subprocess.run(["bash", str(bindir / "new_bs_log.sh"), str(repo)],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    new = Path(res.stdout.strip())
    assert new.parent == repo / "bs_logs"
    assert (repo / "bs.log").resolve() == new.resolve()
