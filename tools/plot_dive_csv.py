#!/usr/bin/env python3
"""Plot a per-dive CSV written by the Triton backseat.

Usage:
    python3 tools/plot_dive_csv.py dive.csv [-o out.png] [--show]

Default output is <csv stem>.png next to the CSV. Two panels: (a) depth vs
time coloured by behaviour state, with detections (colour = class, size =
confidence) and event lines; (b) overhead lat/lon track with detections and
trigger/state-change events. Tolerates missing header, no det/event rows,
no GPS fix, and a truncated last line (bad lines are skipped with a warning).
"""
import argparse
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

NUMERIC = ["t", "depth", "lat", "lon", "conf"]
REQUIRED = ["row_type", "t", "depth"]
OPTIONAL = ["lat", "lon", "conf", "state", "class", "event"]
MAX_LABELS = 30
MAX_LINES = 300


def parse_header(path):
    """Return {key: value} from the leading '# key: value' lines."""
    meta = {}
    with open(path, errors="replace") as f:
        for line in f:
            if not line.startswith("#"):
                break
            key, sep, val = line[1:].partition(":")
            if sep and key.strip():
                meta[key.strip()] = val.strip()
    return meta


def load(path):
    """Read the CSV by column name. Raises ValueError if it is unusable."""
    try:
        df = pd.read_csv(path, comment="#", on_bad_lines="skip", dtype=str,
                         engine="python", skip_blank_lines=True)
    except pd.errors.EmptyDataError:
        raise ValueError("file has no column-header row or data")
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"missing required column(s) {', '.join(missing)} (no column-header row?)")
    for c in OPTIONAL:
        if c not in df.columns:
            df[c] = np.nan
    for c in NUMERIC:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    n0 = len(df)
    # A truncated last line pads with NaN, so it fails the finite checks here or in plot().
    # A line cut early (power-off) still has a finite t, so also require the field each
    # row type always has: depth for tick/det, the text for event (both come after t).
    has_body = np.where(df["row_type"] == "event",
                        df["event"].fillna("").astype(str).str.strip() != "",
                        np.isfinite(df["depth"]))
    df = df[df["row_type"].isin(["tick", "det", "event"]) & np.isfinite(df["t"]) & has_body]
    if len(df) < n0:
        print(f"warning: dropped {n0 - len(df)} malformed row(s)", file=sys.stderr)
    return df.sort_values("t", kind="stable").reset_index(drop=True)


def has_fix(d):
    """lat and lon both finite and not both exactly 0 (the no-fix placeholder)."""
    return np.isfinite(d.lat) & np.isfinite(d.lon) & ((d.lat != 0) | (d.lon != 0))


def title_of(meta):
    head = " | ".join(meta[k] for k in ("strategy", "deployment", "start_utc") if k in meta)
    tg = meta.get("targets", "").replace("|", ", ")
    return "\n".join(s for s in (head or "dive (no header)", tg and f"targets: {tg}") if s)


def is_marker(ev):
    e = str(ev)
    return "->" in e or e.startswith("trigger")


def plot(df, meta, plt):
    t0 = df["t"].min() if len(df) else 0.0
    df = df.assign(m=(df["t"] - t0) / 60.0)
    ticks = df[(df.row_type == "tick") & np.isfinite(df.depth)]
    dets = df[(df.row_type == "det") & np.isfinite(df.depth)]
    evs = df[df.row_type == "event"]
    states = sorted(ticks["state"].dropna().unique())
    cmap = plt.get_cmap("tab10")
    scol = {s: cmap(i % 10) for i, s in enumerate(states)}
    classes = sorted(dets["class"].dropna().unique())
    ccol = {c: plt.get_cmap("Dark2")(i % 8) for i, c in enumerate(classes)}

    fig, (ax, bx) = plt.subplots(1, 2, figsize=(15, 6.5), gridspec_kw={"width_ratios": [2, 1]})
    fig.suptitle(title_of(meta), fontsize=11)

    # (a) depth vs time, segments coloured by state
    for i in range(len(ticks) - 1):
        a, b = ticks.iloc[i], ticks.iloc[i + 1]
        ax.plot([a.m, b.m], [a.depth, b.depth], color=scol.get(a.state, "gray"), lw=2)
    if len(ticks) == 1:
        ax.plot(ticks.m, ticks.depth, "o", color="gray")
    for s in states:
        ax.plot([], [], color=scol[s], lw=3, label=s)
    lab = evs[np.array([is_marker(e) for e in evs.event], dtype=bool)]
    for m in lab.m.iloc[::math.ceil(len(lab) / MAX_LINES) or 1]:
        ax.axvline(m, color="k", lw=0.5, alpha=0.4)
    step = max(1, math.ceil(len(lab) / MAX_LABELS))
    # Labels inside the top of the axes; skip one that would overlap the previous label.
    span = max(float(df.m.max() - df.m.min()), 1e-9)
    last_m = None
    for _, r in lab.iloc[::step].iterrows():
        if last_m is not None and r.m - last_m < span / 70:
            continue
        last_m = r.m
        txt = str(r.event).split("->")[-1].strip() if "->" in str(r.event) else str(r.event)
        ax.annotate(txt[:28], (r.m, 1), xycoords=("data", "axes fraction"), xytext=(2, -3),
                    textcoords="offset points", rotation=90, fontsize=6.5, va="top")
    for c in classes:
        d = dets[dets["class"] == c]
        ax.scatter(d.m, d.depth, s=20 + 160 * d.conf.fillna(0.3).clip(0, 1), color=ccol[c],
                   edgecolor="k", linewidth=0.5, alpha=0.8, zorder=5, label=c)
    ax.invert_yaxis()
    ax.set_xlabel("minutes since first row")
    ax.set_ylabel("depth (m)")
    ax.grid(alpha=0.25)
    if states or classes:
        thr = meta.get("conf_threshold")
        ax.legend(fontsize=8, loc="lower right",
                  title=f"state / class (size ~ conf, thr {thr})" if thr else "state / class (size ~ conf)",
                  title_fontsize=8)

    # (b) lat/lon track
    fix = df[(df.row_type != "event") & has_fix(df)]
    trk = fix[fix.row_type == "tick"]
    if trk.empty:
        bx.text(0.5, 0.5, "no GPS fix in log", ha="center", va="center", transform=bx.transAxes)
    else:
        bx.plot(trk.lon, trk.lat, "-", color="0.5", lw=1.2)
        bx.plot(trk.lon.iloc[0], trk.lat.iloc[0], "g^", ms=10, label="start", zorder=6)
        bx.plot(trk.lon.iloc[-1], trk.lat.iloc[-1], "rs", ms=9, label="end", zorder=6)
        for c in classes:
            d = fix[(fix.row_type == "det") & (fix["class"] == c)]
            bx.scatter(d.lon, d.lat, s=25, color=ccol[c], edgecolor="k", linewidth=0.5, zorder=5, label=c)
        # event rows carry the latest known lat/lon
        ev = evs[has_fix(evs)]
        # State changes first, triggers on top (they share the same lat/lon).
        for key, mk, name, size, col, z in (("->", "D", "state change", 40, "w", 7),
                                            ("trigger", "*", "trigger", 160, "gold", 8)):
            sel = ev[ev.event.astype(str).str.contains(key, regex=False)]
            if len(sel):
                bx.scatter(sel.lon, sel.lat, marker=mk, s=size, color=col, edgecolor="k", zorder=z, label=name)
        # True shape, but widen the data limits (not shrink the panel) for a narrow track.
        bx.set_aspect(1.0 / math.cos(math.radians(trk.lat.mean())), adjustable="datalim")
        bx.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=3, frameon=False)
        bx.ticklabel_format(useOffset=False)
        bx.tick_params(axis="x", labelrotation=45)
        bx.locator_params(axis="x", nbins=5)
    bx.set_xlabel("lon")
    bx.set_ylabel("lat")
    bx.grid(alpha=0.25)
    fig.tight_layout()
    return fig


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("csv")
    ap.add_argument("-o", "--out")
    ap.add_argument("--show", action="store_true")
    args = ap.parse_args(argv)
    import matplotlib
    if not args.show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    meta = parse_header(args.csv)
    if not meta:
        print("warning: no '# key: value' header found", file=sys.stderr)
    try:
        df = load(args.csv)
    except ValueError as e:
        print(f"error: {args.csv}: {e}", file=sys.stderr)
        return 1
    if df.empty:
        print("error: no usable rows", file=sys.stderr)
        return 1
    fig = plot(df, meta, plt)
    out = Path(args.out) if args.out else Path(args.csv).with_suffix(".png")
    fig.savefig(out, dpi=130)
    print(f"wrote {out}")
    if args.show:
        plt.show()
    return 0


if __name__ == "__main__":
    sys.exit(main())
