"""Report tests: the fleet view (last test and benchmark verdict per unit),
hardware consistency, the unit and run reports, and the CSV / JSON exports —
on real runs driven through the API on conn='local' units.
"""
import os, sys, csv, io, json, time, tempfile, pathlib

TMP = tempfile.mkdtemp(prefix='ccp_reports_')
SRC = f'{TMP}/sources/lab-tests'
os.environ.update({
    'CCP_DB': f'{TMP}/ccp.db',
    'CCP_FILES_DIR': f'{TMP}/files',
    'CCP_JOBS_DIR': f'{TMP}/jobs',
    'CCP_SSH_KEY': f'{TMP}/ssh/id_ccp',
    'CCP_ANSIBLE_DIRS': SRC,
    'CCP_ADMIN_USER': 'admin',
    'CCP_ADMIN_PASSWORD': 'adminpass123',
    'CCP_TEST_SYNC_JOBS': '1',
    'CCP_MONITOR_INTERVAL': '0',
})
pathlib.Path(f'{TMP}/ssh').mkdir(parents=True)
pathlib.Path(f'{TMP}/ssh/id_ccp').write_text('FAKE\n')
pathlib.Path(f'{TMP}/ssh/id_ccp.pub').write_text('ssh-ed25519 AAAATEST ccp\n')
root = pathlib.Path(SRC)
(root / 'plans').mkdir(parents=True)
(root / 'plans' / 'incoming.yml').write_text('''
name: Incoming check
steps:
  - name: Power supply
    run: |
      [ "$CCP_UNIT" != rack0_sled2_gpu ] || { echo "PSU 2 reports no input"; exit 1; }
  - name: Throughput
    run: echo "CCP_METRIC rate 100 MB/s"
    pass: {metrics: {rate: {spread: 20%}}}
''')
(root / 'plans' / 'strict.yml').write_text('''
name: Strict check
steps:
  - name: Always fails
    run: echo "=HYPERLINK(1)"; exit 4
''')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as ccp                                            # noqa: E402
import benchmark                                             # noqa: E402
import db                                                    # noqa: E402
import monitor                                               # noqa: E402
import reports                                               # noqa: E402
import testplans                                             # noqa: E402
import testrun                                               # noqa: E402

benchmark.SIZES['quick'] = {'cpu': 16, 'mem': 64, 'disk': 32, 'net': 1, 'timeout': '2m'}
SRC_R = str(root.resolve())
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

def unit(name, rack, sled, role, gpus=None, mem_mb=515000, state='managed', conn='local'):
    """gpus=None: no hardware scan."""
    nid = db.execute(
        "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state,"
        "rack,sled,role,topo_source,mac) VALUES (?,?,?,'root',22,?,?,?,?,?,?,'hostname',?)",
        (name, '127.0.0.1', conn, role, int(time.time()), state, rack, sled, role,
         f'aa:bb:cc:00:{rack:02d}:{sled:02d}'))
    if gpus is not None:
        db.execute('INSERT INTO hardware (node_id, cpu_model, cpu_cores, mem_mb, gpu_count, '
                   'gpu_model, os_name, kernel, disks, nics, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (nid, 'Xeon 8480', 112, mem_mb, gpus, 'H100' if gpus else '',
                    'Ubuntu 22.04.4 LTS', '5.15.0-105', 'nvme0n1 1.9TB', 'eno1 10.0.0.9',
                    int(time.time())))
    return nid

def rows_of(resp):
    text = resp.data.decode('utf-8-sig')
    return list(csv.reader(io.StringIO(text)))

g1, g2, g3, g4 = (unit(f'rack0_sled{i}_gpu', 0, i, 'gpu', gpus=4) for i in range(1, 5))
g5 = unit('rack0_sled5_gpu', 0, 5, 'gpu', gpus=3)
g6 = unit('rack0_sled6_gpu', 0, 6, 'gpu')
c1, c2 = unit('rack1_sled1_cpu', 1, 1, 'cpu', gpus=0, mem_mb=257000), unit('rack1_sled2_cpu', 1, 2, 'cpu', gpus=0, mem_mb=257000)
d1 = unit('rack1_sled3_cpu', 1, 3, 'cpu', state='discovered', conn='ssh')

admin, ah = client_for('admin', 'adminpass123')
admin.post('/api/users', headers=ah, json={'username': 'vera', 'password': 'viewerpass1', 'role': 'viewer'})
viewer, vh = client_for('vera', 'viewerpass1')

print('== nothing tested yet ==')
f = reports.fleet()
check('every unit in the inventory is listed, managed or not', len(f['units']) == 9)
check('managed units all count as not tested',
      f['counts'] == {'passed': 0, 'failed': 0, 'incomplete': 0, 'untested': 8, 'managed': 8}, f['counts'])
check('reports page renders before any run', admin.get('/reports').status_code == 200)

print('== runs ==')
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/incoming.yml', 'node_ids': [g1, g2, g3]})
run1 = r.get_json()['run_id']
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/strict.yml', 'node_ids': [g1]})
run2 = r.get_json()['run_id']
# a run that was stopped before rack0_sled4_gpu finished it
plan = testplans.load(SRC_R, 'plans/incoming.yml')
run3 = testrun.create(plan, SRC_R, 'plans/incoming.yml', [{'id': g4, 'name': 'rack0_sled4_gpu'}], 'admin')
db.execute("UPDATE test_results SET status='pass' WHERE run_id=? AND step_idx=0", (run3,))
db.execute("UPDATE test_results SET status='skipped', detail='run stopped by an operator' "
           "WHERE run_id=? AND step_idx=1", (run3,))
db.execute("UPDATE test_runs SET status='stopped', finished_at=? WHERE id=?", (int(time.time()), run3))
r = admin.post('/api/benchmarks', headers=ah, json={'tests': ['cpu'], 'spread': 90, 'node_ids': [c1, c2]})
bench = r.get_json()['run_id']
# a run still in progress on rack1_sled1_cpu
run5 = testrun.create(plan, SRC_R, 'plans/incoming.yml', [{'id': c1, 'name': 'rack1_sled1_cpu'}], 'admin')

print('== fleet: last verdict per unit ==')
f = reports.fleet()
u = {x['name']: x for x in f['units']}
check('counts by the last finished test-plan run of each managed unit',
      f['counts'] == {'passed': 1, 'failed': 2, 'incomplete': 1, 'untested': 4, 'managed': 8}, f['counts'])
check('the most recent run decides: a unit that passed and then failed is failed',
      u['rack0_sled1_gpu']['last_test']['run_id'] == run2
      and u['rack0_sled1_gpu']['last_test']['verdict'] == 'failed', u['rack0_sled1_gpu']['last_test'])
ft = u['rack0_sled2_gpu']['last_test']
check('a failed unit carries its first failed step and the reason',
      ft['verdict'] == 'failed' and ft['failure'] == {
          'step': 1, 'name': 'Power supply',
          'reason': 'exit code 1, expected 0: PSU 2 reports no input'}, ft)
check('passed and incomplete told apart',
      u['rack0_sled3_gpu']['last_test']['verdict'] == 'passed'
      and u['rack0_sled4_gpu']['last_test']['verdict'] == 'incomplete')
check('a run still in progress is not reported as a result',
      u['rack1_sled1_cpu']['last_test'] is None)
check('benchmarks are reported separately from test plans',
      u['rack1_sled1_cpu']['last_benchmark']['run_id'] == bench
      and u['rack1_sled1_cpu']['last_benchmark']['verdict'] == 'passed'
      and u['rack0_sled3_gpu']['last_benchmark'] is None, u['rack1_sled1_cpu']['last_benchmark'])
check('an unmanaged unit is listed but not counted',
      u['rack1_sled3_cpu']['managed'] is False and u['rack1_sled3_cpu']['last_test'] is None)
monitor.sample_all()
u = {x['name']: x for x in reports.fleet()['units']}
check('health comes from monitoring', u['rack1_sled1_cpu']['health'] in monitor.STATUSES
      and u['rack1_sled3_cpu']['health'] == '', u['rack1_sled1_cpu']['health'])

print('== hardware consistency ==')
hw = {g['role']: g for g in reports.hardware_groups(reports.fleet()['units'])}
gpu = hw['gpu']
check('gpu role: the common configuration first, with its units',
      gpu['total'] == 6 and len(gpu['configs'][0]['units']) == 4 and not gpu['configs'][0]['odd']
      and gpu['configs'][0]['hw_class'] == 'Xeon 8480 · 112 CPUs · 512 GB · 4× H100', gpu['configs'][0])
odd = gpu['configs'][1]
check('the unit with a GPU missing is called out with the difference',
      odd['odd'] and [x['name'] for x in odd['units']] == ['rack0_sled5_gpu']
      and odd['differences'] == ['3 GPUs (others: 4)'] and gpu['odd'] == 1, odd)
check('an unscanned unit is listed as such', [x['name'] for x in gpu['unscanned']] == ['rack0_sled6_gpu'])
check('cpu role: all the same, the unmanaged unscanned unit left out',
      hw['cpu']['total'] == 2 and len(hw['cpu']['configs']) == 1 and hw['cpu']['odd'] == 0
      and hw['cpu']['unscanned'] == [], hw['cpu'])
def fake(name, cls, mem=515000, gpus=4):
    return {'id': 1, 'name': name, 'role': 'x', 'managed': True, 'scanned': True, 'hw_class': cls,
            'cpu_model': 'Xeon', 'cpu_cores': 64, 'mem_mb': mem, 'gpu_count': gpus, 'gpu_model': 'H100'}
split = reports.hardware_groups([fake('a', 'A'), fake('b', 'A'), fake('c', 'B', mem=257000), fake('d', 'B', mem=257000)])[0]
check('two equally common configurations: neither is called odd', split['odd'] == 0 and len(split['configs']) == 2, split)
many = reports.hardware_groups([fake(f'u{i}', 'A') for i in range(8)] + [fake('v1', 'B', mem=257000), fake('v2', 'B', mem=257000)])[0]
check('a configuration on a quarter of the units or fewer is called out, with the memory difference',
      many['odd'] == 2 and many['configs'][1]['differences'] == ['256 GB memory (others: 512 GB)'], many['configs'][1])

print('== CSV writer ==')
text = reports.to_csv(['a', 'b', 'c'], [['=1+1', None, 1.5], ['-x', '@y', 'plain, with "quotes"']])
parsed = list(csv.reader(io.StringIO(text)))
check('cells a spreadsheet would run as formulas are neutralised; empty and quoted cells survive',
      parsed == [['a', 'b', 'c'], ["'=1+1", '', '1.5'], ["'-x", "'@y", 'plain, with "quotes"']], parsed)

print('== inventory export ==')
r = viewer.get('/reports/inventory.csv')
inv = rows_of(r)
check('CSV download: attachment, UTF-8 with byte-order mark, header row',
      r.status_code == 200 and r.mimetype == 'text/csv' and r.data.startswith(b'\xef\xbb\xbf')
      and 'attachment; filename="ccp-inventory-' in r.headers['Content-Disposition']
      and inv[0] == reports.INVENTORY_HEADER, r.headers.get('Content-Disposition'))
by = {row[0]: dict(zip(inv[0], row)) for row in inv[1:]}
check('one row per unit with place, hardware and last verdicts',
      len(by) == 9 and by['rack0_sled5_gpu']['gpus'] == '3' and by['rack0_sled5_gpu']['memory_gb'] == '503'
      and by['rack0_sled5_gpu']['rack'] == '0' and by['rack0_sled5_gpu']['sled'] == '5'
      and by['rack0_sled2_gpu']['last_test_verdict'] == 'failed'
      and by['rack0_sled2_gpu']['last_test_plan'] == 'Incoming check'
      and by['rack1_sled2_cpu']['last_benchmark_verdict'] == 'passed'
      and by['rack0_sled6_gpu']['gpus'] == '' and by['rack0_sled6_gpu']['last_test_run'] == '',
      by['rack0_sled5_gpu'])
r = admin.get('/reports/inventory.json')
doc = json.loads(r.data)
check('JSON export carries the same units and counts',
      r.mimetype == 'application/json' and len(doc['units']) == 9 and doc['counts']['failed'] == 2)
aud = db.query("SELECT * FROM audit WHERE action='report.export' ORDER BY id DESC LIMIT 1", one=True)
check('exports are audited', aud and aud['detail'].startswith('ccp-inventory-') and aud['username'] == 'admin',
      dict(aud) if aud else None)
anon = ccp.app.test_client().get('/reports/inventory.csv')
check('exports need a login', anon.status_code in (302, 303, 401), anon.status_code)

print('== run report ==')
run = db.query('SELECT * FROM test_runs WHERE id=?', (run1,), one=True)
rep = reports.run_report(run)
check('counts and a verdict per unit',
      rep['counts'] == {'passed': 2, 'failed': 1, 'incomplete': 0, 'running': 0}
      and {x['name']: x['verdict'] for x in rep['units']} == {
          'rack0_sled1_gpu': 'passed', 'rack0_sled2_gpu': 'failed', 'rack0_sled3_gpu': 'passed'}, rep['counts'])
bad = next(x for x in rep['units'] if x['name'] == 'rack0_sled2_gpu')
check('every failure of a unit listed with step and reason',
      bad['failures'] == [{'step': 1, 'name': 'Power supply',
                           'reason': 'exit code 1, expected 0: PSU 2 reports no input'}], bad['failures'])
check('measurements grouped by hardware for the table',
      len(rep['measure_groups']) == 1 and [n for n, _ in rep['measure_groups'][0]['units']]
      == ['rack0_sled1_gpu', 'rack0_sled3_gpu'], rep['measure_groups'])
page = admin.get(f'/reports/runs/{run1}')
check('run report page: verdict, failed units with reasons, matrix, measurements, plan',
      page.status_code == 200 and b'Units that failed' in page.data and b'PSU 2 reports no input' in page.data
      and b'Results by unit and step' in page.data and b'Measurements' in page.data
      and b'What was run' in page.data and b'2 passed, 1 failed' in page.data, page.status_code)
check('unknown run → 404 for the page and every export',
      all(admin.get(p).status_code == 404 for p in (
          '/reports/runs/9999', '/reports/runs/9999/results.csv',
          '/reports/runs/9999/measurements.csv', '/reports/runs/9999/report.json')))
res = rows_of(admin.get(f'/reports/runs/{run1}/results.csv'))
check('results CSV: one row per unit and step',
      res[0] == reports.RESULTS_HEADER and len(res) == 1 + 3 * 2
      and ['rack0_sled2_gpu', '1', 'Power supply', 'fail', '1',
           'exit code 1, expected 0: PSU 2 reports no input'] == res[3][2:8], res[:4])
check('a held step is in the export as skipped with the reason',
      res[4][5] == 'skipped' and 'held: failed step 1' in res[4][7], res[4])
met = rows_of(admin.get(f'/reports/runs/{run1}/measurements.csv'))
check('measurements CSV: value, hardware, median of the other units, limit flag',
      met[0] == reports.METRICS_HEADER and len(met) == 3
      and met[1][1] == 'rack0_sled1_gpu' and met[1][5:11] == ['rate', '100', 'MB/s', '100', '0', 'no'], met[1])
doc = json.loads(admin.get(f'/reports/runs/{run1}/report.json').data)
check('run JSON: run, steps, units with failures, measurements',
      doc['run']['id'] == run1 and len(doc['steps']) == 2 and doc['counts']['failed'] == 1
      and doc['measurements'][0]['name'] == 'rate' and 'measure_groups' not in doc, list(doc))
check('benchmark runs have a report too',
      b'built-in benchmark' in admin.get(f'/reports/runs/{bench}').data)

print('== unit report ==')
ur = reports.unit_report(g1)
check('unit report: history newest first with the failure, hardware, health',
      [x['run_id'] for x in ur['runs']] == [run2, run1] and ur['runs'][0]['failure']['name'] == 'Always fails'
      and ur['unit']['hw_class'].endswith('4× H100') and ur['health'] is not None, ur['runs'])
check('unit report carries the latest benchmark figures',
      reports.unit_report(c1)['benchmark']['values']['cpu_all_cores']['run_id'] == bench
      and reports.unit_report(g1)['benchmark'] is None)
check('unknown unit → None / 404', reports.unit_report(9999) is None
      and admin.get('/reports/units/9999').status_code == 404)
page = viewer.get(f'/reports/units/{g1}')
check('unit report page: identity, hardware, health, history',
      page.status_code == 200 and b'aa:bb:cc:00:00:01' in page.data and b'Xeon 8480' in page.data
      and b'Strict check' in page.data and b'Always fails' in page.data and b'Health now' in page.data,
      page.status_code)
check('benchmark figures on the page', b'CPU, all cores' in admin.get(f'/reports/units/{c1}').data)
page = admin.get(f'/reports/units/{g6}')
check('a unit without a scan says so', b'No hardware scan yet' in page.data and b'has not been in a test run' in page.data)
check('an unmanaged unit says it is not monitored', b'Not monitored' in admin.get(f'/reports/units/{d1}').data)

print('== pages that link to reports ==')
page = viewer.get('/reports')
check('reports page: counts, units with failure reasons, hardware consistency, exports',
      page.status_code == 200 and b'Power supply' in page.data and b'3 GPUs (others: 4)' in page.data
      and b'Hardware consistency' in page.data and b'/reports/inventory.csv' in page.data
      and f'/reports/runs/{run1}/results.csv'.encode() in page.data, page.status_code)
check('dashboard shows verification counts', b'Verification' in admin.get('/').data
      and b'Managed units by the result of their most recent test-plan run' in admin.get('/').data)
check('run page links to its report', f'/reports/runs/{run1}'.encode() in admin.get(f'/testruns/{run1}').data)
check('monitoring unit page links to the unit report',
      f'/reports/units/{g1}'.encode() in admin.get(f'/monitoring/{g1}').data)

print(f'\n{ok} passed, {fail} failed')
sys.exit(1 if fail else 0)
