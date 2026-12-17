"""scripts/check_cfg.py: the field check of an edited app_cfg.yaml."""
import copy
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('check_cfg', REPO / 'scripts' / 'check_cfg.py')
check_cfg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_cfg)

CFG = yaml.safe_load((REPO / 'backseat_app' / 'config' / 'app_cfg.yaml').read_text())


def problems(edit):
    cfg = copy.deepcopy(CFG)
    edit(cfg)
    return check_cfg.find_problems(cfg, CFG)


def test_committed_config_is_clean():
    assert CFG['detection']['class_conf']          # guard: the checks below have input
    assert check_cfg.find_problems(copy.deepcopy(CFG), CFG) == []


def test_class_conf_name_not_a_class():
    def edit(cfg):
        cc = cfg['detection']['class_conf']
        cc['Bathochordaeus inner filtre'] = cc.pop('Bathochordaeus inner filter')
    out = problems(edit)
    # Not only the 'missing/new key vs HEAD' lines: a committed typo must be caught too.
    assert any('not in detection.status_class_names' in p and 'inner filtre' in p
               for p in out), out


def test_class_conf_name_typo_caught_when_committed():
    cfg = copy.deepcopy(CFG)
    cc = cfg['detection']['class_conf']
    cc['Bathochordaeus inner filtre'] = cc.pop('Bathochordaeus inner filter')
    out = check_cfg.find_problems(cfg, cfg)          # the typo is in HEAD as well
    assert any('class_conf' in p and 'inner filtre' in p for p in out), out


@pytest.mark.parametrize('value', [8.5, -0.1, 0, 'high'])
def test_class_conf_value_out_of_range(value):
    def edit(cfg):
        cfg['detection']['class_conf']['Bathochordaeus outer filter'] = value
    out = problems(edit)
    assert any('class_conf' in p and 'outer filter' in p for p in out), out


@pytest.mark.parametrize('value', [['Bathochordaeus inner filter', 0.85], [], '', False, 0])
def test_class_conf_not_a_mapping(value):
    cfg = copy.deepcopy(CFG)
    cfg['detection']['class_conf'] = value
    out = check_cfg.find_problems(cfg, cfg)          # also when HEAD has the same value
    assert any('class_conf must be' in p for p in out), out


@pytest.mark.parametrize('value', [None, {}])
def test_class_conf_empty_is_clean(value):
    cfg = copy.deepcopy(CFG)
    cfg['detection']['class_conf'] = value
    assert check_cfg.find_problems(cfg, cfg) == []


@pytest.mark.parametrize('value', [3, 1.5, 0])
def test_conf_out_of_range(value):
    def edit(cfg):
        cfg['detection']['conf'] = value
    out = problems(edit)
    assert any('detection.conf' in p for p in out), out


def test_conf_in_range_is_clean():
    def edit(cfg):
        cfg['detection']['conf'] = 0.25
        cfg['detection']['class_conf']['Bathochordaeus outer filter'] = 1.0
    assert problems(edit) == []


def test_duplicate_key_is_an_error():
    with pytest.raises(yaml.YAMLError):
        yaml.load('detection:\n  conf: 0.3\n  conf: 0.4\n', Loader=check_cfg.UniqueKeyLoader)


def test_bad_indent_is_an_error():
    with pytest.raises(yaml.YAMLError):
        yaml.load('detection:\n  conf: 0.3\n imgsz: 960\n', Loader=check_cfg.UniqueKeyLoader)


# --- The CLI on an edited copy in a scratch git repo: line numbers, sed fixes, undo. ---

SCRIPT = REPO / 'scripts' / 'check_cfg.py'
TEXT = (REPO / 'backseat_app' / 'config' / 'app_cfg.yaml').read_text()


def run_cli(path):
    out = subprocess.run([sys.executable, str(SCRIPT), str(path)], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, universal_newlines=True, timeout=60)
    return out.returncode, out.stdout


def committed(tmp_path, head, now, newline=None, head_newline=None):
    """Commit head as app_cfg.yaml in a scratch repo, then write now over it."""
    path = tmp_path / 'app_cfg.yaml'
    with open(path, 'w', newline=head_newline, encoding='utf-8') as f:
        f.write(head)
    git = ['git', '-C', str(tmp_path), '-c', 'user.name=t', '-c', 'user.email=t@t']
    subprocess.run(git + ['init', '-q'], check=True)
    subprocess.run(git + ['add', 'app_cfg.yaml'], check=True)
    subprocess.run(git + ['commit', '-qm', 'cfg'], check=True)
    with open(path, 'w', newline=newline, encoding='utf-8') as f:
        f.write(now)
    return path


def edited(tmp_path, old, new, newline=None):
    """Commit the real app_cfg.yaml in a scratch repo, then replace old with new once."""
    assert TEXT.count(old) == 1, old
    return committed(tmp_path, TEXT, TEXT.replace(old, new), newline)


def line_of(text, needle):
    return text[:text.index(needle)].count('\n') + 1


def fixes(out):
    return re.findall(r'^    fix[^:]*: (sed .*)$', out, re.M)


# (name, old, new, text on the edited line, gets a sed)
CASES = [
    ('tab', '  conf: 0.30', '\tconf: 0.30', '\tconf: 0.30', True),
    ('no_space', '  imgsz: 960', '  imgsz:960', 'imgsz:960', True),
    ('indent_whitespace_only', '  imgsz: 960', ' imgsz: 960', ' imgsz: 960', True),
    ('indent_new_value', '  imgsz: 960', ' imgsz: 640', ' imgsz: 640', False),
    ('duplicate', '  imgsz: 960\n', '  imgsz: 960\n  conf: 0.40\n', 'conf: 0.40', False),
    ('class_conf_7.5', 'outer filter: 0.75', 'outer filter: 7.5', 'outer filter: 7.5', True),
    ('class_conf_name', '  Bathochordaeus inner filter: 0.75', '  Bathochordaeus inner filtr: 0.75',
     'inner filtr:', False),
    ('target_name', '  - Praya dubia', '  - Praya Dubia', '- Praya Dubia', False),
    ('key_typo', 'annotate_fps:', 'anotate_fps:', 'anotate_fps:', False),
    ('not_a_number', '  imgsz: 960', '  imgsz: 960x', 'imgsz: 960x', True),
    ('unclosed_quote', "cam_channel: 'MANTA_CENTER'", "cam_channel: 'MANTA_CENTER", "cam_channel: 'MANTA_CENTER ", False),
]


@pytest.mark.parametrize('name,old,new,needle,has_fix', CASES, ids=[c[0] for c in CASES])
def test_cli_locates_and_fixes(tmp_path, name, old, new, needle, has_fix):
    path = edited(tmp_path, old, new)
    code, out = run_cli(path)
    assert code == 1, out
    lines = {int(n) for n in re.findall(rf'^check_cfg: {re.escape(str(path))}:(\d+):', out, re.M)}
    assert line_of(path.read_text(), needle) in lines, out
    seds = fixes(out)
    assert bool(seds) == has_fix, out
    for cmd in seds:
        subprocess.run(['bash', '-c', cmd], check=True, timeout=30)
    if has_fix:
        code, after = run_cli(path)
        assert code == 0, after


@pytest.mark.parametrize('old,new,hint', [
    ('  Bathochordaeus inner filter: 0.75', '  Bathochordaeus inner filtr: 0.75',
     "did you mean 'Bathochordaeus inner filter'"),
    ('  - Praya dubia', '  - Praya Dubia', "did you mean 'Praya dubia'"),
    ('annotate_fps:', 'anotate_fps:', "did you mean 'detection.annotate_fps'"),
])
def test_cli_did_you_mean(tmp_path, old, new, hint):
    code, out = run_cli(edited(tmp_path, old, new))
    assert code == 1 and hint in out, out


def test_cli_missing_key_names_committed_line(tmp_path):
    code, out = run_cli(edited(tmp_path, 'annotate_fps:', 'anotate_fps:'))
    assert f'missing detection.annotate_fps (committed at line {line_of(TEXT, "annotate_fps:")})' in out, out


def test_cli_undo_restores(tmp_path):
    path = edited(tmp_path, '  conf: 0.30', '\tconf: 0.30')
    code, out = run_cli(path)
    undo = re.findall(r'^check_cfg: undo all edits: (git .*)$', out, re.M)
    assert code == 1 and len(undo) == 1 and out.rstrip().endswith(undo[0]), out
    subprocess.run(['bash', '-c', undo[0]], check=True, timeout=30)
    assert run_cli(path)[0] == 0


@pytest.mark.parametrize('old,new', [('#  - Prayiid', '  - Prayiid'), ('  conf: 0.30', '  conf: 0.25')])
def test_cli_legit_edit_is_ok(tmp_path, old, new):
    path = edited(tmp_path, old, new)
    assert run_cli(path) == (0, f'check_cfg: OK {path} vs HEAD\n')


@pytest.mark.parametrize('text', ["  cam_channel: 'MANTA_CENTER'  # it's", r'  a: \1 & b/c \\n "q"'])
def test_sed_replaces_line_exactly(tmp_path, text):
    path = tmp_path / 'f.txt'
    path.write_text('one\ntwo\nthree\n')
    subprocess.run(['bash', '-c', check_cfg.sed_fix(str(path), 2, text)], check=True, timeout=30)
    assert path.read_text() == f'one\n{text}\nthree\n'


# --- No sed where the line is not certain; no traceback on odd shapes. ---

def test_no_sed_when_dotted_key_collides_with_nested_key(tmp_path):
    head = 'a:\n  b: 1\n"a.b": 2\n'
    code, out = run_cli(committed(tmp_path, head, head.replace('"a.b": 2', '"a.b": x')))
    assert code == 1 and 'a.b' in out and not fixes(out), out


def test_no_sed_with_yaml_alias(tmp_path):
    head = 'base: &b\n  conf: 0.3\ndetection: *b\n'
    code, out = run_cli(committed(tmp_path, head, head.replace('conf: 0.3', 'conf: 3')))
    assert code == 1 and 'detection.conf' in out and not fixes(out), out


def test_no_sed_with_crlf(tmp_path):
    path = edited(tmp_path, 'outer filter: 0.75', 'outer filter: 7.5', newline='\r\n')
    code, out = run_cli(path)
    assert code == 1 and 'outer filter' in out and not fixes(out), out


@pytest.mark.parametrize('now', ['- a\n- b\n', 'just text\n',
                                 TEXT.replace('\ndetection:\n', '\ndetection: 7\nxdetection:\n'),
                                 TEXT.replace('\ntarget_priorities:\n', '\ntarget_priorities: 7\nxtarget:\n')],
                         ids=['top_list', 'top_scalar', 'detection_7', 'targets_7'])
def test_odd_shape_fails_without_traceback(tmp_path, now):
    assert now != TEXT
    path = committed(tmp_path, TEXT, now)
    code, out = run_cli(path)
    assert code == 1 and 'Traceback' not in out, out
    assert f'check_cfg: FAIL {path} vs HEAD' in out and 'undo all edits' in out, out


def test_no_sed_with_crlf_head(tmp_path):
    now = TEXT.replace('outer filter: 0.75', 'outer filter: 7.5')
    code, out = run_cli(committed(tmp_path, TEXT, now, head_newline='\r\n'))
    assert code == 1 and 'outer filter' in out and not fixes(out), out


def test_no_sed_with_unicode_line_separator(tmp_path):
    # YAML counts U+2028 as a line break and sed does not, so line numbers differ.
    now = TEXT.replace('  class_conf:\n', '  # note\u2028\n  class_conf:\n')
    now = now.replace('outer filter: 0.75', 'outer filter: 7.5')
    code, out = run_cli(committed(tmp_path, TEXT, now))
    assert code == 1 and 'outer filter' in out and not fixes(out), out


@pytest.mark.parametrize('text,ok', [('a\nb\n', True), ('a\nb', True), ('', True), ('a\n\n', True),
                                     ('a\r\nb\n', False), ('a\u2028b\n', False), ('a\x0cb\n', False)])
def test_lf_only(text, ok):
    assert check_cfg.lf_only(text) is ok
