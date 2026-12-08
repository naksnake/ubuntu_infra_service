"""Snapshots, the cycle test and the default system check.

Nothing is really restarted here. The units are reached through a stand-in
``ssh`` that runs the remote command line on this machine, and "restarting"
is a stand-in ``systemctl`` that takes the unit off the air for a moment and
gives it a new boot id — with scripted faults (a GPU that does not come back,
a new kernel error) after chosen boots. The stand-in ssh refuses to run
anything unless the stand-in systemctl is the one on PATH.
"""
import os, sys, time, tempfile, pathlib

TMP = tempfile.mkdtemp(prefix='ccp_cycle_')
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
    'CCP_REBOOT_POLL': '0.3',
    'CCP_REBOOT_SETTLE': '0',
    'CCP_REBOOT_DOWN_GRACE': '5',
})
for d in ('ssh', 'ansible/plans', 'bin', 'state'):
    pathlib.Path(f'{TMP}/{d}').mkdir(parents=True)
pathlib.Path(f'{TMP}/ssh/id_ccp').write_text('FAKE\n')
pathlib.Path(f'{TMP}/ssh/id_ccp.pub').write_text('ssh-ed25519 AAAATEST ccp\n')
BIN, STATE = pathlib.Path(f'{TMP}/bin'), pathlib.Path(f'{TMP}/state')
REAL_DMESG = '/usr/bin/dmesg' if os.path.exists('/usr/bin/dmesg') else '/bin/dmesg'
os.environ['PATH'] = f'{BIN}:' + os.environ['PATH']

STANDINS = {
    # the unit is named by its address; "down" = it does not answer
    'ssh': f'''#!/bin/sh
for a; do target=$cmd; cmd=$a; done
addr=${{target#*@}}
state={STATE}/$addr
[ -d "$state" ] || exit 255
[ -e "$state/down" ] && exit 255
[ "$(command -v systemctl)" = "{BIN}/systemctl" ] || {{ echo "refusing: real systemctl on PATH"; exit 99; }}
export CCP_FAKE_UNIT=$addr
cmd=$(printf '%s' "$cmd" | sed "s#/proc/sys/kernel/random/boot_id#$state/boot_id#g")
exec /bin/sh -c "$cmd"
''',
    'systemctl': f'''#!/bin/sh
state={STATE}/$CCP_FAKE_UNIT
case "$1" in
  reboot)
    [ -n "$CCP_FAKE_UNIT" ] || {{ touch {STATE}/LOCAL_RESTART; exit 0; }}
    n=$(($(cat "$state/boots") + 1)); echo "$n" > "$state/boots"
    [ -e "$state/stuck" ] && exit 0
    touch "$state/down"
    [ -e "$state/dead" ] && exit 0
    ( sleep 1
      cat /proc/sys/kernel/random/uuid > "$state/boot_id"
      [ -e "$state/after_boot_$n" ] && . "$state/after_boot_$n"
      rm -f "$state/down" ) > /dev/null 2>&1 &
    ;;
  --failed) cat "$state/failed" 2>/dev/null ;;
  is-system-running) echo running ;;
esac
exit 0
''',
    'nvidia-smi': f'''#!/bin/sh
state={STATE}/$CCP_FAKE_UNIT
[ -n "$CCP_FAKE_UNIT" ] && [ -s "$state/gpus" ] || exit 9
case "$*" in
  *uuid*) cat "$state/gpus" ;;
  *temperature*) awk -F', ' '{{ print NR - 1 ", " $6 ", " $2 }}' "$state/gpus" ;;
  *) awk 'END {{ for (i = 0; i < NR; i++) print i }}' "$state/gpus" ;;
esac
''',
    'dmesg': f'''#!/bin/sh
[ -n "$CCP_FAKE_UNIT" ] || exec {REAL_DMESG} "$@"
state={STATE}/$CCP_FAKE_UNIT
[ -e "$state/dmesg_denied" ] && {{ echo "dmesg: read kernel buffer failed: Operation not permitted" >&2; exit 1; }}
cat "$state/dmesg" 2>/dev/null
exit 0
''',
}
for name, text in STANDINS.items():
    (BIN / name).write_text(text)
    os.chmod(BIN / name, 0o755)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as ccp                                            # noqa: E402
import cycletest                                             # noqa: E402
import db                                                    # noqa: E402
import executor                                              # noqa: E402
import reports                                               # noqa: E402
import snapshot                                              # noqa: E402
import testplans                                             # noqa: E402
import testrun                                               # noqa: E402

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

GPU = 'GPU-{:04d}aaaa-bbbb-cccc-dddd-eeeeeeeeeeee, NVIDIA H100, 81559, 16, 16, {}'
CPUS = sum(1 for ln in open('/proc/cpuinfo') if ln.startswith('processor'))
MEM_MB = next(int(ln.split()[1]) // 1024 for ln in open('/proc/meminfo') if ln.startswith('MemTotal'))

def unit(name, address=None, gpus=2, scan=True, cpus=CPUS):
    """A managed unit. With an address it is reached through the stand-in ssh
    and has its own state directory; without one it is conn='local'."""
    nid = db.execute(
        "INSERT INTO nodes (name,address,conn,ssh_user,ssh_port,groups,created_at,state) "
        "VALUES (?,?,?,'root',22,'',?,'managed')",
        (name, address or '127.0.0.1', 'ssh' if address else 'local', int(time.time())))
    if scan:
        db.execute('INSERT INTO hardware (node_id, cpu_model, cpu_cores, mem_mb, gpu_count, '
                   'gpu_model, updated_at) VALUES (?,?,?,?,?,?,?)',
                   (nid, 'Xeon 8480', cpus, MEM_MB, gpus if address else 0,
                    'H100' if gpus and address else '', int(time.time())))
    if address:
        reset(address, gpus)
    return nid

def reset(address, gpus=2):
    d = STATE / address
    if d.exists():
        for f in d.iterdir():
            f.unlink()
    d.mkdir(exist_ok=True)
    (d / 'boot_id').write_text('00000000-0000-4000-8000-000000000000\n')
    (d / 'boots').write_text('0\n')
    (d / 'gpus').write_text(''.join(GPU.format(i, 40 + i) + '\n' for i in range(gpus)))
    (d / 'dmesg').write_text('ACPI Error: AE_NOT_FOUND, Evaluating _PSS\n')

def boots(address):
    return int((STATE / address / 'boots').read_text())

def cells(run_id):
    out = {}
    for r in db.query('SELECT * FROM test_results WHERE run_id=? ORDER BY node_name, step_idx', (run_id,)):
        out.setdefault(r['node_name'], []).append(r['status'])
    return out

def result(run_id, name, step):
    return db.query('SELECT * FROM test_results WHERE run_id=? AND node_name=? AND step_idx=?',
                    (run_id, name, step), one=True)

def metric_values(run_id, name, metric):
    return [r['value'] for r in db.query(
        'SELECT value FROM test_metrics WHERE run_id=? AND node_name=? AND name=? ORDER BY step_idx',
        (run_id, name, metric))]

def node(nid):
    return executor._resolve_nodes([nid], open(os.devnull, 'w'))[0]


print('== snapshot: reading and comparing ==')
BASE = '''noise before
CCP_SNAP_BEGIN
cpu.model=Intel(R) Xeon(R) Platinum 8480+
cpu.sockets=2
cpu.present=0-223
cpu.online=0-223
mem.total_mb=515701
mem.dimm=CPU0_DIMM_A1 | 32 GB | 4800 MT/s | M321R4GA3BB6-CQKET
mem.dimm=CPU0_DIMM_B1 | 32 GB | 4800 MT/s | M321R4GA3BB6-CQKET
disk=960 GB | SAMSUNG MZQL2960HCJR S64FNE0R500001
disk=960 GB | SAMSUNG MZQL2960HCJR S64FNE0R500002
nic=eno1 | 7c:c2:55:00:00:01 | link up | 25000 Mb/s
nic=eno2 | 7c:c2:55:00:00:02 | link down | -1 Mb/s
pci=17:00.0 | 3D controller | NVIDIA Corporation GH100
gpu=GPU-1111 | NVIDIA H100 | 81559 MiB | PCIe x16 of x16
gpu=GPU-2222 | NVIDIA H100 | 81559 MiB | PCIe x16 of x16
os.release=Ubuntu 22.04.4 LTS
os.kernel=5.15.0-105-generic
os.cmdline=BOOT_IMAGE=/vmlinuz root=/dev/sda2 ro
fw.bios=American Megatrends 1.4 03/01/2024
pkg.count=812
pkg.hash=aaaaaaaaaaaaaaaa
mount=/ | ext4 | rw
mount=/data | xfs | rw
addr=eno1 | 10.0.0.11/24
dmesg.readable=yes
dmesg=ACPI Error: AE_NOT_FOUND, Evaluating _PSS
dmesg=mce: [Hardware Error]: CPU 3: Machine Check: 0 Bank 5: be00000000800400
bogus.key=ignored
CCP_SNAP_END
noise after
'''
base = snapshot.parse(BASE)
check('markers frame the snapshot; unknown keys and outside noise are ignored',
      base['cpu.sockets'] == '2' and len(base['mem.dimm']) == 2 and len(base['dmesg']) == 2
      and 'bogus.key' not in base and base['service.failed'] == [])
check('output without both markers is not a snapshot',
      snapshot.parse('cpu.model=x\n') is None and snapshot.parse('CCP_SNAP_BEGIN\ncpu.model=x\n') is None)
check('a snapshot does not differ from itself', snapshot.diff(base, base) == [])

def changed(*edits):
    text = BASE
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new)
    return snapshot.parse(text)

d = snapshot.diff(base, changed(('mem.dimm=CPU0_DIMM_B1 | 32 GB | 4800 MT/s | M321R4GA3BB6-CQKET\n', ''),
                                ('mem.total_mb=515701', 'mem.total_mb=482933')))
check('a DIMM that did not come back is named, with the memory that went with it',
      d == ['Memory: 515,701 MB before, 482,933 MB now (32,768 MB less)',
            'DIMM missing: CPU0_DIMM_B1 (32 GB | 4800 MT/s | M321R4GA3BB6-CQKET)'], d)
check('a few MB more or less memory after a boot is not a difference',
      snapshot.diff(base, changed(('mem.total_mb=515701', 'mem.total_mb=515680'))) == [])
d = snapshot.diff(base, changed(('gpu=GPU-2222 | NVIDIA H100 | 81559 MiB | PCIe x16 of x16\n', ''),
                                ('gpu=GPU-1111 | NVIDIA H100 | 81559 MiB | PCIe x16 of x16', 'gpu=GPU-1111 | NVIDIA H100 | 81559 MiB | PCIe x8 of x16')))
check('a missing GPU and a GPU on a narrower PCIe link are both reported',
      d == ['GPU GPU-1111 changed: was "NVIDIA H100 | 81559 MiB | PCIe x16 of x16", '
            'now "NVIDIA H100 | 81559 MiB | PCIe x8 of x16"',
            'GPU missing: GPU-2222 (NVIDIA H100 | 81559 MiB | PCIe x16 of x16)'], d)
d = snapshot.diff(base, changed(('link up | 25000 Mb/s', 'link up | 10000 Mb/s')))
check('a link that came up at another speed is a hardware difference',
      len(d) == 1 and d[0].startswith('Network interface eno1 changed') and '10000 Mb/s' in d[0], d)
d = snapshot.diff(base, changed(('disk=960 GB | SAMSUNG MZQL2960HCJR S64FNE0R500002\n', '')))
check('a disk is identified by size, model and serial, not by its device name',
      d == ['Disk missing: 960 GB | SAMSUNG MZQL2960HCJR S64FNE0R500002'], d)
d = snapshot.diff(base, changed(('os.kernel=5.15.0-105-generic', 'os.kernel=5.15.0-112-generic'),
                                ('pkg.hash=aaaaaaaaaaaaaaaa', 'pkg.hash=bbbbbbbbbbbbbbbb'),
                                ('mount=/data | xfs | rw\n', ''),
                                ('dmesg.readable', 'service.failed=nvidia-persistenced.service\ndmesg.readable')))
check('software: new kernel, changed packages, a filesystem not mounted, a newly failed service',
      d == ['Kernel: was "5.15.0-105-generic", now "5.15.0-112-generic"',
            'Package versions changed (same number of packages)',
            'Filesystem missing: /data (xfs | rw)',
            'Service failed that did not fail before: nvidia-persistenced.service'], d)
after = changed(('Bank 5: be00000000800400', 'Bank 5: be00000000800999\n'
                 'dmesg=nvme nvme0: I/O 12 QID 3 timeout, aborting\n'
                 'dmesg=mce: [Hardware Error]: CPU 9: Machine Check: 0 Bank 5: be0000000080aaaa'))
d = snapshot.diff(base, after)
check('kernel log: the same message with other numbers is not new; a new message is',
      d == ['New kernel error: nvme nvme0: I/O 12 QID 3 timeout, aborting'], d)
check('only the chosen parts are compared',
      snapshot.diff(base, after, ['hardware', 'software']) == []
      and snapshot.diff(base, changed(('os.kernel=5.15.0-105-generic', 'os.kernel=6')), ['hardware']) == [])
check('a kernel log that became unreadable is itself reported',
      snapshot.diff(base, changed(('dmesg.readable=yes', 'dmesg.readable=no')))
      == ['Kernel log readable: was "yes", now "no"'])
check('the summary names what was found',
      snapshot.summary(base) == 'CPUs 0-223, 515,701 MB memory, 2 DIMMs, 2 disks, 2 network interfaces, '
                                '2 GPUs, 1 PCI device, kernel 5.15.0-105-generic, 2 kernel error lines',
      snapshot.summary(base))
real, rc, out = testrun.take_snapshot({'conn': 'local', 'name': 'x', 'address': '127.0.0.1'})
check('the snapshot script runs on this machine and finds its CPUs, memory and kernel',
      rc == 0 and real and real.get('cpu.online') and int(real['mem.total_mb']) > 0
      and real.get('os.kernel') == os.uname().release, [rc, out[-300:]])

print('== plan format: snapshot and reboot steps ==')
plan = testplans.validate({'name': 'p', 'steps': [
    {'name': 'Before', 'kind': 'snapshot'},
    {'name': 'Restart', 'kind': 'reboot', 'compare': ['kernel_log', 'hardware'], 'timeout': '20m'},
    {'name': 'After driver update', 'kind': 'snapshot', 'compare': 'software'}]}, '')
check('a snapshot compares everything unless told otherwise; parts keep a fixed order',
      plan['steps'][0]['compare'] == ['hardware', 'software', 'kernel_log']
      and plan['steps'][1]['compare'] == ['hardware', 'kernel_log']
      and plan['steps'][2]['compare'] == ['software'])
check('a reboot step restarts with systemctl by default, settle time from the environment',
      plan['steps'][1]['run'] == 'systemctl reboot' and plan['steps'][1]['settle'] == 0
      and plan['steps'][1]['timeout'] == 1200)
check('the pass rule is stated in words',
      'same as before the first reboot (hardware, kernel log)' in plan['steps'][1]['expect']
      and 'first snapshot is the baseline' in plan['steps'][0]['expect'])
for step, why in (({'kind': 'reboot', 'timeout': 30}, 'reboot with a 30 s limit'),
                  ({'kind': 'snapshot', 'compare': ['bios']}, 'unknown part to compare'),
                  ({'kind': 'snapshot', 'compare': []}, 'nothing to compare'),
                  ({'kind': 'snapshot', 'run': 'true'}, 'snapshot with a command'),
                  ({'kind': 'reboot', 'pass': {'exit_code': 0}}, 'reboot with a pass rule'),
                  ({'kind': 'reboot', 'run': 'a\nb'}, 'restart command of two lines'),
                  ({'kind': 'reboot', 'settle': '1h'}, 'settle time of an hour'),
                  ({'kind': 'restart'}, 'unknown kind')):
    try:
        testplans.validate({'name': 'p', 'steps': [step]}, '')
        check(f'reject: {why}', False)
    except testplans.PlanError:
        check(f'reject: {why}', True)

print('== the plans that ship with CCP ==')
listed = testplans.list_plans()
sc = next((p for p in listed if p['name'] == 'System check'), None)
check('System check is listed without any file in the Ansible sources',
      sc is not None and sc['builtin'] and not sc['error'] and sc['path'] == 'plans/system-check.yml',
      [(p['name'], p['error']) for p in listed])
check('it is read-only in spirit: no step uses sudo, restarts or runs a playbook',
      sc and all(s['kind'] == 'shell' and not s['sudo'] for s in sc['steps']) and sc['reboots'] == 0
      and sc['on_fail'] == 'continue' and len(sc['steps']) == 12, sc and len(sc['steps']))
pathlib.Path(f'{TMP}/ansible/plans/mine.yml').write_text(
    'name: Mine\nsteps:\n  - run: "true"\n  - {kind: reboot}\n  - {kind: reboot}\n')
listed = testplans.list_plans()
check('the operator\'s own plans come first and are not marked built-in',
      [p['name'] for p in listed] == ['Mine', 'System check'] and not listed[0]['builtin']
      and listed[0]['reboots'] == 2, [p['name'] for p in listed])
for src, rel in ((testplans.BUILTIN_SOURCE, 'plans/../../app.py'), ('/etc', 'plans/x.yml'),
                 (testplans.BUILTIN_SOURCE, 'plans/nope.yml')):
    try:
        testplans.load(src, rel)
        check(f'reject plan path {rel} in {src}', False)
    except testplans.PlanError:
        check(f'reject plan path {rel} in {src}', True)

print('== composing a cycle test ==')
plan = cycletest.build_plan(3)
check('a baseline, then one restart step per cycle',
      [(s['name'], s['kind']) for s in plan['steps']]
      == [('Baseline', 'snapshot'), ('Cycle 1', 'reboot'), ('Cycle 2', 'reboot'), ('Cycle 3', 'reboot')]
      and plan['name'] == 'Cycle test: 3 × warm reboot' and plan['on_fail'] == 'hold')
plan = cycletest.build_plan('200', 'power', ['kernel_log', 'hardware'], 'continue', 30)
check('power cycle through the unit\'s BMC, chosen parts, time limit and 200 cycles',
      len(plan['steps']) == 201 and plan['steps'][7]['run'] == 'ipmitool chassis power cycle'
      and plan['steps'][7]['compare'] == ['hardware', 'kernel_log'] and plan['steps'][7]['timeout'] == 1800
      and plan['on_fail'] == 'continue')
for args, why in (((0,), 'no cycles'), ((201,), '201 cycles'), (('many',), 'cycles that is not a number'),
                  ((True,), 'cycles given as true'), ((3, 'kexec'), 'unknown method'),
                  ((3, 'reboot', ['firmware']), 'unknown part'), ((3, 'reboot', None, 'ignore'), 'unknown reaction'),
                  ((3, 'reboot', None, 'hold', 1), 'time limit of a minute')):
    try:
        cycletest.build_plan(*args)
        check(f'reject: {why}', False)
    except cycletest.CycleTestError:
        check(f'reject: {why}', True)

print('== API: RBAC and validation ==')
admin, ah = client_for('admin', 'adminpass123')
for u, role in (('op', 'operator'), ('view', 'viewer')):
    admin.post('/api/users', headers=ah, json={'username': u, 'password': 'password123', 'role': role})
viewer, vh = client_for('view', 'password123')
oper, oh = client_for('op', 'password123')
a = unit('cy-a', '127.0.0.2')
b = unit('cy-b', '127.0.0.3')
local = unit('cy-local')
r = viewer.post('/api/cycletests', headers=vh, json={'cycles': 1, 'node_ids': [a]})
check('a viewer cannot start a cycle test', r.status_code == 403 and boots('127.0.0.2') == 0, r.status_code)
check('a viewer can open the page', viewer.get('/cycletest').status_code == 200)
r = oper.post('/api/cycletests', json={'cycles': 1, 'node_ids': [a]})
check('no restart without the CSRF token', r.status_code in (400, 403) and boots('127.0.0.2') == 0, r.status_code)
r = oper.post('/api/cycletests', headers=oh, json={'cycles': 999, 'node_ids': [a]})
check('too many cycles is refused with the limit',
      r.status_code == 400 and 'between 1 and 200' in r.get_json()['error'], r.get_json())
r = oper.post('/api/cycletests', headers=oh, json={'cycles': 1})
check('no units selected is refused', r.status_code == 400, r.get_json())
check('nothing was restarted by the refused requests', boots('127.0.0.2') == 0 and boots('127.0.0.3') == 0)

print('== a cycle test: one unit loses a GPU after its second boot ==')
(STATE / '127.0.0.3' / 'after_boot_2').write_text(
    'sed -i 2d "$state/gpus"\n'
    'echo "NVRM: Xid (PCI:0000:17:00): 79, GPU has fallen off the bus." >> "$state/dmesg"\n')
(STATE / '127.0.0.3' / 'after_boot_3').write_text(
    f'echo "{GPU.format(1, 41)}" >> "$state/gpus"\n'
    'echo "ACPI Error: AE_NOT_FOUND, Evaluating _PSS" > "$state/dmesg"\n')
r = oper.post('/api/cycletests', headers=oh, json={
    'cycles': 3, 'on_difference': 'continue', 'node_ids': [a, b, local]})
check('an operator starts it', r.status_code == 201, r.get_json())
rid = r.get_json()['run_id']
run = db.query('SELECT * FROM test_runs WHERE id=?', (rid,), one=True)
got = cells(rid)
check('the healthy unit passes the baseline and all three cycles',
      got['cy-a'] == ['pass'] * 4, [got, result(rid, 'cy-a', 1)['detail'], result(rid, 'cy-a', 1)['output'][-600:]])
check('it really went through three restarts', boots('127.0.0.2') == 3 and boots('127.0.0.3') == 3,
      [boots('127.0.0.2'), boots('127.0.0.3')])
check('the other unit fails exactly the cycle after which a GPU was missing',
      got['cy-b'] == ['pass', 'pass', 'fail', 'pass'], got['cy-b'])
bad = result(rid, 'cy-b', 2)
check('the reason names the missing GPU and the new kernel error',
      'GPU missing: GPU-0001aaaa' in bad['detail'] and 'New kernel error: NVRM: Xid' in bad['detail'],
      bad['detail'])
check('the saved output ends with the list of differences',
      '2 differences from the baseline:' in bad['output'] and 'restart requested with: systemctl reboot' in bad['output'],
      bad['output'][-500:])
check('a passed cycle says how long the unit was away',
      result(rid, 'cy-a', 1)['detail'].startswith('back after ') and 'same as the baseline' in result(rid, 'cy-a', 1)['detail'],
      result(rid, 'cy-a', 1)['detail'])
check('the baseline cell says what the unit consists of',
      result(rid, 'cy-a', 0)['detail'].startswith('baseline: CPUs ') and '2 GPUs' in result(rid, 'cy-a', 0)['detail'],
      result(rid, 'cy-a', 0)['detail'])
check('the machine CCP runs on is snapshotted but never restarted',
      got['cy-local'] == ['pass', 'na', 'na', 'na'] and not (STATE / 'LOCAL_RESTART').exists()
      and 'not restarted' in result(rid, 'cy-local', 1)['detail'], got['cy-local'])
check('the run failed, as a test run of kind cycle', run['status'] == 'failed' and run['kind'] == 'cycle', dict(run))
times = metric_values(rid, 'cy-a', 'boot_seconds')
check('time to come back is stored for every cycle', len(times) == 3 and all(1 < t < 30 for t in times), times)
check('the start is in the audit log',
      db.query("SELECT COUNT(*) AS c FROM audit WHERE action='cycletest.start'", one=True)['c'] == 1)
latest = {u['name']: u for u in cycletest.latest_by_unit()}
check('latest per unit: passed 3 of 3 with boot times',
      latest['cy-a']['verdict'] == 'passed' and latest['cy-a']['passed'] == 3 and latest['cy-a']['cycles'] == 3
      and latest['cy-a']['boot']['max'] >= latest['cy-a']['boot']['median'] > 1, latest['cy-a'])
check('latest per unit: the failed unit shows the cycle and the first difference',
      latest['cy-b']['verdict'] == 'failed' and latest['cy-b']['passed'] == 2
      and latest['cy-b']['failure']['step'] == 2 and 'GPU missing' in latest['cy-b']['failure']['reason'],
      latest['cy-b'])
check('latest per unit: the CCP host is N/A', latest['cy-local']['verdict'] == 'na', latest['cy-local'])
page = viewer.get('/cycletest').get_data(as_text=True)
check('the page lists the units, the difference and the run',
      'cy-a' in page and 'GPU missing: GPU-0001aaaa' in page and f'/testruns/{rid}' in page
      and '3 of 3' in page and 'the CCP host is not restarted' in page)
check('run page, report and exports work for a cycle test',
      all(viewer.get(u).status_code == 200 for u in (
          f'/testruns/{rid}', f'/api/testruns/{rid}', f'/reports/runs/{rid}',
          f'/reports/runs/{rid}/results.csv', f'/reports/runs/{rid}/measurements.csv'))
      and 'built-in cycle test' in viewer.get(f'/testruns/{rid}').get_data(as_text=True))
fleet = {u['name']: u for u in reports.fleet()['units']}
check('a failed cycle test counts as the unit\'s last verification result',
      fleet['cy-b']['last_test']['verdict'] == 'failed' and fleet['cy-a']['last_test']['verdict'] == 'passed'
      and 'GPU missing' in fleet['cy-b']['last_test']['failure']['reason'], fleet['cy-b']['last_test'])

print('== hold: a unit that differs is left as it is ==')
reset('127.0.0.2'); reset('127.0.0.3')
(STATE / '127.0.0.3' / 'after_boot_1').write_text('echo nvidia-persistenced.service > "$state/failed"\n')
r = oper.post('/api/cycletests', headers=oh, json={'cycles': 3, 'node_ids': [a, b], 'compare': ['software']})
rid = r.get_json()['run_id']
got = cells(rid)
check('the unit with a newly failed service is held after its first cycle',
      got['cy-b'] == ['pass', 'fail', 'skipped', 'skipped'] and boots('127.0.0.3') == 1,
      [got['cy-b'], boots('127.0.0.3')])
check('the reason names the service', 'nvidia-persistenced.service' in result(rid, 'cy-b', 1)['detail'],
      result(rid, 'cy-b', 1)['detail'])
check('the other unit goes on to the end', got['cy-a'] == ['pass'] * 4 and boots('127.0.0.2') == 3, got['cy-a'])

print('== only what was chosen is compared; an unreadable kernel log is said ==')
reset('127.0.0.2')
(STATE / '127.0.0.2' / 'after_boot_1').write_text('sed -i 2d "$state/gpus"\n')
r = oper.post('/api/cycletests', headers=oh, json={'cycles': 1, 'node_ids': [a], 'compare': ['software', 'kernel_log']})
rid = r.get_json()['run_id']
check('a missing GPU does not fail a run that compares software and kernel log only',
      cells(rid)['cy-a'] == ['pass', 'pass'], cells(rid))
reset('127.0.0.2')
(STATE / '127.0.0.2' / 'dmesg_denied').write_text('')
r = oper.post('/api/cycletests', headers=oh, json={'cycles': 1, 'node_ids': [a]})
rid = r.get_json()['run_id']
cell = result(rid, 'cy-a', 1)
check('a kernel log that cannot be read does not fail the unit, and the result says it was not compared',
      cell['status'] == 'pass' and 'kernel log not readable' in cell['detail']
      and 'kernel log not readable' in result(rid, 'cy-a', 0)['detail'], [cell['status'], cell['detail']])

print('== restarts that go wrong ==')
STEP = {'name': 'Cycle', 'kind': 'reboot', 'run': 'systemctl reboot', 'settle': 0, 'timeout': 8,
        'compare': list(snapshot.PARTS)}
reset('127.0.0.2')
(STATE / '127.0.0.2' / 'stuck').write_text('')
status, reason, rc, out, metrics = testrun._unit_reboot(STEP, node(a), {})
check('a unit that ignores the restart command fails with "did not go down"',
      status == 'fail' and 'did not go down within' in reason and 'same boot' in reason and not metrics, reason)
reset('127.0.0.2')
(STATE / '127.0.0.2' / 'dead').write_text('')
t0 = time.time()
status, reason, rc, out, metrics = testrun._unit_reboot(STEP, node(a), {})
check('a unit that does not come back fails when the time limit is over',
      status == 'fail' and 'was not back within 8 s' in reason and 'has not answered since' in reason
      and 7 < time.time() - t0 < 40, [reason, time.time() - t0])
reset('127.0.0.2')
status, reason, rc, out, metrics = testrun._unit_reboot(dict(STEP, run='ipmitool chassis power cycle'), node(a), {})
check('a restart tool that is not on the unit is said before anything happens',
      status == 'fail' and 'ipmitool is not installed on this unit' in reason and boots('127.0.0.2') == 0, reason)
(STATE / '127.0.0.2' / 'down').write_text('')
status, reason, rc, out, metrics = testrun._unit_reboot(STEP, node(a), {})
check('a unit that is unreachable beforehand is not counted as restarted',
      status == 'fail' and reason.startswith('not restarted') and boots('127.0.0.2') == 0, reason)
reset('127.0.0.2')
status, reason, rc, out, metrics = testrun._unit_reboot(STEP, node(local), {})
check('asked directly, the engine still refuses to restart the CCP host',
      status == 'na' and not (STATE / 'LOCAL_RESTART').exists(), [status, reason])
baselines = {}
status, reason, rc, out, metrics = testrun._unit_reboot(STEP, node(a), baselines)
check('a reboot step without an earlier snapshot takes its own baseline first',
      status == 'pass' and a in baselines and 'baseline taken before the first restart' in out
      and metrics['boot_seconds'][1] == 's', [status, reason])

print('== a plan file with a reboot step, from the Test plans page ==')
pathlib.Path(f'{TMP}/ansible/plans/mine.yml').write_text('''name: Driver update check
steps:
  - {name: Before, kind: snapshot}
  - name: Pretend to update
    run: echo updated
  - {name: Restart, kind: reboot, timeout: 2m}
  - name: Uptime is short
    run: 'test -n "$CCP_UNIT"'
''')
reset('127.0.0.2')
r = oper.post('/api/testruns', headers=oh, json={
    'source': str(pathlib.Path(f'{TMP}/ansible').resolve()), 'plan': 'plans/mine.yml', 'node_ids': [a]})
rid = r.get_json().get('run_id')
check('snapshot, shell and reboot steps mix in one plan',
      r.status_code == 201 and cells(rid)['cy-a'] == ['pass'] * 4 and boots('127.0.0.2') == 1,
      [r.get_json(), rid and cells(rid)])
page = oper.get('/testplans').get_data(as_text=True)
check('the Test plans page knows which plans restart units', '"reboots": 1' in page and '"builtin": true' in page)

print('== the default system check ==')
for n in ('127.0.0.2', '127.0.0.3'):
    reset(n)
(STATE / '127.0.0.3' / 'dmesg').write_text(
    'ACPI Error: AE_NOT_FOUND, Evaluating _PSS\n'
    'NVRM: Xid (PCI:0000:17:00): 79, pid=1234, GPU has fallen off the bus.\n')
(STATE / '127.0.0.3' / 'gpus').write_text(GPU.format(0, 95) + '\n')      # one of two, and hot
odd = unit('cy-odd', cpus=CPUS + 8)          # the scan saw more CPUs than are online now
bare = unit('cy-bare', scan=False)
r = oper.post('/api/testruns', headers=oh, json={
    'source': testplans.BUILTIN_SOURCE, 'plan': 'plans/system-check.yml', 'node_ids': [a, b, local, odd, bare]})
check('it starts from the built-in source', r.status_code == 201, r.get_json())
rid = r.get_json()['run_id']
got = cells(rid)
names = [s['name'] for s in sc['steps']]
at = {n: i for i, n in enumerate(names)}

def st(unit_name, step):
    return got[unit_name][at[step]]

def why(unit_name, step):
    return result(rid, unit_name, at[step])['detail']

def said(unit_name, step):
    return result(rid, unit_name, at[step])['output']

check('every check ends as pass, fail or N/A on every unit — none is left open or skipped',
      all(s in ('pass', 'fail', 'na') for row in got.values() for s in row), got)
for n in sorted(got):
    print('        ', n.ljust(9), ' '.join(s.ljust(4) for s in got[n]))
check('hardware matches the scan: pass where it does',
      st('cy-a', 'Hardware matches the scan') == 'pass' and st('cy-local', 'Hardware matches the scan') == 'pass',
      [why('cy-a', 'Hardware matches the scan'), why('cy-local', 'Hardware matches the scan')])
check('…fail with the figures where CPUs differ from the scan',
      st('cy-odd', 'Hardware matches the scan') == 'fail'
      and f'CPUs: {CPUS} online, the scan found {CPUS + 8}' in why('cy-odd', 'Hardware matches the scan'),
      why('cy-odd', 'Hardware matches the scan'))
check('…fail where a scanned GPU does not answer',
      st('cy-b', 'Hardware matches the scan') == 'fail'
      and 'GPUs: 1 answer, the scan found 2' in why('cy-b', 'Hardware matches the scan'),
      why('cy-b', 'Hardware matches the scan'))
check('…and N/A before a hardware scan', st('cy-bare', 'Hardware matches the scan') == 'na'
      and 'no hardware scan' in why('cy-bare', 'Hardware matches the scan'))
check('all CPUs online', all(st(n, 'All CPUs online') == 'pass' for n in got), [why('cy-a', 'All CPUs online')])
check('kernel log: clean passes, an Xid fails with the line',
      st('cy-a', 'Kernel log free of hardware errors') == 'pass'
      and st('cy-b', 'Kernel log free of hardware errors') == 'fail'
      and 'NVRM: Xid' in why('cy-b', 'Kernel log free of hardware errors'),
      [why('cy-a', 'Kernel log free of hardware errors'), why('cy-b', 'Kernel log free of hardware errors')])
check('filesystems: root usage is measured; deliberately read-only mounts are not a fault',
      metric_values(rid, 'cy-a', 'root_used') and (st('cy-a', 'Filesystems') == 'pass'
                                                   or 'above the maximum 90' in why('cy-a', 'Filesystems')),
      why('cy-a', 'Filesystems'))
check('GPUs: healthy passes with its temperature, a 95 °C GPU fails, no GPUs is N/A',
      st('cy-a', 'GPUs healthy') == 'pass' and metric_values(rid, 'cy-a', 'gpu_temp_max') == [41.0]
      and st('cy-b', 'GPUs healthy') == 'fail' and 'above the maximum 90' in why('cy-b', 'GPUs healthy')
      and st('cy-local', 'GPUs healthy') == 'na',
      [why('cy-a', 'GPUs healthy'), why('cy-b', 'GPUs healthy'), why('cy-local', 'GPUs healthy')])
check('checks whose tool is missing here are N/A with the reason, not failures',
      st('cy-a', 'Disk health') == 'na' and 'smartctl is not installed' in why('cy-a', 'Disk health'),
      why('cy-a', 'Disk health'))
check('the run fails because units failed checks, and every unit ran all twelve',
      db.query('SELECT status FROM test_runs WHERE id=?', (rid,), one=True)['status'] == 'failed'
      and all(len(row) == 12 for row in got.values()))
check('nothing was restarted by the system check',
      boots('127.0.0.2') == 0 and boots('127.0.0.3') == 0 and not (STATE / 'LOCAL_RESTART').exists())

print('== the system check where the tools exist ==')
# this machine has no ip, ping, smartctl or timedatectl: stand-ins answer for
# the units, healthy on cy-a and faulty on cy-b
LINKED = next((d.name for d in sorted(pathlib.Path('/sys/class/net').iterdir())
               if (d / 'carrier').exists() and (d / 'carrier').read_text().strip() == '1'), '')
MORE = {
    'ip': f"""#!/bin/sh
case "$*" in *route*) echo "default via 10.0.0.1 dev {LINKED or 'nolink0'} proto dhcp" ;; esac
""",
    'ping': f"""#!/bin/sh
for target; do :; done
grep -qx "$target" "{STATE}/$CCP_FAKE_UNIT/noping" 2>/dev/null && exit 1
exit 0
""",
    'smartctl': f"""#!/bin/sh
if [ -e "{STATE}/$CCP_FAKE_UNIT/smart_failing" ]; then
  echo "SMART overall-health self-assessment test result: FAILED!"; exit 8
fi
echo "SMART overall-health self-assessment test result: PASSED"
""",
    'timedatectl': f"""#!/bin/sh
[ -e "{STATE}/$CCP_FAKE_UNIT/clock_adrift" ] && echo no || echo yes
""",
}
for name, text in MORE.items():
    (BIN / name).write_text(text)
    os.chmod(BIN / name, 0o755)
for n in ('127.0.0.2', '127.0.0.3'):
    reset(n)
for flag in ('smart_failing', 'clock_adrift'):
    (STATE / '127.0.0.3' / flag).write_text('')
(STATE / '127.0.0.3' / 'noping').write_text('127.0.0.2\n')
r = oper.post('/api/testruns', headers=oh, json={
    'source': testplans.BUILTIN_SOURCE, 'plan': 'plans/system-check.yml', 'node_ids': [a, b]})
rid = r.get_json()['run_id']
got = cells(rid)
for n in sorted(got):
    print('        ', n.ljust(9), ' '.join(s.ljust(4) for s in got[n]))
check('the healthy unit passes every check that applies',
      all(s in ('pass', 'na') for s in got['cy-a']), [(names[i], why('cy-a', names[i]))
                                                      for i, s in enumerate(got['cy-a']) if s == 'fail'])
check('disk health: SMART passes on one unit and fails on the other',
      st('cy-a', 'Disk health') == 'pass' and 'pass their SMART health check' in said('cy-a', 'Disk health')
      and st('cy-b', 'Disk health') == 'fail' and 'SMART health check failed' in why('cy-b', 'Disk health'),
      [why('cy-a', 'Disk health'), why('cy-b', 'Disk health')])
check('other units reachable: the unit that cannot ping its peer says which one',
      st('cy-a', 'Other units reachable') == 'pass' and st('cy-b', 'Other units reachable') == 'fail'
      and 'no answer from: 127.0.0.2' in why('cy-b', 'Other units reachable'),
      [why('cy-a', 'Other units reachable'), why('cy-b', 'Other units reachable')])
check('clock: synchronised passes, adrift fails',
      st('cy-a', 'Clock synchronised') == 'pass' and st('cy-b', 'Clock synchronised') == 'fail',
      [why('cy-a', 'Clock synchronised'), why('cy-b', 'Clock synchronised')])
if LINKED:
    check('network link: the interface of the default route has a link',
          st('cy-a', 'Network link') == 'pass' and f'{LINKED} has a link' in said('cy-a', 'Network link'),
          why('cy-a', 'Network link'))
for name in MORE:
    os.remove(BIN / name)

print('== version ==')
version = pathlib.Path(os.path.dirname(os.path.abspath(__file__)), 'VERSION').read_text().strip()
check('the version is shown in the sidebar', f'v{version}' in oper.get('/').get_data(as_text=True) and version)

print(f'\n{ok} passed, {fail} failed')
sys.exit(1 if fail else 0)
