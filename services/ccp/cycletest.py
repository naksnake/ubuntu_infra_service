"""Cycle test: restart units again and again and check after every restart
that each one came back as the same machine.

A cycle test is a test run (kind ``cycle``) of a plan composed here:

    Baseline        snapshot of hardware, software and kernel errors
    Cycle 1 … N     restart, wait for the unit, snapshot, compare with the
                    baseline

so it has the matrix, the stop button, job history, audit and reports of
every other test run. What a difference is — a DIMM, disk, GPU or network
port that did not come back, a link at another speed, a changed kernel, a new
failed service, a new kernel error — is defined in snapshot.py.
"""
import statistics

import db
import snapshot
import testplans

MAX_CYCLES = 200
DEFAULT_CYCLES = 10
DEFAULT_TIMEOUT_MIN = 15
METHODS = {
    'reboot': {
        'title': 'Warm reboot',
        'about': 'The operating system restarts the unit (systemctl reboot).',
        'run': 'systemctl reboot',
    },
    'power': {
        'title': 'Power cycle',
        'about': 'The unit\'s own BMC switches it off and on again (ipmitool chassis '
                 'power cycle, run on the unit after a sync). Needs ipmitool and a '
                 'BMC on every unit.',
        'run': 'ipmitool chassis power cycle',
    },
}


class CycleTestError(ValueError):
    """A cycle test that cannot be composed; the message is for the operator."""


def _whole(value, field, low, high):
    try:
        if isinstance(value, bool):
            raise ValueError
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise CycleTestError(f'{field} must be a whole number')
    if not low <= number <= high:
        raise CycleTestError(f'{field} must be between {low} and {high}')
    return number


def build_plan(cycles=DEFAULT_CYCLES, method='reboot', compare=None,
               on_difference='hold', timeout_min=DEFAULT_TIMEOUT_MIN):
    """The plan of a cycle test, validated like a plan file.

    on_difference: 'hold' stops cycling a unit after its first failed cycle,
    so it stays in the state that differs; 'continue' keeps cycling it."""
    cycles = _whole(cycles, 'the number of cycles', 1, MAX_CYCLES)
    timeout_min = _whole(timeout_min, 'the time limit per cycle (minutes)', 2, 120)
    if method not in METHODS:
        raise CycleTestError('unknown restart method')
    if on_difference not in ('hold', 'continue'):
        raise CycleTestError('"when a unit differs" must be hold or continue')
    parts = [p for p in snapshot.PARTS if p in (compare or snapshot.PARTS)]
    if not parts or (compare and set(compare) - set(snapshot.PARTS)):
        raise CycleTestError('choose what to compare: hardware, software, kernel_log')
    how = METHODS[method]
    doc = {
        'name': f'Cycle test: {cycles} × {how["title"].lower()}',
        'description': f'{cycles} restart(s) of every unit; after each one the unit is '
                       f'compared with its snapshot from before the first restart.',
        'on_fail': on_difference,
        'steps': [{'name': 'Baseline', 'kind': 'snapshot', 'compare': parts,
                   'timeout': '5m'}]
                 + [{'name': f'Cycle {i}', 'kind': 'reboot', 'run': how['run'],
                     'compare': parts, 'timeout': f'{timeout_min}m'}
                    for i in range(1, cycles + 1)],
    }
    return testplans.validate(doc, '', max_steps=MAX_CYCLES + 1)


def latest_by_unit():
    """Each unit's most recent cycle test: how many cycles it passed, how long
    it took to come back, and the first thing that differed."""
    rows = db.query(
        'SELECT t.node_id, t.node_name, t.run_id, t.step_idx, t.status, t.detail, '
        'r.created_at, r.status AS run_status '
        'FROM test_results t JOIN test_runs r ON r.id = t.run_id '
        "WHERE r.kind = 'cycle' AND t.run_id = (SELECT MAX(t2.run_id) FROM test_results t2 "
        "JOIN test_runs r2 ON r2.id = t2.run_id WHERE r2.kind = 'cycle' "
        'AND t2.node_id = t.node_id) ORDER BY t.node_name, t.step_idx')
    units = {}
    for r in rows:
        u = units.setdefault(r['node_id'], {
            'node_id': r['node_id'], 'name': r['node_name'], 'run_id': r['run_id'],
            'at': r['created_at'], 'run_status': r['run_status'], 'cycles': 0,
            'passed': 0, 'failed': 0, 'open': 0, 'not_run': 0, 'na': 0,
            'failure': None, 'boot': None})
        if r['status'] == 'fail' and u['failure'] is None:
            u['failure'] = {'step': r['step_idx'], 'reason': r['detail']}
        if r['step_idx'] == 0:      # the baseline, not a cycle
            continue
        u['cycles'] += 1
        key = {'pass': 'passed', 'fail': 'failed', 'na': 'na', 'skipped': 'not_run'}
        u[key.get(r['status'], 'open')] += 1
    if units:
        marks = ','.join('?' for _ in units)
        boots = {}
        for m in db.query(
                "SELECT m.node_id, m.run_id, m.value FROM test_metrics m "
                f"WHERE m.name = 'boot_seconds' AND m.node_id IN ({marks})",
                tuple(units)):
            if m['run_id'] == units[m['node_id']]['run_id']:
                boots.setdefault(m['node_id'], []).append(m['value'])
        for nid, values in boots.items():
            units[nid]['boot'] = {'min': min(values), 'median': statistics.median(values),
                                  'max': max(values)}
    for u in units.values():
        if u['failure']:
            u['verdict'] = 'failed'
        elif u['open']:
            u['verdict'] = 'running'
        elif u['cycles'] and u['na'] == u['cycles']:
            u['verdict'] = 'na'         # the CCP host: never restarted
        else:
            u['verdict'] = 'incomplete' if u['not_run'] else 'passed'
    return sorted(units.values(), key=lambda u: u['name'])
