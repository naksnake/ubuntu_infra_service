"""Reports: what the lab knows about its units, put together for reading,
printing and exporting. Nothing here measures or changes anything — every
figure comes from what discovery, the hardware scan, monitoring and the test
runs already stored.

  fleet()            one row per unit: identity, hardware, health, the verdict
                     of its last test run and of its last benchmark
  hardware_groups()  units of the same role side by side, by hardware
                     configuration, with the odd ones out named
  unit_report()      everything about one unit
  run_report()       one test run, unit by unit
  *_csv / *_rows     the same data as flat tables for a spreadsheet
"""
import csv
import io
import json

import benchmark
import db
import monitor
import testrun

_FORMULA_START = ('=', '+', '-', '@', '\t', '\r')


def to_csv(header, rows):
    """CSV text. A cell that a spreadsheet would run as a formula is quoted
    with a leading apostrophe: step output and reasons come from the units."""
    def cell(v):
        if v is None:
            return ''
        if isinstance(v, float):
            return f'{v:.6g}'
        s = str(v)
        return "'" + s if s.startswith(_FORMULA_START) else s
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator='\r\n')
    w.writerow(header)
    for row in rows:
        w.writerow([cell(v) for v in row])
    return buf.getvalue()


# ── verdicts ─────────────────────────────────────────────────────────────────

def unit_verdict(fails, open_, skipped):
    """One unit's result in one run, from its step counts."""
    if fails:
        return 'failed'
    if open_:
        return 'running'
    return 'incomplete' if skipped else 'passed'


def _unit_runs(node_ids=None, limit_per_unit=None):
    """Per unit, its runs newest first: [{run_id, plan_name, kind, at,
    finished_at, verdict, steps, fails}]."""
    where, args = '', ()
    if node_ids is not None:
        if not node_ids:
            return {}
        where = 'WHERE t.node_id IN (%s) ' % ','.join('?' for _ in node_ids)
        args = tuple(node_ids)
    rows = db.query(
        'SELECT t.node_id, t.run_id, r.plan_name, r.kind, r.created_at, r.finished_at, '
        "SUM(t.status = 'fail') AS fails, SUM(t.status IN ('waiting','running')) AS open, "
        "SUM(t.status = 'skipped') AS skipped, COUNT(*) AS steps "
        'FROM test_results t JOIN test_runs r ON r.id = t.run_id ' + where +
        'GROUP BY t.run_id, t.node_id ORDER BY t.run_id DESC', args)
    out = {}
    for r in rows:
        runs = out.setdefault(r['node_id'], [])
        if limit_per_unit and len(runs) >= limit_per_unit:
            continue
        runs.append({'run_id': r['run_id'], 'plan_name': r['plan_name'], 'kind': r['kind'],
                     'at': r['created_at'], 'finished_at': r['finished_at'],
                     'verdict': unit_verdict(r['fails'], r['open'], r['skipped']),
                     'steps': r['steps'], 'fails': r['fails']})
    return out


def first_failure(run_id, node_id):
    """(step name, reason) of the first step the unit failed in a run."""
    row = db.query("SELECT step_idx, detail FROM test_results WHERE run_id=? AND "
                   "node_id=? AND status='fail' ORDER BY step_idx LIMIT 1",
                   (run_id, node_id), one=True)
    if not row:
        return None
    plan = db.query('SELECT plan_json FROM test_runs WHERE id=?', (run_id,), one=True)
    steps = json.loads(plan['plan_json'])['steps'] if plan else []
    name = steps[row['step_idx']]['name'] if row['step_idx'] < len(steps) else ''
    return {'step': row['step_idx'] + 1, 'name': name, 'reason': row['detail']}


# ── the fleet ────────────────────────────────────────────────────────────────

def fleet():
    """Every unit in the inventory with what is known about it, and counts of
    the managed units by the verdict of their last test-plan run."""
    nodes = db.query(
        'SELECT n.*, h.cpu_model, h.cpu_sockets, h.cpu_cores, h.mem_mb, h.disks, h.nics, '
        'h.gpu_count, h.gpu_model, h.os_name, h.kernel, h.infiniband, '
        'h.updated_at AS scanned_at '
        'FROM nodes n LEFT JOIN hardware h ON h.node_id = n.id ORDER BY n.name')
    health = {n['id']: n for n in monitor.overview()['nodes']}
    runs = _unit_runs()
    units = []
    counts = {'passed': 0, 'failed': 0, 'incomplete': 0, 'untested': 0, 'managed': 0}
    for n in nodes:
        mine = runs.get(n['id'], [])
        # a run still in progress says nothing yet: report the last finished one
        # a cycle test verifies a unit like a plan does; benchmarks stand apart
        last = {slot: next((r for r in mine if r['kind'] in kinds and r['verdict'] != 'running'), None)
                for slot, kinds in (('plan', ('plan', 'cycle')), ('benchmark', ('benchmark',)))}
        for r in last.values():
            if r and r['verdict'] == 'failed' and 'failure' not in r:
                r['failure'] = first_failure(r['run_id'], n['id'])
        h = health.get(n['id'])
        managed = n['state'] == 'managed' or n['conn'] == 'local'
        if managed:
            counts['managed'] += 1
            v = last['plan']['verdict'] if last['plan'] else 'untested'
            counts[v if v in counts else 'incomplete'] += 1
        units.append({
            'id': n['id'], 'name': n['name'], 'address': n['address'], 'mac': n['mac'],
            'state': n['state'], 'managed': managed, 'groups': n['groups'],
            'rack': n['rack'], 'sled': n['sled'], 'role': n['role'],
            'onboarded_at': n['onboarded_at'],
            'scanned': n['scanned_at'] is not None,
            'hw_class': testrun.hw_class(n) if n['scanned_at'] is not None else '',
            'cpu_model': n['cpu_model'] or '', 'cpu_cores': n['cpu_cores'],
            'mem_mb': n['mem_mb'], 'gpu_count': n['gpu_count'] or 0,
            'gpu_model': n['gpu_model'] or '', 'os_name': n['os_name'] or '',
            'kernel': n['kernel'] or '', 'disks': n['disks'] or '', 'nics': n['nics'] or '',
            'infiniband': n['infiniband'] or '',
            'health': h['status'] if h else '', 'issues': h['issues'] if h else [],
            'last_test': last['plan'], 'last_benchmark': last['benchmark'],
        })
    return {'units': units, 'counts': counts}


INVENTORY_HEADER = ['name', 'address', 'mac', 'state', 'groups', 'rack', 'sled', 'role',
                    'cpu_model', 'cpus', 'memory_gb', 'gpus', 'gpu_model', 'os', 'kernel',
                    'disks', 'nics', 'infiniband', 'health', 'health_issues',
                    'last_test_run', 'last_test_plan', 'last_test_verdict',
                    'last_benchmark_run', 'last_benchmark_verdict']


def inventory_rows(units):
    for u in units:
        t, b = u['last_test'], u['last_benchmark']
        yield [u['name'], u['address'], u['mac'], u['state'], u['groups'],
               u['rack'], u['sled'], u['role'], u['cpu_model'], u['cpu_cores'],
               round(u['mem_mb'] / 1024) if u['mem_mb'] else None,
               u['gpu_count'] if u['scanned'] else None, u['gpu_model'],
               u['os_name'], u['kernel'], u['disks'], u['nics'], u['infiniband'],
               u['health'], '; '.join(u['issues']),
               t['run_id'] if t else None, t['plan_name'] if t else None,
               t['verdict'] if t else None,
               b['run_id'] if b else None, b['verdict'] if b else None]


# ── hardware consistency ─────────────────────────────────────────────────────

def _differences(u, ref):
    """In words: how unit u's hardware differs from the reference unit's."""
    out = []
    if u['cpu_model'] != ref['cpu_model']:
        out.append(f'CPU {u["cpu_model"] or "unknown"} (others: {ref["cpu_model"] or "unknown"})')
    if u['cpu_cores'] != ref['cpu_cores']:
        out.append(f'{u["cpu_cores"] or "?"} CPUs (others: {ref["cpu_cores"] or "?"})')
    mine, theirs = testrun.mem_gb(u['mem_mb']), testrun.mem_gb(ref['mem_mb'])
    if mine != theirs:
        out.append(f'{mine} GB memory (others: {theirs} GB)')
    if u['gpu_count'] != ref['gpu_count']:
        out.append(f'{u["gpu_count"]} GPU{"" if u["gpu_count"] == 1 else "s"} '
                   f'(others: {ref["gpu_count"]})')
    elif u['gpu_model'] != ref['gpu_model']:
        out.append(f'GPU {u["gpu_model"] or "unknown"} (others: {ref["gpu_model"] or "unknown"})')
    return out


def hardware_groups(units):
    """Units of one role should be the same machine. Per role: the hardware
    configurations found, largest first, and the units that are the odd ones
    out — a configuration held by a quarter of the largest one's units or
    fewer — with what is different about them. Unscanned units are listed
    so the gap is visible."""
    roles = {}
    for u in units:
        if not (u['managed'] or u['scanned']):
            continue
        roles.setdefault(u['role'] or '', []).append(u)
    out = []
    for role in sorted(roles, key=lambda r: (r == '', r)):
        members = roles[role]
        classes = {}
        for u in members:
            if u['scanned']:
                classes.setdefault(u['hw_class'], []).append(u)
        ordered = sorted(classes.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        configs, odd = [], 0
        for i, (cls, us) in enumerate(ordered):
            biggest = ordered[0][1]
            is_odd = i > 0 and len(us) <= max(1, len(biggest) // 4)
            if is_odd:
                odd += len(us)
            configs.append({
                'hw_class': cls, 'units': [{'id': u['id'], 'name': u['name']} for u in us],
                'odd': is_odd, 'common': len(biggest),
                'differences': _differences(us[0], biggest[0]) if is_odd else []})
        out.append({'role': role, 'total': len(members), 'configs': configs, 'odd': odd,
                    'unscanned': [{'id': u['id'], 'name': u['name']}
                                  for u in members if not u['scanned']]})
    return out


# ── one unit ─────────────────────────────────────────────────────────────────

def unit_report(node_id):
    data = fleet()
    unit = next((u for u in data['units'] if u['id'] == node_id), None)
    if not unit:
        return None
    runs = _unit_runs([node_id], limit_per_unit=25).get(node_id, [])
    for r in runs:
        if r['verdict'] == 'failed':
            r['failure'] = first_failure(r['run_id'], node_id)
    bench = next((b for b in benchmark.latest_by_unit() if b['node_id'] == node_id), None)
    detail = monitor.node_detail(node_id, hours=1)
    # the headline readings (CPU, memory, fullest disk, uptime) as monitoring
    # shows them
    now = next((n for n in monitor.overview()['nodes'] if n['id'] == node_id), {})
    return {'unit': unit, 'runs': runs, 'benchmark': bench,
            'health': detail['health'], 'metrics': now}


# ── one run ──────────────────────────────────────────────────────────────────

def run_report(run):
    """A test run for reading top to bottom: verdict per unit with the reason
    for every failure, then the matrix and the measurements."""
    s = testrun.summary(run)
    full = db.query('SELECT node_id, step_idx, status, detail, exit_code, started_at, '
                    'finished_at FROM test_results WHERE run_id=?', (run['id'],))
    by_unit = {}
    for r in full:
        by_unit.setdefault(r['node_id'], []).append(r)
    units = []
    for u in s['units']:
        rows = by_unit.get(u['node_id'], [])
        fails = [r for r in sorted(rows, key=lambda r: r['step_idx']) if r['status'] == 'fail']
        units.append({
            'node_id': u['node_id'], 'name': u['name'], 'cells': u['cells'],
            'verdict': unit_verdict(len(fails),
                                    sum(r['status'] in ('waiting', 'running') for r in rows),
                                    sum(r['status'] == 'skipped' for r in rows)),
            'failures': [{'step': r['step_idx'] + 1,
                          'name': s['steps'][r['step_idx']]['name'],
                          'reason': r['detail']} for r in fails]})
    counts = {v: sum(u['verdict'] == v for u in units)
              for v in ('passed', 'failed', 'incomplete', 'running')}
    # measurements regrouped for a table: hardware class → unit → metric
    groups = {}
    for i, m in enumerate(s['measurements']):
        for v in m['values']:
            g = groups.setdefault(v['hw_class'], {})
            g.setdefault(v['node_name'], {})[i] = v
    return {'run': s['run'], 'steps': s['steps'], 'on_fail': s['on_fail'], 'units': units,
            'counts': counts, 'measurements': s['measurements'],
            'measure_groups': [{'hw_class': cls, 'units': sorted(us.items())}
                               for cls, us in sorted(groups.items())]}


RESULTS_HEADER = ['run', 'plan', 'unit', 'step', 'step_name', 'status', 'exit_code',
                  'reason', 'started_at', 'finished_at', 'seconds']


def results_rows(run):
    plan = json.loads(run['plan_json'])
    for r in db.query('SELECT * FROM test_results WHERE run_id=? '
                      'ORDER BY node_name, step_idx', (run['id'],)):
        took = (r['finished_at'] - r['started_at']
                if r['finished_at'] and r['started_at'] else None)
        name = plan['steps'][r['step_idx']]['name'] if r['step_idx'] < len(plan['steps']) else ''
        yield [run['id'], run['plan_name'], r['node_name'], r['step_idx'] + 1, name,
               r['status'], r['exit_code'], r['detail'], r['started_at'],
               r['finished_at'], took]


METRICS_HEADER = ['run', 'unit', 'hardware', 'step', 'step_name', 'metric', 'value',
                  'unit_of_measure', 'median_of_other_units', 'percent_worse', 'broke_limit']


def metrics_rows(run):
    plan = json.loads(run['plan_json'])
    for m in testrun.measurements(run['id'], plan):
        for v in m['values']:
            yield [run['id'], v['node_name'], v['hw_class'], m['step'] + 1, m['step_name'],
                   m['name'], v['value'], m['unit'], v['ref'],
                   round(v['worse_pct'], 1) if v['worse_pct'] is not None else None,
                   'yes' if v['flagged'] else 'no']
