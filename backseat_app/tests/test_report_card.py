"""Tests for backseat_app/report_card.py (synthetic schema-3 dive CSVs)."""
import ast
import os
import subprocess
import sys
import time

import pytest

from backseat_app import report_card as rc
from report_card_synth import (DiveBuilder, SCHEMA2_COLUMNS, SCHEMA3_COLUMNS, const,
                               hockey_stop_dive, run_segment)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def summarize(b, tmp_path, tail='', name='dive_20261110T221500Z.csv'):
    p = b.write(tmp_path / name, tail=tail)
    return rc.summarize(str(p))


# ------------------------------------------------------------------ summary
def test_all_species_totals_from_counts(tmp_path):
    b, facts = hockey_stop_dive()
    s = summarize(b, tmp_path)
    assert s['counts_available'] is True
    assert s['species_counts']['krill'] == facts['krill']
    assert s['species_counts']['Apolemia'] == facts['apolemia']
    assert s['target_det_counts'] == {'Apolemia': facts['apolemia_dets']}


def test_species_with_spaces_and_targets_first(tmp_path):
    b = DiveBuilder('hockey_stop', targets=('Apolemia', 'Praya dubia'))
    run_segment(b, b.t0, 10, 'TRANSECT', const(30.0),
                lambda t: {'krill': 50, 'Bathochordaeus inner filter': 3, 'Praya dubia': 1,
                           'Apolemia': 0})
    s = summarize(b, tmp_path)
    names = list(s['species_counts'])
    # Targets first, in header order (a target with 0 counts is still listed).
    assert names[:2] == ['Apolemia', 'Praya dubia']
    assert s['species_counts']['Apolemia'] == 0
    assert s['species_counts']['Praya dubia'] == 10
    # Then the other species, most counts first.
    assert names[2:] == ['krill', 'Bathochordaeus inner filter']
    assert s['species_counts']['Bathochordaeus inner filter'] == 30


def test_episode_hockey_stop_stop_pattern(tmp_path):
    b, f = hockey_stop_dive(pattern='stop')
    s = summarize(b, tmp_path)
    assert s['search_states'] == {'TRANSECT'}
    assert len(s['triggers']) == 1
    (ep,) = s['episodes']
    assert ep['start_t'] == pytest.approx(f['t_trig'])
    assert ep['end_t'] == pytest.approx(f['t_end'])
    assert ep['duration_s'] == pytest.approx(140.0)
    assert ep['depth'] == pytest.approx(40.0)
    assert ep['trigger'] == '3 counts in 60 s >= 3 at 40.0 m'
    assert ep['states'] == ['HOCKEY_STOP', 'STOP_HOLD']
    assert ep['behaviour'] == 'hockey stop -> stop and hold'
    assert ep['exit'] == 'hold time done'
    assert ep['ongoing'] is False


def test_episode_hockey_stop_circle_pattern(tmp_path):
    b, f = hockey_stop_dive(pattern='circle')
    s = summarize(b, tmp_path)
    (ep,) = s['episodes']
    assert ep['states'] == ['HOCKEY_STOP', 'LEG']
    assert ep['behaviour'] == 'hockey stop -> circle leg'
    assert ep['exit'] == 'no detections for 60s'
    assert ep['duration_s'] == pytest.approx(320.0)


def yoyo(b, t, dur, period=200.0, lo=20.0, hi=80.0, counts_fn=None, event=None):
    """Alternating YOYO states with a triangle depth profile."""
    half = period / 2.0
    end = t + dur
    first = True
    while t < end:
        k = int((t - b.t0) // half)
        st = 'YOYO_DESCENDING' if k % 2 == 0 else 'YOYO_ASCENDING'
        seg = min(half - ((t - b.t0) % half), end - t)

        def depth(ti, k=k):
            frac = ((ti - b.t0) % half) / half
            return lo + (hi - lo) * (frac if k % 2 == 0 else 1 - frac)
        t = run_segment(b, t, seg, st, depth, counts_fn, event=event if first else None)
        first = False
    return t


def test_episode_circle_hotspot(tmp_path):
    b = DiveBuilder('circle_hotspot')
    t = yoyo(b, b.t0, 400)
    t_trig = t
    t = run_segment(b, t, 600, 'CIRCLE', const(45.0),
                    event='trigger: 2 high-signal profile(s), circle band 35.0-55.0 m')
    t_end = t
    yoyo(b, t, 200, event='circle exit: hotspot lost (2 low-signal profile(s))')
    s = summarize(b, tmp_path)
    assert s['search_states'] == {'YOYO_ASCENDING', 'YOYO_DESCENDING'}
    (ep,) = s['episodes']
    assert ep['start_t'] == pytest.approx(t_trig)
    assert ep['end_t'] == pytest.approx(t_end)
    assert ep['behaviour'] == 'circle'
    assert ep['trigger'] == '2 high-signal profile(s), circle band 35.0-55.0 m'
    assert ep['exit'] == 'hotspot lost (2 low-signal profile(s))'


def test_episode_expanding_donut_detection_profile_and_dropped(tmp_path):
    b = DiveBuilder('expanding_donut')
    t = yoyo(b, b.t0, 200)
    # 1) detection trigger -> hockey stop -> spiral -> exit
    t1 = t
    t = run_segment(b, t, 30, 'HOCKEY_STOP', const(50.0),
                    event='trigger: 4 counts in 60 s >= 3 at 50.0 m')
    t = run_segment(b, t, 300, 'SPIRAL', const(50.0), event='hockey stop done, spiral start')
    t = yoyo(b, t, 60, event='spiral exit: max duration 300 s')
    # 2) profile trigger while still yo-yoing, dropped one leg later (no episode)
    b.event(t, 'trigger: 2 high-signal profile(s), spiral band 30.0-40.0 m set')
    t = yoyo(b, t, 60)
    b.event(t, 'trigger dropped: spiral band not reached within one leg')
    t = yoyo(b, t, 60)
    # 3) profile trigger, then the spiral starts on reaching the band
    b.event(t, 'trigger: 2 high-signal profile(s), spiral band 40.0-50.0 m set')
    t = yoyo(b, t, 20)
    t3 = t
    t = run_segment(b, t, 120, 'SPIRAL', const(45.0), event='spiral start at 45.0 m')
    s = summarize(b, tmp_path)
    assert len(s['triggers']) == 3
    assert [tr['dropped'] for tr in s['triggers']] == [False, True, False]
    e1, e3 = s['episodes']
    assert e1['start_t'] == pytest.approx(t1)
    assert e1['behaviour'] == 'hockey stop -> expanding spiral'
    assert e1['trigger'].startswith('4 counts')
    assert e1['exit'] == 'max duration 300 s'
    assert e3['start_t'] == pytest.approx(t3)
    assert e3['behaviour'] == 'expanding spiral'
    assert e3['trigger'] == '2 high-signal profile(s), spiral band 40.0-50.0 m set'
    assert e3['ongoing'] is True
    assert e3['exit'] == 'still running'


def test_adaptive_yoyo_flip_count_no_episodes(tmp_path):
    b = DiveBuilder('adaptive_yoyo')
    t = yoyo(b, b.t0, 800)
    for i, ev in enumerate(['flip to ascent: max depth limit',
                            'flip to descent: signal edge (smoothed 0.20 < 0.5 x peak 2.00)',
                            'flip to ascent: signal edge (smoothed 0.10 < 0.5 x peak 1.00)']):
        b.event(b.t0 + 100 + i * 200, ev)
    s = summarize(b, tmp_path)
    assert s['uses_episodes'] is False
    assert s['episodes'] == []
    assert s['flips'] == {'total': 3, 'signal': 2, 'limit': 1}
    txt = rc.render_text(s)
    assert 'flips: 3' in txt.lower()


def test_combined_event_text_split(tmp_path):
    """The strategy joins several events of one tick with '; '."""
    b = DiveBuilder('adaptive_yoyo')
    yoyo(b, b.t0, 100)
    b.event(b.t0 + 50, 'flip to ascent: max depth limit; flip to descent: min depth limit')
    s = summarize(b, tmp_path)
    assert s['flips']['total'] == 2


def test_schema2_no_counts_still_renders(tmp_path):
    b, f = hockey_stop_dive(DiveBuilder('hockey_stop', schema=2))
    p = b.write(tmp_path / 'dive_s2.csv')
    s = rc.summarize(str(p))
    assert s['counts_available'] is False
    assert len(s['episodes']) == 1               # the rest still works
    txt = rc.render_text(s)
    assert 'all-species counts unavailable (schema < 3)' in txt
    out = rc.write_outputs(str(p), str(tmp_path / 'out'))
    assert os.path.getsize(out['png']) > 10000


def test_surfacing_needs_30s(tmp_path):
    """Same rule as the watcher: one shallow sample is not a surfacing."""
    b = DiveBuilder('hockey_stop')
    t = run_segment(b, b.t0, 100, 'TRANSECT', const(40.0))
    t = run_segment(b, t, 1, 'TRANSECT', const(0.5))         # one bad depth sample
    t = run_segment(b, t, 100, 'TRANSECT', const(40.0))
    t = run_segment(b, t, 25, 'TRANSECT', const(0.5))        # 25 s at the surface
    t = run_segment(b, t, 100, 'TRANSECT', const(40.0))
    s = summarize(b, tmp_path)
    assert s['surfacings'] == []


def test_surfacing_found(tmp_path):
    b = DiveBuilder('hockey_stop')
    t = run_segment(b, b.t0, 100, 'TRANSECT', const(40.0))
    t_surf = t
    t = run_segment(b, t, 60, 'TRANSECT', const(0.5))
    t = run_segment(b, t, 100, 'TRANSECT', const(40.0))
    s = summarize(b, tmp_path)
    assert [x['t'] for x in s['surfacings']] == [pytest.approx(t_surf)]


def test_targets_from_late_mission_event(tmp_path):
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    run_segment(b, b.t0, 10, 'TRANSECT', const(30.0), lambda t: {'krill': 1, 'Nanomia': 1})
    b.event(b.t0 + 5, 'mission: hockey_stop (id 2); targets: Nanomia; conf 0.4')
    s = summarize(b, tmp_path)
    assert s['targets'] == ['Nanomia']
    assert list(s['species_counts'])[0] == 'Nanomia'


def _late_latch(strategy='adaptive_yoyo', latched=False, event='mission: hockey_stop (id 2)'):
    """The header is written 60 s after start with the YAML default (not latched).
    The mission latches later and is only an event row. Rows before it carry the
    default strategy's yo-yo states."""
    b = DiveBuilder(strategy, targets=('Apolemia',), latched=latched)
    t = yoyo(b, b.t0, 100, counts_fn=lambda ti: {'Apolemia': 1, 'krill': 2})
    b.det(t - 0.5, 'Apolemia')
    b.event(t, '%s; targets: Apolemia|Praya dubia; conf 0.3' % event)
    t = run_segment(b, t, 50, 'TRANSECT', const(40.0), lambda ti: {'Praya dubia': 1})
    b.det(t - 0.5, 'Praya dubia')
    return b


def test_late_latched_mission_wins_over_unlatched_header(tmp_path):
    s = summarize(_late_latch(), tmp_path)
    assert s['strategy'] == 'hockey_stop'
    assert s['uses_episodes'] is True
    assert s['targets'] == ['Apolemia', 'Praya dubia']
    # The pre-latch yo-yo rows are searching, not a triggered behaviour.
    assert s['episodes'] == [] and s['triggers'] == []
    assert s['has_behaviour'] is False
    assert all(beh == 0 for _, beh in s['species_split'].values())
    assert all(beh == 0 for _, beh in s['det_split'].values())
    assert s['species_counts']['Apolemia'] == 100 and s['species_counts']['Praya dubia'] == 50
    txt = rc.render_text(s)
    assert '| hockey_stop |' in txt
    assert 'Adaptive yo-yo' not in txt and 'Triggers: 0 | behaviours: 0' in txt


def test_latched_header_keeps_its_strategy(tmp_path):
    s = summarize(_late_latch(strategy='circle_hotspot', latched=True), tmp_path)
    assert s['strategy'] == 'circle_hotspot'


def test_header_without_latched_key_keeps_its_strategy(tmp_path):
    # Older dive CSVs have no 'latched' header key: the header strategy stays.
    b = _late_latch(strategy='circle_hotspot', latched=None)
    assert '# latched:' not in b.header_text()            # guard: the key is really absent
    s = summarize(b, tmp_path)
    assert s['strategy'] == 'circle_hotspot'


def test_unlatched_mission_event_does_not_override_header(tmp_path):
    s = summarize(_late_latch(strategy='circle_hotspot',
                              event='mission: adaptive_yoyo (not latched)'), tmp_path)
    assert s['strategy'] == 'circle_hotspot'


def test_last_latched_mission_event_wins(tmp_path):
    b = _late_latch()
    b.event(b.t0 + 200, 'mission: circle_hotspot (id 3); targets: Apolemia; conf 0.3')
    s = summarize(b, tmp_path)
    assert s['strategy'] == 'circle_hotspot'


REAL_LATE_LATCH = os.path.expanduser(
    '~/Bioinspiration/triton_v4_switch_20261125/latch_test_20261125/dive_20261125T231936Z.csv')
needs_real = pytest.mark.skipif(not os.path.isfile(REAL_LATE_LATCH),
                                reason='real late-latch CSV not on this machine')


@needs_real
def test_real_late_latch_csv():
    """Triton62 bench test 2026-11-25: header adaptive_yoyo (not latched), then
    hockey_stop latched 4 s later. Read in place (read-only)."""
    s = rc.summarize(REAL_LATE_LATCH)
    assert s['strategy'] == 'hockey_stop'
    assert s['episodes'] == [] and s['has_behaviour'] is False
    assert s['targets'][-1] == 'Prayiid'
    assert 'Adaptive yo-yo' not in rc.render_text(s, status='final')


def _header_boxes(s, monkeypatch):
    """Render the PNG; return the window boxes of header line 3 and of the key."""
    axes = []
    draw = rc._draw_header
    monkeypatch.setattr(rc, '_draw_header', lambda ax, *a: (axes.append(ax), draw(ax, *a)))
    rc.render_png_bytes(s, status='final', now=rc.time.time())
    (ax,) = axes
    r = ax.figure.canvas.get_renderer()
    l3 = [t_ for t_ in ax.texts if t_.get_text().startswith('Targets:')]
    key = [t_ for t_ in ax.texts if t_.get_text().startswith(('Triggers ', 'Direction flips '))]
    assert len(l3) == 1 and len(key) == 1
    return l3[0].get_window_extent(r), key[0].get_window_extent(r)


@pytest.mark.parametrize('targets', [
    ('Apolemia',),
    ('Bathochordaeus inner filter', 'Bathochordaeus outer filter', 'Praya dubia', 'Prayiid'),
    ['Target species with a very long name %d' % i for i in range(6)],
])
@pytest.mark.parametrize('strategy', ['hockey_stop', 'adaptive_yoyo'])
def test_header_targets_line_does_not_overlap_key(tmp_path, monkeypatch, targets, strategy):
    b = DiveBuilder(strategy, targets=targets)
    run_segment(b, b.t0, 20, 'TRANSECT', const(40.0))
    l3, key = _header_boxes(summarize(b, tmp_path), monkeypatch)
    assert not l3.overlaps(key)


@needs_real
def test_real_header_targets_line_does_not_overlap_key(monkeypatch):
    l3, key = _header_boxes(rc.summarize(REAL_LATE_LATCH), monkeypatch)
    assert not l3.overlaps(key)


# ------------------------------------------------------------------ robustness
def test_truncated_last_line(tmp_path):
    b, f = hockey_stop_dive()
    s_full = summarize(b, tmp_path, name='a.csv')
    s = summarize(b, tmp_path, tail='tick,2026-11-10T23:00:00.000Z,1794352', name='b.csv')
    assert s['n_ticks'] == s_full['n_ticks']
    assert s['last_t'] == s_full['last_t']


def test_truncated_last_line_inside_last_field(tmp_path):
    """A line cut inside the event text has every field: only the missing
    newline shows that it is incomplete. It must not count as a trigger."""
    b, f = hockey_stop_dive()
    b.event(f['t_end'] + 500, 'trigger: 3 counts in 60 s >= 3 at 40.0 m')
    cut = b.rows.pop()[:-12]                     # no newline, all commas present
    assert cut.count(',') == len(SCHEMA3_COLUMNS) - 1
    s = summarize(b, tmp_path, tail=cut)
    assert len(s['triggers']) == 1


def test_missing_meta_header(tmp_path):
    b, f = hockey_stop_dive(DiveBuilder('hockey_stop', meta=False))
    s = summarize(b, tmp_path)
    assert s['meta'] == {}
    assert s['strategy'] == 'hockey_stop'          # inferred from the states
    assert s['targets'] == ['Apolemia']            # from the det rows
    assert len(s['episodes']) == 1
    assert s['species_counts']['krill'] == f['krill']


@pytest.mark.parametrize('meta', [True, False])     # '# columns:' line, or guess by field count
@pytest.mark.parametrize('schema', [2, 3])
def test_missing_column_row(tmp_path, schema, meta):
    b, f = hockey_stop_dive(DiveBuilder('hockey_stop', schema=schema, meta=meta,
                                        column_row=False))
    s = summarize(b, tmp_path)
    assert s['n_ticks'] > 500
    assert len(s['episodes']) == 1
    assert s['counts_available'] is (schema >= 3)
    if schema >= 3:
        assert s['species_counts']['krill'] == f['krill']


def test_empty_file(tmp_path):
    p = tmp_path / 'empty.csv'
    p.write_text('')
    s = rc.summarize(str(p))
    assert s['n_rows'] == 0
    assert 'no data yet' in rc.render_text(s).lower()
    out = rc.write_outputs(str(p), str(tmp_path / 'out'))
    assert os.path.getsize(out['stem_png']) > 5000
    assert 'no data yet' in open(out['stem_txt']).read().lower()
    assert out['png'] is None                     # not a deep dive: latest.* untouched
    assert not (tmp_path / 'out' / 'latest.png').exists()


def test_header_only_file(tmp_path):
    b = DiveBuilder('hockey_stop')
    s = summarize(b, tmp_path)
    assert s['n_rows'] == 0
    assert s['strategy'] == 'hockey_stop'
    assert 'no data yet' in rc.render_text(s).lower()


def test_garbage_rows_skipped(tmp_path):
    b, f = hockey_stop_dive()
    s_ok = summarize(b, tmp_path, name='ok.csv')
    good = b.rows[:]
    b.rows.insert(5, 'this is not,a row\n')
    b.rows.insert(7, '\x00\x00\xff garbage\n')
    b.rows.insert(9, 'tick,x,notanumber,,40,,,TRANSECT\n')
    b.rows.insert(11, 'tick,x,nan,,inf,,,TRANSECT' + ',' * 30 + '\n')
    b.rows.insert(13, 'bogus' + ',' * 32 + '\n')
    b.rows.insert(15, '"unterminated quote,,,\n')
    s = summarize(b, tmp_path, name='bad.csv')
    assert s['n_bad'] >= 5
    assert s['n_ticks'] == s_ok['n_ticks']
    assert len(s['episodes']) == 1
    assert len(good) < len(b.rows)
    rc.write_outputs(str(tmp_path / 'bad.csv'), str(tmp_path / 'out'))


def test_nan_inf_depth_tick_dropped(tmp_path):
    b = DiveBuilder('hockey_stop')
    run_segment(b, b.t0, 10, 'TRANSECT', const(30.0))
    b.rows[3] = b.rows[3].replace('30.00', 'nan')
    b.rows[4] = b.rows[4].replace('30.00', 'inf')
    s = summarize(b, tmp_path)
    assert s['n_ticks'] == 8
    rc.write_outputs(str(tmp_path / 'dive_20261110T221500Z.csv'), str(tmp_path / 'out'))


# ------------------------------------------------------------------ outputs
def test_outputs_written_atomic_and_small(tmp_path):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'dive_20261110T221500Z.csv')
    out_dir = tmp_path / 'cards'
    out = rc.write_outputs(str(p), str(out_dir), status='final')
    names = sorted(os.listdir(str(out_dir)))
    assert names == ['dive_20261110T221500Z.png', 'dive_20261110T221500Z.txt',
                     'latest.png', 'latest.txt']          # no tmp files left
    png = (out_dir / 'latest.png').read_bytes()
    assert png[:8] == b'\x89PNG\r\n\x1a\n'
    assert len(png) < 300 * 1024
    assert len(png) > 20 * 1024                            # not a blank page
    txt = (out_dir / 'latest.txt').read_bytes()
    assert len(txt) < 2048
    assert b'FINAL' in txt
    assert (out_dir / 'dive_20261110T221500Z.png').read_bytes() == png
    assert out['png'] == str(out_dir / 'latest.png')


def test_png_dimensions(tmp_path):
    import struct
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'd.csv')
    rc.write_outputs(str(p), str(tmp_path / 'o'))
    head = (tmp_path / 'o' / 'latest.png').read_bytes()[:24]
    w, h = struct.unpack('>II', head[16:24])
    assert (w, h) == (1600, 1000)


def test_failed_render_leaves_previous_card(tmp_path, monkeypatch):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'd.csv')
    out_dir = tmp_path / 'o'
    rc.write_outputs(str(p), str(out_dir))
    before = {n: (out_dir / n).read_bytes() for n in os.listdir(str(out_dir))}
    assert len(before) == 4

    def boom(*a, **k):
        raise RuntimeError('matplotlib exploded')
    monkeypatch.setattr(rc, 'render_png_bytes', boom)
    with pytest.raises(RuntimeError):
        rc.write_outputs(str(p), str(out_dir))
    after = {n: (out_dir / n).read_bytes() for n in os.listdir(str(out_dir))}
    assert after == before


def test_failed_write_leaves_no_tmp(tmp_path, monkeypatch):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'd.csv')
    out_dir = tmp_path / 'o'
    rc.write_outputs(str(p), str(out_dir))
    before = (out_dir / 'latest.txt').read_bytes()
    real_replace = os.replace
    calls = []

    def bad_replace(src, dst):
        calls.append(dst)
        if str(dst).endswith('latest.txt'):
            raise OSError('disk full')
        return real_replace(src, dst)
    monkeypatch.setattr(rc.os, 'replace', bad_replace)
    with pytest.raises(OSError):
        rc.write_outputs(str(p), str(out_dir), status='final')
    assert calls, 'os.replace was never called: the test would pass vacuously'
    assert not [n for n in os.listdir(str(out_dir)) if n.endswith('.tmp')]
    assert (out_dir / 'latest.txt').read_bytes() == before


def test_stale_tmp_removed(tmp_path):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'd.csv')
    out_dir = tmp_path / 'o'
    out_dir.mkdir()
    stale = out_dir / '.latest.png.abc.tmp'
    stale_stem = out_dir / '.d.txt.xyz.tmp'
    other = out_dir / '.someone_else.tmp'
    old = time.time() - 3600
    for f in (stale, stale_stem, other):
        f.write_bytes(b'x')
        os.utime(str(f), (old, old))
    rc.write_outputs(str(p), str(out_dir))
    assert not stale.exists()
    assert not stale_stem.exists()
    assert other.exists()                          # not one of our temp names


def test_text_contents(tmp_path):
    b, f = hockey_stop_dive()
    s = summarize(b, tmp_path)
    txt = rc.render_text(s, status='in-progress')
    assert 'IN PROGRESS' in txt
    assert 'Log file: dive_20261110T221500Z.csv' in txt
    assert 'per frame' in txt                               # what the totals count
    assert 'Triton62' in txt and 'hockey_stop' in txt
    lines = txt.splitlines()
    i_apo = [i for i, l in enumerate(lines) if 'Apolemia' in l and '20' in l]
    i_krill = [i for i, l in enumerate(lines) if 'krill' in l and '100' in l]
    assert i_apo and i_krill and i_apo[0] < i_krill[0]      # targets first
    assert 'Triggers: 1' in txt
    assert 'hockey stop -> stop and hold' in txt
    assert '40.0' in txt                                    # target depth range


def test_text_capped_with_many_species_and_episodes(tmp_path):
    b = DiveBuilder('hockey_stop', targets=['Target species number %d' % i for i in range(8)])
    t = b.t0
    many = {'Other species with a long name %d' % i: i + 1 for i in range(60)}
    for k in range(40):
        t = run_segment(b, t, 20, 'TRANSECT', const(40.0), lambda ti: many)
        t = run_segment(b, t, 10, 'HOCKEY_STOP', const(40.0),
                        event='trigger: 3 counts in 60 s >= 3 at 40.0 m and some more words')
        t = run_segment(b, t, 10, 'STOP_HOLD', const(40.0),
                        event='stop: brake done, hold at 40.0 m')
        b.event(t, 'stop: hold done, resume transect')
    s = summarize(b, tmp_path)
    assert len(s['episodes']) == 40
    txt = rc.render_text(s)
    assert len(txt.encode('utf-8')) < 2048
    assert 'more' in txt                                    # says what it left out


def test_long_dive_render_time(tmp_path):
    """6 h at 1 Hz: 21600 ticks, plus dets and episodes."""
    b = DiveBuilder('hockey_stop')
    t = b.t0
    for k in range(18):                                    # 18 x 20 min = 6 h
        t = run_segment(b, t, 1000, 'TRANSECT', lambda ti: 40.0 + 5 * ((ti // 60) % 2),
                        lambda ti: {'krill': 1, 'Nanomia': 1} if int(ti) % 3 == 0 else {})
        t = run_segment(b, t, 30, 'HOCKEY_STOP', const(42.0),
                        lambda ti: {'Apolemia': 2},
                        event='trigger: 3 counts in 60 s >= 3 at 42.0 m',
                        dets_fn=lambda ti: ['Apolemia'])
        t = run_segment(b, t, 170, 'STOP_HOLD', const(42.0),
                        event='stop: brake done, hold at 42.0 m')
    n_ticks = sum(1 for r in b.rows if r.startswith('tick,'))
    assert n_ticks == 21600
    p = b.write(tmp_path / 'dive_6h.csv')
    t0 = time.time()
    rc.write_outputs(str(p), str(tmp_path / 'o'))
    dt = time.time() - t0
    print('6 h dive render: %.2f s, png %d bytes' % (
        dt, os.path.getsize(str(tmp_path / 'o' / 'latest.png'))))
    assert dt < 30.0
    assert os.path.getsize(str(tmp_path / 'o' / 'latest.png')) < 300 * 1024


def test_cli(tmp_path):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'dive_x.csv')
    link = tmp_path / 'dive.csv'
    os.symlink('dive_x.csv', str(link))
    r = subprocess.run([sys.executable, '-m', 'backseat_app.report_card', str(link),
                        '-o', str(tmp_path / 'o'), '--final'],
                       cwd=REPO, env=dict(os.environ, MPLBACKEND='Agg'),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    # The link is followed: the per-dive files take the real file's stem.
    assert sorted(os.listdir(str(tmp_path / 'o'))) == [
        'dive_x.png', 'dive_x.txt', 'latest.png', 'latest.txt']
    assert 'FINAL' in (tmp_path / 'o' / 'latest.txt').read_text()


def test_cli_missing_file_writes_nothing(tmp_path):
    r = subprocess.run([sys.executable, '-m', 'backseat_app.report_card',
                        str(tmp_path / 'nope.csv'), '-o', str(tmp_path / 'o')],
                       cwd=REPO, capture_output=True, text=True, timeout=120)
    assert r.returncode != 0
    assert not (tmp_path / 'o').exists() or not os.listdir(str(tmp_path / 'o'))


def test_known_columns_match_dive_log():
    """report_card keeps its own copy of the column lists (it must not import
    dive_log). They must match the writer: schema 2 now, schema 3 after the
    'counts' column lands."""
    from backseat_app import dive_log
    assert rc.SCHEMA2_COLUMNS == SCHEMA2_COLUMNS
    assert rc.SCHEMA3_COLUMNS == SCHEMA3_COLUMNS
    assert tuple(dive_log.COLUMNS) in (rc.SCHEMA2_COLUMNS, rc.SCHEMA3_COLUMNS)


def test_py38_syntax():
    for name in ('report_card.py', 'report_card_watcher.py'):
        src = open(os.path.join(REPO, 'backseat_app', name)).read()
        ast.parse(src, feature_version=(3, 8))
        for bad in ('removeprefix', 'removesuffix', 'zip(strict'):
            assert bad not in src, (name, bad)


def test_contract_with_real_dive_log_writer(tmp_path):
    """A CSV written by dive_log.DiveCsvLog (schema 3) gives the expected summary."""
    from backseat_app import dive_log
    clock = [T0_REAL]
    log = dive_log.DiveCsvLog(str(tmp_path / 'logs'), clock=lambda: clock[0])
    assert log.path, 'the writer made no file: the test would pass vacuously'
    log.write_header({'strategy': 'hockey_stop', 'targets': 'Apolemia|Praya dubia',
                      'deployment': 'Triton62', 'conf_threshold': 0.4})
    assert 'counts' in dive_log.COLUMNS
    prev = None
    for i in range(400):
        clock[0] = T0_REAL + i
        state = 'HOCKEY_STOP' if 200 <= i < 260 else 'TRANSECT'
        counts = {'krill': 2, 'Praya dubia': 1 if i % 4 == 0 else 0, 'odd:name|x': 1}
        log.row('tick', depth=45.0, state=state, target_count=counts['Praya dubia'],
                counts=dive_log.format_counts(counts))
        if state != prev and prev is not None:
            if state == 'HOCKEY_STOP':
                log.row('event', depth=45.0, state=state,
                        event='trigger: 3 counts in 60 s >= 3 at 45.0 m')
            log.row('event', depth=45.0, state=state, event='%s -> %s' % (prev, state))
        if i % 50 == 0:
            log.row('det', depth=45.0, state=state, conf=0.7, **{'class': 'Praya dubia'})
        prev = state
    assert log.drain()
    log.close()
    s = rc.summarize(log.path)
    assert s['counts_available'] is True
    assert s['species_counts']['krill'] == 800
    assert s['species_counts']['Praya dubia'] == 100
    assert s['species_counts']['odd_name_x'] == 400        # the writer's escaping
    assert list(s['species_counts'])[:2] == ['Apolemia', 'Praya dubia']
    assert s['target_det_counts'] == {'Praya dubia': 8}
    (ep,) = s['episodes']
    assert ep['duration_s'] == pytest.approx(60.0)
    assert ep['trigger'] == '3 counts in 60 s >= 3 at 45.0 m'
    assert s['n_bad'] == 0


T0_REAL = 1794348900.0


# ------------------------------------------------------------------ fix round
def test_status_labels(tmp_path):
    b, f = hockey_stop_dive()
    s = summarize(b, tmp_path)
    first = lambda st: rc.render_text(s, status=st).splitlines()[0]
    assert first('in-progress').endswith('IN PROGRESS')
    assert first('final').endswith('- FINAL')
    assert first('final-restart').endswith('FINAL (completed after restart)')
    with pytest.raises(ValueError):
        rc.render_text(s, status='bogus')


def _shallow(name, tmp_path, depth=0.5):
    b = DiveBuilder('hockey_stop')
    run_segment(b, b.t0, 120, 'TRANSECT', const(depth), lambda t: {'krill': 1})
    return b.write(tmp_path / name)


def test_latest_only_from_deep_csv(tmp_path):
    out_dir = tmp_path / 'o'
    b, f = hockey_stop_dive()
    deep = b.write(tmp_path / 'dive_20261110T221500Z.csv')
    o1 = rc.write_outputs(str(deep), str(out_dir), status='final-restart')
    assert o1['png'] is not None
    before = (out_dir / 'latest.txt').read_text()
    assert 'dive_20261110T221500Z.csv' in before
    # A newer surface session (never deeper than 10 m): its own card only.
    shallow = _shallow('dive_20261111T030000Z.csv', tmp_path, depth=8.0)
    o2 = rc.write_outputs(str(shallow), str(out_dir))
    assert o2['png'] is None
    assert (out_dir / 'dive_20261111T030000Z.txt').exists()
    assert (out_dir / 'latest.txt').read_text() == before
    # A newer deep dive takes over.
    b2, _ = hockey_stop_dive()
    deep2 = b2.write(tmp_path / 'dive_20261112T000000Z.csv')
    o3 = rc.write_outputs(str(deep2), str(out_dir))
    assert o3['png'] is not None
    assert 'dive_20261112T000000Z.csv' in (out_dir / 'latest.txt').read_text()


def test_older_deep_csv_does_not_replace_newer(tmp_path):
    out_dir = tmp_path / 'o'
    b, f = hockey_stop_dive()
    new = b.write(tmp_path / 'dive_20261112T000000Z.csv')
    old = b.write(tmp_path / 'dive_20261110T221500Z.csv')
    rc.write_outputs(str(new), str(out_dir), status='final')
    o = rc.write_outputs(str(old), str(out_dir), status='final-restart')
    assert o['png'] is None
    assert (out_dir / 'dive_20261110T221500Z.txt').exists()
    assert 'dive_20261112T000000Z.csv' in (out_dir / 'latest.txt').read_text()


def test_latest_flag(tmp_path):
    shallow = _shallow('dive_x.csv', tmp_path)
    assert rc.write_outputs(str(shallow), str(tmp_path / 'a'), latest='always')['png']
    b, f = hockey_stop_dive()
    deep = b.write(tmp_path / 'dive_y.csv')
    assert rc.write_outputs(str(deep), str(tmp_path / 'b'), latest='never')['png'] is None


def test_rows_kept_in_file_order(tmp_path):
    """The wall clock can step back (NTP). Rows are not sorted by t."""
    b, f = hockey_stop_dive()
    t = f['t_end'] + 200 - 3600                     # clock stepped back 1 h
    run_segment(b, t, 30, 'TRANSECT', const(40.0))
    s = summarize(b, tmp_path)
    assert s['last_t'] == pytest.approx(t + 29)       # the last row, not the largest t
    (ep,) = s['episodes']
    assert ep['duration_s'] == pytest.approx(140.0)


def _species_axes():
    from matplotlib.figure import Figure
    fig = Figure()
    return fig.add_subplot(211), fig.add_subplot(212)


def _texts(ax):
    return [t_.get_text().strip() for t_ in ax.texts]


def _ylabels(ax):
    return [t_.get_text() for t_ in ax.get_yticklabels()]


def test_species_two_panels_targets_visible(tmp_path):
    """Targets get their own panel and axis: never hidden next to krill."""
    b, f = hockey_stop_dive()                       # targets Apolemia (20), Praya dubia (0)
    s = summarize(b, tmp_path)
    s['species_counts']['krill'] = 100000           # a large spread
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert ax_t.get_xscale() == 'linear' and ax_o.get_xscale() == 'linear'
    assert _ylabels(ax_t) == ['Apolemia', 'Praya dubia']      # a zero-count target is listed
    assert '20' in _texts(ax_t) and '0' in _texts(ax_t)       # a number on each bar
    assert ax_t.get_xlim()[1] < 100                           # its own axis, not krill's
    assert _ylabels(ax_o) == ['krill']
    assert '100000' in _texts(ax_o)
    assert 'Target' in ax_t.get_title(loc='left') and 'Other' in ax_o.get_title(loc='left')
    assert 'one animal can be counted many times' in ax_o.get_xlabel()


def test_species_other_panel_truncated(tmp_path):
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    many = {'sp%02d' % i: 100 - i for i in range(rc.MAX_OTHER_BARS + 5)}
    run_segment(b, b.t0, 3, 'TRANSECT', const(40.0), lambda t: many)
    s = summarize(b, tmp_path)
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert len(_ylabels(ax_o)) == rc.MAX_OTHER_BARS
    assert _ylabels(ax_o)[0] == 'sp00'                        # most counts at the top
    assert '+5 more species' in _texts(ax_o)


def test_species_edge_cases(tmp_path):
    # No targets set, no other species.
    b = DiveBuilder('hockey_stop', targets=())
    run_segment(b, b.t0, 3, 'TRANSECT', const(40.0))
    s = summarize(b, tmp_path)
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert any('No target species' in t_ for t_ in _texts(ax_t))
    assert any('No other species' in t_ for t_ in _texts(ax_o))
    # All targets at zero.
    b = DiveBuilder('hockey_stop', targets=('Apolemia', 'Praya dubia'))
    run_segment(b, b.t0, 3, 'TRANSECT', const(40.0), lambda t: {'krill': 1})
    s = summarize(b, tmp_path)
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert _ylabels(ax_t) == ['Apolemia', 'Praya dubia']
    assert _texts(ax_t).count('0') == 2
    assert any('none seen' in t_ for t_ in _texts(ax_t))
    # Schema 2: no all-species counts.
    b2, _ = hockey_stop_dive(DiveBuilder('hockey_stop', schema=2))
    s = summarize(b2, tmp_path, name='s2.csv')
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert _ylabels(ax_t) == ['Apolemia', 'Praya dubia']      # from the det rows
    assert any('unavailable (schema < 3)' in t_ for t_ in _texts(ax_o))

def test_stem_cards_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, 'MAX_STEM_CARDS', 5)
    out_dir = tmp_path / 'o'
    out_dir.mkdir()
    b, f = hockey_stop_dive()
    src = b.write(tmp_path / 'dive_20261101T000000Z.csv')
    rc.write_outputs(str(src), str(out_dir))          # latest.* comes from this one
    old = time.time() - 86400
    for i in range(10):
        for ext in ('png', 'txt'):
            p = out_dir / ('dive_20261102T%06dZ.%s' % (i, ext))
            p.write_text('x')
            os.utime(str(p), (old + i, old + i))
    os.utime(str(out_dir / 'dive_20261101T000000Z.txt'), (old - 10, old - 10))
    (out_dir / 'notes.txt').write_text('mine')
    shallow = _shallow('dive_20261103T000000Z.csv', tmp_path)
    rc.write_outputs(str(shallow), str(out_dir))
    stems = sorted(n[:-4] for n in os.listdir(str(out_dir)) if n.startswith('dive_') and n.endswith('.txt'))
    assert 'dive_20261101T000000Z' in stems          # the latest.* source is kept
    assert 'dive_20261103T000000Z' in stems          # the one just written
    assert len(stems) == 5 + 1                       # newest 5 + the latest source
    assert (out_dir / 'notes.txt').exists()
    assert not (out_dir / 'dive_20261102T000000Z.png').exists()
    pngs = [n for n in os.listdir(str(out_dir)) if n.startswith('dive_') and n.endswith('.png')]
    assert len(pngs) == len(stems)


def _fast_csv(path, hours):
    """A schema-3 hockey_stop CSV at 1 Hz, written without the csv module."""
    cols = SCHEMA3_COLUMNS
    n = int(hours * 3600)
    blank = ',' * (len(cols) - 10)
    with open(str(path), 'w') as f:
        f.write('# strategy: hockey_stop\n# targets: Apolemia\n' + ','.join(cols) + '\n')
        for i in range(n):
            t = 1.79e9 + i
            st = 'HOCKEY_STOP' if i % 1200 > 1170 else 'TRANSECT'
            f.write('tick,2026-11-10T00:00:00.000Z,%.3f,,%.2f,36.7%05d,-122.0%05d,%s,1,'
                    'krill:%d|Apolemia:1%s\n' % (t, 40 + (i % 60) / 10.0, i % 99999,
                                                 i % 99999, st, i % 7 + 1, blank))
            if i % 30 == 0:
                f.write('det,x,%.3f,,40.00,36.7,-122.0,TRANSECT,,%sApolemia,0.6,,,,,,,\n'
                        % (t + 0.2, ',' * 15))
    return n


def test_memory_bounded_long_csv(tmp_path):
    import tracemalloc
    p = tmp_path / 'dive_24h.csv'
    n = _fast_csv(p, 24)
    with open(str(p)) as f:                          # the generator itself is right
        for line in f:
            if not line.startswith('#'):
                assert line.count(',') == len(SCHEMA3_COLUMNS) - 1, line
    tracemalloc.start()
    try:
        t0 = time.time()
        s = rc.summarize(str(p))
        dt = time.time() - t0
        cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    size = os.path.getsize(str(p))
    print('24 h CSV %d MB: summarize %.1f s, peak %.1f MB' % (size >> 20, dt, peak / 1e6))
    assert s['n_ticks'] == n                         # the whole file was parsed
    assert s['n_dets'] == n // 30
    assert peak < 40e6
    assert peak < 2.5 * size                         # no copy of the whole file in rows


# ------------------------------------------------------------------ round 3
def test_deep_needs_30s_below_10m(tmp_path):
    """One spurious deep sample does not make a surface session a real dive."""
    b = DiveBuilder('hockey_stop')
    t = run_segment(b, b.t0, 60, 'TRANSECT', const(0.5))
    t = run_segment(b, t, 1, 'TRANSECT', const(40.0))           # one bad sample
    t = run_segment(b, t, 25, 'TRANSECT', const(12.0))          # 25 s deep: not enough
    t = run_segment(b, t, 60, 'TRANSECT', const(0.5))
    p = b.write(tmp_path / 'dive_20261111T030000Z.csv')
    s = rc.summarize(str(p))
    assert s['deep'] is False
    o = rc.write_outputs(str(p), str(tmp_path / 'o'), latest='deep')
    assert o['png'] is None
    t = run_segment(b, t, 31, 'TRANSECT', const(12.0))          # 31 s deeper than 10 m
    p = b.write(tmp_path / 'dive_20261111T030000Z.csv')
    assert rc.summarize(str(p))['deep'] is True


def test_latest_deep_mode_ignores_name_order(tmp_path):
    out_dir = str(tmp_path / 'o')
    b, f = hockey_stop_dive()
    new_name = b.write(tmp_path / 'dive_20261110T221500Z.csv')
    behind = b.write(tmp_path / 'dive_20000101T000000Z.csv')   # newer dive, clock behind
    rc.write_outputs(str(new_name), out_dir, status='final')
    assert rc.write_outputs(str(behind), out_dir, latest='auto')['png'] is None
    assert rc.write_outputs(str(behind), out_dir, latest='deep')['png'] is not None
    assert rc.latest_source(out_dir) == 'dive_20000101T000000Z.csv'
    shallow = _shallow('dive_20000101T050000Z.csv', tmp_path)
    assert rc.write_outputs(str(shallow), out_dir, latest='deep')['png'] is None


def test_latest_own_mode(tmp_path):
    out_dir = str(tmp_path / 'o')
    b, f = hockey_stop_dive()
    a = b.write(tmp_path / 'dive_20000101T000000Z.csv')
    c = b.write(tmp_path / 'dive_20261110T221500Z.csv')
    rc.write_outputs(str(a), out_dir, latest='deep')
    assert rc.write_outputs(str(c), out_dir, latest='own')['png'] is None     # not its card
    assert rc.write_outputs(str(a), out_dir, status='final', latest='own')['png'] is not None
    assert 'FINAL' in open(os.path.join(out_dir, 'latest.txt')).readline()


def test_card_records_csv_size(tmp_path):
    b, f = hockey_stop_dive()
    p = b.write(tmp_path / 'dive_20261110T221500Z.csv', tail='tick,partial')
    o = rc.write_outputs(str(p), str(tmp_path / 'o'))
    txt = open(o['stem_txt']).read()
    assert 'Log file: dive_20261110T221500Z.csv (%d bytes)' % os.path.getsize(str(p)) in txt
    assert rc.card_bytes(str(tmp_path / 'o'), 'dive_20261110T221500Z') == os.path.getsize(str(p))
    assert rc.latest_source(str(tmp_path / 'o')) == 'dive_20261110T221500Z.csv'


@pytest.mark.parametrize('secs', [40, 180, 900, 7200])
def test_time_axis_labels_do_not_repeat(tmp_path, secs):
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    b = DiveBuilder('hockey_stop')
    run_segment(b, b.t0 + 11.0, secs, 'TRANSECT', lambda t: 30 + (t % 50))
    s = summarize(b, tmp_path, name='d%d.csv' % secs)
    fig = Figure(figsize=(10, 4))
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    rc._draw_depth(ax, s, {})
    fig.canvas.draw()
    labels = [t_.get_text() for t_ in ax.get_xticklabels() if t_.get_text()]
    assert len(labels) >= 2, labels
    assert len(labels) == len(set(labels)), labels


def test_bar_axis_labels_short_and_few():
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    fig = Figure(figsize=(4, 2))
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)
    rc._bars(ax, [('krill', 175000), ('Nanomia', 3)], '#999999')
    fig.canvas.draw()
    labels = [t_.get_text() for t_ in ax.get_xticklabels() if t_.get_text()]
    assert 2 <= len(labels) <= 5, labels
    assert all(len(l) <= 5 for l in labels), labels
    assert any(l.endswith('k') for l in labels), labels
    assert rc._compact(175000) == '175k' and rc._compact(12500) == '12.5k'
    assert rc._compact(9999) == '9999' and rc._compact(0) == '0'
    assert rc._compact(2500000) == '2.5M'


# ------------------------------------------------------------------ searching vs behaviour split
def _assert_split_sums(s):
    for name, total in s['species_counts'].items():
        srch, beh = s['species_split'][name]
        assert srch >= 0 and beh >= 0, (name, srch, beh)
        assert srch + beh == total, (name, srch, beh, total)
    for name, total in s['target_det_counts'].items():
        srch, beh = s['det_split'][name]
        assert srch >= 0 and beh >= 0, (name, srch, beh)
        assert srch + beh == total, (name, srch, beh, total)


def test_split_by_tick_state(tmp_path):
    b, f = hockey_stop_dive()             # krill while searching; Apolemia in the hockey stop
    s = summarize(b, tmp_path)
    _assert_split_sums(s)
    # A tick's counts accrued in the PREVIOUS tick's state: the first HOCKEY_STOP
    # tick's Apolemia was seen while searching, and the krill on the tick that
    # resumes TRANSECT was seen during the stop.
    assert s['species_split']['krill'] == (f['krill'] - 2, 2)
    assert s['species_split']['Apolemia'] == (1, f['apolemia'] - 1)
    assert s['species_split']['Praya dubia'] == (0, 0)
    assert s['det_split']['Apolemia'] == (0, f['apolemia_dets'])
    assert s['has_behaviour'] is True


def test_split_state_classes(tmp_path):
    """Each state class goes to the right bucket; an empty state counts as searching.
    Any other non-search state (here SOME_NEW_STATE) is a behaviour, like the episode table."""
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    search = ('TRANSECT', 'YOYO_ASCENDING', 'YOYO_DESCENDING', '')
    behaviour = ('HOCKEY_STOP', 'LEG', 'STOP_HOLD', 'CIRCLE', 'SPIRAL', 'SOME_NEW_STATE')
    t = b.t0
    for k, st in enumerate(search + behaviour):
        # The counts arrive on the next tick, whose own state is of the other class:
        # only the state they accrued in (the previous tick's) decides.
        b.tick(t, 40.0, st)
        other = 'HOCKEY_STOP' if st in search else 'TRANSECT'
        b.tick(t + 1, 40.0, other, {'sp_%s' % (st or 'empty'): k + 1})
        t += 2
    b.tick(t, 40.0, 'TRANSECT')
    s = summarize(b, tmp_path)
    _assert_split_sums(s)
    for k, st in enumerate(search + behaviour):
        name = 'sp_%s' % (st or 'empty')
        want = (k + 1, 0) if st in search else (0, k + 1)
        assert s['species_split'][name] == want, (st, s['species_split'][name])


def test_det_split_uses_the_row_state(tmp_path):
    """A det row is classified by its own state column (the backseat writes the
    state of the latest tick), not by the episode time span. A det row with an
    empty state takes the state of the latest tick."""
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    t = run_segment(b, b.t0, 10, 'TRANSECT', const(40.0))
    t = run_segment(b, t, 10, 'HOCKEY_STOP', const(40.0),
                    event='trigger: 3 counts in 60 s >= 3 at 40.0 m')
    # Inside the episode span, but its own state says searching:
    b.state = 'TRANSECT'
    b.det(t - 5, 'Apolemia')
    b.det(t - 5, 'Apolemia')
    b.state = ''                                      # empty: the latest tick (HOCKEY_STOP)
    b.det(t - 4, 'Apolemia')
    b.state = 'HOCKEY_STOP'
    t = run_segment(b, t, 10, 'TRANSECT', const(40.0), event='stop: hold done, resume transect')
    b.state = 'STOP_HOLD'                             # outside the span, but its state is a behaviour
    b.det(t + 1, 'Apolemia')
    b.state = 'TRANSECT'
    run_segment(b, t + 2, 5, 'TRANSECT', const(40.0))
    s = summarize(b, tmp_path)
    _assert_split_sums(s)
    assert s['det_split']['Apolemia'] == (2, 2)


def test_species_split_schema2_uses_det_rows(tmp_path):
    b, f = hockey_stop_dive(DiveBuilder('hockey_stop', schema=2))
    s = summarize(b, tmp_path)
    _assert_split_sums(s)
    assert s['species_split']['Apolemia'] == (0, f['apolemia_dets'])
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert ax_t.get_legend() is not None             # the target panel is split


def _bar_patches(ax):
    from matplotlib.patches import Rectangle
    return [p for p in ax.patches if isinstance(p, Rectangle)]


def test_species_bars_stacked_with_one_legend(tmp_path):
    b, f = hockey_stop_dive()
    s = summarize(b, tmp_path)
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert len(_bar_patches(ax_t)) == 2 * 2          # 2 targets x (searching, behaviour)
    assert len(_bar_patches(ax_o)) == 2 * 1          # krill
    legends = [a.get_legend() for a in (ax_t, ax_o) if a.get_legend() is not None]
    assert len(legends) == 1
    labels = [t_.get_text() for t_ in legends[0].get_texts()]
    assert labels == ['while searching', 'during a behaviour']
    assert '20' in _texts(ax_t) and '100' in _texts(ax_o)   # totals at the bar ends


def test_species_bars_plain_without_behaviour(tmp_path):
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    run_segment(b, b.t0, 20, 'TRANSECT', const(40.0), lambda t: {'krill': 2, 'Apolemia': 1})
    s = summarize(b, tmp_path)
    assert s['has_behaviour'] is False
    ax_t, ax_o = _species_axes()
    rc._draw_species(ax_t, ax_o, s)
    assert len(_bar_patches(ax_t)) == 1 and len(_bar_patches(ax_o)) == 1
    assert ax_t.get_legend() is None and ax_o.get_legend() is None


def test_text_split_format_both_ways(tmp_path):
    b, f = hockey_stop_dive()
    txt = rc.render_text(summarize(b, tmp_path, name='a.csv'))
    assert 'Apolemia: 20 (searching 1, behaviour 19)' in txt
    assert 'krill: 100 (searching 98, behaviour 2)' in txt
    assert len(txt.encode('utf-8')) < 2048
    b = DiveBuilder('hockey_stop', targets=('Apolemia',))
    run_segment(b, b.t0, 20, 'TRANSECT', const(40.0), lambda t: {'krill': 2})
    txt = rc.render_text(summarize(b, tmp_path, name='b.csv'))
    assert '  krill: 40\n' in txt and 'searching' not in txt.split('Targets:')[1].split('Triggers')[0]



def test_trigger_detections_count_as_searching(tmp_path):
    """The real row order (realcheck3): the det row is written in TRANSECT, and its
    count rides on the next tick, which already says HOCKEY_STOP. Both splits must
    say 'searching' for it; the first tick of the file uses its own state."""
    b = DiveBuilder('hockey_stop', targets=('Apolemia', 'Praya dubia'))
    b.tick(b.t0, 48.0, 'HOCKEY_STOP', {'krill': 7})          # first tick: its own state
    t = run_segment(b, b.t0 + 1, 10, 'TRANSECT', const(48.0), lambda ti: {'krill': 1})
    b.det(t - 0.1, 'Apolemia')                                 # state TRANSECT
    b.tick(t, 48.0, 'HOCKEY_STOP', {'Apolemia': 1, 'krill': 1},
           event='trigger: 1 counts in 10 s >= 1 at 48.0 m')
    b.det(t + 0.9, 'Praya dubia')                              # state HOCKEY_STOP
    b.tick(t + 2, 48.0, 'HOCKEY_STOP', {'Praya dubia': 1, 'krill': 5})
    run_segment(b, t + 3, 5, 'TRANSECT', const(48.0), event='stop: hold done, resume transect')
    s = summarize(b, tmp_path)
    _assert_split_sums(s)
    assert s['species_split']['Apolemia'] == (1, 0) == s['det_split']['Apolemia']
    assert s['species_split']['Praya dubia'] == (0, 1) == s['det_split']['Praya dubia']
    # krill: 7 on the first tick (own state HOCKEY_STOP), 1 on the first TRANSECT
    # tick (accrued in HOCKEY_STOP), 9 + 1 searching, 5 accrued in HOCKEY_STOP.
    assert s['species_split']['krill'] == (9 + 1, 7 + 1 + 5)
