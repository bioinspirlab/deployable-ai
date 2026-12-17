"""Keep the per-dive CSV out of the repo during tests.

app_cfg.yaml enables dive_log with dir/link '' (= <repo>/dive_logs, <repo>/dive.csv).
Tests that build a BackseatProcessor from that file would write there, so every
test gets a temp REPO_ROOT instead.
"""
import os
import sys

import pytest

_repo = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
for _p in (_repo, os.path.join(_repo, 'lrauv'), os.path.join(_repo, 'lcm_types')):
    if _p not in sys.path:
        sys.path.insert(0, _p)


@pytest.fixture(autouse=True)
def _dive_log_repo_root(tmp_path, monkeypatch):
    from backseat_app import dive_log
    monkeypatch.setattr(dive_log, 'REPO_ROOT', str(tmp_path / 'repo_root'))
