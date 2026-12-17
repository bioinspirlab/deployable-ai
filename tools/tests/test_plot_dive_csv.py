"""Tests for tools/plot_dive_csv.py (synthetic dive CSVs, run via subprocess)."""
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1]
SCRIPT = TOOLS / "plot_dive_csv.py"
COLS = ("row_type,utc,t,fs_t,depth,lat,lon,state,target_count,counts,smoothed_signal,published,go_down,"
        "speed_cmd,rudder_cmd,rudder_preset,in_leg,leg_depth,circle_min,circle_max,band_min,"
        "band_max,rudder_angle,elevator_angle,class,conf,frame_utime,det_seq,x0,y0,x1,y1,"
        "event").split(",")
HEADER = ("# strategy: hockey_stop\n# strategy_id: 2\n# targets: Apolemia|Praya dubia\n"
          "# conf_threshold: 0.4\n# deployment: Triton62\n# start_utc: 2026-11-10T22:15:00Z\n"
          "# schema: 3\n# unknown_key: whatever\n")


def row(**kw):
    return ",".join(str(kw.get(c, "")) for c in COLS) + "\n"


def make_csv(path, header=True, dets=True, events=True, gps=True, truncate=True):
    t0 = 1.7e9
    out = [HEADER] if header else []
    out.append(",".join(COLS) + "\n")
    for i in range(120):
        depth = 100 * abs(math.sin(i / 38.0))
        state = "YOYO_DESCENDING" if (i // 40) % 2 == 0 else "YOYO_ASCENDING"
        if i >= 100:
            state = "HOCKEY_STOP"
        lat = 36.7 + i * 1e-5 if gps and i > 5 else 0.0
        lon = -122.0 + i * 1e-5 if gps and i > 5 else 0.0
        counts = "Bathochordaeus inner filter:2|Praya dubia:1|krill:4" if i % 10 == 3 else ""
        out.append(row(row_type="tick", t=t0 + i, depth=depth, lat=lat, lon=lon, state=state,
                       counts=counts))
        if dets and i % 15 == 7:
            out.append(row(row_type="det", t=t0 + i + 0.3, depth=depth, lat=lat, lon=lon, state=state,
                           **{"class": "Apolemia" if i % 2 else "Praya dubia"}, conf=0.45 + i / 300))
        if events and i in (40, 80, 100):
            ev = {40: "YOYO_DESCENDING -> YOYO_ASCENDING", 80: "trigger: 3 detections in 60 s",
                  100: "mission: hockey_stop"}[i]
            out.append(row(row_type="event", t=t0 + i + 0.5, depth=depth, lat=lat, lon=lon, state=state, event=ev))
    text = "".join(out)
    if truncate:
        text += "tick,2026-11-10T22:17:01Z,17000001"  # power-off mid-line
    path.write_text(text)
    return path


def run(csv, *extra):
    env = dict(os.environ, MPLBACKEND="Agg")
    return subprocess.run([sys.executable, str(SCRIPT), str(csv), *extra], env=env,
                          capture_output=True, text=True, timeout=120)


def assert_png(csv):
    r = run(csv)
    assert r.returncode == 0, r.stderr
    png = csv.with_suffix(".png")
    assert png.exists() and png.stat().st_size > 1000
    return r


def test_full_synthetic(tmp_path):
    assert_png(make_csv(tmp_path / "dive.csv"))


def test_explicit_output(tmp_path):
    csv = make_csv(tmp_path / "dive.csv")
    out = tmp_path / "sub.png"
    assert run(csv, "-o", str(out)).returncode == 0
    assert out.stat().st_size > 1000


def test_no_det_no_event(tmp_path):
    assert_png(make_csv(tmp_path / "d.csv", dets=False, events=False))


def test_all_zero_latlon(tmp_path):
    assert_png(make_csv(tmp_path / "d.csv", gps=False))


def test_no_header_warns(tmp_path):
    r = assert_png(make_csv(tmp_path / "d.csv", header=False))
    assert "header" in r.stderr


def test_empty_data_fails_cleanly(tmp_path):
    p = tmp_path / "e.csv"
    p.write_text(",".join(COLS) + "\n")
    assert run(p).returncode == 1


def write_rows(path, rows, cols=COLS, header=True):
    lines = ([",".join(cols)] if header else []) + rows
    path.write_text("\n".join(lines) + "\n")
    return path


def simple_rows(n=30, t0=0.0, **extra):
    return [row(row_type="tick", t=t0 + i, depth=i, lat=36.7 + i * 1e-5, lon=-122.0, state="S", **extra).strip()
            for i in range(n)]


def test_relative_timestamps(tmp_path):
    assert_png(write_rows(tmp_path / "r.csv", simple_rows(t0=0)))


def test_equator_event_kept(tmp_path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    sys.path.insert(0, str(TOOLS))
    try:
        from plot_dive_csv import load, plot
    finally:
        sys.path.remove(str(TOOLS))
    rows = [row(row_type="tick", t=i, depth=i, lat=0.0, lon=-122.0 + i * 1e-4, state="S").strip() for i in range(10)]
    rows.append(row(row_type="event", t=5.5, depth=5, lat=0.0, lon=-122.0003, state="S", event="trigger: x").strip())
    fig = plot(load(write_rows(tmp_path / "q.csv", rows)), {}, plt)
    bx = fig.axes[1]
    assert any(len(c.get_offsets()) == 1 for c in bx.collections), "equator trigger star missing"
    plt.close(fig)


@pytest.mark.parametrize("text", ["", "# strategy: x\n# schema: 1\n", "tick,1,2,3\ntick,2,3,4\n"])
def test_unusable_file_exits_1(tmp_path, text):
    p = tmp_path / "bad.csv"
    p.write_text(text)
    r = run(p)
    assert r.returncode == 1
    assert "error" in r.stderr and "Traceback" not in r.stderr


def test_inf_t_row_dropped(tmp_path):
    rows = simple_rows() + [row(row_type="tick", t="inf", depth=5).strip()]
    r = assert_png(write_rows(tmp_path / "i.csv", rows))
    assert "dropped 1" in r.stderr


def test_many_events_fast(tmp_path):
    rows = simple_rows(100)
    rows += [row(row_type="event", t=i * 0.01, depth=5, lat=36.7, lon=-122.0, event=f"A -> B{i}").strip()
             for i in range(5000)]
    r = subprocess.run([sys.executable, str(SCRIPT), str(write_rows(tmp_path / "m.csv", rows))],
                       env=dict(os.environ, MPLBACKEND="Agg"), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_extra_and_reordered_columns(tmp_path):
    cols = ["published"] + COLS[::-1]
    rows = [",".join(("1" if c == "published" else {"row_type": "tick", "t": str(i), "depth": str(i),
                      "lat": "36.7", "lon": "-122.0", "state": "S"}.get(c, "")) for c in cols)
            for i in range(20)]
    assert_png(write_rows(tmp_path / "x.csv", rows, cols=cols))


def test_parse_header(tmp_path):
    sys.path.insert(0, str(TOOLS))
    try:
        from plot_dive_csv import parse_header
    finally:
        sys.path.remove(str(TOOLS))
    p = tmp_path / "h.csv"
    p.write_text(HEADER + "# not a kv line\n" + ",".join(COLS) + "\n# late: ignored\n")
    meta = parse_header(p)
    assert meta["strategy"] == "hockey_stop"
    assert meta["targets"] == "Apolemia|Praya dubia"
    assert meta["start_utc"] == "2026-11-10T22:15:00Z"  # value keeps its colons
    assert meta["unknown_key"] == "whatever"
    assert "late" not in meta
    p.write_text(",".join(COLS) + "\n")
    assert parse_header(p) == {}


def test_truncated_row_with_finite_t_is_dropped(tmp_path):
    # The cut line keeps a finite but wrong t (17000001); it must not become t0.
    sys.path.insert(0, str(SCRIPT.parent))
    from plot_dive_csv import load
    p = tmp_path / "trunc.csv"
    make_csv(p)
    df = load(str(p))
    assert df["t"].min() >= 1.7e9
    assert not (df["t"] == 17000001).any()


def test_event_row_cut_before_its_text_is_dropped(tmp_path):
    sys.path.insert(0, str(SCRIPT.parent))
    from plot_dive_csv import load
    p = tmp_path / "ev.csv"
    make_csv(p, truncate=False)
    with open(p, "a") as f:
        f.write("event,2026-11-10T22:17:01Z,17000")   # cut inside t, no event text
    df = load(str(p))
    assert not (df["t"] == 17000).any()
