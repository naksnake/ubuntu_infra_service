"""Monitoring tests: probe output parsing, health rules, a real probe of a
conn='local' unit, an unreachable ssh unit (stand-in ssh), storage and
pruning, the API (RBAC) and the pages that show health.
"""
import os, sys, time, json, tempfile, pathlib

TMP = tempfile.mkdtemp(prefix='ccp_monitoring_')
os.environ.update({
    'CCP_DB': f'{TMP}/ccp.db',
    'CCP_FILES_DIR': f'{TMP}/files',
    'CCP_JOBS_DIR': f'{TMP}/jobs',
    'CCP_SSH_KEY': f'{TMP}/ssh/id_ccp',
    'CCP_ANSIBLE_DIRS': f'{TMP}/ansible',
    'CCP_ADMIN_USER': 'admin',
    'CCP_ADMIN_PASSWORD': 'adminpass123',
    'CCP_TEST_SYNC_JOBS': '1',
    'CCP_MONITOR_INTERVAL': '60',
    'CCP_MONITOR_RETENTION_HOURS': '2',
})
pathlib.Path(f'{TMP}/ssh').mkdir(parents=True)
pathlib.Path(f'{TMP}/ssh/id_ccp').write_text('FAKE\n')
pathlib.Path(f'{TMP}/ssh/id_ccp.pub').write_text('ssh-ed25519 AAAATEST ccp\n')
# No sshd here: a stand-in ssh that behaves like a host that does not answer.
BIN = pathlib.Path(f'{TMP}/bin')
BIN.mkdir()
(BIN / 'ssh').write_text('#!/bin/sh\necho "ssh: connect to host 10.9.9.9 port 22: '
                         'No route to host" >&2\nexit 255\n')
os.chmod(BIN / 'ssh', 0o755)
os.environ['PATH'] = f'{BIN}:' + os.environ['PATH']

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as ccp                                            # noqa: E402
import db                                                    # noqa: E402
import monitor                                               # noqa: E402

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

def node(name, state='managed', conn='local', groups='', address='127.0.0.1'):
    return db.execute(
        "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state) "
        "VALUES (?,?,?,'root',22,?,?,?)", (name, address, conn, groups, int(time.time()), state))

GPU_NODE = '''motd noise before the markers
CCP_PROBE_BEGIN
uptime_s=864000
load=3.50|2.10|1.05
cpus=64
cpu_pct=42.5
mem_kb=528000000|132000000
disk=/|40|960000000|384000000
disk=/data|96|3840000000|3686400000
failed_units=2
temp_mc=61000
gpu_tool=1
gpu=0, NVIDIA H100, 98, 70000, 81559, 71, 612.4
gpu=1, NVIDIA H100, 0, 12, 81559, 34, 71.0
gpu=2, NVIDIA H100, [N/A], 12, 81559, 93, [N/A]
CCP_PROBE_END
'''

print('== probe parsing ==')
m = monitor.parse_probe(GPU_NODE)
check('headline numbers parsed', m['cpus'] == 64 and m['cpu_pct'] == 42.5 and m['load1'] == 3.5
      and m['uptime_s'] == 864000 and m['failed_units'] == 2 and m['temp_c'] == 61.0, m)
check('memory used derived from total and available',
      m['mem_pct'] == 75.0 and m['mem_total_mb'] == 515625 and m['mem_used_mb'] == 386719, m)
check('fullest filesystem reported', m['disk_pct'] == 96 and len(m['disks']) == 2
      and m['disks'][1]['mount'] == '/data', m['disks'])
check('per-GPU rows; unsupported fields become empty, not zero',
      len(m['gpus']) == 3 and m['gpus'][2]['util'] is None and m['gpus'][2]['power'] is None
      and m['gpus'][0]['power'] == 612.4, m['gpus'])
check('GPU roll-ups: mean utilisation over GPUs that report it, hottest, total power',
      m['gpu_util'] == 49.0 and m['gpu_temp'] == 93 and m['gpu_power'] == 683.4, m)
check('output cut off before the end marker is not a reading',
      monitor.parse_probe('CCP_PROBE_BEGIN\ncpus=4\n') is None)
bare = monitor.parse_probe('CCP_PROBE_BEGIN\ncpus=2\nCCP_PROBE_END\n')
check('a minimal unit still parses', bare['cpus'] == 2 and bare['gpus'] == []
      and 'mem_pct' not in bare and not bare['gpu_tool'], bare)

print('== health rules ==')
st, why = monitor.evaluate(m, expected_gpus=4)
check('critical: a full disk, a hot GPU and a missing GPU are all named',
      st == 'crit' and any('/data is 96% full' in w for w in why)
      and any('GPU 2 at 93' in w for w in why)
      and any('only 3 of 4 GPUs answer' in w for w in why), why)
check('warning-level findings listed too', any('2 systemd units failed' in w for w in why), why)
st, why = monitor.evaluate(bare, expected_gpus=0)
check('nothing wrong → ok with no reasons', st == 'ok' and why == [], (st, why))
st, why = monitor.evaluate(bare, expected_gpus=8)
check('GPUs expected but no driver tool → critical',
      st == 'crit' and 'nvidia-smi is missing (8 GPUs expected)' in why[0], why)
st, why = monitor.evaluate({'disks': [{'mount': '/', 'pct': 88}], 'mem_pct': 50}, 0)
check('one warning → warn', st == 'warn' and why == ['/ is 88% full'], (st, why))
check('busy CPU alone is not a fault',
      monitor.evaluate({'cpu_pct': 100, 'load1': 300, 'cpus': 64, 'disks': []}, 0)[0] == 'ok')

print('== a round over the inventory ==')
a = node('unit-a', groups='gpu')
down = node('unit-down', conn='ssh', address='10.9.9.9', groups='gpu,lab')
node('unit-new', state='discovered', conn='ssh', address='10.9.9.8')
n = monitor.sample_all()
check('only managed units are probed', n == 2, n)
ha = db.query('SELECT * FROM node_health WHERE node_id=?', (a,), one=True)
ma = json.loads(ha['metrics_json'])
check('local unit probed for real', ha['status'] in ('ok', 'warn', 'crit')
      and ma['cpus'] >= 1 and ma.get('mem_pct') is not None and ma.get('cpu_pct') is not None,
      dict(ha))
hd = db.query('SELECT * FROM node_health WHERE node_id=?', (down,), one=True)
check('unit that does not answer is down, with ssh\'s own reason',
      hd['status'] == 'down' and 'No route to host' in hd['issues'], dict(hd))
check('lifecycle state untouched by monitoring',
      db.query('SELECT state FROM nodes WHERE id=?', (down,), one=True)['state'] == 'managed')
s = db.query('SELECT * FROM node_samples WHERE node_id=?', (down,))
check('down sample stored without readings', len(s) == 1 and s[0]['up'] == 0 and s[0]['cpu_pct'] is None)

since = ha['since']
db.execute('UPDATE node_health SET since=since-500, checked_at=checked_at-500')
db.execute('UPDATE node_samples SET ts=ts-500')
monitor.sample_all()
check('status unchanged → "since" kept; a second sample added',
      db.query('SELECT since FROM node_health WHERE node_id=?', (a,), one=True)['since'] == since - 500
      and len(db.query('SELECT 1 FROM node_samples WHERE node_id=?', (a,))) == 2)
db.execute('UPDATE node_samples SET ts=ts-3*3600 WHERE ts < ?', (int(time.time()) - 100,))
monitor.sample_all()
check('samples older than the retention are pruned',
      len(db.query('SELECT 1 FROM node_samples WHERE node_id=?', (a,))) == 2)
db.execute("UPDATE nodes SET state='failed' WHERE id=?", (down,))
monitor.sample_all()
check('a unit that leaves the managed set has no current health',
      db.query('SELECT 1 FROM node_health WHERE node_id=?', (down,), one=True) is None)
db.execute("UPDATE nodes SET state='managed' WHERE id=?", (down,))
monitor.sample_all()

print('== overview ==')
db.execute("INSERT INTO hardware (node_id, cpu_cores, mem_mb, gpu_count, gpu_model, updated_at) "
           "VALUES (?,?,?,?,?,?)", (down, 64, 515000, 8, 'NVIDIA H100', int(time.time())))
o = monitor.overview()
check('counts per status', o['summary']['down'] == 1 and o['summary']['total'] == 2
      and o['summary']['ok'] + o['summary']['warn'] + o['summary']['crit'] == 1, o['summary'])
check('capacity counts only units that answer', o['capacity']['up'] == 1
      and o['capacity']['units'] == 2 and o['capacity']['gpus'] == 0
      and o['capacity']['cpus'] == ma['cpus'], o['capacity'])
g = {x['name']: x for x in o['groups']}
check('group roll-up: a unit counts in each of its groups, worst status shown',
      set(g) == {'gpu', 'lab'} and g['gpu']['units'] == 2 and g['gpu']['up'] == 1
      and g['gpu']['worst'] == 'down' and g['lab']['units'] == 1, g)
db.execute('UPDATE node_health SET checked_at=checked_at-3600 WHERE node_id=?', (a,))
o = monitor.overview()
stale = [x for x in o['nodes'] if x['id'] == a][0]
check('an old reading is shown as "no data", not as healthy',
      stale['status'] == 'unknown' and 'last checked 60 min ago' in stale['issues'][0], stale)
monitor.sample_all()

print('== API and pages ==')
admin, ah = client_for('admin', 'adminpass123')
admin.post('/api/users', headers=ah, json={'username': 'vera', 'password': 'viewerpass1', 'role': 'viewer'})
viewer, vh = client_for('vera', 'viewerpass1')
r = viewer.get('/api/monitor')
check('viewer can read monitoring', r.status_code == 200 and len(r.get_json()['nodes']) == 2)
check('viewer cannot trigger a round',
      viewer.post('/api/monitor/refresh', headers=vh).status_code == 403)
before = db.query('SELECT checked_at FROM node_health WHERE node_id=?', (a,), one=True)['checked_at']
db.execute('UPDATE node_health SET checked_at=checked_at-30')
r = admin.post('/api/monitor/refresh', headers=ah)
after = db.query('SELECT checked_at FROM node_health WHERE node_id=?', (a,), one=True)['checked_at']
check('operator "check now" runs a round', r.status_code == 202 and after >= before, (before, after))
check('anonymous gets 401', ccp.app.test_client().get('/api/monitor').status_code == 401)
r = admin.get(f'/api/monitor/nodes/{a}?hours=1')
d = r.get_json()
check('unit detail: latest reading and history, oldest first',
      r.status_code == 200 and d['health']['metrics']['cpus'] == ma['cpus']
      and len(d['samples']) >= 2 and d['samples'][0]['ts'] <= d['samples'][-1]['ts'], d)
check('unknown unit → 404', admin.get('/api/monitor/nodes/9999').status_code == 404
      and admin.get('/monitoring/9999').status_code == 404)
check('bad hours → 400', admin.get(f'/api/monitor/nodes/{a}?hours=x').status_code == 400)
check('monitoring pages render', admin.get('/monitoring').status_code == 200
      and b'unit-a' in admin.get(f'/monitoring/{a}').data)
r = admin.get('/')
check('dashboard shows health counts', b'Health of managed units' in r.data and b'Unreachable' in r.data)
db.execute('UPDATE nodes SET rack=0, sled=1 WHERE id=?', (down,))
r = admin.get('/rack')
check('rack view marks the unreachable unit', b'sled-health' in r.data and b'Unreachable' in r.data)
admin.delete(f'/api/nodes/{down}', headers=ah)
check('deleting a unit removes its health and history',
      db.query('SELECT 1 FROM node_health WHERE node_id=?', (down,), one=True) is None
      and db.query('SELECT 1 FROM node_samples WHERE node_id=?', (down,), one=True) is None)
check('sampler does not start in the synchronous test mode', monitor.start() is False)

print(f'\n{ok} passed, {fail} failed')
sys.exit(1 if fail else 0)
