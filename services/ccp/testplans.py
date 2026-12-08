"""Test plans: ordered verification steps read from the Ansible source dirs.

A plan is one YAML file under ``<source>/plans/``. Like playbooks, plans are
written outside CCP and consumed read-only (CCP is not an IDE). CCP also
ships a few plans of its own (``default_plans/``), listed like any other. Each
step is one of four kinds, all executed by the existing engines:

  shell    a command run on every unit in parallel over key SSH; the unit
           passes on the expected exit code (and optional output patterns and
           limits on the numbers the command reports as CCP_METRIC lines)
  ansible  a playbook from the same source run once against all units of the
           run (rack level); a unit passes when the play recap reports no
           failed and no unreachable tasks for it
  snapshot records what the unit consists of and runs (hardware, software,
           kernel errors); the first one in a run is the unit's baseline,
           later ones fail the unit when something differs from it
  reboot   restarts the unit, waits for it to come back and compares it with
           its baseline — the building block of the cycle test

See docs/ccp/verification-plans.md for the file format.
"""
import json
import os
import re
import pathlib

import yaml

import ansible_sources
import snapshot

PLAN_DIR = 'plans'
# plans that ship with CCP: a read-only source next to the code
BUILTIN_SOURCE = str(pathlib.Path(__file__).resolve().parent / 'default_plans')
STEP_KINDS = ('shell', 'ansible', 'snapshot', 'reboot')
REBOOT_COMMAND = 'systemctl reboot'
DEFAULT_SETTLE = int(os.environ.get('CCP_REBOOT_SETTLE', '10'))
MAX_SETTLE = 600
MAX_STEPS = 50
MAX_PLAN_BYTES = 256 * 1024
MAX_COMMAND_LEN = 8000
MAX_TIMEOUT = 7 * 24 * 3600
DEFAULT_STEP_TIMEOUT = int(os.environ.get('CCP_TEST_STEP_TIMEOUT', '900'))

NA_EXIT_CODE = 77           # a shell step's "does not apply to this unit"
METRIC_NAME = re.compile(r'[a-z][a-z0-9_]{0,39}\Z')
_METRIC_KEYS = {'min', 'max', 'spread', 'better', 'optional'}

_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
_DURATION = re.compile(r'\s*(\d+)\s*([smhd]?)\s*\Z')


class PlanError(ValueError):
    """A plan file that cannot be used; the message is shown to the operator."""


def parse_duration(value, field='timeout'):
    """Seconds from 300, '300', '300s', '5m', '2h' or '1d'."""
    if isinstance(value, bool):
        raise PlanError(f'{field}: not a duration')
    if isinstance(value, int):
        secs = value
    else:
        m = _DURATION.match(str(value))
        if not m:
            raise PlanError(f'{field}: {value!r} is not a duration '
                            f'(use seconds or 30s / 10m / 2h / 1d)')
        secs = int(m.group(1)) * _UNITS[m.group(2) or 's']
    if not 1 <= secs <= MAX_TIMEOUT:
        raise PlanError(f'{field}: must be between 1 second and 7 days')
    return secs


def fmt_duration(secs):
    for unit, size in (('d', 86400), ('h', 3600), ('m', 60)):
        if secs >= size and secs % size == 0:
            return f'{secs // size} {unit}'
    return f'{secs} s'


def _regex(value, field):
    if value is None:
        return None
    text = str(value)
    try:
        re.compile(text)
    except re.error as exc:
        raise PlanError(f'{field}: invalid regular expression ({exc})')
    return text


_PLAN_KEYS = {'name', 'description', 'on_fail', 'steps'}
_STEP_KEYS = {
    'shell': {'name', 'kind', 'run', 'sudo', 'timeout', 'expect', 'pass'},
    'ansible': {'name', 'kind', 'playbook', 'extra_vars', 'timeout', 'expect'},
    'snapshot': {'name', 'kind', 'compare', 'timeout', 'expect'},
    'reboot': {'name', 'kind', 'run', 'compare', 'settle', 'timeout', 'expect'},
}


def _compare(raw, where):
    """The parts of a snapshot a step compares, in the fixed order."""
    if raw is None:
        return list(snapshot.PARTS)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise PlanError(f'{where}: compare must be a list of '
                        f'{", ".join(snapshot.PARTS)}')
    wanted = {str(p) for p in raw}
    unknown = sorted(wanted - set(snapshot.PARTS))
    if unknown:
        raise PlanError(f'{where}: compare: unknown part {unknown[0]!r} '
                        f'(use {", ".join(snapshot.PARTS)})')
    return [p for p in snapshot.PARTS if p in wanted]


def _no_unknown(mapping, allowed, where):
    unknown = sorted(str(k) for k in mapping if k not in allowed)
    if unknown:
        raise PlanError(f'{where}: unknown key {unknown[0]!r} '
                        f'(allowed: {", ".join(sorted(allowed))})')


def _number(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f'{field}: must be a number')
    return float(value)


def _metric_rules(raw, where):
    """Normalise pass.metrics: {name: {min, max, spread, better}}."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PlanError(f'{where}: pass.metrics must be a mapping of metric name to limits')
    out = {}
    for name, rule in raw.items():
        name = str(name)
        field = f'{where}: pass.metrics.{name}'
        if not METRIC_NAME.match(name):
            raise PlanError(f'{field}: a metric name is lower-case letters, digits and _')
        if not isinstance(rule, dict) or not rule:
            raise PlanError(f'{field}: needs at least one of min, max, spread')
        _no_unknown(rule, _METRIC_KEYS, field)
        better = str(rule.get('better') or 'higher')
        if better not in ('higher', 'lower'):
            raise PlanError(f'{field}: better must be "higher" or "lower"')
        optional = rule.get('optional', False)
        if not isinstance(optional, bool):
            raise PlanError(f'{field}.optional: must be true or false')
        norm = {'min': None, 'max': None, 'spread': None, 'better': better,
                'optional': optional}
        for key in ('min', 'max'):
            if rule.get(key) is not None:
                norm[key] = _number(rule[key], f'{field}.{key}')
        if rule.get('spread') is not None:
            text = str(rule['spread']).strip().rstrip('%').strip()
            try:
                spread = float(text)
            except ValueError:
                raise PlanError(f'{field}.spread: use a percentage such as 15%')
            if not 0 < spread < 100:
                raise PlanError(f'{field}.spread: must be between 0 and 100 percent')
            norm['spread'] = spread
        if norm['min'] is None and norm['max'] is None and norm['spread'] is None:
            raise PlanError(f'{field}: needs at least one of min, max, spread')
        if norm['min'] is not None and norm['max'] is not None and norm['min'] > norm['max']:
            raise PlanError(f'{field}: min is larger than max')
        out[name] = norm
    return out


def _step(raw, idx, source):
    where = f'step {idx + 1}'
    if not isinstance(raw, dict):
        raise PlanError(f'{where}: must be a mapping')
    name = str(raw.get('name') or f'Step {idx + 1}').strip()[:80]
    where = f'step {idx + 1} ({name})'
    kind = str(raw.get('kind') or ('ansible' if raw.get('playbook') else 'shell'))
    if kind not in STEP_KINDS:
        raise PlanError(f'{where}: kind must be one of {", ".join(STEP_KINDS)}')
    # a misspelt key ("pas:", "timout:") must not silently fall back to the
    # default rule — the step would pass without checking what was intended
    _no_unknown(raw, _STEP_KEYS[kind], where)
    step = {
        'name': name,
        'kind': kind,
        'timeout': parse_duration(raw.get('timeout', DEFAULT_STEP_TIMEOUT),
                                  f'{where}: timeout'),
        'expect': str(raw.get('expect') or '').strip()[:300],
    }
    if kind == 'shell':
        run = raw.get('run')
        if not isinstance(run, str) or not run.strip():
            raise PlanError(f'{where}: a shell step needs a "run" command')
        if len(run) > MAX_COMMAND_LEN:
            raise PlanError(f'{where}: command is longer than {MAX_COMMAND_LEN} characters')
        rule = raw.get('pass') or {}
        if not isinstance(rule, dict):
            raise PlanError(f'{where}: "pass" must be a mapping')
        unknown = set(rule) - {'exit_code', 'output_match', 'output_not_match', 'metrics'}
        if unknown:
            raise PlanError(f'{where}: unknown pass rule {sorted(unknown)[0]!r}')
        code = rule.get('exit_code', 0)
        if isinstance(code, bool) or not isinstance(code, int) or not 0 <= code <= 255:
            raise PlanError(f'{where}: pass.exit_code must be 0..255')
        sudo = raw.get('sudo', False)
        if not isinstance(sudo, bool):
            raise PlanError(f'{where}: sudo must be true or false')
        step.update(run=run.strip(), sudo=sudo, **{'pass': {
            'exit_code': code,
            'output_match': _regex(rule.get('output_match'), f'{where}: pass.output_match'),
            'output_not_match': _regex(rule.get('output_not_match'),
                                       f'{where}: pass.output_not_match'),
            'metrics': _metric_rules(rule.get('metrics'), where),
        }})
    elif kind == 'snapshot':
        step.update(compare=_compare(raw.get('compare'), where))
    elif kind == 'reboot':
        run = raw.get('run', REBOOT_COMMAND)
        if not isinstance(run, str) or not run.strip():
            raise PlanError(f'{where}: "run" must be the command that restarts the unit')
        if len(run) > 500 or '\n' in run.strip():
            raise PlanError(f'{where}: the restart command must be one line of '
                            f'at most 500 characters')
        settle = raw.get('settle', DEFAULT_SETTLE)
        # 0 is a valid settle time, which parse_duration does not accept
        settle = 0 if str(settle).strip() in ('0', '0s') and not isinstance(settle, bool) \
            else parse_duration(settle, f'{where}: settle')
        if settle > MAX_SETTLE:
            raise PlanError(f'{where}: settle may be at most {MAX_SETTLE} seconds')
        if step['timeout'] < 60:
            raise PlanError(f'{where}: a reboot step needs a timeout of at least 60 seconds')
        step.update(run=run.strip(), settle=settle,
                    compare=_compare(raw.get('compare'), where))
    else:
        rel = str(raw.get('playbook') or '').strip()
        if not rel:
            raise PlanError(f'{where}: an ansible step needs a "playbook" path')
        try:
            path = ansible_sources.resolve_playbook(source, rel)
        except ValueError as exc:
            raise PlanError(f'{where}: playbook {rel!r}: {exc}')
        extra = raw.get('extra_vars') or ''
        if isinstance(extra, dict):
            extra = json.dumps(extra)       # the natural YAML form
        if not isinstance(extra, str):
            raise PlanError(f'{where}: extra_vars must be a mapping or a '
                            f'string (key=value or JSON)')
        step.update(playbook=rel, playbook_path=path, extra_vars=extra.strip())
    if not step['expect']:
        step['expect'] = describe(step)
    return step


def describe(step):
    """Plain-language pass rule shown next to the step."""
    if step['kind'] == 'ansible':
        return 'The playbook finishes with no failed or unreachable tasks on the unit.'
    if step['kind'] in ('snapshot', 'reboot'):
        parts = ', '.join(snapshot.PART_TITLES[p].lower() for p in step['compare'])
        if step['kind'] == 'snapshot':
            return (f'The unit is the same as in its first snapshot of this run '
                    f'({parts}). The first snapshot is the baseline and passes.')
        return (f'The unit goes down, is back within the time limit and is the '
                f'same as before the first reboot ({parts}).')
    rule = step['pass']
    parts = [f'exit code {rule["exit_code"]}']
    if rule['output_match']:
        parts.append(f'output matches /{rule["output_match"]}/')
    if rule['output_not_match']:
        parts.append(f'output does not match /{rule["output_not_match"]}/')
    text = 'The command ends with ' + ', and '.join(parts) + '.'
    for name, r in (rule.get('metrics') or {}).items():
        limits = []
        if r['min'] is not None:
            limits.append(f'at least {r["min"]:g}')
        if r['max'] is not None:
            limits.append(f'at most {r["max"]:g}')
        if r['spread'] is not None:
            limits.append(f'no more than {r["spread"]:g}% '
                          f'{"below" if r["better"] == "higher" else "above"} '
                          f'the median of the other units with the same hardware')
        text += f' {name}: ' + ', '.join(limits) + '.'
    return text


def validate(doc, source, max_steps=MAX_STEPS):
    """Normalise a parsed plan document; raises PlanError naming the problem."""
    if not isinstance(doc, dict):
        raise PlanError('the file must be a mapping with "name" and "steps"')
    _no_unknown(doc, _PLAN_KEYS, 'plan')
    name = str(doc.get('name') or '').strip()[:80]
    if not name:
        raise PlanError('"name" is required')
    on_fail = str(doc.get('on_fail') or 'hold')
    if on_fail not in ('hold', 'continue'):
        raise PlanError('on_fail must be "hold" or "continue"')
    steps = doc.get('steps')
    if not isinstance(steps, list) or not steps:
        raise PlanError('"steps" must be a non-empty list')
    if len(steps) > max_steps:
        raise PlanError(f'a plan may have at most {max_steps} steps')
    return {
        'name': name,
        'description': str(doc.get('description') or '').strip()[:500],
        'on_fail': on_fail,
        'steps': [_step(s, i, source) for i, s in enumerate(steps)],
    }


def plan_sources():
    """Where plans are read from: the Ansible source dirs, then the plans
    that ship with CCP."""
    out = ansible_sources.sources()
    if os.path.isdir(BUILTIN_SOURCE) and BUILTIN_SOURCE not in out:
        out.append(BUILTIN_SOURCE)
    return out


def _plan_file(source, relpath):
    """Containment-checked absolute path of a plan file (same layered checks
    as ansible_sources.resolve_playbook)."""
    if source not in plan_sources():
        raise PlanError('unknown ansible source')
    rel = (relpath or '').strip()
    if (not rel or rel.startswith('/') or '\\' in rel or '\x00' in rel
            or len(rel) > 512 or not rel.endswith(('.yml', '.yaml'))
            or not rel.startswith(PLAN_DIR + '/')):
        raise PlanError('invalid plan path')
    if any(seg in ('.', '..') or seg.startswith('.') for seg in rel.split('/')):
        raise PlanError('invalid plan path')
    root = pathlib.Path(source).resolve()
    full = (root / rel).resolve()
    if not full.is_relative_to(root):
        raise PlanError('plan path escapes the source')
    if not full.is_file():
        raise PlanError('plan not found')
    return full


def load(source, relpath):
    """Read and validate one plan. Returns the normalised plan dict."""
    full = _plan_file(source, relpath)
    if full.stat().st_size > MAX_PLAN_BYTES:
        raise PlanError('plan file is too large')
    try:
        doc = yaml.safe_load(full.read_text(errors='replace'))
    except yaml.YAMLError as exc:
        raise PlanError(f'not valid YAML: {str(exc).splitlines()[0]}')
    except OSError as exc:
        raise PlanError(f'cannot read the file: {exc}')
    return validate(doc, source)


def list_plans():
    """Every plan file in every source. Unusable files are listed with their
    error so the operator can see why a plan does not appear as runnable."""
    out = []
    for source in plan_sources():
        base = pathlib.Path(source) / PLAN_DIR
        if not base.is_dir():
            continue
        for path in sorted(base.rglob('*')):
            rel = path.relative_to(source)
            if (path.suffix not in ('.yml', '.yaml') or not path.is_file()
                    or len(rel.parts) > 4
                    or any(p.startswith('.') for p in rel.parts)):
                continue
            entry = {'source': source, 'path': str(rel), 'error': '',
                     'name': path.stem, 'description': '', 'on_fail': 'hold',
                     'steps': [], 'builtin': source == BUILTIN_SOURCE}
            try:
                plan = load(source, str(rel))
                entry.update(plan)
                entry['reboots'] = sum(s['kind'] == 'reboot' for s in entry['steps'])
                for s in entry['steps']:
                    s['timeout_text'] = fmt_duration(s['timeout'])
            except PlanError as exc:
                entry['error'] = str(exc)
            out.append(entry)
    return out
