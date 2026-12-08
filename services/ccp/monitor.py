"""Node monitoring: is every managed unit up, and how loaded is it.

A background thread probes each managed unit every CCP_MONITOR_INTERVAL
seconds with one short key-SSH command (``conn='local'`` units through
/bin/sh). The probe needs nothing installed on the unit beyond coreutils and
/proc; GPU figures come from nvidia-smi when it is there.

Two tables hold the result:

  node_health   the latest reading and verdict per unit (ok | warn | crit |
                down) with the reasons, for the Monitoring page, the dashboard
                and the rack view
  node_samples  a short history of the headline numbers, for the per-unit
                charts; pruned after CCP_MONITOR_RETENTION_HOURS

Probes are not jobs: they would bury the job history. They use the same gate
as jobs (only managed units, re-validated row fields) and never change a
unit's lifecycle state — "managed but unreachable" is exactly what the
operator needs to see.
"""
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import db
import executor

INTERVAL = int(os.environ.get('CCP_MONITOR_INTERVAL', '60'))     # 0 = off
RETENTION_HOURS = int(os.environ.get('CCP_MONITOR_RETENTION_HOURS', '72'))
PROBE_TIMEOUT = 25          # whole probe, seconds
MAX_PARALLEL = 16

# (warning at, critical at)
DISK_PCT = (85, 95)
MEM_PCT = (90, 97)
GPU_TEMP_C = (85, 92)
CPU_TEMP_C = (90, 100)

# POSIX sh; every section degrades to nothing rather than failing. key=value
# lines between markers, like the hardware fact script.
PROBE_SCRIPT = r'''
export LC_ALL=C
echo CCP_PROBE_BEGIN
echo "uptime_s=$(cut -d. -f1 /proc/uptime 2>/dev/null)"
read l1 l5 l15 rest < /proc/loadavg 2>/dev/null && echo "load=$l1|$l5|$l15"
echo "cpus=$(nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo 2>/dev/null)"
s1=$(sed -n 1p /proc/stat 2>/dev/null); sleep 1; s2=$(sed -n 1p /proc/stat 2>/dev/null)
printf '%s\n%s\n' "$s1" "$s2" | awk '
  NR==1{for(i=2;i<=NF;i++)a+=$i; ai=$5+$6}
  NR==2{for(i=2;i<=NF;i++)b+=$i; bi=$5+$6; d=b-a; if(d>0) printf "cpu_pct=%.1f\n", 100*(1-(bi-ai)/d)}'
awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{if(t) print "mem_kb="t"|"a}' /proc/meminfo 2>/dev/null
df -P -x tmpfs -x devtmpfs -x squashfs -x efivarfs 2>/dev/null | awk '
  NR>1 && !seen[$1]++ {gsub("%","",$5); print "disk="$6"|"$5"|"$2"|"$3}'
if command -v systemctl >/dev/null 2>&1; then
  echo "failed_units=$(systemctl --failed --no-legend 2>/dev/null | grep -c .)"
fi
t=$(cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1)
[ -n "$t" ] && echo "temp_mc=$t"
if command -v nvidia-smi >/dev/null 2>&1; then
  echo "gpu_tool=1"
  timeout 10 nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw \
    --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu=/'
fi
echo CCP_PROBE_END
'''


def _num(text):
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None             # '[N/A]', '[Not Supported]', ''


def parse_probe(text):
    """PROBE_SCRIPT output → metrics dict, or None when the markers are
    missing (the command did not run to the end)."""
    raw, inside, done = {}, False, False
    for line in text.splitlines():
        line = line.strip()
        if line == 'CCP_PROBE_BEGIN':
            inside, raw = True, {}
        elif line == 'CCP_PROBE_END':
            inside, done = False, True
        elif inside and '=' in line:
            k, _, v = line.partition('=')
            raw.setdefault(k, []).append(v.strip())
    if not done:
        return None

    def first(key):
        return raw.get(key, [''])[0]

    m = {'uptime_s': _num(first('uptime_s')), 'cpus': _num(first('cpus')),
         'cpu_pct': _num(first('cpu_pct')),
         'failed_units': _num(first('failed_units'))}
    load = (first('load') + '||').split('|')
    m['load1'], m['load5'], m['load15'] = (_num(x) for x in load[:3])
    total, _, avail = first('mem_kb').partition('|')
    total, avail = _num(total), _num(avail)
    if total:
        m['mem_total_mb'] = round(total / 1024)
        if avail is not None:
            m['mem_used_mb'] = round((total - avail) / 1024)
            m['mem_pct'] = round(100 * (total - avail) / total, 1)
    disks = []
    for d in raw.get('disk', []):
        mount, pct, size, used = (d.split('|') + ['', '', ''])[:4]
        if _num(pct) is not None:
            disks.append({'mount': mount, 'pct': _num(pct),
                          'size_kb': _num(size), 'used_kb': _num(used)})
    m['disks'] = disks
    if disks:
        m['disk_pct'] = max(d['pct'] for d in disks)
    temp = _num(first('temp_mc'))
    if temp:
        m['temp_c'] = round(temp / 1000, 1)
    m['gpu_tool'] = bool(first('gpu_tool'))
    gpus = []
    for g in raw.get('gpu', []):
        f = [x.strip() for x in g.split(',')]
        if len(f) >= 7:
            gpus.append({'index': f[0], 'name': f[1], 'util': _num(f[2]),
                         'mem_used': _num(f[3]), 'mem_total': _num(f[4]),
                         'temp': _num(f[5]), 'power': _num(f[6])})
    m['gpus'] = gpus
    if gpus:
        def vals(key):
            return [g[key] for g in gpus if g[key] is not None]
        if vals('util'):
            m['gpu_util'] = round(sum(vals('util')) / len(vals('util')), 1)
        if vals('temp'):
            m['gpu_temp'] = max(vals('temp'))
        if vals('power'):
            m['gpu_power'] = round(sum(vals('power')), 1)
        used, tot = sum(vals('mem_used')), sum(vals('mem_total'))
        if tot:
            m['gpu_mem_pct'] = round(100 * used / tot, 1)
    return m


def _level(value, limits):
    if value is None:
        return 0
    return 2 if value >= limits[1] else 1 if value >= limits[0] else 0


def evaluate(m, expected_gpus=0):
    """(status, [reasons]) for a reachable unit. `expected_gpus` is the GPU
    count the hardware scan recorded: a GPU that stops answering is the fault
    a GPU lab most needs to hear about."""
    worst, issues = 0, []

    def flag(level, text):
        nonlocal worst
        if level:
            worst = max(worst, level)
            issues.append(text)

    for d in m.get('disks', []):
        flag(_level(d['pct'], DISK_PCT), f'{d["mount"]} is {d["pct"]:.0f}% full')
    flag(_level(m.get('mem_pct'), MEM_PCT),
         f'memory {m.get("mem_pct", 0):.0f}% used')
    flag(_level(m.get('temp_c'), CPU_TEMP_C),
         f'system temperature {m.get("temp_c", 0):.0f} °C')
    for g in m.get('gpus', []):
        flag(_level(g['temp'], GPU_TEMP_C),
             f'GPU {g["index"]} at {g["temp"] or 0:.0f} °C')
    if m.get('failed_units'):
        n = int(m['failed_units'])
        flag(1, f'{n} systemd unit{"s" if n != 1 else ""} failed')
    if expected_gpus:
        found = len(m.get('gpus', []))
        if not m.get('gpu_tool'):
            flag(2, f'nvidia-smi is missing ({expected_gpus} GPUs expected)')
        elif found < expected_gpus:
            flag(2, f'only {found} of {expected_gpus} GPUs answer')
    return ('ok', 'warn', 'crit')[worst], issues


def probe(node):
    """Run the probe on one unit. Returns (metrics | None, error text)."""
    if node['conn'] == 'local':
        cmd = ['/bin/sh', '-c', PROBE_SCRIPT]
    else:
        # the first ConnectTimeout wins: fail fast, a dead unit must not
        # hold the whole round for SSH_COMMON's ten seconds
        cmd = (['ssh', '-o', 'ConnectTimeout=5'] + list(executor.SSH_COMMON)
               + ['-i', executor.SSH_KEY, '-p', str(node['ssh_port']),
                  f'{node["ssh_user"]}@{node["address"]}', PROBE_SCRIPT])
    try:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, errors='replace', timeout=PROBE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None, f'no answer within {PROBE_TIMEOUT} s'
    except OSError as exc:
        return None, f'could not start the probe: {exc}'
    metrics = parse_probe(p.stdout or '')
    if metrics is not None:
        return metrics, ''
    lines = ((p.stderr or '') + (p.stdout or '')).strip().splitlines()
    reason = lines[-1][:200] if lines else f'exit code {p.returncode}'
    if p.returncode == 255:
        return None, f'SSH failed: {reason}'
    return None, f'probe did not complete: {reason}'


def _targets():
    ids = [r['id'] for r in db.query('SELECT id FROM nodes')]
    return executor._resolve_nodes(ids)


_round = threading.Lock()


def sample_all():
    """Probe every managed unit once and store the result. Returns the number
    of units probed, or None when another round is still in progress."""
    if not _round.acquire(blocking=False):
        return None
    try:
        nodes = _targets()
        expected = {r['node_id']: r['gpu_count'] or 0 for r in
                    db.query('SELECT node_id, gpu_count FROM hardware')}
        results = []
        if nodes:
            with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(nodes))) as pool:
                results = list(zip(nodes, pool.map(probe, nodes)))
        now = int(time.time())
        conn = db.get_db()
        for node, (m, err) in results:
            if m is None:
                status, issues, m = 'down', [err], {}
            else:
                status, issues = evaluate(m, expected.get(node['id'], 0))
            prev = conn.execute('SELECT status, since FROM node_health WHERE node_id=?',
                                (node['id'],)).fetchone()
            since = prev['since'] if prev and prev['status'] == status else now
            conn.execute(
                'INSERT INTO node_health (node_id, checked_at, status, issues, '
                'metrics_json, since) VALUES (?,?,?,?,?,?) '
                'ON CONFLICT(node_id) DO UPDATE SET checked_at=excluded.checked_at, '
                'status=excluded.status, issues=excluded.issues, '
                'metrics_json=excluded.metrics_json, since=excluded.since',
                (node['id'], now, status, '\n'.join(issues), json.dumps(m), since))
            conn.execute(
                'INSERT OR REPLACE INTO node_samples (node_id, ts, up, cpu_pct, '
                'mem_pct, disk_pct, load1, gpu_util, gpu_mem_pct, gpu_temp, '
                'gpu_power) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (node['id'], now, 0 if status == 'down' else 1, m.get('cpu_pct'),
                 m.get('mem_pct'), m.get('disk_pct'), m.get('load1'),
                 m.get('gpu_util'), m.get('gpu_mem_pct'), m.get('gpu_temp'),
                 m.get('gpu_power')))
        # a unit that left the managed set has no current health
        keep = [n['id'] for n in nodes]
        marks = ','.join('?' for _ in keep) or 'NULL'
        conn.execute(f'DELETE FROM node_health WHERE node_id NOT IN ({marks})',
                     tuple(keep))
        conn.execute('DELETE FROM node_samples WHERE ts < ?',
                     (now - RETENTION_HOURS * 3600,))
        conn.commit()
        return len(results)
    finally:
        _round.release()


def refresh_async():
    """Start a round now without making the caller wait for slow units."""
    if os.environ.get('CCP_TEST_SYNC_JOBS') == '1':
        sample_all()
        return
    threading.Thread(target=_safe_round, daemon=True).start()


def _safe_round():
    try:
        sample_all()
    except Exception as exc:                    # noqa: BLE001 — keep sampling
        sys.stderr.write(f'[ccp] monitoring round failed: {exc}\n')


_started = False


def start():
    """Start the background sampler once per process (no-op when monitoring
    is off or under the synchronous test mode)."""
    global _started
    if _started or INTERVAL <= 0 or os.environ.get('CCP_TEST_SYNC_JOBS') == '1':
        return False
    _started = True

    def loop():
        time.sleep(5)                           # let the worker finish booting
        while True:
            began = time.time()
            _safe_round()
            time.sleep(max(5, max(INTERVAL, 10) - (time.time() - began)))

    threading.Thread(target=loop, daemon=True, name='ccp-monitor').start()
    return True


# ── reading ──────────────────────────────────────────────────────────────────

STATUSES = ('ok', 'warn', 'crit', 'down', 'unknown')
_RANK = {s: i for i, s in enumerate(STATUSES)}


def _stale_after():
    return max(3 * max(INTERVAL, 10), 180)


def _groups_of(node):
    return [g.strip() for g in (node['groups'] or '').split(',') if g.strip()]


def overview():
    """Everything the Monitoring page, the dashboard and the rack view show:
    one entry per managed unit, counts per status, fleet capacity and
    per-group roll-ups."""
    rows = db.query(
        'SELECT n.id, n.name, n.address, n.conn, n.state, n.groups, n.rack, n.sled, '
        'h.cpu_cores, h.mem_mb, h.gpu_count, h.gpu_model, '
        'm.checked_at, m.status, m.issues, m.metrics_json, m.since '
        'FROM nodes n LEFT JOIN hardware h ON h.node_id = n.id '
        'LEFT JOIN node_health m ON m.node_id = n.id ORDER BY n.name')
    now = int(time.time())
    nodes, last = [], 0
    for r in rows:
        if not executor.node_eligible(r):
            continue
        m = json.loads(r['metrics_json']) if r['metrics_json'] else {}
        status = r['status'] or 'unknown'
        issues = [i for i in (r['issues'] or '').split('\n') if i]
        stale = bool(r['checked_at']) and now - r['checked_at'] > _stale_after()
        if stale:
            status = 'unknown'
            issues = [f'last checked {(now - r["checked_at"]) // 60} min ago']
        last = max(last, r['checked_at'] or 0)
        nodes.append({
            'id': r['id'], 'name': r['name'], 'address': r['address'],
            'groups': _groups_of(r), 'rack': r['rack'], 'sled': r['sled'],
            'status': status, 'issues': issues, 'checked_at': r['checked_at'],
            'since': r['since'],
            'cpus': int(m.get('cpus') or r['cpu_cores'] or 0),
            'cpu_pct': m.get('cpu_pct'), 'load1': m.get('load1'),
            'mem_pct': m.get('mem_pct'),
            'mem_total_mb': m.get('mem_total_mb') or r['mem_mb'] or 0,
            'mem_used_mb': m.get('mem_used_mb'),
            'disk_pct': m.get('disk_pct'), 'uptime_s': m.get('uptime_s'),
            'gpu_count': len(m.get('gpus') or []) or (r['gpu_count'] or 0),
            'gpu_model': r['gpu_model'] or '',
            'gpu_util': m.get('gpu_util'), 'gpu_temp': m.get('gpu_temp'),
            'gpu_power': m.get('gpu_power'), 'gpu_mem_pct': m.get('gpu_mem_pct'),
            'gpus_busy': sum(1 for g in (m.get('gpus') or [])
                             if (g.get('util') or 0) >= 5),
        })
    summary = {s: 0 for s in STATUSES}
    for n in nodes:
        summary[n['status']] += 1
    summary['total'] = len(nodes)

    def roll(members):
        live = [n for n in members if n['status'] not in ('down', 'unknown')]
        cpus = sum(n['cpus'] for n in live)
        mem = sum(n['mem_total_mb'] for n in live)
        return {
            'units': len(members), 'up': len(live),
            'cpus': cpus,
            'cpus_busy': round(sum(n['cpus'] * (n['cpu_pct'] or 0) / 100 for n in live)),
            'mem_total_mb': mem,
            'mem_used_mb': sum(n['mem_used_mb'] or 0 for n in live),
            'gpus': sum(n['gpu_count'] for n in live),
            'gpus_busy': sum(n['gpus_busy'] for n in live),
            'gpu_power': round(sum(n['gpu_power'] or 0 for n in live)),
            'idle_units': sum(1 for n in live if (n['cpu_pct'] or 0) < 10
                              and not n['gpus_busy']),
            'worst': max((n['status'] for n in members),
                         key=lambda s: _RANK[s] if s != 'unknown' else -1,
                         default='unknown'),
        }

    groups = {}
    for n in nodes:
        for g in (n['groups'] or ['ungrouped']):
            groups.setdefault(g, []).append(n)
    return {
        'enabled': INTERVAL > 0, 'interval': max(INTERVAL, 10) if INTERVAL > 0 else 0,
        'checked_at': last or None, 'now': now,
        'summary': summary, 'capacity': roll(nodes),
        'groups': [dict(roll(members), name=g) for g, members in sorted(groups.items())],
        'nodes': nodes,
    }


def node_detail(node_id, hours=6):
    """Latest reading (with per-GPU and per-filesystem rows) and the sample
    history of one unit, oldest first."""
    r = db.query('SELECT * FROM node_health WHERE node_id=?', (node_id,), one=True)
    hours = min(max(int(hours), 1), max(RETENTION_HOURS, 1))
    since = int(time.time()) - hours * 3600
    samples = [dict(s) for s in db.query(
        'SELECT ts, up, cpu_pct, mem_pct, disk_pct, load1, gpu_util, gpu_mem_pct, '
        'gpu_temp, gpu_power FROM node_samples WHERE node_id=? AND ts>=? ORDER BY ts',
        (node_id, since))]
    return {
        'health': ({'status': r['status'], 'checked_at': r['checked_at'],
                    'since': r['since'],
                    'issues': [i for i in r['issues'].split('\n') if i],
                    'metrics': json.loads(r['metrics_json'])} if r else None),
        'hours': hours, 'samples': samples,
        'interval': max(INTERVAL, 10) if INTERVAL > 0 else 0,
    }
