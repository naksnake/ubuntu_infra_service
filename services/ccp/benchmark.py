"""Built-in benchmark suite: CPU, memory, disk, GPU and unit-to-unit network.

A benchmark is not a separate engine. The chosen tests are composed into a
test plan (one shell step per test) and run through the test-run engine, so a
benchmark has the same run page, job log, history, stop button and audit trail
as any other test run. Each test reports its numbers as CCP_METRIC lines and
carries a `spread` rule: a unit that is clearly slower than the other units
with the same hardware fails that test. Nobody has to know the "right" number
for a machine in advance — identical machines are expected to agree.

The tests use only what a stock Ubuntu install has (coreutils, awk, python3
for the network test, nvidia-smi where there are NVIDIA GPUs). They are
comparison figures for finding the odd unit out, not published benchmark
scores:

  cpu      sha256 throughput on one core and on all cores at once
  memory   write and read back through RAM (/dev/shm)
  disk     sequential write and read with direct I/O on the system disk
  gpu      every expected GPU answers, full PCIe link width, temperature
  network  TCP throughput and round-trip time from every unit to the next
           unit in the run (a ring), so real links are tested, not loopback
"""
import json
import os

import db
import testplans
import testrun

NET_PORT = int(os.environ.get('CCP_BENCH_NET_PORT', '50555'))
NET_GRACE = int(os.environ.get('CCP_BENCH_NET_GRACE', '20'))
DEFAULT_SPREAD = 20         # percent slower than identical units that fails
MAX_RING = 64               # units in one network test (= testrun.MAX_PARALLEL)

# work per size: MiB hashed per core, MiB through memory, MiB to disk,
# seconds of network traffic, step time limit
SIZES = {
    'quick':    {'cpu': 1024, 'mem': 2048, 'disk': 1024, 'net': 5, 'timeout': '10m'},
    'thorough': {'cpu': 8192, 'mem': 8192, 'disk': 8192, 'net': 30, 'timeout': '45m'},
}

_SH_HEAD = r'''set -u
now() { date +%s.%N; }
rate() { awk -v m="$1" -v a="$2" -v b="$3" 'BEGIN { d = b - a; if (d <= 0) d = 0.001; printf "%.1f", m / d }'; }
'''

_CPU = _SH_HEAD + r'''
mb=@CPU@
n=$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN)
work() { dd if=/dev/zero bs=1M count="$mb" 2>/dev/null | sha256sum > /dev/null; }
t0=$(now); work; t1=$(now)
one=$(rate "$mb" "$t0" "$t1")
t0=$(now); i=0
while [ "$i" -lt "$n" ]; do work & i=$((i + 1)); done
wait
t1=$(now)
all=$(rate "$((mb * n))" "$t0" "$t1")
echo "$n CPUs: one core $one MB/s, all cores together $all MB/s (sha256 over $mb MiB per core)"
echo "CCP_METRIC cpu_one_core $one MB/s"
echo "CCP_METRIC cpu_all_cores $all MB/s"
'''

_MEMORY = _SH_HEAD + r'''
d=/dev/shm
[ -d "$d" ] && [ -w "$d" ] || { echo "/dev/shm is not available on this unit"; exit 77; }
avail=$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo)
mb=@MEM@
[ "$((avail / 4))" -lt "$mb" ] && mb=$((avail / 4))
[ "$mb" -ge 64 ] || { echo "not enough free memory to test: $avail MB available"; exit 1; }
f=$d/ccp_bench.$$
trap 'rm -f "$f"' EXIT
trap 'rm -f "$f"; exit 143' INT TERM
t0=$(now)
dd if=/dev/zero of="$f" bs=1M count="$mb" 2>/dev/null || { echo "could not write $mb MiB to $d"; exit 1; }
t1=$(now)
dd if="$f" of=/dev/null bs=1M 2>/dev/null || { echo "could not read the test file back"; exit 1; }
t2=$(now)
w=$(rate "$mb" "$t0" "$t1"); r=$(rate "$mb" "$t1" "$t2")
echo "$mb MiB through memory: write $w MB/s, read $r MB/s"
echo "CCP_METRIC mem_write $w MB/s"
echo "CCP_METRIC mem_read $r MB/s"
'''

_DISK = _SH_HEAD + r'''
dir=/var/tmp
mb=@DISK@
[ -d "$dir" ] && [ -w "$dir" ] || { echo "$dir is not writable for this user"; exit 1; }
free=$(df -Pm "$dir" | awk 'NR == 2 { print $4 }')
[ "$free" -ge "$((mb * 2))" ] || { echo "needs $((mb * 2)) MB free in $dir, only $free MB there"; exit 1; }
f=$dir/ccp_bench.$$
trap 'rm -f "$f"' EXIT
trap 'rm -f "$f"; exit 143' INT TERM
echo "test file on $(df -PT "$dir" | awk 'NR == 2 { print $1 " (" $2 ")" }')"
direct=1
t0=$(now)
if ! dd if=/dev/zero of="$f" bs=1M count="$mb" oflag=direct conv=fsync 2>/dev/null; then
  direct=0; rm -f "$f"
  t0=$(now)
  dd if=/dev/zero of="$f" bs=1M count="$mb" conv=fsync 2>/dev/null || { echo "could not write $mb MiB to $dir"; exit 1; }
fi
t1=$(now)
w=$(rate "$mb" "$t0" "$t1")
echo "CCP_METRIC disk_write $w MB/s"
if [ "$direct" = 1 ]; then
  t0=$(now)
  dd if="$f" of=/dev/null bs=1M iflag=direct 2>/dev/null || { echo "could not read the test file back"; exit 1; }
  t1=$(now)
  r=$(rate "$mb" "$t0" "$t1")
  echo "CCP_METRIC disk_read $r MB/s"
  echo "$mb MiB sequential, direct I/O: write $w MB/s, read $r MB/s"
else
  echo "$mb MiB sequential write $w MB/s (flushed to disk)"
  echo "read speed not measured: this filesystem does not support direct I/O, so a read would come from memory"
fi
'''

_GPU = r'''set -u
want=${CCP_GPUS:-0}
if ! command -v nvidia-smi > /dev/null 2>&1; then
  if lspci 2>/dev/null | grep -qi nvidia; then
    echo "this unit has NVIDIA devices but nvidia-smi is not installed"; exit 1
  fi
  echo "no NVIDIA GPU on this unit"; exit 77
fi
out=$(timeout 60 nvidia-smi --query-gpu=index,name,pcie.link.width.current,pcie.link.width.max,temperature.gpu,memory.total --format=csv,noheader,nounits 2>&1) \
  || { echo "nvidia-smi failed:"; echo "$out"; exit 1; }
printf '%s\n' "$out"
printf '%s\n' "$out" | awk -F', *' -v want="$want" '
  NF >= 6 {
    n++
    if ($3 ~ /^[0-9]+$/ && $4 ~ /^[0-9]+$/ && $3 + 0 < $4 + 0) {
      bad++; printf "GPU %s (%s): PCIe link is x%s, the card supports x%s\n", $1, $2, $3, $4
    }
    if ($5 ~ /^[0-9.]+$/ && $5 + 0 > hot) hot = $5 + 0
    if ($6 ~ /^[0-9.]+$/) mem += $6
  }
  END {
    printf "CCP_METRIC gpu_count %d\n", n
    if (n) { printf "CCP_METRIC gpu_temp_max %d C\n", hot; printf "CCP_METRIC gpu_memory_total %.0f GiB\n", mem / 1024 }
    if (want + 0 > 0 && n < want + 0) { printf "only %d of the %d GPUs found by the hardware scan answer\n", n, want; exit 1 }
    if (!n) { print "nvidia-smi lists no GPU"; exit 1 }
    if (bad) { printf "%d GPU(s) on a reduced PCIe link: reseat the card or its riser\n", bad; exit 1 }
    printf "%d GPU(s) answer on a full-width PCIe link\n", n
  }'
'''

_NETWORK = r'''set -u
[ -n "${CCP_NEXT:-}" ] || { echo "needs at least two units in the run"; exit 77; }
command -v python3 > /dev/null 2>&1 || { echo "python3 is required for the network test"; exit 1; }
dev=$(ip -o route get "$CCP_NEXT" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p')
speed=$(cat "/sys/class/net/$dev/speed" 2>/dev/null)
case "$speed" in ''|-*|0) ;; *) echo "link $dev negotiated $speed Mbit/s"; echo "CCP_METRIC net_link_speed $speed Mbit/s" ;; esac
BENCH_PORT=@PORT@ BENCH_SECS=@NET@ BENCH_GRACE=@GRACE@ exec python3 - <<'CCP_PY'
import os, socket, statistics, sys, threading, time

port = int(os.environ['BENCH_PORT'])
secs = float(os.environ['BENCH_SECS'])
grace = float(os.environ['BENCH_GRACE'])
nxt = os.environ['CCP_NEXT']
nxt_name = os.environ.get('CCP_NEXT_NAME') or nxt
state = threading.Condition()
busy, served = 0, False


def handle(conn):
    """One connection from the previous unit in the ring: 'P' echoes single
    bytes (round-trip time), 'D' counts what arrives and reports it back."""
    global busy, served
    try:
        conn.settimeout(secs + 60)
        mode = conn.recv(1)
        if mode == b'P':
            while True:
                b = conn.recv(1)
                if not b:
                    break
                conn.sendall(b)
        elif mode == b'D':
            total, start = 0, time.monotonic()
            while True:
                chunk = conn.recv(1 << 20)
                if not chunk:
                    break
                total += len(chunk)
            conn.sendall(('%d %.6f\n' % (total, time.monotonic() - start)).encode())
            with state:
                served = True
    except OSError:
        pass
    finally:
        conn.close()
        with state:
            busy -= 1
            state.notify_all()


def listen():
    err = None
    for family, addr in ((socket.AF_INET6, '::'), (socket.AF_INET, '0.0.0.0')):
        try:
            s = socket.socket(family, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, 'SO_REUSEPORT'):
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            if family == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            s.bind((addr, port))
            s.listen(32)
            return s
        except OSError as exc:
            err = exc
    print('cannot listen on TCP port %d: %s' % (port, err))
    sys.exit(1)


def accept_loop(sock):
    global busy
    while True:
        try:
            conn, _ = sock.accept()
        except OSError:
            return
        with state:
            busy += 1
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def connect():
    """The next unit may still be starting: keep trying for half a minute."""
    end, err = time.monotonic() + 30, None
    while time.monotonic() < end:
        try:
            return socket.create_connection((nxt, port), timeout=5)
        except OSError as exc:
            err = exc
            time.sleep(0.5)
    raise OSError('cannot connect to %s (%s) on TCP port %d: %s — is the unit '
                  'reachable and the port open between units?' % (nxt_name, nxt, port, err))


def measure():
    c = connect()
    c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    c.settimeout(10)
    c.sendall(b'P')
    trips = []
    for _ in range(40):
        t = time.monotonic()
        c.sendall(b'x')
        if not c.recv(1):
            raise OSError('%s closed the connection' % nxt_name)
        trips.append(time.monotonic() - t)
    c.close()
    rtt = statistics.median(trips[5:]) * 1000

    c = connect()
    c.settimeout(secs + 60)
    c.sendall(b'D')
    block, end = bytes(1 << 20), time.monotonic() + secs
    while time.monotonic() < end:
        c.sendall(block)
    c.shutdown(socket.SHUT_WR)
    reply = b''
    while not reply.endswith(b'\n'):
        part = c.recv(64)
        if not part:
            break
        reply += part
    c.close()
    total, took = reply.split()
    return int(total) * 8 / max(float(took), 0.001) / 1e6, rtt


sock = listen()
threading.Thread(target=accept_loop, args=(sock,), daemon=True).start()
code = 0
try:
    mbps, rtt = measure()
    print('to %s (%s): %.0f Mbit/s over %.0f s, round trip %.3f ms' % (nxt_name, nxt, mbps, secs, rtt))
    print('CCP_METRIC net_throughput %.1f Mbit/s' % mbps)
    print('CCP_METRIC net_round_trip %.3f ms' % rtt)
except (OSError, ValueError) as exc:
    print('network test to %s failed: %s' % (nxt_name, exc))
    code = 1
sys.stdout.flush()
# stay up until the previous unit in the ring has finished sending to this one
with state:
    state.wait_for(lambda: served and busy == 0, timeout=grace)
sys.exit(code)
CCP_PY
'''

# key → what the launcher shows and the plan step it becomes
TESTS = {
    'cpu': {
        'title': 'CPU',
        'about': 'sha256 throughput on one core and on all cores at once.',
        'step': 'CPU throughput', 'script': _CPU,
        'metrics': {'cpu_one_core': {}, 'cpu_all_cores': {}},
    },
    'memory': {
        'title': 'Memory',
        'about': 'Write and read back through RAM (/dev/shm).',
        'step': 'Memory throughput', 'script': _MEMORY,
        'metrics': {'mem_write': {}, 'mem_read': {}},
    },
    'disk': {
        'title': 'Disk',
        'about': 'Sequential write and read with direct I/O on the system disk '
                 '(a temporary file in /var/tmp, removed afterwards).',
        'step': 'Disk throughput', 'script': _DISK,
        'metrics': {'disk_write': {}, 'disk_read': {'optional': True}},
    },
    'gpu': {
        'title': 'GPU',
        'about': 'Every GPU found by the hardware scan answers, on a full-width '
                 'PCIe link. Not applicable to units without NVIDIA GPUs.',
        'step': 'GPU presence and link', 'script': _GPU,
        'metrics': {},
    },
    'network': {
        'title': 'Network, unit to unit',
        'about': 'TCP throughput and round-trip time from every unit to the next '
                 'unit in the run (a ring). Needs two or more units and TCP port '
                 f'{NET_PORT} open between them.',
        'step': 'Network to the next unit', 'script': _NETWORK,
        'metrics': {'net_throughput': {}},
    },
}

# columns of the "latest results" table: metric, heading, unit
HEADLINE = [
    ('cpu_one_core', 'CPU, one core', 'MB/s'),
    ('cpu_all_cores', 'CPU, all cores', 'MB/s'),
    ('mem_write', 'Memory write', 'MB/s'),
    ('disk_write', 'Disk write', 'MB/s'),
    ('disk_read', 'Disk read', 'MB/s'),
    ('net_throughput', 'Network to next unit', 'Mbit/s'),
    ('gpu_count', 'GPUs answering', ''),
]


class BenchmarkError(ValueError):
    pass


def build_plan(tests, size='quick', spread=DEFAULT_SPREAD):
    """The chosen tests as a validated test plan (see testplans.validate)."""
    if not isinstance(tests, (list, tuple)):
        raise BenchmarkError('tests must be a list')
    chosen = [k for k in TESTS if k in tests]          # fixed order, no repeats
    unknown = [str(t) for t in tests if t not in TESTS]
    if unknown:
        raise BenchmarkError('unknown test: ' + ', '.join(unknown))
    if not chosen:
        raise BenchmarkError('choose at least one test')
    if size not in SIZES:
        raise BenchmarkError('size must be "quick" or "thorough"')
    try:
        spread = float(spread)
    except (TypeError, ValueError):
        raise BenchmarkError('the allowed difference must be a percentage')
    if not 1 <= spread <= 90:
        raise BenchmarkError('the allowed difference must be between 1 and 90 percent')
    work = SIZES[size]
    steps = []
    for key in chosen:
        t = TESTS[key]
        script = (t['script'].replace('@CPU@', str(work['cpu']))
                  .replace('@MEM@', str(work['mem'])).replace('@DISK@', str(work['disk']))
                  .replace('@NET@', str(work['net'])).replace('@PORT@', str(NET_PORT))
                  .replace('@GRACE@', str(NET_GRACE)))
        rules = {name: dict(extra, spread=spread) for name, extra in t['metrics'].items()}
        step = {'name': t['step'], 'run': script, 'timeout': work['timeout']}
        if rules:
            step['pass'] = {'metrics': rules}
            step['expect'] = (f'The test finishes and the unit is not more than {spread:g}% '
                              'slower than the other units with the same hardware.')
        else:
            step['expect'] = 'Every GPU the hardware scan found answers on a full-width PCIe link.'
        steps.append(step)
    doc = {'name': 'Benchmark: ' + ', '.join(TESTS[k]['title'] for k in chosen),
           'description': f'Built-in benchmark, {size} size.',
           'on_fail': 'continue', 'steps': steps}
    return testplans.validate(doc, '')


def latest_by_unit():
    """Per unit still in the inventory: its most recent benchmark value for
    every metric, with the run it came from and whether it failed there.
    Units that were never benchmarked are not listed.

    failed = this value broke its limit, or the test failed for a reason that
    is not one of its numbers (a GPU on a reduced link, a link that is down)."""
    rows = db.query(
        "SELECT m.node_id, n.name AS node_name, m.name, m.value, m.unit, m.run_id, "
        "m.step_idx, m.hw_class, r.created_at, t.status "
        "FROM test_metrics m JOIN test_runs r ON r.id = m.run_id "
        "JOIN nodes n ON n.id = m.node_id "
        "LEFT JOIN test_results t ON t.run_id = m.run_id AND t.node_id = m.node_id "
        "     AND t.step_idx = m.step_idx "
        "WHERE r.kind = 'benchmark' ORDER BY m.run_id")
    units = {}
    for r in rows:
        u = units.setdefault(r['node_id'], {'node_id': r['node_id'], 'name': r['node_name'],
                                            'hw_class': '', 'values': {}, 'run_id': 0,
                                            'at': 0})
        u['values'][r['name']] = {'value': r['value'], 'unit': r['unit'],
                                  'run_id': r['run_id'], 'step': r['step_idx'],
                                  'failed': r['status'] == 'fail'}
        if r['run_id'] >= u['run_id']:
            u['run_id'], u['at'], u['hw_class'] = r['run_id'], r['created_at'], r['hw_class']

    # which numbers broke their limit, per run that supplied a value
    flagged = {}
    for run_id in {v['run_id'] for u in units.values() for v in u['values'].values()}:
        run = db.query('SELECT plan_json FROM test_runs WHERE id=?', (run_id,), one=True)
        for m in testrun.measurements(run_id, json.loads(run['plan_json'])):
            for v in m['values']:
                if v['flagged']:
                    flagged.setdefault((run_id, v['node_id'], m['step']), set()).add(m['name'])
    for u in units.values():
        for name, v in u['values'].items():
            broke = flagged.get((v['run_id'], u['node_id'], v.pop('step')))
            if broke:
                v['failed'] = name in broke
    return sorted(units.values(), key=lambda u: u['name'])
