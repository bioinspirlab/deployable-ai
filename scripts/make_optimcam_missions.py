#!/usr/bin/env python3
"""Generate missions/optimcam_<X>.tl from missions/tritoncam_<X>.tl.

Galene has an Optim camera and MultiRay lights. The Optim backseat cannot
switch them, so the frontseat mission must do it. Triton keeps tritoncam_*.

Edit only the tritoncam_* files. Then run this script to write the optimcam_*
files. The mission names inside the files do not change.

All 8 files get:
  - a "Generated from" comment above the `mission ... {` line,
  - the camera power block after `  insert Insert/PowerOnly.tl`.
The 4 dive missions (they insert NeedComms) also get:
  - "for Triton LRAUV" -> "for Galene LRAUV (Optim camera)" in the docstring,
  - the MultiRay lights block after the camera power block,
  - the 3 light arguments at the end of the `arguments` block.
The surface variants get no lights: the lights must stay off on deck.
The surface variants keep the 2 h Iridium "Burn on" timeout: they also run at sea.
One extra bench mission, optimcam_lights_backseat_on_surface_adaptive_yoyo, is
the adaptive_yoyo surface mission plus a timed lights test: the lights come on
after LightsStartDelay, stay on for LightsOnDuration, then go off. Its mission
name is lights_backseat_on_surface_adaptive_yoyo. It is for the lab bench only, so
its 2 h Iridium timeout logs a line instead of "Burn on" (no drop weight burn).

Usage:
  /usr/bin/python3 scripts/make_optimcam_missions.py           # write the 8 files
  /usr/bin/python3 scripts/make_optimcam_missions.py --check   # exit 1 if a file differs

An anchor that is missing or found more than once stops the script (exit 2).
The script also stops if `insert Insert/PowerOnly.tl` comes after the first
top-level item that blocks the mission sequence (the camera would never get
power), or if the arguments block does not close with a plain `  }` line.
An optimcam_*.tl with no source, or a tritoncam_*.tl with no optimcam output,
gives exit 1.
"""
import argparse
import os
import re
import sys

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))

DIVE = ['hockey_stop', 'expanding_donut', 'circle_hotspot', 'adaptive_yoyo']
SURFACE = ['run_backseat_on_surface_' + m for m in DIVE]
LIGHTS_TEST = 'lights_backseat_on_surface_adaptive_yoyo'
MISSIONS = DIVE + SURFACE + [LIGHTS_TEST]
# Output stem -> tritoncam source stem.
SOURCE = dict({m: m for m in DIVE + SURFACE},
              **{LIGHTS_TEST: 'run_backseat_on_surface_adaptive_yoyo'})

NEEDCOMMS = '  insert id="NeedComms" Insert/NeedComms.tl\n'
POWERONLY = '  insert Insert/PowerOnly.tl\n'
ARGS_OPEN = '  arguments {\n'
BLOCK_CLOSE = '  }\n'
MISSION_RE = re.compile(r'^mission \w+ \{\n', re.M)
TRITON_DOC = 'for Triton LRAUV'
GALENE_DOC = 'for Galene LRAUV (Optim camera)'

HEADER = ('# Generated from tritoncam_{stem}.tl by scripts/make_optimcam_missions.py in '
          'triton-deployable-ai. Edit the tritoncam file, not this one.\n')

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

LIGHT_ARGS = '''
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


class AnchorError(Exception):
    """An anchor is missing or is found more than once."""


def _count_lines(text, line):
    """Number of times `line` (with its newline) is a whole line of `text`."""
    return text.splitlines(keepends=True).count(line)


def _line_end(text, line, what):
    """Offset just after the one whole-line match of `line`. Raise AnchorError unless exactly 1."""
    lines = text.splitlines(keepends=True)
    n = lines.count(line)
    if n != 1:
        raise AnchorError('%s: anchor %r found %d times, need exactly 1'
                          % (what, line.rstrip('\n'), n))
    i = lines.index(line)
    return sum(len(l) for l in lines[:i + 1])


TOP_ITEM_RE = re.compile(r'^  (behavior|aggregate|readDatum|call)\b')
RUN_RE = re.compile(r'^    run in (sequence|progression)\b')
OTHER_RUN_RE = re.compile(r'^    run\b')


def _mask(text, what):
    """Return `text` with docstrings, strings and comments blanked to spaces.

    Newlines and line lengths are kept, so line i of the result matches line i of
    the input. Strings honour backslash escapes. A `#` starts a comment only in code.
    A string that reaches the end of its line, or a docstring that reaches the end
    of the file, raises AnchorError: it would hide the rest of the file from the
    checks. (No TethysL file in lrauv-mission has a string that spans lines.)
    """
    out = []
    i, n = 0, len(text)
    state = 'code'
    while i < n:
        c = text[i]
        if state == 'code':
            if text.startswith('"""', i):
                state = 'doc'
                out.append('   ')
                i += 3
                continue
            if c == '"':
                state = 'str'
                out.append(' ')
            elif c == '#':
                state = 'comment'
                out.append(' ')
            else:
                out.append(c)
        elif state == 'doc':
            if text.startswith('"""', i):
                state = 'code'
                out.append('   ')
                i += 3
                continue
            out.append('\n' if c == '\n' else ' ')
        elif state == 'str':
            if c == '\\' and i + 1 < n:
                out.append('  ' if text[i + 1] != '\n' else ' \n')
                i += 2
                continue
            if c == '\n':
                raise AnchorError('%s: unterminated string on line %d'
                                  % (what, text.count('\n', 0, i) + 1))
            if c == '"':
                state = 'code'
            out.append(' ')
        else:  # comment
            if c == '\n':
                state = 'code'
                out.append('\n')
            else:
                out.append(' ')
        i += 1
    if state in ('str', 'doc'):
        raise AnchorError('%s: unterminated %s' % (what, 'string' if state == 'str' else
                                                    'docstring'))
    return ''.join(out)


def _first_blocking_line(lines):
    """Index of the first top-level item that blocks the mission sequence, or None.

    `lines` must be masked (see _mask). A `call` or `readDatum` blocks. A behavior
    or aggregate blocks when it runs in sequence or in progression, or has no run
    clause.
    """
    for i, line in enumerate(lines):
        m = TOP_ITEM_RE.match(line)
        if not m:
            continue
        if m.group(1) in ('call', 'readDatum'):
            return i
        for nxt in lines[i + 1:]:
            if RUN_RE.match(nxt):
                return i
            if OTHER_RUN_RE.match(nxt):
                break
            if TOP_ITEM_RE.match(nxt) or nxt.startswith('}'):
                return i      # no run clause: runs in sequence
    return None


def _block_close_index(lines, open_idx, what):
    """Index of the line that closes the block opened on lines[open_idx].

    `lines` must be masked (see _mask), so braces in docstrings, strings and
    comments do not count.
    """
    depth = 0
    for i in range(open_idx, len(lines)):
        depth += lines[i].count('{') - lines[i].count('}')
        if depth == 0 and i > open_idx:
            return i
    raise AnchorError('%s: the arguments block does not close' % what)


def _insert_after_line(text, line, block, what):
    i = _line_end(text, line, what)
    return text[:i] + block + text[i:]


def generate(stem, text):
    """Return the text of optimcam_<stem>.tl, made from its tritoncam source text.

    Raise AnchorError on a bad anchor.
    """
    if stem not in MISSIONS:
        raise AnchorError('%s: not one of the known missions %s' % (stem, MISSIONS))
    dive = stem in DIVE
    lights_test = stem == LIGHTS_TEST
    src = SOURCE[stem]
    what = 'tritoncam_%s.tl' % src

    has_needcomms = _count_lines(text, NEEDCOMMS)
    if has_needcomms != (1 if dive else 0):
        raise AnchorError('%s: anchor %r found %d times, need %d (%s mission)'
                          % (what, NEEDCOMMS.strip(), has_needcomms, 1 if dive else 0,
                             'dive' if dive else 'surface'))

    m = MISSION_RE.findall(text)
    if len(m) != 1:
        raise AnchorError('%s: anchor "mission <name> {" found %d times, need exactly 1'
                          % (what, len(m)))
    if lights_test:
        # A new mission name, so it is not confused with the camera-only surface mission.
        n = text.count(src)
        if n != 2:   # the mission line and the restart syslog
            raise AnchorError('%s: mission name %r found %d times, need 2' % (what, src, n))
        text = text.replace(src, stem)

    out = MISSION_RE.sub(lambda mo: HEADER.format(stem=src) + mo.group(0), text, count=1)

    lines = out.splitlines(keepends=True)
    first_block = _first_blocking_line(_mask(out, what).splitlines(keepends=True))
    if first_block is not None and POWERONLY in lines[first_block:]:
        raise AnchorError('%s: %r comes after the blocking item %r; the camera would '
                          'never get power' % (what, POWERONLY.strip(),
                                               lines[first_block].strip()))

    extra = LIGHTS if dive else (LIGHTS_TEST_BLOCK if lights_test else '')
    out = _insert_after_line(out, POWERONLY, CAMERA + extra, what)

    if lights_test:
        n = out.count(BURN)
        if n != 1:
            raise AnchorError('%s: Iridium "Burn on" timeout block found %d times, need 1'
                              % (what, n))
        out = out.replace(BURN, NO_BURN, 1)

    if dive:
        n = out.count(TRITON_DOC)
        if n != 1:
            raise AnchorError('%s: anchor %r found %d times, need exactly 1'
                              % (what, TRITON_DOC, n))
        out = out.replace(TRITON_DOC, GALENE_DOC, 1)

    if dive or lights_test:
        _line_end(out, ARGS_OPEN, what)          # exactly one arguments block
        lines = out.splitlines(keepends=True)
        close = _block_close_index(_mask(out, what).splitlines(keepends=True),
                                   lines.index(ARGS_OPEN), what)
        if lines[close] != BLOCK_CLOSE:
            raise AnchorError('%s: the arguments block closes with %r, need %r'
                              % (what, lines[close], BLOCK_CLOSE))
        end = sum(len(l) for l in lines[:close])
        out = out[:end] + (LIGHT_ARGS if dive else LIGHTS_TEST_ARGS) + out[end:]
    return out


def _read(path):
    with open(path, newline='') as f:
        return f.read()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--check', action='store_true',
                    help='write nothing; exit 1 and name each optimcam file that differs')
    ap.add_argument('--missions-dir', default=os.path.join(REPO, 'missions'),
                    help='folder with the tritoncam_*.tl files (default: missions/)')
    a = ap.parse_args(argv)

    results = {}
    try:
        for stem in MISSIONS:
            src = os.path.join(a.missions_dir, 'tritoncam_%s.tl' % SOURCE[stem])
            results[stem] = generate(stem, _read(src))
    except (AnchorError, OSError) as e:
        print('make_optimcam_missions: ERROR: %s' % e, file=sys.stderr)
        print('make_optimcam_missions: no file written.', file=sys.stderr)
        return 2

    known = {'optimcam_%s.tl' % s for s in MISSIONS} | {'tritoncam_%s.tl' % s
                                                       for s in SOURCE.values()}
    unknown = sorted(f for f in os.listdir(a.missions_dir)
                     if re.match(r'(optimcam|tritoncam)_.*\.tl$', f) and f not in known)

    differ = []
    for stem, text in results.items():
        dst = os.path.join(a.missions_dir, 'optimcam_%s.tl' % stem)
        try:
            same = _read(dst) == text
        except OSError:
            same = False
        if same:
            continue
        differ.append(dst)
        if not a.check:
            tmp = dst + '.tmp'
            with open(tmp, 'w', newline='') as f:
                f.write(text)
            os.replace(tmp, dst)

    for f in unknown:
        print('not handled by this script: %s (add it to DIVE/SURFACE, or remove a stale '
              'optimcam file)' % f, file=sys.stderr)

    if a.check:
        for p in differ:
            print('differs from the generated text: %s' % os.path.relpath(p), file=sys.stderr)
        if differ:
            print('Run scripts/make_optimcam_missions.py to regenerate.', file=sys.stderr)
        if differ or unknown:
            return 1
        print('optimcam missions are up to date (%d files)' % len(results))
        return 0
    print('wrote %d of %d optimcam files' % (len(differ), len(results)))
    return 1 if unknown else 0


if __name__ == '__main__':
    sys.exit(main())
