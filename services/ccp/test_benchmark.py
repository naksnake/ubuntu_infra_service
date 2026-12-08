"""Benchmark tests: composing the built-in tests into a plan, the API (RBAC,
validation, ring size) and real runs on conn='local' units — CPU, memory and
disk figures, the GPU checks against a stand-in nvidia-smi, the unit-to-unit
network test over real TCP sockets, the same-hardware comparison catching a
slowed-down unit, and the "latest result per unit" view.
"""
import os, sys, time, glob, shutil, tempfile, pathlib

TMP = tempfile.mkdtemp(prefix='ccp_benchmark_')
os.environ.update({
    'CCP_DB': f'{TMP}/ccp.db',
    'CCP_FILES_DIR': f'{TMP}/files',
    'CCP_JOBS_DIR': f'{TMP}/jobs',
    'CCP_SSH_KEY': f'{TMP}/ssh/id_ccp',
    'CCP_ANSIBLE_DIRS': f'{TMP}/ansible',
    'CCP_ADMIN_USER': 'admin',
    'CCP_ADMIN_PASSWORD': 'adminpass123',
    'CCP_TEST_SYNC_JOBS': '1',
    'CCP_MONITOR_INTERVAL': '0',
    'CCP_BENCH_NET_GRACE': '3',
    'CCP_BENCH_NET_PORT': '50617',
})
pathlib.Path(f'{TMP}/ssh').mkdir(parents=True)
pathlib.Path(f'{TMP}/ssh/id_ccp').write_text('FAKE\n')
pathlib.Path(f'{TMP}/ssh/id_ccp.pub').write_text('ssh-ed25519 AAAATEST ccp\n')
REAL_SHA = shutil.which('sha256sum')
BIN = pathlib.Path(f'{TMP}/bin')
BIN.mkdir()
os.environ['PATH'] = f'{BIN}:' + os.environ['PATH']

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as ccp                                            # noqa: E402
import benchmark                                             # noqa: E402
import db                                                    # noqa: E402
import executor                                              # noqa: E402
import testrun                                               # noqa: E402

# a few MiB instead of gigabytes: the tests check behaviour, not the machine
benchmark.SIZES['quick'] = {'cpu': 48, 'mem': 64, 'disk': 32, 'net': 1, 'timeout': '2m'}

ok = fail = 0

def check(name, cond, detail=''):
    global ok, fail
    if cond:
        ok += 1
        print(f'  PASS  {name}')
    else:
        fail += 1
        print(f'  FAIL  {name}  {detail}')

def client_for(username, password):
    c = ccp.app.test_client()
    r = c.post('/login', data={'username': username, 'password': password})
    assert r.status_code in (302, 303)
    with c.session_transaction() as s:
        csrf = s['csrf']
    return c, {'X-CSRF-Token': csrf}

def unit(name, gpus=2, address='127.0.0.1', scan=True):
    nid = db.execute(
        "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state) "
        "VALUES (?,?,'local','root',22,'',?,'managed')", (name, address, int(time.time())))
    if scan:
        db.execute('INSERT INTO hardware (node_id, cpu_model, cpu_cores, mem_mb, gpu_count, '
                   'gpu_model, updated_at) VALUES (?,?,?,?,?,?,?)',
                   (nid, 'Xeon 8480', 112, 515000, gpus, 'H100' if gpus else '', int(time.time())))
    return nid

def cells(run_id):
    out = {}
    for r in db.query('SELECT * FROM test_results WHERE run_id=? ORDER BY node_name, step_idx', (run_id,)):
        out.setdefault(r['node_name'], []).append(r['status'])
    return out

def result(run_id, name, step):
    return db.query('SELECT * FROM test_results WHERE run_id=? AND node_name=? AND step_idx=?',
                    (run_id, name, step), one=True)

def metrics(run_id, name):
    return {r['name']: r['value'] for r in db.query(
        'SELECT name, value FROM test_metrics WHERE run_id=? AND node_name=?', (run_id, name))}

print('== composing a plan ==')
plan = benchmark.build_plan(['network', 'cpu', 'gpu', 'disk', 'memory'])
check('tests always run in the same order, whatever order they were chosen in',
      [s['name'] for s in plan['steps']] == ['CPU throughput', 'Memory throughput', 'Disk throughput',
                                             'GPU presence and link', 'Network to the next unit'])
check('a benchmark runs every test even after one fails', plan['on_fail'] == 'continue')
check('each measured test carries the same-hardware spread rule',
      plan['steps'][0]['pass']['metrics']['cpu_all_cores']['spread'] == 20.0
      and plan['steps'][4]['pass']['metrics']['net_throughput']['spread'] == 20.0
      and plan['steps'][3]['pass']['metrics'] == {})
check('disk read speed is optional (not measurable without direct I/O)',
      plan['steps'][2]['pass']['metrics']['disk_read']['optional'] is True
      and plan['steps'][2]['pass']['metrics']['disk_write']['optional'] is False)
check('the allowed difference is taken from the request',
      benchmark.build_plan(['cpu'], spread='35')['steps'][0]['pass']['metrics']['cpu_one_core']['spread'] == 35.0)
check('plan name lists the chosen tests', benchmark.build_plan(['disk', 'cpu'])['name'] == 'Benchmark: CPU, Disk')
for args, why in ((([],), 'no test chosen'), ((['cpu', 'quantum'],), 'unknown test'),
                  (('cpu',), 'tests that is not a list'), ((['cpu'], 'huge'), 'unknown size'),
                  ((['cpu'], 'quick', 'lots'), 'spread that is not a number'),
                  ((['cpu'], 'quick', 0), 'spread of 0'), ((['cpu'], 'quick', 95), 'spread of 95')):
    try:
        benchmark.build_plan(*args)
        check(f'reject: {why}', False)
    except benchmark.BenchmarkError:
        check(f'reject: {why}', True)

print('== API: RBAC and validation ==')
admin, ah = client_for('admin', 'adminpass123')
admin.post('/api/users', headers=ah, json={'username': 'vera', 'password': 'viewerpass1', 'role': 'viewer'})
viewer, vh = client_for('vera', 'viewerpass1')
a, b = unit('bm-a'), unit('bm-b')
r = viewer.post('/api/benchmarks', headers=vh, json={'tests': ['cpu'], 'node_ids': [a]})
check('viewer cannot start a benchmark', r.status_code == 403, r.status_code)
check('viewer can read the results', viewer.get('/api/benchmarks').status_code == 200)
for body, why in (({'tests': [], 'node_ids': [a]}, 'no test'),
                  ({'tests': ['warp'], 'node_ids': [a]}, 'unknown test'),
                  ({'tests': ['cpu'], 'size': 'huge', 'node_ids': [a]}, 'unknown size'),
                  ({'tests': ['cpu'], 'node_ids': []}, 'no unit')):
    r = admin.post('/api/benchmarks', headers=ah, json=body)
    check(f'400: {why}', r.status_code == 400 and r.get_json().get('error'), r.get_json())
crowd = [unit(f'crowd-{i:02d}', scan=False) for i in range(benchmark.MAX_RING + 1)]
r = admin.post('/api/benchmarks', headers=ah, json={'tests': ['network'], 'node_ids': crowd})
check('network test refuses more units than can be driven at once',
      r.status_code == 400 and 'at most 64' in r.get_json()['error'], r.get_json())
check('nothing was started by the refused requests',
      db.query('SELECT COUNT(*) AS c FROM test_runs', one=True)['c'] == 0)
db.execute("DELETE FROM nodes WHERE name LIKE 'crowd-%'")

print('== a real run: CPU, memory, disk, GPU (none here), network between two units ==')
r = admin.post('/api/benchmarks', headers=ah,
               json={'tests': ['cpu', 'memory', 'disk', 'gpu', 'network'], 'spread': 90,
                     'node_ids': [a, b]})
check('benchmark accepted', r.status_code == 201, r.get_json())
rid = r.get_json()['run_id']
run = db.query('SELECT * FROM test_runs WHERE id=?', (rid,), one=True)
m = cells(rid)
check('every measured test passes on both units; GPU test is N/A without NVIDIA GPUs',
      m == {'bm-a': ['pass', 'pass', 'pass', 'na', 'pass'],
            'bm-b': ['pass', 'pass', 'pass', 'na', 'pass']},
      [m, [dict(x)['detail'] for x in db.query('SELECT detail FROM test_results WHERE run_id=?', (rid,))]])
check('run recorded as a benchmark and passed', run['kind'] == 'benchmark' and run['status'] == 'passed'
      and run['plan_source'] == 'built-in', dict(run))
ma = metrics(rid, 'bm-a')
check('CPU, memory and disk figures stored',
      all(ma.get(k, 0) > 0 for k in ('cpu_one_core', 'cpu_all_cores', 'mem_write', 'mem_read', 'disk_write')), ma)
check('network figures stored for the link to the next unit',
      ma.get('net_throughput', 0) > 0 and ma.get('net_round_trip', -1) >= 0, ma)
out = result(rid, 'bm-a', 4)['output']
check('network test names the unit it sent to', 'to bm-b (127.0.0.1):' in out, out)
check('ring: the last unit sends back to the first', 'to bm-a (127.0.0.1):' in result(rid, 'bm-b', 4)['output'])
check('GPU test says why it does not apply',
      result(rid, 'bm-a', 3)['detail'] == 'does not apply to this unit: no NVIDIA GPU on this unit',
      result(rid, 'bm-a', 3)['detail'])
check('temporary test files removed', not glob.glob('/var/tmp/ccp_bench.*') and not glob.glob('/dev/shm/ccp_bench.*'),
      glob.glob('/var/tmp/ccp_bench.*') + glob.glob('/dev/shm/ccp_bench.*'))
aud = db.query("SELECT * FROM audit WHERE action='benchmark.start' ORDER BY id DESC LIMIT 1", one=True)
check('start audited', aud and 'on 2 unit(s)' in aud['detail'], dict(aud) if aud else None)
check('job recorded', db.query('SELECT kind FROM jobs WHERE id=?', (run['job_id'],), one=True)['kind'] == 'testrun')

print('== network: one unit alone, and one broken link ==')
r = admin.post('/api/benchmarks', headers=ah, json={'tests': ['network'], 'node_ids': [a]})
alone = r.get_json()['run_id']
check('a single unit: network test is N/A',
      cells(alone) == {'bm-a': ['na']}
      and 'needs at least two units' in result(alone, 'bm-a', 0)['detail'], cells(alone))
far = unit('bm-far', address='192.0.2.1')          # TEST-NET: nothing answers there
r = admin.post('/api/benchmarks', headers=ah, json={'tests': ['network'], 'spread': 90,
                                                    'node_ids': [a, far]})
link = r.get_json()['run_id']
bad = result(link, 'bm-a', 0)
check('the unit whose next unit does not answer fails, naming the unit and the port',
      bad['status'] == 'fail' and 'cannot connect to bm-far (192.0.2.1) on TCP port 50617' in bad['output'],
      dict(bad))
check('the other direction of the ring still passes',
      result(link, 'bm-far', 0)['status'] == 'pass', dict(result(link, 'bm-far', 0)))
db.execute('DELETE FROM nodes WHERE id=?', (far,))

print('== over the SSH command line ==')
# No sshd here: a stand-in ssh that runs the remote command line locally (as
# the remote shell would), so the quoting of the long scripts is exercised.
(BIN / 'ssh').write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {TMP}/ssh.argv\n'
                         'for last; do :; done\nexec /bin/sh -c "$last"\n')
os.chmod(BIN / 'ssh', 0o755)
s1, s2 = unit('bm-ssh1'), unit('bm-ssh2')
db.execute("UPDATE nodes SET conn='ssh' WHERE id IN (?,?)", (s1, s2))
r = admin.post('/api/benchmarks', headers=ah, json={
    'tests': ['cpu', 'memory', 'disk', 'network'], 'spread': 90, 'node_ids': [s1, s2]})
srid = r.get_json()['run_id']
check('all four scripts survive the SSH command line and pass on both units',
      cells(srid) == {'bm-ssh1': ['pass'] * 4, 'bm-ssh2': ['pass'] * 4},
      [cells(srid), result(srid, 'bm-ssh1', 3)['output'][-400:]])
argv = pathlib.Path(f'{TMP}/ssh.argv').read_text()
check('the unit is reached with the CCP key as the node user, command wrapped in timeout',
      'root@127.0.0.1' in argv and f'{TMP}/ssh/id_ccp' in argv and 'timeout -k 10 120 /bin/sh -c' in argv,
      argv[:400])
check('network figures stored for the ssh units', metrics(srid, 'bm-ssh1').get('net_throughput', 0) > 0)
db.execute('DELETE FROM nodes WHERE id IN (?,?)', (s1, s2))
os.remove(BIN / 'ssh')

print('== GPU checks and the slow unit, against stand-ins ==')
(BIN / 'nvidia-smi').write_text('''#!/bin/sh
row() { echo "$1, NVIDIA H100, $2, 16, $3, 81559"; }
case "$CCP_UNIT" in
  bm-c) row 0 16 51; row 1 8 55 ;;
  bm-d) row 0 16 51 ;;
  *) row 0 16 51; row 1 16 63 ;;
esac
''')
(BIN / 'sha256sum').write_text(f'#!/bin/sh\n[ "$CCP_UNIT" = bm-slow ] && sleep 4\nexec {REAL_SHA} "$@"\n')
for f in ('nvidia-smi', 'sha256sum'):
    os.chmod(BIN / f, 0o755)
c, d, slow = unit('bm-c'), unit('bm-d'), unit('bm-slow')
r = admin.post('/api/benchmarks', headers=ah, json={'tests': ['cpu', 'gpu'], 'spread': 90,
                                                    'node_ids': [a, b, c, d, slow]})
grid = r.get_json()['run_id']
m = cells(grid)
check('healthy units pass both tests', m['bm-a'] == ['pass', 'pass'] and m['bm-b'] == ['pass', 'pass'], m)
sl = result(grid, 'bm-slow', 0)
check('the slowed-down unit fails the CPU test against identical units',
      sl['status'] == 'fail' and 'below the median' in sl['detail'] and 'other unit(s) with the same hardware' in sl['detail'],
      dict(sl))
gc = result(grid, 'bm-c', 1)
check('a GPU on a reduced PCIe link fails the unit and is named',
      gc['status'] == 'fail' and 'GPU 1 (NVIDIA H100): PCIe link is x8, the card supports x16' in gc['output'], dict(gc))
gd = result(grid, 'bm-d', 1)
check('a GPU that does not answer fails the unit',
      gd['status'] == 'fail' and 'only 1 of the 2 GPUs found by the hardware scan answer' in gd['output'], dict(gd))
ga = metrics(grid, 'bm-a')
check('GPU figures stored: count, hottest GPU, memory',
      ga.get('gpu_count') == 2 and ga.get('gpu_temp_max') == 63 and ga.get('gpu_memory_total') == 159, ga)
check('run failed overall', db.query('SELECT status FROM test_runs WHERE id=?', (grid,), one=True)['status'] == 'failed')
os.remove(BIN / 'sha256sum')

print('== latest result per unit ==')
latest = {u['name']: u for u in benchmark.latest_by_unit()}
check('one row per benchmarked unit still in the inventory',
      set(latest) == {'bm-a', 'bm-b', 'bm-c', 'bm-d', 'bm-slow'}, sorted(latest))
check('values come from the most recent run that measured them',
      latest['bm-a']['values']['cpu_all_cores']['run_id'] == grid
      and latest['bm-a']['values']['net_throughput']['run_id'] == rid
      and latest['bm-a']['run_id'] == grid, latest['bm-a'])
check('a value that broke its limit is marked; other values are not',
      latest['bm-slow']['values']['cpu_one_core']['failed'] is True
      and latest['bm-a']['values']['cpu_all_cores']['failed'] is False
      and latest['bm-slow']['values']['gpu_count']['failed'] is False)
check('a test that failed for a reason that is not a number marks its values',
      latest['bm-c']['values']['gpu_count']['failed'] is True
      and latest['bm-c']['values']['cpu_one_core']['failed'] is False)
check('hardware class carried for grouping', latest['bm-a']['hw_class'].endswith('2× H100'))
api = admin.get('/api/benchmarks').get_json()
check('API returns the same view with its column list',
      [h['name'] for h in api['headline']][:2] == ['cpu_one_core', 'cpu_all_cores']
      and len(api['latest']) == 5, api['headline'])

print('== pages ==')
page = admin.get('/benchmark')
check('benchmark page: launcher, latest results, history',
      page.status_code == 200 and b'Network, unit to unit' in page.data and b'bm-slow' in page.data
      and b'test failed' in page.data and b'Benchmark runs' in page.data, page.status_code)
check('viewer sees the page with the run button disabled',
      b'id="bench-btn" onclick="startBench()" disabled' in viewer.get('/benchmark').data)
check('test-run list names benchmark runs', b'built-in benchmark' in admin.get('/testruns').data)
check('run page links back to the benchmark page', b'\xe2\x86\x90 Benchmark' in admin.get(f'/testruns/{grid}').data)
summary = admin.get(f'/api/testruns/{grid}').get_json()
check('run summary lists the measurements with the comparison',
      summary['run']['kind'] == 'benchmark'
      and any(x['name'] == 'cpu_all_cores' and any(v['flagged'] for v in x['values'])
              for x in summary['measurements']), summary['measurements'][:1])

print(f'\n{ok} passed, {fail} failed')
sys.exit(1 if fail else 0)
