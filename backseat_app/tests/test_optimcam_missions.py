"""scripts/make_optimcam_missions.py: optimcam_*.tl are generated from tritoncam_*.tl.

The expected insertions are written out here on purpose (not imported from the
script), so a change to the generated text must also change this test.
"""
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / 'scripts' / 'make_optimcam_missions.py'
MISSIONS = REPO / 'missions'

DIVE = ['hockey_stop', 'expanding_donut', 'circle_hotspot', 'adaptive_yoyo']
SURFACE = ['run_backseat_on_surface_' + m for m in DIVE]
LIGHTS_TEST = 'lights_backseat_on_surface_adaptive_yoyo'
LIGHTS_TEST_SRC = 'run_backseat_on_surface_adaptive_yoyo'
ALL = DIVE + SURFACE + [LIGHTS_TEST]

POWERONLY = '  insert Insert/PowerOnly.tl\n'

CAMERA = (
    '\n'
    '  # Optim camera: the frontseat keeps the camera on for the whole mission.\n'
    '  assign in sequence PowerOnly:SampleLoad1 = true\n'
)

LIGHTS = '''
  # MultiRay lights: the frontseat sets the light mode. The Optim backseat cannot.
  assign in sequence Sensor:MultiRay.lightModeCommand = 0 count

  readData strategy="MinError" {
    Sensor:MultiRay.lightModeLog
  }

  aggregate LightsOn {
    run when (
      ( not NeedComms:IsActive )
      and ( Universal:depth > LightsOnDepth )
      and ( LightsOffDepth < LightsOnDepth )
      and ( Sensor:MultiRay.lightModeCommand != LightMode )
    )
    syslog info "MultiRay light mode set to " + LightMode~count
    assign in sequence Sensor:MultiRay.lightModeCommand = LightMode
  }

  aggregate LightsOff {
    run when (
      (
        NeedComms:IsActive
        or ( Universal:depth < LightsOffDepth )
        or isNaN ( Universal:depth )
        or isNaN ( LightsOnDepth )
        or isNaN ( LightsOffDepth )
        or ( LightsOffDepth >= LightsOnDepth )
      )
      and ( Sensor:MultiRay.lightModeCommand != 0 count )
    )
    syslog info "MultiRay lights off"
    assign in sequence Sensor:MultiRay.lightModeCommand = 0 count
  }
'''

ARGS = '''
    LightMode = 2 count
      """MultiRay mode at depth: 0 = off, 1 = red, 2 = white."""

    LightsOnDepth = 5 meter
      """Lights on deeper than this, except while surfacing for comms."""

    LightsOffDepth = 3 meter
      """Lights off shallower than this. Must be less than LightsOnDepth, or the lights stay off."""
'''

LIGHTS_TEST_BLOCK = '''
  # MultiRay lights test: on after LightsStartDelay for LightsOnDuration, then off.
  assign in sequence Sensor:MultiRay.lightModeCommand = 0 count

  readData strategy="MinError" {
    Sensor:MultiRay.lightModeLog
  }

  # Parallel to the rest of the mission; the steps inside run in sequence.
  aggregate LightsTest {
    run in parallel

    aggregate Steps {
      run in sequence

      behavior Guidance:Wait {
        run in sequence
        set duration = LightsStartDelay
      }

      syslog important "MultiRay lights test: mode " + LightMode~count
           + " for " + LightsOnDuration~minute
      assign in sequence Sensor:MultiRay.lightModeCommand = LightMode

      behavior Guidance:Wait {
        run in sequence
        set duration = LightsOnDuration
      }

      assign in sequence Sensor:MultiRay.lightModeCommand = 0 count
      syslog important "MultiRay lights test done, lights off"

      # Hold here so the test runs once. A finished parallel aggregate starts again.
      behavior Guidance:Wait {
        run in sequence
        set duration = 9999 hour
      }
    }
  }
'''

LIGHTS_TEST_ARGS = '''
    LightMode = 2 count
      """MultiRay mode for the lights test: 0 = off, 1 = red, 2 = white."""

    LightsStartDelay = 30 second
      """Wait this long after the mission starts before the lights go on."""

    LightsOnDuration = 1 minute
      """Lights stay on this long, then go off. Keep it short out of the water."""
'''

BURN = '''      timeout duration=P2H {
        behavior Guidance:Execute {
          run in sequence

          set command = "Burn on"
        }

        syslog critical "Dropped weight due to communications timeout."
      }
'''

NO_BURN = '''      # Bench mission: no drop weight burn. Log the timeout and go on.
      timeout duration=P2H {
        syslog important "No Iridium comms for 2 h. Bench mission: no drop weight burn."
      }
'''

TRITON_DOC = 'for Triton LRAUV'
GALENE_DOC = 'for Galene LRAUV (Optim camera)'


def header(stem):
    return ('# Generated from tritoncam_%s.tl by scripts/make_optimcam_missions.py in '
            'triton-deployable-ai. Edit the tritoncam file, not this one.\n' % stem)


def load_module():
    spec = importlib.util.spec_from_file_location('make_optimcam_missions', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read(path):
    with open(path, newline='') as f:
        return f.read()


def run_script(*args):
    return subprocess.run([sys.executable, str(SCRIPT)] + list(args), capture_output=True,
                          text=True, timeout=60)


def swap_once(text, old, new, what):
    n = text.count(old)
    assert n == 1, '%s: expected once, found %d times' % (what, n)
    return text.replace(old, new, 1)


def test_check_passes_on_committed_files():
    r = run_script('--check')
    assert r.returncode == 0, r.stdout + r.stderr
    # Guard against a vacuous pass: the check must cover all 9 files.
    assert sorted(load_module().MISSIONS) == sorted(ALL)


@pytest.mark.parametrize('stem', DIVE + SURFACE)
def test_only_generated_insertions_differ(stem):
    """Undo exactly the generated insertions; the result must be the source, byte for byte."""
    src = read(MISSIONS / ('tritoncam_%s.tl' % stem))
    out = read(MISSIONS / ('optimcam_%s.tl' % stem))
    assert out != src
    back = swap_once(out, header(stem), '', 'header')
    if stem in DIVE:
        back = swap_once(back, POWERONLY + CAMERA + LIGHTS, POWERONLY, 'camera + lights blocks')
        back = swap_once(back, ARGS + '  }\n', '  }\n', 'light arguments')
        back = swap_once(back, GALENE_DOC, TRITON_DOC, 'Galene docstring')
    else:
        back = swap_once(back, POWERONLY + CAMERA, POWERONLY, 'camera block')
    assert back == src


@pytest.mark.parametrize('stem', DIVE)
def test_dive_missions_drive_lights_and_camera(stem):
    src = read(MISSIONS / ('tritoncam_%s.tl' % stem))
    out = read(MISSIONS / ('optimcam_%s.tl' % stem))
    assert 'insert id="NeedComms" Insert/NeedComms.tl' in src
    for s in ('aggregate LightsOn {', 'aggregate LightsOff {',
              'assign in sequence PowerOnly:SampleLoad1 = true',
              '    LightMode = 2 count\n', '    LightsOnDepth = 5 meter\n',
              '    LightsOffDepth = 3 meter\n', GALENE_DOC):
        assert out.count(s) == 1, s
    assert TRITON_DOC not in out
    assert 'Triton' not in out


@pytest.mark.parametrize('stem', SURFACE)
def test_surface_missions_power_camera_only(stem):
    src = read(MISSIONS / ('tritoncam_%s.tl' % stem))
    out = read(MISSIONS / ('optimcam_%s.tl' % stem))
    assert 'NeedComms' not in src
    assert out.count('assign in sequence PowerOnly:SampleLoad1 = true') == 1
    assert 'MultiRay' not in out
    assert 'Light' not in out


@pytest.fixture
def tmp_missions(tmp_path):
    d = tmp_path / 'missions'
    d.mkdir()
    for p in MISSIONS.glob('*cam_*.tl'):
        shutil.copy(p, d / p.name)
    return d


def test_missing_poweronly_anchor_fails(tmp_missions):
    mod = load_module()
    src = read(MISSIONS / 'tritoncam_hockey_stop.tl')
    bad = src.replace(POWERONLY, '', 1)
    assert POWERONLY not in bad
    with pytest.raises(mod.AnchorError, match='PowerOnly'):
        mod.generate('hockey_stop', bad)
    (tmp_missions / 'tritoncam_hockey_stop.tl').write_text(bad)
    r = run_script('--missions-dir', str(tmp_missions))
    assert r.returncode != 0
    assert 'tritoncam_hockey_stop.tl' in r.stderr and 'PowerOnly' in r.stderr, r.stderr


def test_duplicate_poweronly_anchor_fails(tmp_missions):
    mod = load_module()
    src = read(MISSIONS / 'tritoncam_run_backseat_on_surface_hockey_stop.tl')
    bad = src.replace(POWERONLY, POWERONLY + POWERONLY, 1)
    assert bad.count(POWERONLY) == 2
    with pytest.raises(mod.AnchorError, match='PowerOnly'):
        mod.generate('run_backseat_on_surface_hockey_stop', bad)
    (tmp_missions / 'tritoncam_run_backseat_on_surface_hockey_stop.tl').write_text(bad)
    r = run_script('--check', '--missions-dir', str(tmp_missions))
    assert r.returncode != 0
    assert 'PowerOnly' in r.stderr, r.stderr


def test_check_names_a_drifted_file(tmp_missions):
    p = tmp_missions / 'optimcam_circle_hotspot.tl'
    text = read(p)
    p.write_text(text.replace('LightsOnDepth = 5 meter', 'LightsOnDepth = 6 meter', 1))
    r = run_script('--check', '--missions-dir', str(tmp_missions))
    assert r.returncode != 0
    assert 'optimcam_circle_hotspot.tl' in r.stdout + r.stderr
    assert 'optimcam_hockey_stop.tl' not in r.stdout + r.stderr


def test_lights_test_mission_is_the_surface_mission_plus_timed_lights():
    """Undo the generated changes; the result must be the adaptive_yoyo surface source."""
    src = read(MISSIONS / ('tritoncam_%s.tl' % LIGHTS_TEST_SRC))
    out = read(MISSIONS / ('optimcam_%s.tl' % LIGHTS_TEST))
    back = swap_once(out, header(LIGHTS_TEST_SRC), '', 'header')
    back = swap_once(back, POWERONLY + CAMERA + LIGHTS_TEST_BLOCK, POWERONLY,
                     'camera + lights test blocks')
    back = swap_once(back, LIGHTS_TEST_ARGS + '  }\n', '  }\n', 'lights test arguments')
    back = swap_once(back, NO_BURN, BURN, 'no-burn Iridium timeout')
    assert back.count(LIGHTS_TEST) == 2   # the mission line and the restart syslog
    assert 'mission %s {' % LIGHTS_TEST in back
    assert back.replace(LIGHTS_TEST, LIGHTS_TEST_SRC) == src


def test_lights_test_mission_has_its_own_name_and_ends_lights_off():
    out = read(MISSIONS / ('optimcam_%s.tl' % LIGHTS_TEST))
    assert 'mission %s {' % LIGHTS_TEST in out
    assert 'mission %s {' % LIGHTS_TEST_SRC not in out
    assert 'NeedComms' not in out
    # The test block turns the lights off after LightsOnDuration.
    block = out[out.index('aggregate LightsTest {'):]
    on = block.index('lightModeCommand = LightMode')
    off = block.index('lightModeCommand = 0 count')
    assert block.index('set duration = LightsOnDuration') > on
    assert off > block.index('set duration = LightsOnDuration')
    # Then it holds, so the parallel aggregate does not start the test again.
    assert block.index('set duration = 9999 hour') > off


def test_lights_bench_mission_never_burns():
    out = read(MISSIONS / ('optimcam_%s.tl' % LIGHTS_TEST))
    assert 'Burn' not in out.replace(NO_BURN, '')
    assert out.count(NO_BURN) == 1


@pytest.mark.parametrize('stem', SURFACE)
def test_surface_missions_keep_the_burn(stem):
    """Surface missions also run at sea, so both tritoncam and optimcam keep the burn."""
    assert read(MISSIONS / ('tritoncam_%s.tl' % stem)).count(BURN) == 1
    out = read(MISSIONS / ('optimcam_%s.tl' % stem))
    assert out.count(BURN) == 1
    assert NO_BURN not in out


# --- Generator error paths: a bad source must stop the script, never misplace text ---

def _src(stem):
    return read(MISSIONS / ('tritoncam_%s.tl' % stem))


def test_arguments_close_with_trailing_space_fails():
    mod = load_module()
    src = _src('hockey_stop')
    head, tail = src.split('  arguments {\n', 1)
    close = tail.index('\n  }\n') + 1
    bad = head + '  arguments {\n' + tail[:close] + '  } \n' + tail[close + 4:]
    assert bad.count('  } \n') == 1
    with pytest.raises(mod.AnchorError, match='arguments block closes'):
        mod.generate('hockey_stop', bad)


def test_brace_in_an_argument_docstring_does_not_end_the_block():
    mod = load_module()
    src = _src('hockey_stop')
    marker = '      """Max search depth'
    assert src.count(marker) == 1
    odd = src.replace(marker, '      """A } brace and a { brace.\n         ' + marker.strip()[3:], 1)
    out = mod.generate('hockey_stop', odd)
    # The light arguments still close the real arguments block, after the odd docstring.
    assert out.index(ARGS + '  }\n') > out.index('A } brace')


def test_poweronly_after_a_blocking_item_fails():
    mod = load_module()
    src = _src('hockey_stop')
    call = '  call id="StartingMission" priorityHere=false refId="NeedComms"\n'
    assert src.count(call) == 1 and src.index(POWERONLY) < src.index(call)
    bad = src.replace(POWERONLY, '', 1).replace(call, call + POWERONLY, 1)
    with pytest.raises(mod.AnchorError, match='never get power'):
        mod.generate('hockey_stop', bad)


def test_surface_poweronly_after_gotosurface_fails():
    mod = load_module()
    src = _src('run_backseat_on_surface_hockey_stop')
    goto = '  behavior Guidance:GoToSurface {\n    run in progression\n  }\n'
    assert src.count(goto) == 1 and src.index(POWERONLY) < src.index(goto)
    bad = src.replace(POWERONLY, '', 1).replace(goto, goto + POWERONLY, 1)
    with pytest.raises(mod.AnchorError, match='never get power'):
        mod.generate('run_backseat_on_surface_hockey_stop', bad)


def test_dive_source_without_needcomms_fails():
    mod = load_module()
    bad = _src('adaptive_yoyo').replace('  insert id="NeedComms" Insert/NeedComms.tl\n', '', 1)
    with pytest.raises(mod.AnchorError, match='NeedComms'):
        mod.generate('adaptive_yoyo', bad)


def test_dive_source_without_triton_doc_fails():
    mod = load_module()
    bad = _src('circle_hotspot').replace(TRITON_DOC, 'for some LRAUV', 1)
    with pytest.raises(mod.AnchorError, match='Triton'):
        mod.generate('circle_hotspot', bad)


def test_lights_source_without_burn_block_fails():
    mod = load_module()
    bad = _src(LIGHTS_TEST_SRC).replace('set command = "Burn on"', 'set command = "Burn"', 1)
    with pytest.raises(mod.AnchorError, match='Burn on'):
        mod.generate(LIGHTS_TEST, bad)


def test_lights_source_with_extra_mission_name_fails():
    mod = load_module()
    bad = _src(LIGHTS_TEST_SRC) + '# see %s\n' % LIGHTS_TEST_SRC
    with pytest.raises(mod.AnchorError, match='mission name'):
        mod.generate(LIGHTS_TEST, bad)


def test_check_flags_a_stale_optimcam_file(tmp_missions):
    (tmp_missions / 'optimcam_old_mission.tl').write_text('mission old_mission {\n}\n')
    r = run_script('--check', '--missions-dir', str(tmp_missions))
    assert r.returncode == 1
    assert 'optimcam_old_mission.tl' in r.stderr, r.stderr


def test_check_flags_a_tritoncam_file_with_no_optimcam_output(tmp_missions):
    (tmp_missions / 'tritoncam_new_mission.tl').write_text('mission new_mission {\n}\n')
    r = run_script('--check', '--missions-dir', str(tmp_missions))
    assert r.returncode == 1
    assert 'tritoncam_new_mission.tl' in r.stderr, r.stderr


# --- Lexer cases (docstrings, escaped quotes, comments are not code) ---

def test_run_clause_inside_a_docstring_does_not_count():
    """An item whose only 'run' text is in its docstring runs in sequence and blocks."""
    mod = load_module()
    src = _src('hockey_stop')
    setup = ('  behavior Guidance:Wait {\n'
             '    """\n'
             '    run in parallel\n'
             '    """\n'
             '  }\n')
    bad = src.replace(POWERONLY, setup + POWERONLY, 1)
    with pytest.raises(mod.AnchorError, match='never get power'):
        mod.generate('hockey_stop', bad)


def test_escaped_quote_and_brace_in_an_argument_string():
    mod = load_module()
    src = _src('hockey_stop')
    odd = src.replace('  arguments {\n',
                      '  arguments {\n    Note = "operator sent \\"}\\""\n', 1)
    out = mod.generate('hockey_stop', odd)
    assert out.index(ARGS + '  }\n') > out.index('operator sent')


def test_triple_quote_inside_a_comment_does_not_open_a_docstring():
    mod = load_module()
    src = _src('hockey_stop')
    odd = src.replace('  arguments {\n',
                      '  arguments {\n    # Documentation uses """ delimiters and a } brace.\n', 1)
    out = mod.generate('hockey_stop', odd)
    assert out.index(ARGS + '  }\n') > out.index('Documentation uses')


@pytest.mark.parametrize('opener', ['"', '"""'])
def test_unterminated_string_or_docstring_fails(opener):
    """An open string would hide the rest of the file from the checks."""
    mod = load_module()
    src = _src('hockey_stop')
    bad = src.replace('  arguments {\n', '  arguments {\n    Note = %sopen\n' % opener, 1)
    with pytest.raises(mod.AnchorError, match='unterminated'):
        mod.generate('hockey_stop', bad)
