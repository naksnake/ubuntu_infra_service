"""SQLite persistence for the Cluster Control Panel.

One connection per thread (gunicorn gthread workers + background job threads each
get their own). SQLite in WAL mode handles the low write concurrency of a lab
control panel comfortably; the schema is created and the bootstrap admin seeded
on first import.
"""
import os
import sys
import json
import time
import sqlite3
import threading

from werkzeug.security import generate_password_hash

DB_PATH = os.environ.get('CCP_DB', '/data/ccp/ccp.db')

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'viewer',
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    address    TEXT NOT NULL,
    conn       TEXT NOT NULL DEFAULT 'ssh',     -- 'ssh' | 'local'
    ssh_user   TEXT NOT NULL DEFAULT 'root',
    ssh_port   INTEGER NOT NULL DEFAULT 22,
    groups     TEXT NOT NULL DEFAULT '',        -- comma-separated
    created_at INTEGER NOT NULL,
    -- lifecycle: discovered | onboarding | managed | failed | unverified.
    -- Only the onboarding/verify job may set 'managed' on an ssh node — and
    -- only after password auth, key install and key-auth execution all pass.
    state        TEXT NOT NULL DEFAULT 'unverified',
    state_detail TEXT NOT NULL DEFAULT '',
    mac          TEXT NOT NULL DEFAULT '',      -- from DHCP discovery, if known
    onboarded_at INTEGER,                       -- when the node became managed
    -- topology: from an imported rack layout row (topo_source='layout') or
    -- parsed from the hostname rack0_sled1_gpu (topo_source='hostname');
    -- NULL/'' when neither places the node. Recomputed, never typed in.
    rack         INTEGER,
    sled         INTEGER,
    role         TEXT NOT NULL DEFAULT '',
    topo_source  TEXT NOT NULL DEFAULT ''
    -- databases created before 2026-09-10 also carry cluster_id and a
    -- clusters table (the Clusters feature was removed); both are ignored
);

CREATE TABLE IF NOT EXISTS scripts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    kind        TEXT NOT NULL DEFAULT 'shell',  -- 'shell' | 'playbook'
    description TEXT NOT NULL DEFAULT '',
    content     TEXT NOT NULL DEFAULT '',
    updated_at  INTEGER NOT NULL,
    updated_by  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,                  -- 'shell' | 'ansible'
    target      TEXT NOT NULL DEFAULT '',       -- human-readable node list
    spec        TEXT NOT NULL DEFAULT '{}',     -- JSON payload
    status      TEXT NOT NULL DEFAULT 'running',-- running | success | failed
    exit_code   INTEGER,
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    finished_at INTEGER
);

-- Metadata for uploaded files. The filesystem remains the source of truth for
-- existence/size (listings walk the disk); these rows add ownership, upload
-- time and quota reporting, and power future features (sharing, admin usage
-- reports) without another disk walk.
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    relpath     TEXT NOT NULL,               -- 'folder/sub/name.ext' under the user root
    size        INTEGER NOT NULL DEFAULT 0,
    uploaded_at INTEGER NOT NULL,
    UNIQUE(owner_id, relpath)
);
CREATE INDEX IF NOT EXISTS idx_files_owner ON files(owner_id);

-- One row per node, replaced on rescan. Summary columns feed the inventory,
-- rack view and the node detail view; raw_json keeps the full fact payload so
-- future features need no schema change.
CREATE TABLE IF NOT EXISTS hardware (
    node_id     INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    cpu_model   TEXT NOT NULL DEFAULT '',
    cpu_sockets INTEGER,
    cpu_cores   INTEGER,                     -- total logical CPUs
    threads_per_core INTEGER,
    mem_mb      INTEGER,
    disks       TEXT NOT NULL DEFAULT '',    -- e.g. 'nvme0n1 1.9TB, sda 480GB'
    nics        TEXT NOT NULL DEFAULT '',    -- e.g. 'eno1 192.168.100.21'
    gpu_count   INTEGER NOT NULL DEFAULT 0,
    gpu_model   TEXT NOT NULL DEFAULT '',
    os_name     TEXT NOT NULL DEFAULT '',
    kernel      TEXT NOT NULL DEFAULT '',
    infiniband  TEXT NOT NULL DEFAULT '',
    raw_json    TEXT NOT NULL DEFAULT '{}',
    updated_at  INTEGER NOT NULL
);

-- Physical rack plan imported from an Excel / CSV / JSON / YAML file (see
-- rack_layout.py). Each row places one machine, identified by MAC, hostname
-- or IP; it overrides hostname-derived topology for the node it matches.
CREATE TABLE IF NOT EXISTS rack_layout (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    hostname    TEXT NOT NULL DEFAULT '',    -- planned hostname, may be ''
    mac         TEXT NOT NULL DEFAULT '',    -- normalised AA:BB:CC:DD:EE:FF
    address     TEXT NOT NULL DEFAULT '',
    rack        INTEGER NOT NULL,
    sled        INTEGER,
    role        TEXT NOT NULL DEFAULT '',
    notes       TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT '',    -- uploaded file name
    imported_at INTEGER NOT NULL,
    imported_by TEXT NOT NULL DEFAULT ''
);

-- One execution of a test plan against a set of units (see testrun.py). The
-- plan is snapshotted in plan_json so a result always records exactly what
-- ran, even after the plan file changes. Rows outlive job-history clean-up.
CREATE TABLE IF NOT EXISTS test_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id         INTEGER,                     -- the 'testrun' job (log, history)
    plan_name      TEXT NOT NULL,
    plan_source    TEXT NOT NULL DEFAULT '',
    plan_path      TEXT NOT NULL DEFAULT '',
    plan_json      TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'running',  -- running | passed | failed | stopped | interrupted
    stop_requested INTEGER NOT NULL DEFAULT 0,
    created_by     TEXT NOT NULL DEFAULT '',
    created_at     INTEGER NOT NULL,
    finished_at    INTEGER,
    kind           TEXT NOT NULL DEFAULT 'plan'      -- plan | benchmark
);

-- One verdict per (unit, step). node_name is a snapshot: history stays
-- readable after a unit is renamed or removed from the inventory.
CREATE TABLE IF NOT EXISTS test_results (
    run_id      INTEGER NOT NULL REFERENCES test_runs(id) ON DELETE CASCADE,
    node_id     INTEGER NOT NULL,
    node_name   TEXT NOT NULL,
    step_idx    INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'waiting',     -- waiting | running | pass | fail | na | skipped
    exit_code   INTEGER,
    detail      TEXT NOT NULL DEFAULT '',            -- why it passed / failed / was skipped
    output      TEXT NOT NULL DEFAULT '',            -- tail of the step's output
    started_at  INTEGER,
    finished_at INTEGER,
    PRIMARY KEY (run_id, node_id, step_idx)
);

-- Numbers a test step reported (CCP_METRIC lines). hw_class is a snapshot of
-- the unit's hardware at run time: units are compared with their own kind.
CREATE TABLE IF NOT EXISTS test_metrics (
    run_id      INTEGER NOT NULL REFERENCES test_runs(id) ON DELETE CASCADE,
    node_id     INTEGER NOT NULL,
    node_name   TEXT NOT NULL,
    step_idx    INTEGER NOT NULL,
    name        TEXT NOT NULL,
    value       REAL NOT NULL,
    unit        TEXT NOT NULL DEFAULT '',
    hw_class    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, node_id, step_idx, name)
);
CREATE INDEX IF NOT EXISTS idx_test_metrics_node ON test_metrics(node_id, name);

-- Monitoring (see monitor.py): the latest reading and verdict per managed
-- unit, and a short history of the headline numbers for the charts.
CREATE TABLE IF NOT EXISTS node_health (
    node_id      INTEGER PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    checked_at   INTEGER NOT NULL,
    status       TEXT NOT NULL,                  -- ok | warn | crit | down
    issues       TEXT NOT NULL DEFAULT '',       -- one reason per line
    metrics_json TEXT NOT NULL DEFAULT '{}',
    since        INTEGER NOT NULL                -- when this status began
);
CREATE TABLE IF NOT EXISTS node_samples (
    node_id     INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    ts          INTEGER NOT NULL,
    up          INTEGER NOT NULL,
    cpu_pct     REAL,
    mem_pct     REAL,
    disk_pct    REAL,
    load1       REAL,
    gpu_util    REAL,
    gpu_mem_pct REAL,
    gpu_temp    REAL,
    gpu_power   REAL,
    PRIMARY KEY (node_id, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS audit (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       INTEGER NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    action   TEXT NOT NULL,
    detail   TEXT NOT NULL DEFAULT '',
    ip       TEXT NOT NULL DEFAULT ''
);
"""


def _connect():
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def get_db():
    conn = getattr(_local, 'conn', None)
    if conn is None:
        conn = _local.conn = _connect()
    return conn


def query(sql, args=(), one=False):
    cur = get_db().execute(sql, args)
    rows = cur.fetchall()
    cur.close()
    return (rows[0] if rows else None) if one else rows


def execute(sql, args=()):
    db = get_db()
    cur = db.execute(sql, args)
    db.commit()
    lastrow = cur.lastrowid
    cur.close()
    return lastrow


def audit(username, action, detail='', ip=''):
    execute('INSERT INTO audit (ts, username, action, detail, ip) VALUES (?,?,?,?,?)',
            (int(time.time()), username or '-', action, detail, ip or ''))


def init_db():
    """Create the schema and seed the bootstrap admin + optional demo data.

    Idempotent: safe to run on every worker start."""
    conn = _connect()
    conn.executescript(SCHEMA)
    conn.commit()

    # migration for databases created before per-user file spaces:
    # NULL quota_mb means "use the CCP_USER_QUOTA_MB default".
    cols = [r['name'] for r in conn.execute('PRAGMA table_info(users)')]
    if 'quota_mb' not in cols:
        conn.execute('ALTER TABLE users ADD COLUMN quota_mb INTEGER')
        conn.commit()

    # M1 — node lifecycle (see docs/ccp/db-migration-plan.md). Legacy ssh rows
    # become 'unverified' (CCP cannot know their credentials work; Verify or
    # re-onboarding promotes them); local rows run via subprocess and need no
    # credentials, so they are managed by definition.
    ncols = [r['name'] for r in conn.execute('PRAGMA table_info(nodes)')]
    if 'state' not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN state TEXT NOT NULL DEFAULT 'unverified'")
        conn.execute("ALTER TABLE nodes ADD COLUMN state_detail TEXT NOT NULL DEFAULT ''")
        conn.execute("ALTER TABLE nodes ADD COLUMN mac TEXT NOT NULL DEFAULT ''")
        conn.execute('ALTER TABLE nodes ADD COLUMN onboarded_at INTEGER')
        conn.execute("UPDATE nodes SET state='managed' WHERE conn='local'")
        conn.commit()

    # M3 — hostname-driven topology: parse rack/sled/role out of every
    # existing node name once; thereafter they are recomputed on rename.
    ncols = [r['name'] for r in conn.execute('PRAGMA table_info(nodes)')]
    if 'rack' not in ncols:
        conn.execute('ALTER TABLE nodes ADD COLUMN rack INTEGER')
        conn.execute('ALTER TABLE nodes ADD COLUMN sled INTEGER')
        conn.execute("ALTER TABLE nodes ADD COLUMN role TEXT NOT NULL DEFAULT ''")
        conn.commit()
        import topology                # local import: topology imports db
        topology.backfill(conn)

    # M7 — rack layout files: remember where each node's topology came from
    ncols = [r['name'] for r in conn.execute('PRAGMA table_info(nodes)')]
    if 'topo_source' not in ncols:
        conn.execute("ALTER TABLE nodes ADD COLUMN topo_source TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE nodes SET topo_source='hostname' WHERE rack IS NOT NULL")
        conn.commit()

    # M8 — built-in benchmarks are test runs of their own kind
    tcols = [r['name'] for r in conn.execute('PRAGMA table_info(test_runs)')]
    if 'kind' not in tcols:
        conn.execute("ALTER TABLE test_runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'plan'")
        conn.commit()

    # M4–M6 (clusters, Slurm settings) are retired: the Clusters feature was
    # removed on 2026-09-10. Existing databases keep nodes.cluster_id and the
    # clusters table (SQLite cannot drop them cheaply); nothing reads them.

    # A worker restart aborts any in-flight onboarding thread; reset those
    # rows to a retryable state (mirrors the running-jobs reaper below).
    conn.execute("UPDATE nodes SET state='failed', "
                 "state_detail='onboarding interrupted by restart — retry' "
                 "WHERE state='onboarding'")
    conn.commit()

    # The single worker runs jobs in in-process threads; if it restarts, those
    # threads are gone, so any job still marked 'running' is orphaned. Reap them
    # so they don't linger forever.
    conn.execute("UPDATE jobs SET status='failed', finished_at=? "
                 "WHERE status='running'", (int(time.time()),))
    # Same for test runs: the thread driving the units is gone. Finished
    # verdicts are kept; whatever had not finished is closed as skipped.
    conn.execute("UPDATE test_results SET status='skipped', "
                 "detail='CCP restarted before this step finished', finished_at=? "
                 "WHERE status IN ('waiting','running') AND run_id IN "
                 "(SELECT id FROM test_runs WHERE status='running')",
                 (int(time.time()),))
    conn.execute("UPDATE test_runs SET status='interrupted', finished_at=? "
                 "WHERE status='running'", (int(time.time()),))
    conn.commit()

    admin_user = os.environ.get('CCP_ADMIN_USER', 'admin')
    admin_pw = os.environ.get('CCP_ADMIN_PASSWORD', '')
    have_users = conn.execute('SELECT COUNT(*) AS c FROM users').fetchone()['c']
    if have_users == 0 and admin_pw:
        conn.execute(
            'INSERT INTO users (username, password_hash, role, created_at) VALUES (?,?,?,?)',
            (admin_user, generate_password_hash(admin_pw), 'admin', int(time.time())))
        conn.commit()
    elif have_users == 0 and not admin_pw:
        # No users and no bootstrap password → nobody can log in and there is no
        # way to create the first account. Make the cause obvious in the logs.
        sys.stderr.write(
            '[ccp] WARNING: no users exist and CCP_ADMIN_PASSWORD is not set — '
            'login is impossible. Set CCP_ADMIN_PASSWORD in .env and recreate the '
            'container (docker compose up -d --force-recreate ccp).\n')
        sys.stderr.flush()

    if os.environ.get('CCP_DEMO', '').lower() in ('1', 'true', 'yes'):
        _seed_demo(conn)

    conn.close()


def _seed_demo(conn):
    """Add a self-contained localhost node + sample script/playbook so the panel
    is immediately usable without any real SSH hosts. Only runs when the tables
    are empty."""
    now = int(time.time())
    if conn.execute('SELECT COUNT(*) AS c FROM nodes').fetchone()['c'] == 0:
        conn.execute(
            'INSERT INTO nodes (name, address, conn, ssh_user, ssh_port, groups, created_at, state) '
            'VALUES (?,?,?,?,?,?,?,?)',
            ('control-plane', 'localhost', 'local', 'root', 22, 'demo,control', now, 'managed'))
    if conn.execute('SELECT COUNT(*) AS c FROM scripts').fetchone()['c'] == 0:
        conn.execute(
            'INSERT INTO scripts (name, kind, description, content, updated_at, updated_by) '
            'VALUES (?,?,?,?,?,?)',
            ('collect-facts', 'shell', 'Print host, kernel, uptime and memory',
             'echo "== $(hostname) =="\nuname -a\nuptime\nfree -h 2>/dev/null || vm_stat',
             now, 'system'))
        conn.execute(
            'INSERT INTO scripts (name, kind, description, content, updated_at, updated_by) '
            'VALUES (?,?,?,?,?,?)',
            ('ping-check', 'playbook', 'Ansible ping + gather a couple of facts',
             '---\n'
             '- name: Connectivity and basic facts\n'
             '  hosts: all\n'
             '  gather_facts: true\n'
             '  tasks:\n'
             '    - name: Ping\n'
             '      ansible.builtin.ping:\n'
             '    - name: Show distribution\n'
             '      ansible.builtin.debug:\n'
             '        msg: "{{ ansible_distribution | default(\'unknown\') }} '
             '{{ ansible_distribution_version | default(\'\') }}"\n',
             now, 'system'))
    conn.commit()
