"""Test-run engine: drives a test plan against the units under test.

One run is one job (kind ``testrun``), so it inherits job history, the log,
audit and the Jobs UI. The engine walks the plan's steps in order and, for each
step, reaches every unit through the engines CCP already has:

  shell step    one SSH session per unit, in parallel, with the CCP key
                (``conn='local'`` units run through /bin/sh). The command sees
                CCP_UNIT, CCP_ADDR, CCP_PEERS and CCP_PEER_NAMES, so a step can
                test unit against unit (rack level), not only loopback.
  ansible step  one ansible-playbook run with an inventory of the units still
                in the run; the play recap gives each unit its own verdict.

Every (unit, step) pair gets its own row in test_results: status, exit code,
the reason and the tail of the output. The plan is snapshotted into the run, so
a result always says exactly what was executed even if the file changes later.
"""
import json
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import db
import executor

OUTPUT_KEEP = 8000          # characters of output stored per result (tail)
MAX_PARALLEL = 32           # units driven at once in a shell step
_RECAP = re.compile(r'^(\S+)\s*:\s*ok=(\d+)\s+changed=(\d+)\s+'
                    r'unreachable=(\d+)\s+failed=(\d+)', re.MULTILINE)


# ── run bookkeeping ──────────────────────────────────────────────────────────

def busy_units(node_ids):
    """Names of the given nodes that are part of a run still in progress. A
    unit is driven by one test run at a time."""
    if not node_ids:
        return []
    marks = ','.join('?' for _ in node_ids)
    rows = db.query(
        'SELECT DISTINCT r.node_name FROM test_results r '
        'JOIN test_runs t ON t.id = r.run_id '
        f"WHERE t.status = 'running' AND r.node_id IN ({marks}) "
        'ORDER BY r.node_name', tuple(node_ids))
    return [r['node_name'] for r in rows]


def create(plan, source, relpath, nodes, created_by):
    """Record a run and one waiting result per (unit, step). Returns run id."""
    now = int(time.time())
    run_id = db.execute(
        'INSERT INTO test_runs (plan_name, plan_source, plan_path, plan_json, '
        'status, created_by, created_at) VALUES (?,?,?,?,?,?,?)',
        (plan['name'], source, relpath, json.dumps(plan), 'running',
         created_by, now))
    conn = db.get_db()
    conn.executemany(
        'INSERT INTO test_results (run_id, node_id, node_name, step_idx) '
        'VALUES (?,?,?,?)',
        [(run_id, n['id'], n['name'], i)
         for n in nodes for i in range(len(plan['steps']))])
    conn.commit()
    return run_id


def _save(run_id, node_id, idx, status, detail='', exit_code=None, output='',
          started=None, finished=None):
    db.execute(
        'UPDATE test_results SET status=?, detail=?, exit_code=?, output=?, '
        'started_at=COALESCE(?, started_at), finished_at=? '
        'WHERE run_id=? AND node_id=? AND step_idx=?',
        (status, detail[:500], exit_code, output[-OUTPUT_KEEP:], started,
         finished, run_id, node_id, idx))


def _skip_rest(run_id, reason, node_id=None):
    """Close every result that never ran (optionally for one unit only)."""
    sql = ("UPDATE test_results SET status='skipped', detail=?, finished_at=? "
           "WHERE run_id=? AND status IN ('waiting','running')")
    args = [reason[:500], int(time.time()), run_id]
    if node_id is not None:
        sql += ' AND node_id=?'
        args.append(node_id)
    db.execute(sql, tuple(args))


def request_stop(run_id):
    db.execute("UPDATE test_runs SET stop_requested=1 "
               "WHERE id=? AND status='running'", (run_id,))


def _stop_requested(run_id):
    row = db.query('SELECT stop_requested FROM test_runs WHERE id=?',
                   (run_id,), one=True)
    return bool(row and row['stop_requested'])


# ── reaching one unit ────────────────────────────────────────────────────────

def _script(step, node, peers):
    env = {'CCP_UNIT': node['name'], 'CCP_ADDR': node['address'],
           'CCP_PEERS': ' '.join(p['address'] for p in peers),
           'CCP_PEER_NAMES': ' '.join(p['name'] for p in peers)}
    exports = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
    return f'export {exports}\n{step["run"]}'


def _exec_shell(step, node, peers):
    """Run a shell step on one unit. Returns (rc, output); rc -1 = timed out
    or could not start."""
    script = _script(step, node, peers)
    timeout = step['timeout']
    if node['conn'] == 'local':
        cmd = ['/bin/sh', '-c', script]
    else:
        # always hand the script to /bin/sh so it behaves the same whatever
        # login shell the onboarding user has; sudo -n for non-root users
        remote = '/bin/sh -c ' + shlex.quote(script)
        if step.get('sudo') and node['ssh_user'] != 'root':
            remote = 'sudo -n ' + remote
        cmd = (['ssh'] + list(executor.SSH_COMMON)
               # a long test produces no output for hours; keep the session up
               + ['-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6',
                  '-i', executor.SSH_KEY, '-p', str(node['ssh_port']),
                  f'{node["ssh_user"]}@{node["address"]}', remote])
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           errors='replace')
        return p.returncode, (p.stdout or '') + (p.stderr or '')
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ''
        if isinstance(partial, bytes):
            partial = partial.decode('utf-8', 'replace')
        return -1, partial + f'\n[ccp] timed out after {timeout}s\n'
    except OSError as exc:
        return -1, f'[ccp] could not start the command: {exc}\n'


def shell_verdict(step, rc, out):
    """(passed, reason) for one unit's shell step."""
    rule = step['pass']
    if rc == -1:
        return False, f'timed out after {step["timeout"]}s'
    if rc != rule['exit_code']:
        if rc == 255:
            return False, 'exit code 255 (SSH could not reach or log in to the unit)'
        return False, f'exit code {rc}, expected {rule["exit_code"]}'
    if rule['output_match'] and not re.search(rule['output_match'], out, re.MULTILINE):
        return False, f'output did not match /{rule["output_match"]}/'
    if rule['output_not_match'] and re.search(rule['output_not_match'], out, re.MULTILINE):
        return False, f'output matched /{rule["output_not_match"]}/, which must not appear'
    return True, f'exit code {rc}'


def _step_shell(step, targets, log):
    """Run the step on all targets in parallel. Yields (node, passed, reason,
    rc, output) as each unit finishes, writing one framed block per unit."""
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(targets))) as pool:
        futures = {pool.submit(_exec_shell, step, n,
                               [p for p in targets if p['id'] != n['id']]): n
                   for n in targets}
        for fut in as_completed(futures):
            node = futures[fut]
            try:
                rc, out = fut.result()
            except Exception as exc:        # never lose a unit's verdict
                rc, out = -1, f'[ccp] step crashed: {exc}\n'
            passed, reason = shell_verdict(step, rc, out)
            where = 'local' if node['conn'] == 'local' else \
                f'ssh {node["ssh_user"]}@:{node["ssh_port"]}'
            log.write(f'===== {node["name"]} ({node["address"]}, {where}) | '
                      f'STATUS: {"SUCCESS" if passed else "FAILED"} =====\n'
                      f'{out.rstrip(chr(10))}\n[{node["name"]} exit {rc}] {reason}\n\n')
            yield node, passed, reason, rc, out


class _Tee:
    """File-like that writes through to the job log and keeps the text."""

    def __init__(self, log):
        self.log = log
        self.parts = []

    def write(self, text):
        self.log.write(text)
        self.parts.append(text)

    def text(self):
        return ''.join(self.parts)


def recap_verdicts(text, names):
    """Per-unit (passed, reason, recap line) from ansible's PLAY RECAP."""
    tail = text[text.rfind('PLAY RECAP'):] if 'PLAY RECAP' in text else ''
    seen = {m.group(1): m for m in _RECAP.finditer(tail)}
    out = {}
    for name in names:
        m = seen.get(name)
        if not m:
            out[name] = (False, 'the playbook produced no result for this unit', '')
            continue
        unreachable, failed = int(m.group(4)), int(m.group(5))
        line = m.group(0).strip()
        if unreachable:
            out[name] = (False, 'the unit was unreachable', line)
        elif failed:
            out[name] = (False, f'{failed} task(s) failed', line)
        else:
            out[name] = (True, f'ok={m.group(2)} changed={m.group(3)}', line)
    return out


def _step_ansible(job_id, step, targets, log):
    tee = _Tee(log)
    rc = executor._run_ansible(job_id, {
        'node_ids': [n['id'] for n in targets],
        'playbook_path': step['playbook_path'],
        'extra_vars': step.get('extra_vars', ''),
        'timeout': step['timeout'],
    }, tee)
    verdicts = recap_verdicts(tee.text(), [n['name'] for n in targets])
    for node in targets:
        passed, reason, line = verdicts[node['name']]
        if rc == 124:
            passed, reason = False, f'timed out after {step["timeout"]}s'
        elif rc != 0 and passed and not line:
            passed, reason = False, f'ansible-playbook exit {rc}'
        yield node, passed, reason, rc, line or f'ansible-playbook exit {rc}'


# ── the run ──────────────────────────────────────────────────────────────────

def execute(job_id, spec, log):
    """Job entry point (executor kind 'testrun'). Returns 0 when every unit
    passed every step."""
    run_id = spec.get('run_id')
    run = db.query('SELECT * FROM test_runs WHERE id=?', (run_id,), one=True)
    if not run:
        log.write(f'[ccp] test run {run_id} not found\n')
        return 2
    db.execute('UPDATE test_runs SET job_id=? WHERE id=?', (job_id, run_id))
    try:
        status = _execute(job_id, run, log)
    except Exception as exc:
        _skip_rest(run_id, f'run crashed: {exc}')
        status = 'failed'
        log.write(f'\n[ccp] test run crashed: {exc}\n')
    db.execute('UPDATE test_runs SET status=?, finished_at=? WHERE id=?',
               (status, int(time.time()), run_id))
    log.write(f'\n[ccp] test run {run_id}: {status.upper()}\n')
    return 0 if status == 'passed' else 1


def _execute(job_id, run, log):
    run_id = run['id']
    plan = json.loads(run['plan_json'])
    steps = plan['steps']
    wanted = [r['node_id'] for r in db.query(
        'SELECT DISTINCT node_id FROM test_results WHERE run_id=?', (run_id,))]
    # re-resolve at execution time: only managed units, safe fields only
    nodes = executor._resolve_nodes(wanted, log)
    for missing in set(wanted) - {n['id'] for n in nodes}:
        _skip_rest(run_id, 'unit is not managed or no longer in the inventory',
                   node_id=missing)
    active = {n['id'] for n in nodes}
    log.write(f'[ccp] test run {run_id}: "{plan["name"]}" on '
              f'{len(nodes)} unit(s), {len(steps)} step(s)\n\n')

    for idx, step in enumerate(steps):
        targets = [n for n in nodes if n['id'] in active]
        if not targets:
            break
        if _stop_requested(run_id):
            _skip_rest(run_id, 'run stopped by an operator')
            log.write('[ccp] stop requested, remaining steps skipped\n')
            return 'stopped'
        log.write(f'##STAGE## {idx + 1}/{len(steps)} {step["name"]}\n')
        started = int(time.time())
        for n in targets:
            _save(run_id, n['id'], idx, 'running', started=started)
        runner = (_step_shell(step, targets, log) if step['kind'] == 'shell'
                  else _step_ansible(job_id, step, targets, log))
        all_ok = True
        for node, passed, reason, rc, out in runner:
            _save(run_id, node['id'], idx, 'pass' if passed else 'fail', reason,
                  exit_code=rc, output=out, finished=int(time.time()))
            if not passed:
                all_ok = False
                if plan['on_fail'] == 'hold':
                    active.discard(node['id'])
                    _skip_rest(run_id, f'held: failed step {idx + 1} ({step["name"]})',
                               node_id=node['id'])
        log.write(f'##STAGE-END## {idx + 1}/{len(steps)} '
                  f'{"PASSED" if all_ok else "FAILED"}\n')

    _skip_rest(run_id, 'not run')
    bad = db.query("SELECT COUNT(*) AS c FROM test_results "
                   "WHERE run_id=? AND status != 'pass'", (run_id,), one=True)['c']
    return 'failed' if bad or not nodes else 'passed'


# ── reading a run ────────────────────────────────────────────────────────────

def summary(run):
    """Matrix view of one run: steps across, units down, one cell each."""
    plan = json.loads(run['plan_json'])
    rows = db.query('SELECT * FROM test_results WHERE run_id=? '
                    'ORDER BY node_name, step_idx', (run['id'],))
    units = {}
    for r in rows:
        u = units.setdefault(r['node_id'], {'node_id': r['node_id'],
                                            'name': r['node_name'], 'cells': []})
        u['cells'].append({'status': r['status'], 'detail': r['detail'],
                           'exit_code': r['exit_code'],
                           'started_at': r['started_at'],
                           'finished_at': r['finished_at']})
    return {
        'run': {k: run[k] for k in ('id', 'job_id', 'plan_name', 'plan_path',
                                    'status', 'stop_requested', 'created_by',
                                    'created_at', 'finished_at')},
        'on_fail': plan['on_fail'],
        'steps': [{'name': s['name'], 'kind': s['kind'], 'expect': s['expect'],
                   'timeout': s['timeout']} for s in plan['steps']],
        'units': list(units.values()),
    }


def unit_counts(run_id):
    """{'units', 'passed', 'failed'} for the run list."""
    rows = db.query(
        "SELECT node_id, SUM(status != 'pass') AS bad, "
        "SUM(status IN ('waiting','running')) AS open "
        'FROM test_results WHERE run_id=? GROUP BY node_id', (run_id,))
    return {'units': len(rows),
            'passed': sum(1 for r in rows if not r['bad']),
            'failed': sum(1 for r in rows if r['bad'] and not r['open'])}
