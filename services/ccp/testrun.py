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
  snapshot step records each unit's hardware, software and kernel errors
                (snapshot.py). A unit's first snapshot in the run is its
                baseline; a later one fails the unit when it differs.
  reboot step   restarts each unit, waits until it is back with a new boot id
                and compares it with its baseline. A ``conn='local'`` unit is
                the CCP host itself and is never restarted.

Every (unit, step) pair gets its own row in test_results: status, exit code,
the reason and the tail of the output. The plan is snapshotted into the run, so
a result always says exactly what was executed even if the file changes later.

Measurements: a shell step reports a number by printing a line

    CCP_METRIC <name> <value> [unit]

Each one is stored in test_metrics. A step's pass rule may put limits on a
metric (min / max), and a `spread`: once every unit has finished the step, a
unit whose value is that many percent worse than the median of the *other*
units with the same hardware fails — the check that finds the one slow unit in
a rack of identical machines. A step that ends with exit code 77 does not apply
to that unit (status `na`): it neither passes nor fails it.
"""
import json
import os
import re
import shlex
import signal
import statistics
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import db
import executor
import snapshot
from testplans import NA_EXIT_CODE, fmt_duration

OUTPUT_KEEP = 8000          # characters of output stored per result (tail)
MAX_PARALLEL = 64           # units driven at once in a shell step
OUTPUT_READ = 4 * 1024 * 1024   # bytes of a step's output read back (tail)
KILL_GRACE = 10             # seconds between TERM and KILL when a step times out
TIMED_OUT, NOT_STARTED = -1, -2     # _exec_shell results that are not exit codes
MAX_METRICS = 50            # per unit and step
_METRIC = re.compile(r'^CCP_METRIC[ \t]+([a-z][a-z0-9_]{0,39})[ \t]+'
                     r'([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)'
                     r'(?:[ \t]+(\S[^\n]{0,23}?))?[ \t]*$', re.MULTILINE)
OK_STATUSES = ('pass', 'na')    # results that do not count against a unit
REBOOT_POLL = float(os.environ.get('CCP_REBOOT_POLL', '5'))     # seconds between looks
# how long a unit may keep answering with its old boot id after the restart
# command before the step says "it did not go down"
REBOOT_DOWN_GRACE = int(os.environ.get('CCP_REBOOT_DOWN_GRACE', '180'))
SNAPSHOT_LIMIT = 300        # seconds for one snapshot around a restart
_BOOT_ID = re.compile(r'^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$', re.MULTILINE)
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


def create(plan, source, relpath, nodes, created_by, kind='plan'):
    """Record a run and one waiting result per (unit, step). Returns run id.
    kind: 'plan' (a plan file) or 'benchmark' (the built-in suite)."""
    now = int(time.time())
    run_id = db.execute(
        'INSERT INTO test_runs (plan_name, plan_source, plan_path, plan_json, '
        'status, created_by, created_at, kind) VALUES (?,?,?,?,?,?,?,?)',
        (plan['name'], source, relpath, json.dumps(plan), 'running',
         created_by, now, kind))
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


def abort(run_id, reason):
    """Close a run whose job never started, so its units are not left busy."""
    _skip_rest(run_id, reason)
    db.execute("UPDATE test_runs SET status='failed', finished_at=? "
               "WHERE id=? AND status='running'", (int(time.time()), run_id))


def request_stop(run_id):
    db.execute("UPDATE test_runs SET stop_requested=1 "
               "WHERE id=? AND status='running'", (run_id,))


def _stop_requested(run_id):
    row = db.query('SELECT stop_requested FROM test_runs WHERE id=?',
                   (run_id,), one=True)
    return bool(row and row['stop_requested'])


# ── hardware classes and measurements ────────────────────────────────────────

def hw_class(hw):
    """A short label for "the same kind of machine": CPU model and count,
    memory size and GPUs. '' when the unit has no hardware scan."""
    if not hw or not (hw['cpu_cores'] or hw['mem_mb']):
        return ''
    parts = [' '.join((hw['cpu_model'] or 'CPU').split()),
             f'{hw["cpu_cores"] or "?"} CPUs',
             f'{mem_gb(hw["mem_mb"])} GB']
    if hw['gpu_count']:
        parts.append(f'{hw["gpu_count"]}× {hw["gpu_model"] or "GPU"}')
    return ' · '.join(parts)


def mem_gb(mem_mb):
    """Installed memory as the size a person would name. The OS reports a
    little less than the DIMM total (firmware and kernel reserve some) and
    twins differ by a few MB, so the reported figure is rounded up to the
    next size that DIMMs add up to: 503 GiB → 512, 251 → 256, 15.5 → 16."""
    gib = (mem_mb or 0) / 1024
    step = 1
    while step * 2 <= gib / 8:
        step *= 2
    return int(-(-gib // step) * step)


def hardware_of(node_ids):
    """{node_id: hardware row} for the units that have been scanned."""
    if not node_ids:
        return {}
    marks = ','.join('?' for _ in node_ids)
    return {r['node_id']: r for r in db.query(
        f'SELECT * FROM hardware WHERE node_id IN ({marks})', tuple(node_ids))}


def reference(values, classes, node_id):
    """What a unit's value is compared with: the median of the same metric on
    the *other* units of the same hardware class. values = {node_id: number}.
    Returns (median, how many others) or (None, 0)."""
    cls = classes.get(node_id) or ''
    others = [v for nid, v in values.items()
              if nid != node_id and cls and classes.get(nid) == cls]
    return (statistics.median(others), len(others)) if others else (None, 0)


def worse_by(value, ref, better):
    """How many percent `value` is worse than `ref` (negative = better)."""
    if ref is None or not ref:
        return None
    gap = (ref - value) if better == 'higher' else (value - ref)
    return 100.0 * gap / abs(ref)


def spread_check(rules, metrics, classes, judged):
    """Apply the spread rules of one step once every unit has reported.

    metrics = {node_id: {name: (value, unit)}} for every unit that ran the
    step; judged = ids of the units that passed so far (only those can still
    fail). Returns ({node_id: reason}, {node_id: note}) — a note says that a
    spread rule could not be checked for that unit, and why."""
    failures, notes = {}, {}
    for name, rule in (rules or {}).items():
        if rule['spread'] is None:
            continue
        values = {nid: m[name][0] for nid, m in metrics.items() if name in m}
        for nid in judged:
            if nid in failures or nid not in values:
                continue
            if not classes.get(nid):
                notes.setdefault(nid, 'spread not checked: this unit has no hardware scan')
                continue
            ref, others = reference(values, classes, nid)
            worse = worse_by(values[nid], ref, rule['better'])
            if worse is None:
                notes.setdefault(nid, 'spread not checked: no other unit with '
                                      'the same hardware reported ' + name)
                continue
            if worse > rule['spread']:
                unit = metrics[nid][name][1]
                failures[nid] = (
                    f'{name} {_fmt(values[nid])}{" " + unit if unit else ""} is '
                    f'{worse:.0f}% {"below" if rule["better"] == "higher" else "above"} '
                    f'the median {_fmt(ref)} of the {others} other unit(s) with the '
                    f'same hardware (limit {rule["spread"]:g}%)')
    return failures, notes


def _save_metrics(run_id, node, idx, metrics):
    if not metrics:
        return
    conn = db.get_db()
    conn.executemany(
        'INSERT OR REPLACE INTO test_metrics (run_id, node_id, node_name, '
        'step_idx, name, value, unit, hw_class) VALUES (?,?,?,?,?,?,?,?)',
        [(run_id, node['id'], node['name'], idx, name, value, unit[:24],
          node.get('hw_class') or '') for name, (value, unit) in metrics.items()])
    conn.commit()


# ── reaching one unit ────────────────────────────────────────────────────────

def _script(step, node, peers):
    # peers arrive in ring order starting after this unit, so the first one
    # is "the next unit": pairing every unit with its next gives each unit
    # exactly one partner for a unit-to-unit test
    env = {'CCP_UNIT': node['name'], 'CCP_ADDR': node['address'],
           'CCP_PEERS': ' '.join(p['address'] for p in peers),
           'CCP_PEER_NAMES': ' '.join(p['name'] for p in peers),
           'CCP_NEXT': peers[0]['address'] if peers else '',
           'CCP_NEXT_NAME': peers[0]['name'] if peers else '',
           # what the hardware scan found, so a step can check the unit
           # against it (0 = not scanned)
           'CCP_GPUS': str(node.get('expected_gpus') or 0),
           'CCP_CPUS': str(node.get('expected_cpus') or 0),
           'CCP_MEM_MB': str(node.get('expected_mem_mb') or 0)}
    exports = ' '.join(f'{k}={shlex.quote(v)}' for k, v in env.items())
    return f'export {exports}\n{step["run"]}'


def _exec_shell(step, node, peers):
    """Run a shell step on one unit. Returns (rc, output); rc is the command's
    exit code, TIMED_OUT or NOT_STARTED.

    The time limit is enforced on the unit itself by coreutils ``timeout``,
    which signals the command's whole process group. Killing only the local
    ssh client would leave a timed-out test running on the unit, on top of
    which the next step would then be measured."""
    limit = step['timeout']
    guarded = ['timeout', '-k', str(KILL_GRACE), str(limit),
               '/bin/sh', '-c', _script(step, node, peers)]
    if node['conn'] == 'local':
        cmd = guarded
    else:
        # always hand the script to /bin/sh so it behaves the same whatever
        # login shell the onboarding user has; sudo -n for non-root users
        remote = ' '.join(shlex.quote(a) for a in guarded)
        if step.get('sudo') and node['ssh_user'] != 'root':
            remote = 'sudo -n ' + remote
        cmd = (['ssh'] + list(executor.SSH_COMMON)
               # a long test produces no output for hours; keep the session up
               + ['-o', 'ServerAliveInterval=30', '-o', 'ServerAliveCountMax=6',
                  '-i', executor.SSH_KEY, '-p', str(node['ssh_port']),
                  f'{node["ssh_user"]}@{node["address"]}', remote])
    started = time.monotonic()
    # output goes to a file, not a pipe: stdout and stderr stay in the order
    # they were written, what was printed before a timeout is kept, and a
    # chatty step cannot grow CCP's memory
    with tempfile.TemporaryFile() as buf:
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=buf,
                                    stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as exc:
            return NOT_STARTED, f'[ccp] could not start the command: {exc}\n'
        try:
            # backstop only: the unit-side timeout normally ends the step
            rc = proc.wait(timeout=limit + KILL_GRACE + 20)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
            rc = TIMED_OUT
        took = time.monotonic() - started
        size = buf.seek(0, os.SEEK_END)
        buf.seek(max(0, size - OUTPUT_READ))
        out = buf.read().decode('utf-8', 'replace')
        if size > OUTPUT_READ:
            out = (f'[ccp] output is {size} bytes; only the last '
                   f'{OUTPUT_READ // (1024 * 1024)} MB are kept\n' + out)
    # timeout(1) exits 124 after TERM and 137 after KILL; the same codes
    # before the limit come from the command itself
    if rc == TIMED_OUT or (rc in (124, 137) and took >= limit):
        return TIMED_OUT, out.rstrip('\n') + f'\n[ccp] timed out after {limit}s\n'
    return rc, out


def parse_metrics(out):
    """{name: (value, unit)} from the CCP_METRIC lines of a step's output; a
    name printed twice keeps its last value."""
    found = {}
    for m in _METRIC.finditer(out):
        if m.group(1) in found or len(found) < MAX_METRICS:
            found[m.group(1)] = (float(m.group(2)), (m.group(3) or '').strip())
    return found


def _fmt(value):
    return f'{value:.4g}' if abs(value) < 1000 else f'{value:,.0f}'


def shell_verdict(step, rc, out, metrics=None):
    """(passed, reason) for one unit's shell step. The spread rule needs every
    unit's value and is applied afterwards (see _apply_spread)."""
    rule = step['pass']
    if rc == TIMED_OUT:
        return False, f'timed out after {step["timeout"]}s'
    if rc == NOT_STARTED:
        return False, 'the command could not be started (see the saved output)'
    # the command's own last words say more than an exit code does
    said = [ln.strip() for ln in out.splitlines()
            if ln.strip() and not ln.startswith(('CCP_METRIC', '[ccp]'))]
    last = f': {said[-1][:200]}' if said else ''
    if rc == NA_EXIT_CODE and rule['exit_code'] != NA_EXIT_CODE:
        return None, 'does not apply to this unit' + last
    if rc != rule['exit_code']:
        if rc == 255:
            return False, ('exit code 255 (from SSH this means the unit could '
                           'not be reached or refused the login)' + last)
        return False, f'exit code {rc}, expected {rule["exit_code"]}' + last
    if rule['output_match'] and not re.search(rule['output_match'], out, re.MULTILINE):
        return False, f'output did not match /{rule["output_match"]}/'
    if rule['output_not_match'] and re.search(rule['output_not_match'], out, re.MULTILINE):
        return False, f'output matched /{rule["output_not_match"]}/, which must not appear'
    metrics = parse_metrics(out) if metrics is None else metrics
    for name, limit in (rule.get('metrics') or {}).items():
        if name not in metrics:
            if limit.get('optional'):
                continue
            return False, f'the command did not report {name}'
        value, unit = metrics[name]
        shown = f'{name} {_fmt(value)}{" " + unit if unit else ""}'
        if limit['min'] is not None and value < limit['min']:
            return False, f'{shown} is below the minimum {limit["min"]:g}'
        if limit['max'] is not None and value > limit['max']:
            return False, f'{shown} is above the maximum {limit["max"]:g}'
    return True, f'exit code {rc}'


def _step_shell(step, targets, log):
    """Run the step on all targets in parallel. Yields (node, status, reason,
    rc, output, metrics) as each unit finishes, writing one framed block per
    unit. status is pass | fail | na."""
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(targets))) as pool:
        futures = {pool.submit(_exec_shell, step, n,
                               targets[i + 1:] + targets[:i]): n
                   for i, n in enumerate(targets)}
        for fut in as_completed(futures):
            node = futures[fut]
            try:
                rc, out = fut.result()
            except Exception as exc:        # never lose a unit's verdict
                rc, out = NOT_STARTED, f'[ccp] step crashed: {exc}\n'
            metrics = parse_metrics(out)
            passed, reason = shell_verdict(step, rc, out, metrics)
            status = 'na' if passed is None else 'pass' if passed else 'fail'
            # the job console reads the frame: "not applicable" is not a
            # failure there, so it is shown as a clean exit
            shown = 0 if status == 'na' else {TIMED_OUT: 124, NOT_STARTED: 1}.get(rc, rc)
            _frame(log, node, status, out, reason, shown)
            yield node, status, reason, rc if rc >= 0 else None, out, metrics


def _frame(log, node, status, out, reason, shown):
    """One unit's block in the job log, in the format the job console reads."""
    where = 'local' if node['conn'] == 'local' else \
        f'ssh {node["ssh_user"]}@:{node["ssh_port"]}'
    log.write(f'===== {node["name"]} ({node["address"]}, {where}) | '
              f'STATUS: {"FAILED" if status == "fail" else "SUCCESS"} =====\n'
              f'{out.rstrip(chr(10))}\n[{node["name"]} exit {shown}] '
              f'{reason}\n\n')


# ── snapshots and restarts ───────────────────────────────────────────────────

def _run_on(node, script, limit, sudo=False):
    """(rc, output) of a script of CCP's own on one unit."""
    return _exec_shell({'run': script, 'timeout': limit, 'sudo': sudo}, node, [])


def _why(rc, out):
    """A failed command of CCP's own, in words."""
    if rc == TIMED_OUT:
        return 'it timed out'
    if rc == 255:
        return 'the unit could not be reached over SSH'
    said = [ln.strip() for ln in out.splitlines()
            if ln.strip() and not ln.startswith('[ccp]')]
    return f'exit code {rc}' + (f': {said[-1][:200]}' if said else '')


def take_snapshot(node, limit=SNAPSHOT_LIMIT):
    """(snapshot or None, rc, raw output) of one unit."""
    rc, out = _run_on(node, snapshot.SCRIPT, limit)
    return (snapshot.parse(out) if rc == 0 else None), rc, out


def _judge(base, snap, parts, lines):
    """Compare a unit with its baseline. Returns (status, reason); the
    snapshot and what differs are appended to `lines` (the saved output,
    whose tail is kept — so the differences come last)."""
    lines.append(snapshot.render(snap, parts).rstrip('\n'))
    diffs = snapshot.diff(base, snap, parts)
    note = ''
    if 'kernel_log' in parts and snap.get('dmesg.readable') != 'yes':
        note = ' · kernel log not readable on this unit (needs root or sudo), not compared'
        lines.append('[ccp] the kernel log cannot be read by the onboarding user '
                     '(no root, no password-less sudo): kernel errors were not compared')
    if not diffs:
        lines.append('[ccp] no difference from the baseline')
        return 'pass', 'same as the baseline' + note
    lines.append(f'[ccp] {len(diffs)} difference{"" if len(diffs) == 1 else "s"} '
                 f'from the baseline:')
    lines.extend(f'  - {d}' for d in diffs)
    more = f' (and {len(diffs) - 2} more)' if len(diffs) > 2 else ''
    return 'fail', '; '.join(diffs[:2]) + more + note


def _unit_snapshot(step, node, baselines):
    """A snapshot step on one unit → (status, reason, rc, output, metrics)."""
    snap, rc, out = take_snapshot(node, step['timeout'])
    if snap is None:
        return ('fail', f'no snapshot could be taken: {_why(rc, out)}',
                rc if rc >= 0 else None, out, {})
    lines = []
    if node['id'] not in baselines:
        baselines[node['id']] = snap
        lines.append(snapshot.render(snap).rstrip('\n'))
        lines.append('[ccp] this is the unit\'s baseline for the run')
        status, reason = 'pass', 'baseline: ' + snapshot.summary(snap)
    else:
        status, reason = _judge(baselines[node['id']], snap, step['compare'], lines)
    return status, reason, 0, '\n'.join(lines) + '\n', {}


def _boot_id(node):
    """The unit's boot id (new on every boot), or '' when it does not answer."""
    rc, out = _run_on(node, 'cat /proc/sys/kernel/random/boot_id', 20)
    m = _BOOT_ID.search(out) if rc == 0 else None
    return m.group(0) if m else ''


def _restart_script(command):
    """Hand the restart command to the unit so that the SSH session ends
    cleanly before the unit goes away: checks first, then the command runs
    detached two seconds later."""
    words = shlex.split(command)
    tool = words[0] if words and re.fullmatch(r'[\w./+-]+', words[0]) else ''
    check = ''
    if tool:
        check = (f'tool={shlex.quote(tool)}\n'
                 'command -v "$tool" > /dev/null 2>&1 '
                 '|| $SUDO /bin/sh -c \'command -v "$0"\' "$tool" > /dev/null 2>&1 '
                 '|| { echo "$tool is not installed on this unit"; exit 1; }\n')
    return ('SUDO=\n'
            'if [ "$(id -u)" != 0 ]; then\n'
            '  sudo -n true 2>/dev/null || { echo "restarting needs root or sudo '
            'without a password for the onboarding user"; exit 1; }\n'
            "  SUDO='sudo -n'\n"
            'fi\n' + check +
            'sync\n'
            f'nohup $SUDO /bin/sh -c {shlex.quote("sleep 2; " + command)} '
            '> /dev/null 2>&1 < /dev/null &\n'
            'echo "restart requested"\n')


_BOOT_DONE = ('if command -v systemctl > /dev/null 2>&1; then '
              'timeout @WAIT@ systemctl is-system-running --wait 2>/dev/null; '
              'else echo no-systemd; fi; exit 0')


def _unit_reboot(step, node, baselines):
    """A reboot step on one unit → (status, reason, rc, output, metrics)."""
    lines, metrics = [], {}

    def say(text):
        lines.append(f'[ccp] {text}')

    def end(status, reason):
        return status, reason, None, '\n'.join(lines) + '\n', metrics

    if node['conn'] == 'local':
        say('this unit is the machine CCP runs on; CCP does not restart it')
        return end('na', 'the CCP host itself is not restarted')
    limit = step['timeout']
    started = time.monotonic()
    base = baselines.get(node['id'])
    if base is None:
        base, rc, out = take_snapshot(node)
        if base is None:
            lines.append(out.rstrip('\n'))
            return end('fail', f'not restarted: no snapshot could be taken first '
                               f'({_why(rc, out)})')
        baselines[node['id']] = base
        say('baseline taken before the first restart: ' + snapshot.summary(base))
    before = _boot_id(node)
    if not before:
        return end('fail', 'not restarted: the unit did not answer just before the restart')
    rc, out = _run_on(node, _restart_script(step['run']), 60)
    if rc != 0:
        lines.append(out.rstrip('\n'))
        return end('fail', f'not restarted: {_why(rc, out)}')
    sent = time.monotonic()
    say(f'restart requested with: {step["run"]}')

    # away and back: the boot id is new on every boot, so a restart that is
    # quicker than one look is still seen, and a unit that merely dropped off
    # the network for a moment is not mistaken for one that restarted
    grace = min(REBOOT_DOWN_GRACE, limit / 2)
    down = None
    while True:
        time.sleep(REBOOT_POLL)
        now = time.monotonic()
        current = _boot_id(node)
        if current and current != before:
            break
        if not current and down is None:
            down = now - sent
            say(f'stopped answering {down:.0f} s after the request')
        if current and down is None and now - sent > grace:
            return end('fail', f'the unit did not go down within {grace:.0f} s of '
                               f'"{step["run"]}" (it is still on the same boot)')
        if now - started > limit:
            if current:
                why = 'it answers again, but still on the boot from before the restart'
            elif down is None:
                why = 'it never stopped answering'
            else:
                why = f'it stopped answering after {down:.0f} s and has not answered since'
            return end('fail', f'the unit was not back within {fmt_duration(limit)}: {why}')
    took = time.monotonic() - sent
    metrics['boot_seconds'] = (round(took, 1), 's')
    say(f'back with a new boot id {took:.0f} s after the request')

    # SSH answers before the last services have started: wait for the boot
    # to finish, then the settle time, so a late driver is not a "difference"
    wait = int(max(10, min(600, limit - (time.monotonic() - started))))
    rc, out = _run_on(node, _BOOT_DONE.replace('@WAIT@', str(wait)), wait + 30)
    state = (out.strip().splitlines() or ['unknown'])[-1].strip() if rc == 0 else 'unknown'
    if state not in ('no-systemd', 'unknown'):
        say(f'boot finished, systemd state: {state}')
    if step.get('settle'):
        time.sleep(step['settle'])
    snap = None
    for attempt in range(3):
        snap, rc, out = take_snapshot(node)
        if snap is not None:
            break
        time.sleep(REBOOT_POLL)
    if snap is None:
        lines.append(out.rstrip('\n'))
        return end('fail', f'back after {took:.0f} s, but no snapshot could be taken '
                           f'({_why(rc, out)})')
    status, reason = _judge(base, snap, step['compare'], lines)
    return end(status, f'back after {took:.0f} s, {reason}' if status == 'pass' else reason)


def _step_units(work, step, targets, baselines, log):
    """Run a snapshot or reboot step on all targets in parallel; yields the
    same tuples as _step_shell."""
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(targets))) as pool:
        futures = {pool.submit(work, step, n, baselines): n for n in targets}
        for fut in as_completed(futures):
            node = futures[fut]
            try:
                status, reason, rc, out, metrics = fut.result()
            except Exception as exc:        # never lose a unit's verdict
                status, reason, rc, out, metrics = \
                    'fail', f'step crashed: {exc}', None, '', {}
            _frame(log, node, status, out, reason, 1 if status == 'fail' else 0)
            yield node, status, reason, rc, out, metrics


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


_TASK = re.compile(r'^(?:RUNNING HANDLER|TASK) \[(.*?)\] \*+\s*$')
_FAILED = re.compile(r'^(?:fatal|failed): \[([^\]\s]+)')


def failed_tasks(text, keep=12):
    """{unit: text} — each failed or unreachable task of the unit with the
    first lines of ansible's explanation, so a failed cell says which check
    failed without opening the full log."""
    out, task, cur, left = {}, '', None, 0
    for line in text.splitlines():
        m = _TASK.match(line)
        if m:
            task, cur = m.group(1), None
            continue
        m = _FAILED.match(line)
        if m:
            cur, left = m.group(1), keep
            out.setdefault(cur, []).append(f'TASK [{task}]\n{line}')
        elif cur and left and line[:1] in (' ', '\t'):
            out[cur].append(line)
            left -= 1
        elif cur and line.strip() == '...ignoring':
            out[cur].append('(ignored by the playbook: does not fail the unit)')
            cur = None
        else:
            cur = None
    return {name: '\n'.join(lines) for name, lines in out.items()}


def _step_ansible(job_id, step, targets, log):
    tee = _Tee(log)
    rc = executor._run_ansible(job_id, {
        'node_ids': [n['id'] for n in targets],
        'playbook_path': step['playbook_path'],
        'extra_vars': step.get('extra_vars', ''),
        'timeout': step['timeout'],
    }, tee)
    text = tee.text()
    verdicts = recap_verdicts(text, [n['name'] for n in targets])
    failures = failed_tasks(text)
    for node in targets:
        passed, reason, line = verdicts[node['name']]
        if rc == 124:
            passed, reason = False, f'timed out after {step["timeout"]}s'
        elif rc != 0 and not line:
            # no recap at all: the playbook never got as far as the units
            # (syntax error, missing role, empty inventory)
            reason = f'ansible-playbook ended with exit code {rc} before reporting on this unit'
        saved = '\n\n'.join(p for p in (failures.get(node['name'], ''), line) if p)
        # ansible's exit code describes the whole run, not this unit, so it
        # is not stored as the unit's exit code
        yield (node, 'pass' if passed else 'fail', reason, None,
               saved or f'ansible-playbook exit {rc}', {})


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
    # re-resolve at execution time: only managed units, safe fields only.
    # Name order fixes the ring: every unit's "next" is the same on each run.
    nodes = sorted(executor._resolve_nodes(wanted, log), key=lambda n: n['name'])
    hardware = hardware_of([n['id'] for n in nodes])
    for n in nodes:
        hw = hardware.get(n['id'])
        n['hw_class'] = hw_class(hw)
        n['expected_gpus'] = (hw['gpu_count'] if hw else 0) or 0
        n['expected_cpus'] = (hw['cpu_cores'] if hw else 0) or 0
        n['expected_mem_mb'] = (hw['mem_mb'] if hw else 0) or 0
    classes = {n['id']: n['hw_class'] for n in nodes}
    for missing in set(wanted) - {n['id'] for n in nodes}:
        _skip_rest(run_id, 'unit is not managed or no longer in the inventory',
                   node_id=missing)
    active = {n['id'] for n in nodes}
    baselines = {}      # node id → the unit's first snapshot in this run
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
        if step['kind'] == 'shell':
            runner = _step_shell(step, targets, log)
        elif step['kind'] == 'ansible':
            runner = _step_ansible(job_id, step, targets, log)
        else:
            runner = _step_units(_unit_reboot if step['kind'] == 'reboot'
                                 else _unit_snapshot, step, targets, baselines, log)
        done, reported = {}, {}
        for node, status, reason, rc, out, metrics in runner:
            now = int(time.time())
            _save(run_id, node['id'], idx, status, reason,
                  exit_code=rc, output=out, finished=now)
            _save_metrics(run_id, node, idx, metrics)
            done[node['id']] = (node, status, reason, rc, out, now)
            if metrics:
                reported[node['id']] = metrics
        # the comparison between units needs everyone's number, so it comes
        # after the step: a unit that passed on its own can still fail here
        rules = step['pass'].get('metrics') if step['kind'] == 'shell' else None
        failures, notes = spread_check(
            rules, reported, classes,
            [nid for nid, d in done.items() if d[1] == 'pass'])
        for nid, text in {**notes, **failures}.items():
            node, status, reason, rc, out, now = done[nid]
            if nid in failures:
                status, reason = 'fail', text
                log.write(f'[ccp] {node["name"]}: FAILED — {text}\n')
            else:
                reason = f'{reason} · {text}'
            _save(run_id, nid, idx, status, reason, exit_code=rc, output=out,
                  finished=now)
            done[nid] = (node, status, reason, rc, out, now)
        failed = [d[0] for d in done.values() if d[1] == 'fail']
        if plan['on_fail'] == 'hold':
            for node in failed:
                active.discard(node['id'])
                _skip_rest(run_id, f'held: failed step {idx + 1} ({step["name"]})',
                           node_id=node['id'])
        log.write(f'##STAGE-END## {idx + 1}/{len(steps)} '
                  f'{"FAILED" if failed else "PASSED"}\n')

    _skip_rest(run_id, 'not run')
    bad = db.query("SELECT COUNT(*) AS c FROM test_results "
                   "WHERE run_id=? AND status NOT IN ('pass','na')",
                   (run_id,), one=True)['c']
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
                                    'created_at', 'finished_at', 'kind')},
        'on_fail': plan['on_fail'],
        'steps': [{'name': s['name'], 'kind': s['kind'], 'expect': s['expect'],
                   'timeout': s['timeout']} for s in plan['steps']],
        'units': list(units.values()),
        'measurements': measurements(run['id'], plan),
    }


def measurements(run_id, plan):
    """The numbers a run produced, one entry per (step, metric), each unit's
    value set against the median of the other units with the same hardware.

    worse_pct is only given for a metric the plan says which way is better;
    flagged = the value broke the step's min / max / spread rule."""
    rows = db.query('SELECT * FROM test_metrics WHERE run_id=? '
                    'ORDER BY step_idx, name, node_name', (run_id,))
    out, by_key = [], {}
    for r in rows:
        key = (r['step_idx'], r['name'])
        if key not in by_key:
            step = plan['steps'][r['step_idx']] if r['step_idx'] < len(plan['steps']) else {}
            rule = ((step.get('pass') or {}).get('metrics') or {}).get(r['name'])
            by_key[key] = {'step': r['step_idx'], 'step_name': step.get('name', ''),
                           'name': r['name'], 'unit': r['unit'], 'rule': rule,
                           'values': []}
            out.append(by_key[key])
        by_key[key]['values'].append({'node_id': r['node_id'], 'node_name': r['node_name'],
                                      'hw_class': r['hw_class'], 'value': r['value']})
    for m in out:
        values = {v['node_id']: v['value'] for v in m['values']}
        classes = {v['node_id']: v['hw_class'] for v in m['values']}
        rule = m['rule']
        for v in m['values']:
            ref, others = reference(values, classes, v['node_id'])
            v['ref'], v['others'] = ref, others
            v['worse_pct'] = worse_by(v['value'], ref, rule['better']) if rule else None
            v['flagged'] = bool(rule and (
                (rule['min'] is not None and v['value'] < rule['min'])
                or (rule['max'] is not None and v['value'] > rule['max'])
                or (rule['spread'] is not None and v['worse_pct'] is not None
                    and v['worse_pct'] > rule['spread'])))
    return out


def cell_metrics(run_id, node_id, idx):
    return [{'name': r['name'], 'value': r['value'], 'unit': r['unit']}
            for r in db.query('SELECT name, value, unit FROM test_metrics WHERE '
                              'run_id=? AND node_id=? AND step_idx=? ORDER BY name',
                              (run_id, node_id, idx))]


def unit_counts(run_id):
    """{'units', 'passed', 'failed'} for the run list."""
    rows = db.query(
        "SELECT node_id, SUM(status NOT IN ('pass','na')) AS bad, "
        "SUM(status IN ('waiting','running')) AS open "
        'FROM test_results WHERE run_id=? GROUP BY node_id', (run_id,))
    return {'units': len(rows),
            'passed': sum(1 for r in rows if not r['bad']),
            'failed': sum(1 for r in rows if r['bad'] and not r['open'])}
