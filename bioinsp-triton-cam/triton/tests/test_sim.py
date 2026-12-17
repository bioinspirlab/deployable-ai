#!/usr/bin/env python3
"""Tests for the simulated camera rig (triton/sim). Run from triton/: python3 -m pytest tests/test_sim.py"""

import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from sim import DensitySchedule, SimulatedCameraRig, ViewVolume, load_config, load_rig  # noqa: E402
from sim.simulator import DEFAULT_CONFIG  # noqa: E402

RIG_FILE = str(Path(__file__).parent.parent / 'calibration' / 'rig_used.json')


@pytest.fixture(scope='module')
def rig():
    return load_rig(RIG_FILE)


def small_cfg(**krill):
    cfg = load_config(DEFAULT_CONFIG)
    cfg['particles']['density_per_m3'] = 500
    cfg['krill'].update(krill)
    return cfg


def test_projection_matches_opencv(rig):
    X = np.array([[0.05, -0.03, 0.3], [-0.1, 0.08, 0.25], [0.0, 0.0, 0.4]])
    for cam in rig.cameras.values():
        uv, _, valid = cam.project(X)
        ref, _ = cv2.projectPoints(cam.to_camera(X), np.zeros(3), np.zeros(3), cam.K, cam.D)
        assert valid.all()
        np.testing.assert_allclose(uv, ref.reshape(-1, 2), atol=1e-6)


def test_rig_geometry(rig):
    assert rig.image_size == (2160, 1440)
    assert rig.baseline == pytest.approx(0.06985, abs=1e-4)
    np.testing.assert_allclose(rig.cameras['1'].center_rig, -rig.cameras['3'].center_rig, atol=1e-9)


def test_dome_offset_round_trip(rig):
    """With an off-centre pupil, the projected ray must pass back through the point."""
    cam = rig.cameras['1']
    cam.dome.pupil_offset = 0.004
    try:
        P = np.array([[0.08, -0.05, 0.3], [-0.12, 0.06, 0.2]])
        ab = cam._normalized_through_dome(P)
        d = np.concatenate([ab, np.ones((2, 1))], 1)
        d /= np.linalg.norm(d, axis=1, keepdims=True)
        o, w = cam._trace_dome(d)
        q = P - o
        miss = np.linalg.norm(np.cross(q, w), axis=1)
        assert miss.max() < 1e-7
        assert np.abs(ab - P[:, :2] / P[:, 2:3]).max() > 1e-4   # refraction actually bends
    finally:
        cam.dome.pupil_offset = 0.0


def test_volume_mean_range(rig):
    vol = ViewVolume.for_rig(rig, 0.3, 0.2, 0.1)
    X = vol.sample(np.random.default_rng(0), 200000)
    assert X[:, 2].mean() == pytest.approx(0.3, abs=2e-3)
    assert vol.z_range[1] - vol.z_range[0] == pytest.approx(0.2)


@pytest.mark.parametrize('kind', ['sine', 'square', 'ramp', 'triangle'])
def test_schedule_averages_one(kind):
    s = DensitySchedule({'type': kind, 'period_s': 60, 'amplitude': 0.8})
    t = np.linspace(0, 60, 60000, endpoint=False)
    assert np.mean([s.scale(x) for x in t]) == pytest.approx(1.0, abs=1e-3)


def test_count_follows_schedule():
    cfg = small_cfg(density_per_m3=400, schedule={'type': 'steps', 'steps': [0.5, 2.0], 'step_s': 1.0})
    sim = SimulatedCameraRig(cfg, seed=0)
    vol = sim.scene.volume.volume
    for _ in range(25):
        truth = sim.scene.truth(sim.rig)
        expected = round(400 * sim.scene.schedule.scale(sim.scene.t) * vol)
        assert truth['krill_in_volume'] == truth['krill_target'] == expected
        sim.scene.step(0.1)


def test_frame_format_and_bayer_phase():
    sim = SimulatedCameraRig(small_cfg(density_per_m3=200), seed=0)
    frames, truth = sim.step()
    assert set(frames) == {'SimLeft', 'SimRight'}
    f = frames['SimLeft']
    assert 'BayerRG8' in str(f.get_pixel_format())
    raw = f.as_numpy_ndarray()
    assert raw.shape == (1440, 2160, 1) and raw.dtype == np.uint8

    # A red-only scene must light only the R sites (even row, even column).
    r = sim.cameras[0].renderer
    rgb = np.zeros((1440, 2160, 3), np.float32)
    rgb[..., 0] = 0.5
    r.sensor = {'read_noise_dn': 0, 'shot_noise': 0, 'black_level_dn': 0, 'gamma': 1.0}
    mosaic = r.to_bayer(rgb)
    assert mosaic[0::2, 0::2].min() > 0
    assert mosaic[0::2, 1::2].max() == mosaic[1::2, 0::2].max() == mosaic[1::2, 1::2].max() == 0


def test_length_config_changes_apparent_size():
    """Mean krill length is honoured (lognormal mean) and visible counts are reported."""
    sim = SimulatedCameraRig(small_cfg(density_per_m3=3000, length_mean_mm=30.0, length_cv=0.2), seed=0)
    assert sim.scene.krill.size.mean() * 1000 == pytest.approx(30.0, rel=0.05)
    truth = sim.scene.truth(sim.rig)
    assert 0 < truth['krill_visible']['cam1'] <= truth['krill_in_volume']


@pytest.mark.parametrize('angle,flip', [(0.0, False), (35.0, False), (-60.0, True), (100.0, True)])
def test_sprite_warp_length_and_angle(angle, flip):
    """A warped sprite's major axis lands at the requested angle and roughly the requested length."""
    from sim.sprites import SpriteBank
    from sim.simulator import load_config
    bank = SpriteBank(load_config(DEFAULT_CONFIG)['krill']['sprites_path'])
    idx = int(np.argmax(bank.lengths))
    patch, _, _ = bank.warp(idx, 120.0, angle, flip, (0.0, 0.0))
    lum = patch.mean(axis=2)
    ys, xs = np.nonzero(lum > 0.3 * lum.max())
    pts = np.stack([xs, ys], 1).astype(float)
    evals, evecs = np.linalg.eigh(np.cov((pts - pts.mean(0)).T))
    axis = evecs[:, 1]
    got = np.degrees(np.arctan2(axis[1], axis[0]))
    diff = (got - angle + 90) % 180 - 90          # axis direction is sign-ambiguous
    assert abs(diff) < 12
    extent = np.ptp((pts - pts.mean(0)) @ axis)
    assert 0.6 * 120 < extent < 1.3 * 120


@pytest.mark.parametrize('flow', [[0.0, 0.0, -0.05], [0.0, 0.0, 0.0]])
def test_density_stays_uniform_over_time(flow):
    """Krill must not drift out of view: the visible fraction and mean depth hold for minutes."""
    cfg = small_cfg(density_per_m3=3000, schedule={'type': 'constant'})
    cfg['flow_mps'] = flow
    sim = SimulatedCameraRig(cfg, seed=0)
    start = sim.scene.truth(sim.rig)
    for _ in range(1200):                       # 120 s at 10 Hz
        sim.scene.step(0.1)
    end = sim.scene.truth(sim.rig)
    f0 = start['krill_visible']['cam1'] / start['krill_in_volume']
    f1 = end['krill_visible']['cam1'] / end['krill_in_volume']
    assert f1 == pytest.approx(f0, abs=0.12)
    assert sim.scene.krill.pos[:, 2].mean() == pytest.approx(0.3, abs=0.03)
