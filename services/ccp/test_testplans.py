"""Test-plan tests: plan file parsing and validation, path containment, and the
run engine end to end on conn='local' units — shell steps (exit code and output
rules, peers, hold/continue), an ansible step judged from the play recap, the
API (RBAC, busy units, stop) and the restart reaper.
"""
import os, sys, time, json, subprocess, tempfile, pathlib

TMP = tempfile.mkdtemp(prefix='ccp_testplans_')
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
})
pathlib.Path(f'{TMP}/ssh').mkdir(parents=True)
pathlib.Path(f'{TMP}/ssh/id_ccp').write_text('FAKE\n')
pathlib.Path(f'{TMP}/ssh/id_ccp.pub').write_text('ssh-ed25519 AAAATEST ccp\n')

root = pathlib.Path(SRC)
(root / 'plans').mkdir(parents=True)
(root / 'playbooks').mkdir()
MARK = f'{TMP}/marks'
pathlib.Path(MARK).mkdir()

(root / 'plans' / 'basic.yml').write_text(f'''
name: Basic check
description: Three shell steps
steps:
  - name: Says ok
    run: echo ok-$CCP_UNIT
    pass:
      output_match: '^ok-unit'
  - name: Unit b fails here
    run: test "$CCP_UNIT" != unit-b
    timeout: 1m
  - name: Leaves a mark
    run: touch {MARK}/$CCP_UNIT; echo peers=$CCP_PEER_NAMES
''')
(root / 'plans' / 'keepgoing.yml').write_text(f'''
name: Keep going
on_fail: continue
steps:
  - name: Always fails
    run: echo boom; exit 3
  - name: Still runs
    run: touch {MARK}/cont-$CCP_UNIT
''')
(root / 'plans' / 'rules.yml').write_text('''
name: Rules
on_fail: continue
steps:
  - name: Expected non-zero
    run: exit 7
    pass: {exit_code: 7}
  - name: Forbidden text
    run: echo "GPU error Xid 79"
    pass: {output_not_match: 'Xid'}
  - name: Times out
    run: |
      echo printed-before-the-limit
      sleep 47 & sleep 48
    timeout: 1
  - name: Exits 124 by itself
    run: exit 124
''')
(root / 'plans' / 'measure.yml').write_text('''
name: Measure
on_fail: continue
steps:
  - name: Throughput
    run: |
      case $CCP_UNIT in m-slow) v=60 ;; m-odd) v=10 ;; *) v=100 ;; esac
      echo "CCP_METRIC rate $v MB/s"
      echo "CCP_METRIC temp 41.5 C"
      echo "next=$CCP_NEXT_NAME/$CCP_NEXT gpus=$CCP_GPUS"
    pass:
      metrics:
        rate: {min: 5, spread: 20%}
        temp: {max: 90, better: lower}
  - name: GPU only
    run: |
      [ "$CCP_GPUS" -gt 0 ] || { echo "no GPU expected here"; exit 77; }
      echo "CCP_METRIC gpus $CCP_GPUS"
  - name: Below the floor
    run: echo "CCP_METRIC rate 3"
    pass: {metrics: {rate: {min: 5}}}
  - name: Forgot to report
    run: "true"
    pass: {metrics: {rate: {min: 5}}}
''')
(root / 'plans' / 'notapplicable.yml').write_text(f'''
name: Not applicable
steps:
  - name: Does not apply
    run: exit 77
  - name: Still runs afterwards
    run: touch {MARK}/na-$CCP_UNIT
  - name: Here 77 is the expected code
    run: exit 77
    pass: {{exit_code: 77}}
''')
(root / 'plans' / 'play.yml').write_text('''
name: With a playbook
steps:
  - name: Marker
    run: "true"
  - name: Playbook step
    playbook: playbooks/check.yml
    extra_vars: {bad_unit: unit-b}
    timeout: 5m
''')
(root / 'playbooks' / 'check.yml').write_text('''---
- name: check
  hosts: all
  gather_facts: false
  tasks:
    - name: fails on the bad unit
      ansible.builtin.fail:
        msg: this unit is bad
      when: inventory_hostname == bad_unit
''')
(root / 'plans' / 'remote.yml').write_text('''
name: Remote
steps:
  - name: As root
    sudo: true
    run: echo "unit=$CCP_UNIT addr=$CCP_ADDR it's quoted"
''')
# No sshd in the test environment: stand-ins for ssh and sudo record how they
# were called and then run the remote command the way sshd would (through a
# shell), so the command line and its quoting are exercised for real.
BIN = pathlib.Path(f'{TMP}/bin')
BIN.mkdir()
(BIN / 'ssh').write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {TMP}/ssh.argv\n'
                         'for last; do :; done\nexec /bin/sh -c "$last"\n')
(BIN / 'sudo').write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > {TMP}/sudo.argv\n'
                          '[ "$1" = -n ] && shift\nexec "$@"\n')
for f in ('ssh', 'sudo'):
    os.chmod(BIN / f, 0o755)
os.environ['PATH'] = f'{BIN}:' + os.environ['PATH']
(root / 'plans' / 'broken.yml').write_text('name: Broken\nsteps:\n  - name: x\n    kind: telepathy\n')
(root / 'plans' / 'notyaml.yml').write_text('name: [unclosed\n')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as ccp                                            # noqa: E402
import ansible_sources                                       # noqa: E402
import db                                                    # noqa: E402
import executor                                              # noqa: E402
import testplans                                             # noqa: E402
import testrun                                               # noqa: E402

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

def node(name, state='managed', conn='local'):
    return db.execute(
        "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state) "
        "VALUES (?,?,?,'root',22,'',?,?)", (name, '127.0.0.1', conn, int(time.time()), state))

def cells(run_id):
    """{unit: [status per step]}"""
    out = {}
    for r in db.query('SELECT * FROM test_results WHERE run_id=? ORDER BY node_name, step_idx', (run_id,)):
        out.setdefault(r['node_name'], []).append(r['status'])
    return out

def result(run_id, unit, step):
    return db.query('SELECT * FROM test_results WHERE run_id=? AND node_name=? AND step_idx=?',
                    (run_id, unit, step), one=True)

print('== plan files ==')
plans = {p['path']: p for p in testplans.list_plans()}
check('all plan files listed', set(plans) == {
    'plans/basic.yml', 'plans/keepgoing.yml', 'plans/rules.yml', 'plans/play.yml',
    'plans/measure.yml', 'plans/notapplicable.yml',
    'plans/remote.yml', 'plans/broken.yml', 'plans/notyaml.yml',
    'plans/system-check.yml'}, sorted(plans))      # the last one ships with CCP
b = plans['plans/basic.yml']
check('valid plan normalised', b['error'] == '' and b['name'] == 'Basic check'
      and [s['kind'] for s in b['steps']] == ['shell'] * 3 and b['on_fail'] == 'hold', b)
check('duration parsed (1m → 60 s) and default applied',
      b['steps'][1]['timeout'] == 60 and b['steps'][0]['timeout'] == testplans.DEFAULT_STEP_TIMEOUT)
check('pass rule described in plain words',
      'output matches /^ok-unit/' in b['steps'][0]['expect'], b['steps'][0]['expect'])
check('ansible step resolves its playbook inside the source',
      plans['plans/play.yml']['steps'][1]['playbook_path'] == f'{SRC_R}/playbooks/check.yml',
      plans['plans/play.yml']['steps'])
check('extra_vars written as a YAML mapping reach ansible as JSON',
      json.loads(plans['plans/play.yml']['steps'][1]['extra_vars']) == {'bad_unit': 'unit-b'},
      plans['plans/play.yml']['steps'][1])
try:
    testplans.validate({'name': 'n', 'steps': [{'run': 'x', 'timout': '1m'}]}, SRC_R)
    check('misspelt key named in the error', False)
except testplans.PlanError as exc:
    check('misspelt key named in the error', "'timout'" in str(exc), str(exc))
check('unknown step kind reported, plan not runnable',
      'kind must be one of' in plans['plans/broken.yml']['error'], plans['plans/broken.yml']['error'])
check('invalid YAML reported', 'not valid YAML' in plans['plans/notyaml.yml']['error'])

for doc, why in (
        ({'steps': [{'run': 'x'}]}, 'name is required'),
        ({'name': 'n', 'steps': []}, 'empty steps'),
        ({'name': 'n', 'steps': [{'name': 's'}]}, 'shell step without run'),
        ({'name': 'n', 'steps': [{'run': 'x', 'timeout': '3 weeks'}]}, 'bad duration'),
        ({'name': 'n', 'steps': [{'run': 'x', 'pass': {'output_match': '('}}]}, 'bad regex'),
        ({'name': 'n', 'steps': [{'run': 'x', 'pass': {'exit': 0}}]}, 'unknown pass rule'),
        ({'name': 'n', 'steps': [{'run': 'x', 'pas': {'output_match': 'ok'}}]}, 'misspelt step key'),
        ({'name': 'n', 'steps': [{'run': 'x', 'playbook': 'playbooks/check.yml'}]},
         'shell and ansible keys mixed in one step'),
        ({'name': 'n', 'onfail': 'continue', 'steps': [{'run': 'x'}]}, 'misspelt plan key'),
        ({'name': 'n', 'steps': [{'run': 'x', 'sudo': 'no'}]}, 'sudo that is not true/false'),
        ({'name': 'n', 'steps': [{'playbook': 'playbooks/check.yml', 'extra_vars': [1]}]},
         'extra_vars that is a list'),
        ({'name': 'n', 'steps': [{'playbook': '../../etc/x.yml'}]}, 'playbook escapes source'),
        ({'name': 'n', 'on_fail': 'explode', 'steps': [{'run': 'x'}]}, 'bad on_fail')):
    try:
        testplans.validate(doc, SRC_R)
        check(f'reject: {why}', False)
    except testplans.PlanError:
        check(f'reject: {why}', True)

for bad_src, bad_rel in ((SRC_R, '../plans/basic.yml'), (SRC_R, 'playbooks/check.yml'),
                         (SRC_R, 'plans/nope.yml'), ('/etc', 'plans/basic.yml'),
                         (SRC_R, 'plans/../../../etc/passwd.yml')):
    try:
        testplans.load(bad_src, bad_rel)
        check(f'reject plan path {bad_rel}', False)
    except testplans.PlanError:
        check(f'reject plan path {bad_rel}', True)

EXAMPLES = str((pathlib.Path(__file__).resolve().parents[2]
                / 'docs/ccp/verification-plan-examples/lab-tests'))
ansible_sources.ANSIBLE_DIRS.append(EXAMPLES)
shipped = [p for p in testplans.list_plans() if p['source'] == EXAMPLES]
ansible_sources.ANSIBLE_DIRS.remove(EXAMPLES)
check('shipped example plans are all valid',
      len(shipped) >= 3 and not any(p['error'] for p in shipped),
      [(p['path'], p['error']) for p in shipped])

print('== run: shell steps, hold on failure, peers ==')
admin, ah = client_for('admin', 'adminpass123')
a, bb, c = node('unit-a'), node('unit-b'), node('unit-c')
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/basic.yml', 'node_ids': [a, bb, c]})
check('run accepted', r.status_code == 201, r.get_json())
rid = r.get_json()['run_id']
run = db.query('SELECT * FROM test_runs WHERE id=?', (rid,), one=True)
check('run failed overall because one unit failed', run['status'] == 'failed', run['status'])
check('job recorded and linked', run['job_id'] == r.get_json()['job_id']
      and db.query('SELECT kind FROM jobs WHERE id=?', (run['job_id'],), one=True)['kind'] == 'testrun')
m = cells(rid)
check('unit-a and unit-c pass every step', m['unit-a'] == ['pass'] * 3 and m['unit-c'] == ['pass'] * 3, m)
check('unit-b: pass, fail, then held out of step 3', m['unit-b'] == ['pass', 'fail', 'skipped'], m)
check('held unit never ran the later step',
      os.path.exists(f'{MARK}/unit-a') and not os.path.exists(f'{MARK}/unit-b'))
fb = result(rid, 'unit-b', 1)
check('failure records exit code and reason',
      fb['exit_code'] == 1 and 'exit code 1, expected 0' in fb['detail'], dict(fb))
check('skip records which step held the unit',
      'held: failed step 2' in result(rid, 'unit-b', 2)['detail'])
check('output saved with the result', 'ok-unit-a' in result(rid, 'unit-a', 0)['output'])
peers = result(rid, 'unit-a', 2)['output']
check('a step sees the other units still in the run (not the held one)',
      'unit-c' in peers and 'unit-b' not in peers and 'unit-a' not in peers.split('=')[1], peers)
log = executor.job_log(run['job_id'])
check('job log has one stage per step and a verdict per unit',
      '##STAGE## 2/3 Unit b fails here' in log and '##STAGE-END## 2/3 FAILED' in log
      and '===== unit-b (127.0.0.1, local) | STATUS: FAILED =====' in log, log[-600:])
check('plan snapshotted into the run', json.loads(run['plan_json'])['steps'][0]['run'] == 'echo ok-$CCP_UNIT')
aud = db.query("SELECT * FROM audit WHERE action='testrun.start' ORDER BY id DESC LIMIT 1", one=True)
check('start audited', aud and 'Basic check on 3 unit(s)' in aud['detail'], dict(aud) if aud else None)

print('== run: on_fail continue, pass rules, timeout ==')
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/keepgoing.yml', 'node_ids': [a]})
rid2 = r.get_json()['run_id']
check('continue: later step still runs after a failure',
      cells(rid2)['unit-a'] == ['fail', 'pass'] and os.path.exists(f'{MARK}/cont-unit-a'), cells(rid2))
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/rules.yml', 'node_ids': [a]})
rid3 = r.get_json()['run_id']
check('expected non-zero exit code passes; forbidden output and timeout fail',
      cells(rid3)['unit-a'] == ['pass', 'fail', 'fail', 'fail'], cells(rid3))
check('forbidden output named in the reason', 'must not appear' in result(rid3, 'unit-a', 1)['detail'])
to = result(rid3, 'unit-a', 2)
check('timeout named in the reason, no exit code recorded',
      'timed out after 1s' in to['detail'] and to['exit_code'] is None, dict(to))
check('output printed before the timeout is kept',
      'printed-before-the-limit' in to['output'] and 'timed out after 1s' in to['output'], to['output'])
left = subprocess.run(['pgrep', '-af', 'sleep 4[78]'], capture_output=True, text=True).stdout
check('timed-out command and its background children are not left running', left == '', left)
own = result(rid3, 'unit-a', 3)
check('a command that exits 124 by itself is not reported as a timeout',
      own['exit_code'] == 124 and 'exit code 124, expected 0' in own['detail'], dict(own))

print('== run: ansible step judged per unit from the recap ==')
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/play.yml', 'node_ids': [a, bb]})
rid4 = r.get_json()['run_id']
m = cells(rid4)
check('playbook: good unit passes, bad unit fails', m == {'unit-a': ['pass', 'pass'],
                                                          'unit-b': ['pass', 'fail']}, m)
fb4 = result(rid4, 'unit-b', 1)
check('playbook failure reason from recap', 'task(s) failed' in fb4['detail'], fb4['detail'])
check('failed cell names the task that failed and keeps the recap line',
      'TASK [' in fb4['output'] and 'fatal: [unit-b]' in fb4['output']
      and 'failed=1' in fb4['output'], fb4['output'])
check('passing unit carries no other unit\'s failure and no run-level exit code',
      'unit-b' not in result(rid4, 'unit-a', 1)['output']
      and result(rid4, 'unit-a', 1)['exit_code'] is None, dict(result(rid4, 'unit-a', 1)))
ft = testrun.failed_tasks(
    'TASK [Check GPUs] ****\nok: [u1]\nfatal: [u2]: FAILED! => \n    msg: 7 of 8 GPUs\n\n'
    'TASK [Optional] ****\nfatal: [u1]: FAILED! => \n    msg: nope\n...ignoring\n'
    'TASK [Reach] ****\nfatal: [u3]: UNREACHABLE! => \n    msg: no route\n')
check('failed tasks: task name, message, ignored failures marked, unreachable included',
      'TASK [Check GPUs]' in ft['u2'] and '7 of 8 GPUs' in ft['u2']
      and 'ignored by the playbook' in ft['u1'] and 'no route' in ft['u3'], ft)
v = testrun.recap_verdicts('PLAY RECAP ***\nu1 : ok=2 changed=0 unreachable=1 failed=0\n', ['u1', 'u2'])
check('recap: unreachable fails, missing unit fails',
      v['u1'][0] is False and 'unreachable' in v['u1'][1] and v['u2'][0] is False, v)

print('== run: ssh unit, sudo for a non-root user ==')
rs = db.execute(
    "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state) "
    "VALUES ('unit-ssh','10.9.9.9','ssh','labuser',2222,'',?,'managed')", (int(time.time()),))
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/remote.yml', 'node_ids': [rs]})
rid5 = r.get_json()['run_id']
argv = pathlib.Path(f'{TMP}/ssh.argv').read_text().split('\n')
check('ssh called with the CCP key, port and user@address',
      f'{TMP}/ssh/id_ccp' in argv and '2222' in argv and 'labuser@10.9.9.9' in argv
      and 'BatchMode=yes' in argv and 'ServerAliveInterval=30' in argv, argv)
limit = str(testplans.DEFAULT_STEP_TIMEOUT)
check('non-root user: sudo -n, then the time limit enforced on the unit, then /bin/sh -c',
      f'\nsudo -n timeout -k 10 {limit} /bin/sh -c ' in '\n'.join(argv)
      and pathlib.Path(f'{TMP}/sudo.argv').read_text().split('\n')[:7]
      == ['-n', 'timeout', '-k', '10', limit, '/bin/sh', '-c'], argv[-3:])
out5 = result(rid5, 'unit-ssh', 0)
check('remote script ran with its environment and quoting intact',
      out5['status'] == 'pass' and "unit=unit-ssh addr=10.9.9.9 it's quoted" in out5['output'], dict(out5))

print('== API: targeting, RBAC, busy units, stop ==')
un = node('unit-new', state='discovered', conn='ssh')
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/basic.yml', 'node_ids': [un]})
check('unmanaged unit refused', r.status_code == 400 and 'not managed' in r.get_json()['error'], r.get_json())
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/broken.yml', 'node_ids': [a]})
check('unusable plan refused with its error', r.status_code == 400 and 'kind must be' in r.get_json()['error'])
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': '../x.yml', 'node_ids': [a]})
check('plan path traversal refused', r.status_code == 400)
admin.post('/api/users', headers=ah, json={'username': 'vera', 'password': 'viewerpass1', 'role': 'viewer'})
viewer, vh = client_for('vera', 'viewerpass1')
r = viewer.post('/api/testruns', headers=vh,
                json={'source': SRC_R, 'plan': 'plans/basic.yml', 'node_ids': [a]})
check('viewer cannot start a run', r.status_code == 403)
check('viewer can read a run', viewer.get(f'/api/testruns/{rid}').status_code == 200)

busy = testrun.create(testplans.load(SRC_R, 'plans/basic.yml'), SRC_R, 'plans/basic.yml',
                      [{'id': a, 'name': 'unit-a'}], 'admin')        # a run left 'running'
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/basic.yml', 'node_ids': [a, c]})
check('unit already in a running test refused, named', r.status_code == 409
      and 'unit-a' in r.get_json()['error'] and 'unit-c' not in r.get_json()['error'], r.get_json())
r = viewer.post(f'/api/testruns/{busy}/stop', headers=vh)
check('viewer cannot stop a run', r.status_code == 403)
r = admin.post(f'/api/testruns/{busy}/stop', headers=ah)
check('stop accepted', r.status_code == 200)
rc = testrun.execute(999, {'run_id': busy}, open(os.devnull, 'w'))
check('stopped run skips every step', rc == 1 and cells(busy)['unit-a'] == ['skipped'] * 3
      and db.query('SELECT status FROM test_runs WHERE id=?', (busy,), one=True)['status'] == 'stopped',
      cells(busy))
check('stopping a finished run refused', admin.post(f'/api/testruns/{busy}/stop', headers=ah).status_code == 409)

real_start = executor.start_job
def no_job(*args, **kw):
    raise OSError('jobs directory is not writable')
executor.start_job = no_job
r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/basic.yml', 'node_ids': [c]})
executor.start_job = real_start
orphan = db.query('SELECT * FROM test_runs ORDER BY id DESC LIMIT 1', one=True)
check('job that cannot start: error returned, run closed, unit not left busy',
      r.status_code == 500 and orphan['status'] == 'failed'
      and cells(orphan['id'])['unit-c'] == ['skipped'] * 3 and testrun.busy_units([c]) == [],
      (r.status_code, dict(orphan)))

d = admin.get(f'/api/testruns/{rid}').get_json()
check('run links to its job while the job exists', d['run']['job_id'] == run['job_id'], d['run'])
check('summary: steps across, units down',
      [s['name'] for s in d['steps']] == ['Says ok', 'Unit b fails here', 'Leaves a mark']
      and [u['name'] for u in d['units']] == ['unit-a', 'unit-b', 'unit-c']
      and d['units'][1]['cells'][1]['status'] == 'fail', d)
r = admin.get(f'/api/testruns/{rid}/result?node_id={bb}&step=1')
check('single result with output', r.status_code == 200 and r.get_json()['status'] == 'fail')
check('unknown run → 404', admin.get('/api/testruns/9999').status_code == 404)

executor.delete_job(run['job_id'])
d = admin.get(f'/api/testruns/{rid}').get_json()
check('job history cleared: results stay, the log link goes',
      d['run']['job_id'] is None and d['units'][1]['cells'][1]['status'] == 'fail', d['run'])

print('== measurements: CCP_METRIC, limits, same-hardware spread, N/A ==')
pm = testrun.parse_metrics(
    'noise\nCCP_METRIC rate 12.5 MB/s\nCCP_METRIC Rate 9\nCCP_METRIC rate abc\n'
    ' CCP_METRIC indented 1\nxCCP_METRIC glued 1\nCCP_METRIC neg -3\n'
    'CCP_METRIC sci 1.5e3 ops/s\nCCP_METRIC bare 7\nCCP_METRIC rate 14 MB/s\n')
check('metric lines parsed: value, unit, last value wins, malformed lines ignored',
      pm == {'rate': (14.0, 'MB/s'), 'neg': (-3.0, ''), 'sci': (1500.0, 'ops/s'),
             'bare': (7.0, '')}, pm)
check('at most 50 metrics kept per unit and step',
      len(testrun.parse_metrics(''.join(f'CCP_METRIC m{i} {i}\n' for i in range(80)))) == 50)

def shell_step(**rule):
    return {'name': 'n', 'steps': [{'run': 'x', 'pass': rule}]}
for doc, why in (
        (shell_step(metrics=['rate']), 'metrics that is a list'),
        (shell_step(metrics={'Rate': {'min': 1}}), 'metric name with a capital'),
        (shell_step(metrics={'rate': {}}), 'metric without a limit'),
        (shell_step(metrics={'rate': {'better': 'lower'}}), 'metric with only "better"'),
        (shell_step(metrics={'rate': {'min': 'fast'}}), 'limit that is not a number'),
        (shell_step(metrics={'rate': {'min': 9, 'max': 3}}), 'min above max'),
        (shell_step(metrics={'rate': {'spread': 'wide'}}), 'spread that is not a percentage'),
        (shell_step(metrics={'rate': {'spread': 150}}), 'spread of 150%'),
        (shell_step(metrics={'rate': {'spread': 10, 'better': 'bigger'}}), 'bad "better"'),
        (shell_step(metrics={'rate': {'minimum': 1}}), 'misspelt limit')):
    try:
        testplans.validate(doc, SRC_R)
        check(f'reject: {why}', False)
    except testplans.PlanError:
        check(f'reject: {why}', True)
opt = testplans.validate(shell_step(metrics={'rate': {'min': 5, 'optional': True}}), SRC_R)['steps'][0]
check('an optional metric that is not reported does not fail the step; a reported one is still checked',
      testrun.shell_verdict(opt, 0, 'nothing') == (True, 'exit code 0')
      and testrun.shell_verdict(opt, 0, 'CCP_METRIC rate 2')[0] is False)
try:
    testplans.validate(shell_step(metrics={'rate': {'min': 5, 'optional': 'yes'}}), SRC_R)
    check('reject: optional that is not true/false', False)
except testplans.PlanError:
    check('reject: optional that is not true/false', True)
mp = testplans.load(SRC_R, 'plans/measure.yml')
rule0 = mp['steps'][0]['pass']['metrics']
check('metric rules normalised (15% and 15 both mean percent, default: higher is better)',
      rule0['rate'] == {'min': 5.0, 'max': None, 'spread': 20.0, 'better': 'higher', 'optional': False}
      and rule0['temp']['better'] == 'lower', rule0)
check('pass rule in words names the metric limits',
      'rate: at least 5, no more than 20% below the median' in mp['steps'][0]['expect']
      and 'temp: at most 90' in mp['steps'][0]['expect'], mp['steps'][0]['expect'])

def scanned(name, mem_mb=515000, gpus=2, cpu='Xeon 8480'):
    nid = node(name)
    db.execute('INSERT INTO hardware (node_id, cpu_model, cpu_cores, mem_mb, gpu_count, '
               'gpu_model, updated_at) VALUES (?,?,?,?,?,?,?)',
               (nid, cpu, 112, mem_mb, gpus, 'H100' if gpus else '', int(time.time())))
    return nid
ma, mb_, mc = scanned('m-a'), scanned('m-b', mem_mb=515900), scanned('m-c')
mslow, modd, mnoscan = scanned('m-slow'), scanned('m-odd', mem_mb=128000, gpus=0), node('m-noscan')
hw = testrun.hardware_of([ma, mb_, modd, mnoscan])
check('hardware class: same kind matches despite a few MB of difference, others differ',
      testrun.hw_class(hw[ma]) == testrun.hw_class(hw[mb_]) == 'Xeon 8480 · 112 CPUs · 512 GB · 2× H100'
      and testrun.hw_class(hw[modd]) == 'Xeon 8480 · 112 CPUs · 128 GB'
      and testrun.hw_class(hw.get(mnoscan)) == '', (testrun.hw_class(hw[ma]), testrun.hw_class(hw[modd])))

r = admin.post('/api/testruns', headers=ah, json={
    'source': SRC_R, 'plan': 'plans/measure.yml',
    'node_ids': [ma, mb_, mc, mslow, modd, mnoscan]})
mrid = r.get_json()['run_id']
m = cells(mrid)
check('units inside the spread pass; limits on a single unit still apply',
      m['m-a'] == ['pass', 'pass', 'fail', 'fail'] and m['m-b'][0] == 'pass', m)
slow = result(mrid, 'm-slow', 0)
check('the one slow unit fails against the median of the others with the same hardware',
      slow['status'] == 'fail' and slow['exit_code'] == 0
      and 'rate 60 MB/s is 40% below the median 100 of the 3 other unit(s)' in slow['detail'], dict(slow))
check('its output is kept when the comparison turns the pass into a fail',
      'CCP_METRIC rate 60' in slow['output'])
odd = result(mrid, 'm-odd', 0)
check('a unit with no equal in the run passes and says the spread was not checked',
      odd['status'] == 'pass' and 'spread not checked: no other unit with the same hardware' in odd['detail'], odd['detail'])
check('a unit without a hardware scan passes and says so',
      'spread not checked: this unit has no hardware scan' in result(mrid, 'm-noscan', 0)['detail'])
na = result(mrid, 'm-odd', 1)
check('exit code 77: step does not apply to the unit (N/A with the reason it printed)',
      na['status'] == 'na' and na['exit_code'] == 77
      and na['detail'] == 'does not apply to this unit: no GPU expected here', dict(na))
check('CCP_GPUS carries the GPU count from the hardware scan',
      'gpus=2' in result(mrid, 'm-a', 0)['output'] and 'gpus=0' in result(mrid, 'm-noscan', 0)['output'])
check('CCP_NEXT pairs every unit with the next one in name order, as a ring',
      'next=m-b/127.0.0.1' in result(mrid, 'm-a', 0)['output']
      and 'next=m-a/127.0.0.1' in result(mrid, 'm-slow', 0)['output'], result(mrid, 'm-slow', 0)['output'])
check('limit on one value: below the minimum', 'rate 3 is below the minimum 5' in result(mrid, 'm-a', 2)['detail'])
check('a metric the rule needs but the command did not print fails the step',
      'did not report rate' in result(mrid, 'm-a', 3)['detail'])
stored = db.query("SELECT * FROM test_metrics WHERE run_id=? AND node_name='m-a' AND step_idx=0 "
                  'ORDER BY name', (mrid,))
check('metrics stored with unit and hardware class',
      [(x['name'], x['value'], x['unit']) for x in stored] == [('rate', 100.0, 'MB/s'), ('temp', 41.5, 'C')]
      and stored[0]['hw_class'].endswith('2× H100'), [dict(x) for x in stored])
mlog = executor.job_log(db.query('SELECT job_id FROM test_runs WHERE id=?', (mrid,), one=True)['job_id'])
check('job log names the unit the comparison failed',
      '[ccp] m-slow: FAILED — rate 60 MB/s is 40% below' in mlog and '##STAGE-END## 1/4 FAILED' in mlog
      and '[m-odd exit 0] does not apply to this unit' in mlog, mlog[-900:])
d = admin.get(f'/api/testruns/{mrid}').get_json()
rate = next(x for x in d['measurements'] if x['step'] == 0 and x['name'] == 'rate')
by = {v['node_name']: v for v in rate['values']}
check('run summary: each value with its reference, deviation and flag',
      rate['unit'] == 'MB/s' and rate['rule']['spread'] == 20.0
      and by['m-slow']['flagged'] and round(by['m-slow']['worse_pct']) == 40 and by['m-slow']['ref'] == 100
      and not by['m-a']['flagged'] and by['m-a']['worse_pct'] == 0
      and by['m-odd']['ref'] is None and not by['m-odd']['flagged'], by)
gp = next(x for x in d['measurements'] if x['name'] == 'gpus')
check('a metric without a rule is listed, never flagged',
      gp['rule'] is None and all(not v['flagged'] and v['worse_pct'] is None for v in gp['values']), gp)
cell = admin.get(f'/api/testruns/{mrid}/result?node_id={ma}&step=0').get_json()
check('single result carries its measurements',
      cell['metrics'] == [{'name': 'rate', 'value': 100.0, 'unit': 'MB/s'},
                          {'name': 'temp', 'value': 41.5, 'unit': 'C'}], cell['metrics'])

r = admin.post('/api/testruns', headers=ah,
               json={'source': SRC_R, 'plan': 'plans/notapplicable.yml', 'node_ids': [modd]})
nrid = r.get_json()['run_id']
check('N/A does not hold the unit or fail the run; an expected exit code 77 is a pass',
      cells(nrid)['m-odd'] == ['na', 'pass', 'pass'] and os.path.exists(f'{MARK}/na-m-odd')
      and db.query('SELECT status FROM test_runs WHERE id=?', (nrid,), one=True)['status'] == 'passed'
      and testrun.unit_counts(nrid) == {'units': 1, 'passed': 1, 'failed': 0}, cells(nrid))

print('== pages ==')
r = admin.get('/testplans')
check('plans page lists usable plans and names the broken ones',
      b'Basic check' in r.data and b'plans/broken.yml' in r.data, r.status_code)
r = admin.get('/testruns')
check('runs page lists runs with counts', b'Basic check' in r.data and b'2 of 3 passed' in r.data)
check('run page renders', admin.get(f'/testruns/{rid}').status_code == 200
      and admin.get('/testruns/9999').status_code == 404)

print('== restart reaper ==')
stuck = testrun.create(testplans.load(SRC_R, 'plans/basic.yml'), SRC_R, 'plans/basic.yml',
                       [{'id': c, 'name': 'unit-c'}], 'admin')
db.execute("UPDATE test_results SET status='pass' WHERE run_id=? AND step_idx=0", (stuck,))
db.execute("UPDATE test_results SET status='running' WHERE run_id=? AND step_idx=1", (stuck,))
db.init_db()
check('interrupted run closed, finished verdicts kept',
      db.query('SELECT status FROM test_runs WHERE id=?', (stuck,), one=True)['status'] == 'interrupted'
      and cells(stuck)['unit-c'] == ['pass', 'skipped', 'skipped'], cells(stuck))
check('finished runs untouched by the reaper',
      db.query('SELECT status FROM test_runs WHERE id=?', (rid,), one=True)['status'] == 'failed')

print(f'\n{ok} passed, {fail} failed')
sys.exit(1 if fail else 0)
