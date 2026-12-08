"""System snapshots: what a unit consists of and runs, in a form that can be
compared with an earlier snapshot of the same unit.

A snapshot is taken by one POSIX-sh script over the unit's existing SSH
access (nothing is installed on the unit). It has three parts:

  hardware    CPUs, memory total and DIMMs, disks, network interfaces with
              link state and speed, PCI devices, GPUs, InfiniBand ports
  software    OS release, kernel and its command line, BIOS, NVIDIA driver,
              installed packages, mounted filesystems, failed services,
              IP addresses
  kernel_log  error-level kernel messages (dmesg)

diff() says in words what changed between two snapshots. It is what the
cycle test uses: snapshot, reboot, snapshot, compare — a DIMM, disk or GPU
that does not come back after a reboot is named.
"""
import re
from collections import Counter

PARTS = ('hardware', 'software', 'kernel_log')
PART_TITLES = {'hardware': 'Hardware', 'software': 'Software', 'kernel_log': 'Kernel log'}
MEM_TOLERANCE_MB = 64       # MemTotal moves by a little between boots; a DIMM does not
MAX_DMESG = 400

# Reads only; uses sudo -n when it is available without a password (DIMM
# details and, on most installs, the kernel log need root).
SCRIPT = r'''SUDO=
if [ "$(id -u)" != 0 ] && sudo -n true 2>/dev/null; then SUDO='sudo -n'; fi
has() { command -v "$1" > /dev/null 2>&1; }
dmi() { cat "/sys/class/dmi/id/$1" 2>/dev/null; }
echo CCP_SNAP_BEGIN
echo "cpu.model=$(sed -n 's/^model name[^:]*:[[:space:]]*//p' /proc/cpuinfo | head -1)"
echo "cpu.sockets=$(grep '^physical id' /proc/cpuinfo | sort -u | grep -c .)"
echo "cpu.present=$(cat /sys/devices/system/cpu/present 2>/dev/null)"
echo "cpu.online=$(cat /sys/devices/system/cpu/online 2>/dev/null)"
echo "mem.total_mb=$(awk '/^MemTotal:/ { print int($2 / 1024) }' /proc/meminfo)"
if has dmidecode; then
  $SUDO dmidecode -t 17 2>/dev/null | awk -F': *' '
    function flush() { if (loc != "" && size != "" && size !~ /No Module/) print "mem.dimm=" loc " | " size " | " speed " | " part; loc = size = speed = part = "" }
    /^Memory Device/ { flush() }
    /^\tLocator:/ { loc = $2 } /^\tSize:/ { size = $2 } /^\tSpeed:/ { speed = $2 } /^\tPart Number:/ { part = $2 }
    END { flush() }'
fi
lsblk -dnb -o NAME,SIZE,TYPE,MODEL,SERIAL 2>/dev/null | awk '
  $3 == "disk" && $2 > 0 && $1 !~ /^(zram|loop|ram|nbd)/ { size = $2; $1 = $2 = $3 = ""; sub(/^ +/, ""); print "disk=" int(size / 1000000000) " GB | " $0 }'
for d in /sys/class/net/*; do
  [ -e "$d/device" ] || continue
  echo "nic=${d##*/} | $(cat "$d/address" 2>/dev/null) | link $(cat "$d/operstate" 2>/dev/null) | $(cat "$d/speed" 2>/dev/null || echo '?') Mb/s"
done
has lspci && lspci -mm 2>/dev/null | sed -n 's/^\([^ ]*\) "\([^"]*\)" "\([^"]*\)" "\([^"]*\)".*/pci=\1 | \2 | \3 \4/p'
if has nvidia-smi; then
  if out=$(timeout 60 nvidia-smi --query-gpu=uuid,name,memory.total,pcie.link.width.current,pcie.link.width.max --format=csv,noheader,nounits 2>/dev/null); then
    printf '%s\n' "$out" | awk -F', *' 'NF >= 5 { print "gpu=" $1 " | " $2 " | " $3 " MiB | PCIe x" $4 " of x" $5 }'
  else
    echo "gpu.query=nvidia-smi fails"
  fi
fi
for p in /sys/class/infiniband/*/ports/*; do
  [ -e "$p/state" ] || continue
  echo "ib=${p#/sys/class/infiniband/} | $(cat "$p/state") | $(cat "$p/rate" 2>/dev/null)"
done
echo "os.release=$(. /etc/os-release 2>/dev/null; echo "$PRETTY_NAME")"
echo "os.kernel=$(uname -r)"
echo "os.cmdline=$(cat /proc/cmdline 2>/dev/null)"
echo "fw.bios=$(dmi bios_vendor) $(dmi bios_version) $(dmi bios_date)"
echo "fw.system=$(dmi sys_vendor) $(dmi product_name)"
[ -r /proc/driver/nvidia/version ] && echo "driver.nvidia=$(sed -n 1p /proc/driver/nvidia/version)"
if has dpkg-query; then
  echo "pkg.count=$(dpkg-query -W -f='${db:Status-Abbrev}\n' 2>/dev/null | grep -c '^ii')"
  echo "pkg.hash=$(dpkg-query -W -f='${Package} ${Version} ${db:Status-Abbrev}\n' 2>/dev/null | sort | sha256sum | cut -c1-16)"
fi
has findmnt && findmnt -rn -t ext2,ext3,ext4,xfs,btrfs,zfs,vfat,nfs,nfs4,lustre,beegfs -o TARGET,FSTYPE,OPTIONS 2>/dev/null \
  | awk '{ split($3, o, ","); print "mount=" $1 " | " $2 " | " o[1] }'
has systemctl && systemctl --failed --no-legend --plain 2>/dev/null | awk 'NF { print "service.failed=" $1 }'
ip -o -4 addr show scope global 2>/dev/null | awk '{ print "addr=" $2 " | " $4 }'
if out=$($SUDO dmesg --notime --level=emerg,alert,crit,err 2>/dev/null); then
  echo "dmesg.readable=yes"
  printf '%s\n' "$out" | awk 'NF && !seen[$0]++ { print "dmesg=" $0 }' | head -400
else
  echo "dmesg.readable=no"
fi
echo CCP_SNAP_END
'''

# key, part, label, how it is compared:
#   scalar   one value; any change counts
#   mem      megabytes; a change larger than MEM_TOLERANCE_MB counts
#   keyed    "id | details" items; missing, new and changed ids count
#   items    unordered items; missing and new ones count
#   newonly  unordered items; only ones that were not there before count
FIELDS = [
    ('cpu.model', 'hardware', 'CPU model', 'scalar'),
    ('cpu.sockets', 'hardware', 'CPU sockets', 'scalar'),
    ('cpu.present', 'hardware', 'CPUs present', 'scalar'),
    ('cpu.online', 'hardware', 'CPUs online', 'scalar'),
    ('mem.total_mb', 'hardware', 'Memory', 'mem'),
    ('mem.dimm', 'hardware', 'DIMM', 'keyed'),
    ('disk', 'hardware', 'Disk', 'items'),
    ('nic', 'hardware', 'Network interface', 'keyed'),
    ('pci', 'hardware', 'PCI device', 'keyed'),
    ('gpu', 'hardware', 'GPU', 'keyed'),
    ('gpu.query', 'hardware', 'GPU query', 'scalar'),
    ('ib', 'hardware', 'InfiniBand port', 'keyed'),
    ('os.release', 'software', 'OS release', 'scalar'),
    ('os.kernel', 'software', 'Kernel', 'scalar'),
    ('os.cmdline', 'software', 'Kernel command line', 'scalar'),
    ('fw.bios', 'software', 'BIOS', 'scalar'),
    ('fw.system', 'software', 'System model', 'scalar'),
    ('driver.nvidia', 'software', 'NVIDIA driver', 'scalar'),
    ('pkg.count', 'software', 'Installed packages', 'scalar'),
    ('pkg.hash', 'software', 'Package versions', 'scalar'),
    ('mount', 'software', 'Filesystem', 'keyed'),
    ('service.failed', 'software', 'Failed service', 'newonly'),
    ('addr', 'software', 'IP address', 'items'),
    ('dmesg.readable', 'kernel_log', 'Kernel log readable', 'scalar'),
    ('dmesg', 'kernel_log', 'Kernel error', 'newonly'),
]
_MULTI = {key for key, _part, _label, how in FIELDS if how in ('keyed', 'items', 'newonly')}
_KNOWN = {key for key, *_ in FIELDS}
# decimal numbers, 0x… and bare hex words such as an MCE status or an address
_NUMBERS = re.compile(r'0x[0-9a-fA-F]+|\b[0-9a-fA-F]{8,}\b|\d+')


def parse(text):
    """Snapshot dict from the script's output, or None when the markers are
    missing (the script did not run to the end). Single values are strings,
    repeated keys are lists in the order printed."""
    start, end = text.find('CCP_SNAP_BEGIN'), text.rfind('CCP_SNAP_END')
    if start < 0 or end < start:
        return None
    snap = {key: [] for key in _MULTI}
    for line in text[start:end].splitlines()[1:]:
        key, sep, value = line.partition('=')
        if not sep or key not in _KNOWN:
            continue
        value = ' '.join(value.split())
        if key in _MULTI:
            if value and len(snap[key]) < (MAX_DMESG if key == 'dmesg' else 4096):
                snap[key].append(value)
        else:
            snap[key] = value
    return snap


def _keyed(items):
    out = {}
    for item in items:
        ident, _, rest = item.partition(' | ')
        out[ident] = rest
    return out


def _same_message(line):
    """A kernel message with its numbers blanked: the same fault at another
    address or on another CPU is the same message."""
    return _NUMBERS.sub('N', line)


def diff(base, cur, parts=PARTS):
    """What is different in `cur` compared with `base`, as sentences."""
    out = []
    for key, part, label, how in FIELDS:
        if part not in parts:
            continue
        if how == 'scalar':
            old, new = base.get(key, ''), cur.get(key, '')
            if old == new:
                continue
            if key == 'pkg.hash':
                # the count already says so when packages came or went
                if base.get('pkg.count') == cur.get('pkg.count'):
                    out.append('Package versions changed (same number of packages)')
            elif key == 'pkg.count':
                out.append(f'{label}: {old or "unknown"} before, {new or "unknown"} now')
            else:
                out.append(f'{label}: was "{old or "none"}", now "{new or "none"}"')
        elif how == 'mem':
            try:
                old, new = int(base.get(key) or 0), int(cur.get(key) or 0)
            except ValueError:
                continue
            if abs(old - new) > MEM_TOLERANCE_MB:
                out.append(f'{label}: {old:,} MB before, {new:,} MB now '
                           f'({abs(old - new):,} MB {"less" if new < old else "more"})')
        elif how == 'keyed':
            old, new = _keyed(base.get(key, [])), _keyed(cur.get(key, []))
            for ident in old:
                if ident not in new:
                    out.append(f'{label} missing: {ident} ({old[ident]})')
                elif old[ident] != new[ident]:
                    out.append(f'{label} {ident} changed: was "{old[ident]}", now "{new[ident]}"')
            out.extend(f'{label} new: {ident} ({new[ident]})' for ident in new if ident not in old)
        elif how == 'items':
            old, new = Counter(base.get(key, [])), Counter(cur.get(key, []))
            out.extend(f'{label} missing: {item}' for item in (old - new).elements())
            out.extend(f'{label} new: {item}' for item in (new - old).elements())
        else:   # newonly
            seen = {_same_message(i) for i in base.get(key, [])}
            fresh = []
            for item in cur.get(key, []):
                norm = _same_message(item)
                if norm not in seen:
                    seen.add(norm)
                    fresh.append(item)
            word = 'Service failed that did not fail before' if key == 'service.failed' \
                else 'New kernel error'
            out.extend(f'{word}: {item[:300]}' for item in fresh)
    return out


def summary(snap):
    """One line: enough to see the snapshot is of the right machine."""
    bits = []
    cpus = snap.get('cpu.online') or snap.get('cpu.present')
    if cpus:
        bits.append(f'CPUs {cpus}')
    if snap.get('mem.total_mb'):
        try:
            bits.append(f'{int(snap["mem.total_mb"]):,} MB memory')
        except ValueError:
            pass
    for key, one, many in (('mem.dimm', 'DIMM', 'DIMMs'), ('disk', 'disk', 'disks'),
                           ('nic', 'network interface', 'network interfaces'),
                           ('gpu', 'GPU', 'GPUs'), ('pci', 'PCI device', 'PCI devices')):
        n = len(snap.get(key, []))
        if n:
            bits.append(f'{n} {one if n == 1 else many}')
    if snap.get('os.kernel'):
        bits.append(f'kernel {snap["os.kernel"]}')
    if snap.get('dmesg.readable') == 'yes':
        n = len(snap.get('dmesg', []))
        bits.append(f'{n} kernel error line{"" if n == 1 else "s"}')
    else:
        bits.append('kernel log not readable (needs root or sudo)')
    return ', '.join(bits)


def render(snap, parts=PARTS):
    """The snapshot as text, part by part, for the saved output of a step."""
    lines = []
    for part in PARTS:
        if part not in parts:
            continue
        lines.append(f'--- {PART_TITLES[part]} ---')
        for key, p, label, how in FIELDS:
            if p != part:
                continue
            value = snap.get(key)
            if key in _MULTI:
                items = value or []
                if key == 'pci' and len(items) > 12:
                    lines.append(f'{label}s: {len(items)}')
                    continue
                shown = items[:40]
                lines.extend(f'{label}: {item}' for item in shown)
                if len(items) > len(shown):
                    lines.append(f'{label}: … and {len(items) - len(shown)} more')
            elif value:
                lines.append(f'{label}: {value}')
    return '\n'.join(lines) + '\n'
