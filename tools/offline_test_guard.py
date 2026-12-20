"""Run one T1 command or an explicitly authorized, fixed T2 host probe.

This is a test supervisor, not a sandbox or permission to run T2/T3 workloads.
"""
import argparse
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.reuse_guard_policy import GuardPolicy, ADMISSION_FULL, ADMISSION_SOME, ADMISSION_SECONDS
from tools.test_runtime import (
    atomic_write_json, cgroup_diagnostics, offline_environment, read_cgroup_limits,
    read_host_memory_psi, read_proc_identity, result_exit_code, short_temporary_directory,
    show_user_unit,
)

SPEC = C = OUT = None
CG = Path('/sys/fs/cgroup')
MIB = 1024**2
MIN_OFFLINE_MEMORY_MIB = 256
DEFAULT_MEMORY_MIB = 512
MAX_OFFLINE_MEMORY_MIB = 1024
DMABUF_COMMAND = [
    '/usr/bin/python3', '-m', 'unittest', '-v',
    'test_dmabuf_roundtrip.DmaBufRoundtripTests.'
    'test_gpu_dmabuf_roundtrip_when_render_node_is_accessible',
]
PREFIXES = {'offline': 'unifier-t1-', 'host-fuse': 'unifier-t2-fuse-',
            'host-dmabuf': 'unifier-t2-dmabuf-'}
SERVER_BUILD_MEMORY_MIB = 2048
HOST_FUSE_COMMAND = [
    '/usr/bin/unshare', '--user', '--map-root-user', '--mount',
    '--propagation', 'private', '--', '/usr/bin/python3',
]


def write(name, value):
    atomic_write_json(OUT / name, value, suffix='.tmp')


def call(argv):
    return subprocess.check_output(argv, timeout=12, text=True).strip()


def fields(unit):
    return show_user_unit(
        unit,
        ('InvocationID', 'ControlGroup', 'ActiveState', 'MainPID',
         'ExecMainCode', 'ExecMainStatus', 'Result', 'LoadState'),
        timeout=12,
        tail_stderr=False,
    )


def proc(pid):
    identity = read_proc_identity(pid)
    identity['pid'] = pid
    return identity


def limits(group):
    return read_cgroup_limits(
        CG / group.lstrip('/'),
        ('memory.max', 'memory.high', 'memory.swap.max', 'pids.max', 'cpu.max'),
    )


def metrics(group):
    root = CG / group.lstrip('/')
    def events(name):
        return dict((k, int(v)) for k, v in
                    (line.split() for line in (root / name).read_text().splitlines()))
    processes = []
    for pid in (root / 'cgroup.procs').read_text().split():
        try:
            processes.append(proc(int(pid)))
        except (FileNotFoundError, ProcessLookupError):
            pass  # An exited task can disappear between the two procfs reads.
    return {'memory': int((root / 'memory.current').read_text()),
            'tasks': int((root / 'pids.current').read_text()),
            'memory_peak': int((root / 'memory.peak').read_text()),
            'tasks_peak': int((root / 'pids.peak').read_text()),
            'memory_events': events('memory.events'),
            'pids_events': events('pids.events'), 'cpu_stat': events('cpu.stat'),
            'processes': processes, **cgroup_diagnostics(root)}


def host():
    return read_host_memory_psi()


def intel_sample(expected=None):
    source = str(ROOT / 'src')
    if source not in sys.path:
        sys.path.insert(0, source)
    from tools.hardware_guard_policy import FIXTURES, observe_device, observe_gpu
    fixture = FIXTURES['intel']
    device = observe_device(fixture)
    if expected is not None and device != expected:
        raise RuntimeError('Intel render node changed')
    return {'device': device, **observe_gpu(fixture, 96 * 53 * 4)}


def on_build_server():
    """The expanded build budget has been sized for one measured host."""
    if os.uname().nodename.split('.')[0] != 'b0512' or len(os.sched_getaffinity(0)) < 2:
        return False
    cpuinfo = Path('/proc/cpuinfo').read_text()
    meminfo = Path('/proc/meminfo').read_text().splitlines()
    return ('E5-2686 v4' in cpuinfo and
            any(line.startswith('MemTotal:') and int(line.split()[1]) >= 120 * 1024**2
                for line in meminfo))


def admission_bytes(memory_mib, reserve):
    worst_mib = memory_mib + 64  # The independent supervisor has its own cgroup.
    return reserve + (worst_mib + max(128, (worst_mib + 9) // 10)) * MIB


def worker():
    # A signal must unwind our private temporary directory too.
    def interrupted(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    with short_temporary_directory() as temporary:
        path = Path(temporary)
        st = path.stat()
        write('temporary.json', {'path': str(path), 'device': st.st_dev, 'inode': st.st_ino})
        return run_worker(path)


def run_worker(temporary):
    identity = proc(os.getpid())
    write('worker-ready.json', {'identity': identity, 'limits': limits(identity['cgroup'])})
    deadline = time.monotonic() + C['seconds']
    # systemd BindsTo handles supervisor exit; heartbeat handles a live but stuck supervisor.
    while not (OUT / 'go').exists():
        if time.monotonic() > deadline:
            raise RuntimeError('no verified launch permission')
        time.sleep(.05)
    private = Path(C.get('private_root', str(OUT / 'private')))
    env = offline_environment(Path(C['root']), private, temporary, C.get('environment'))
    if C.get('scope') == 'host-dmabuf':
        env.update(MULTILINUX_INTEGRATION='1', MULTILINUX_RENDER_NODE='/dev/dri/renderD128',
                   UNIFIER_DMABUF_RECEIPT=str(OUT / 'dmabuf.json'), PATH='/usr/bin:/bin')
    with (OUT / 'command.log').open('wb') as log:
        stdin = open(C['stdin'], 'rb') if C.get('stdin') else subprocess.DEVNULL
        child = subprocess.Popen(C['command'], cwd=C['root'], env=env,
                                 stdin=stdin, stdout=log, stderr=subprocess.STDOUT)
        try:
            identity_record = proc(child.pid)
        except FileNotFoundError:
            if child.poll() is None:
                raise
            identity_record = None  # A fast command may exit before registration.
        write('command-identity.json', {'identity': identity_record, 'argv': C['command']})
        while child.poll() is None:
            heartbeat = json.loads((OUT / 'heartbeat.json').read_text())['monotonic']
            if time.monotonic() - heartbeat > 2:
                raise RuntimeError('independent supervisor heartbeat stale')
            if time.monotonic() > deadline:
                raise RuntimeError('command deadline')
            time.sleep(.1)
        write('worker-final-cgroup.json', metrics(identity['cgroup']))
        write('command-result.json', {'exit_code': child.returncode, 'finished': time.time()})
        return child.returncode


def guardian():
    reason = None
    owned = None
    minimum = 2**63
    peak_memory = peak_tasks = 0
    job_lock = None
    start = time.monotonic()
    unit = C['unit'] + '-work.service'
    ownunit = C['unit'] + '-guard.service'
    memory_mib = C['memory_mib']
    memory_high_mib = memory_mib * 7 // 8
    cpu_count = 2 if C.get('server_build') else 1
    scope = {'host-fuse': 'T2 host FUSE only; private namespace, no containers or GUI',
             'host-dmabuf': 'T2 Intel DMA-BUF only; offscreen, no containers or GUI'
             }.get(C.get('scope'), 'T1 offline only; containers and GUI not admitted')
    gpu = C.get('scope') == 'host-dmabuf'
    receipt = {'reserve_bytes': C['reserve_bytes'], 'command': C['command'],
               'scope': scope,
               'supervisor': proc(os.getpid())}
    receipt['supervisor_limits'] = limits(receipt['supervisor']['cgroup'])
    try:
        if (OUT / 'abort.json').exists():
            raise RuntimeError('persistent abort record exists')
        lockpath = ROOT / '.lab/agents/test-job.lock'
        lockpath.parent.mkdir(parents=True, exist_ok=True)
        job_lock = os.open(lockpath, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        fcntl.flock(job_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if shutil.disk_usage(ROOT).free < max(5 * 1024**3, shutil.disk_usage(ROOT).total // 10):
            raise RuntimeError('BLOCKED_DISK')
        supervisor_limits = receipt['supervisor_limits']
        quota, period = supervisor_limits['cpu.max'].split()
        if (supervisor_limits['memory.max'] != str(64*MIB)
                or supervisor_limits['memory.high'] != str(48*MIB)
                or supervisor_limits['memory.swap.max'] != '0' or supervisor_limits['pids.max'] != '16'
                or quota == 'max' or not 0 < int(quota) <= int(period)):
            raise RuntimeError('supervisor hard budget mismatch')
        # Fresh admission, including the independent monitor and margin.
        threshold = admission_bytes(memory_mib, C['reserve_bytes'])
        receipt['admission_bytes'] = threshold
        with (OUT / 'admission.jsonl').open('w') as log:
            stable_since = None
            admission_deadline = time.monotonic() + 60
            while True:
                sample = host()
                log.write(json.dumps(sample) + '\n')
                log.flush()
                if (sample['available'] < threshold or sample['psi']['full']['avg10'] >= ADMISSION_FULL
                        or sample['psi']['some']['avg10'] >= ADMISSION_SOME):
                    stable_since = None
                elif stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= ADMISSION_SECONDS:
                    break
                if time.monotonic() >= admission_deadline:
                    raise RuntimeError(f'no continuous {ADMISSION_SECONDS}s admission window within 60s')
                time.sleep(.25)
        write('heartbeat.json', {'monotonic': time.monotonic()})
        properties = ['MemoryMax=' + str(memory_mib) + 'M',
                      'MemoryHigh=' + str(memory_high_mib) + 'M',
                      'MemorySwapMax=0', 'TasksMax=96', f'CPUQuota={cpu_count * 100}%',
                      'RuntimeMaxSec=' + str(C['seconds']), 'TimeoutStopSec=10s',
                      'KillMode=control-group', 'Restart=no', 'LimitCORE=0',
                      'UMask=0077', 'BindsTo=' + ownunit, 'After=' + ownunit]
        args = ['systemd-run', '--user', '--quiet', '--unit=' + unit,
                '--working-directory=' + C['root']]
        for value in properties:
            args += ['--property=' + value]
        call(args + ['/usr/bin/python3', str(Path(__file__).resolve()), 'worker', str(SPEC)])
        owned = fields(unit)
        receipt['unit_identity'] = owned
        ready_deadline = time.monotonic() + 5
        while not (OUT / 'worker-ready.json').exists():
            write('heartbeat.json', {'monotonic': time.monotonic()})
            if time.monotonic() > ready_deadline:
                raise RuntimeError('worker did not register')
            time.sleep(.1)
        ready = json.loads((OUT / 'worker-ready.json').read_text())
        group = ready['identity']['cgroup']
        actual = ready['limits']
        quota, period = actual['cpu.max'].split()
        if (owned['ControlGroup'] != group or int(actual['memory.max']) != memory_mib * MIB
                or actual['memory.high'] != str(memory_high_mib * MIB)
                or actual['memory.swap.max'] != '0' or actual['pids.max'] != '96'
                or quota == 'max' or not 0 < int(quota) <= cpu_count * int(period)
                or (cpu_count == 2 and int(quota) != 2 * int(period))):
            raise RuntimeError('actual worker cgroup budget mismatch')
        receipt['worker'] = ready
        if gpu:
            receipt['gpu_before'] = intel_sample()
        (OUT / 'go').touch()
        policy = GuardPolicy(reserve=C['reserve_bytes'], memory_limit=memory_mib * MIB,
                             task_limit=96, deadline=start+C['seconds']+65)
        with (OUT / 'samples.jsonl').open('w') as log:
            while True:
                sample = host()
                if gpu:
                    sample['gpu'] = intel_sample(receipt['gpu_before']['device'])
                minimum = min(minimum, sample['available'])
                write('heartbeat.json', {'monotonic': time.monotonic()})
                try:
                    load = metrics(group)
                except OSError as exc:
                    # An empty cgroup may disappear between metric reads.
                    # Accept teardown only with both durable worker receipts;
                    # final event counters are still checked below.
                    if (exc.errno in {errno.ENOENT, errno.ENODEV}
                            and (OUT / 'command-result.json').exists()
                            and (OUT / 'worker-final-cgroup.json').exists()):
                        break
                    raise
                receipt['last_cgroup_metrics'] = load
                peak_memory = max(peak_memory, load['memory'])
                peak_tasks = max(peak_tasks, load['tasks'])
                decision = policy.check({
                    'available': sample['available'], 'full': sample['psi']['full']['avg10'],
                    'some': sample['psi']['some']['avg10'], 'memory': load['memory'],
                    'tasks': load['tasks'], 'oom_events': sum(load['memory_events'].get(k, 0)
                    for k in ('oom', 'oom_kill')), 'max_events': load['memory_events'].get('max', 0),
                    'pids_events': load['pids_events'].get('max', 0)}, now=time.monotonic())
                log.write(json.dumps({'host': sample, 'load': load}) + '\n')
                log.flush()
                if decision:
                    raise RuntimeError(decision)
                if not policy.may_enqueue({'tasks': load['tasks']}):
                    (OUT / 'queue-closed').touch()
                if (OUT / 'command.log').exists() and (OUT / 'command.log').stat().st_size > 20 * MIB:
                    raise RuntimeError('log budget exceeded')
                if time.monotonic() - start > C['seconds'] + 65:
                    raise RuntimeError('supervisor total deadline')
                if (OUT / 'command-result.json').exists():
                    break
                if proc(ready['identity']['pid']) != ready['identity']:
                    raise RuntimeError('worker lost without receipt')
                time.sleep(.25)
        receipt['command_result'] = json.loads((OUT / 'command-result.json').read_text())
        if gpu and receipt['command_result']['exit_code'] == 0:
            result = json.loads((OUT / 'dmabuf.json').read_text())
            if (result.get('passed') is not True or result.get('resources_released') is not True
                    or result.get('render_node') != '/dev/dri/renderD128'
                    or result['readback']['matching_pixels'] != 96 * 53):
                raise RuntimeError('missing or invalid DMA-BUF readback')
        receipt['worker_final_cgroup'] = json.loads((OUT / 'worker-final-cgroup.json').read_text())
        final = receipt['worker_final_cgroup']
        if (any(final['memory_events'].get(k, 0) for k in ('max', 'oom', 'oom_kill'))
                or final['pids_events'].get('max', 0)):
            raise RuntimeError('final hard resource event: invalid sample')
    except Exception as exc:
        reason = str(exc)
        write('abort.json', {'reason': reason, 'at': time.time()})
    finally:
        try:
            finish_owned_unit(owned, receipt, unit)
            clean_temporary(receipt)
        except Exception as exc:
            reason = (reason or '') + ' CLEANUP_UNKNOWN: ' + str(exc)
        if job_lock is not None:
            os.close(job_lock)
        receipt.update(reason=reason, min_available_bytes=minimum if minimum != 2**63 else None,
                       peak_memory_bytes=peak_memory, peak_tasks=peak_tasks,
                       elapsed_seconds=time.monotonic() - start)
        receipt['state'] = 'INVALID' if reason else ('PASS' if receipt.get('command_result', {}).get('exit_code') == 0 else 'FAIL')
        write('receipt.json', receipt)
    return result_exit_code(reason, receipt.get('command_result'))


def finish_owned_unit(owned, receipt, unit):
    if owned:
        current = fields(unit)
        group = CG / owned['ControlGroup'].lstrip('/')
        gone = not group.exists()
        if gone and not current.get('InvocationID'):
            receipt['already_exited'] = True
            receipt['cgroup_removed'] = True
            receipt['final_unit'] = current
        elif current.get('InvocationID') != owned['InvocationID'] or (current.get('ControlGroup') and current['ControlGroup'] != owned['ControlGroup']):
            raise RuntimeError('unit identity changed')
        else:
            try:
                call(['systemctl', '--user', 'stop', unit])
            except subprocess.CalledProcessError as exc:
                if exc.returncode != 5:
                    raise
                # A finished transient service can unload between show and
                # stop. Only treat that race as clean if the exact scope is
                # gone and the name was not reused.
                final = fields(unit)
                if (group.exists() or final.get('LoadState') != 'not-found'
                        or final.get('InvocationID') or final.get('ControlGroup')
                        or final.get('MainPID') != '0' or final.get('ActiveState') != 'inactive'):
                    raise
                receipt['already_exited'] = True
            else:
                final = fields(unit)
            receipt['final_unit'] = final
            receipt['cgroup_removed'] = not group.exists()
            if group.exists() and int((group/'pids.current').read_text()) != 0:
                raise RuntimeError('owned workload still has tasks after stop')


def clean_temporary(receipt):
    marker = OUT / 'temporary.json'
    if not marker.exists():
        return
    value = json.loads(marker.read_text())
    path = Path(value['path'])
    if path.parent != Path('/tmp') or not path.name.startswith('ut-') or path.is_symlink():
        raise RuntimeError('temporary path identity invalid')
    if path.exists():
        st = path.stat()
        if (st.st_dev, st.st_ino) != (value['device'], value['inode']):
            raise RuntimeError('temporary path was replaced')
        shutil.rmtree(path)
    receipt['temporary_removed'] = True


def validate_spec(config):
    scope = config.get('scope', 'offline')
    if scope not in PREFIXES:
        raise ValueError('invalid guarded job scope')
    prefix = PREFIXES[scope]
    max_seconds = {'host-fuse': 120, 'host-dmabuf': 90, 'offline': 300}[scope]
    min_memory_mib = MIN_OFFLINE_MEMORY_MIB
    max_memory_mib = MAX_OFFLINE_MEMORY_MIB
    server_build = config.get('server_build', False)
    if type(server_build) is not bool:
        raise ValueError('invalid server build setting')
    if server_build:
        if scope != 'offline' or not on_build_server():
            raise ValueError('server build requires the measured Xeon host and offline scope')
        min_memory_mib = max_memory_mib = SERVER_BUILD_MEMORY_MIB
    elif scope != 'offline':
        min_memory_mib = max_memory_mib = DEFAULT_MEMORY_MIB
    memory_mib = config.get('memory_mib')
    if (type(memory_mib) is not int or not min_memory_mib <= memory_mib <= max_memory_mib
            or config.get('reserve_bytes') != 1024**3
            or type(config.get('seconds')) is not int or not 1 <= config['seconds'] <= max_seconds
            or config.get('root') != str(ROOT)
            or not isinstance(config.get('command'), list) or not config['command']
            or any(not isinstance(x, str) or '\0' in x for x in config['command'])
            or not config['command'][0]
            or not isinstance(config.get('unit'), str)
            or not config['unit'].startswith(prefix)
            or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for c in config['unit'])):
        raise ValueError('invalid T1 spec or changed safety budget')
    if scope == 'host-dmabuf':
        if (config['command'] != DMABUF_COMMAND or 'stdin' in config or 'private_root' in config
                or config.get('environment') != {'LANG': 'C', 'LC_ALL': 'C'}):
            raise ValueError('only the fixed Intel DMA-BUF readback is authorized')
    if scope == 'host-fuse':
        command = config['command']
        probe = Path(command[-1])
        if (command[:-1] != HOST_FUSE_COMMAND or not probe.is_absolute()
                or probe != probe.resolve() or not probe.is_relative_to(ROOT / 'artifacts')
                or probe.suffix != '.py' or not probe.is_file()):
            raise ValueError('host FUSE probe requires a Python file under artifacts and a private mount namespace')


def main(argv=None):
    global SPEC, C, OUT
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    launch = sub.add_parser('run', help='run one authorized offline command; no automatic retries')
    launch.add_argument('--out', required=True, type=Path, help='new evidence directory')
    launch.add_argument('--seconds', type=int, default=300)
    budgets = launch.add_mutually_exclusive_group()
    budgets.add_argument('--memory-mib', type=int, default=DEFAULT_MEMORY_MIB,
                         help='T1 memory budget in MiB (256–1024, default: 512)')
    budgets.add_argument('--server-build', action='store_true',
                         help='offline Xeon server build: 2048 MiB and two CPUs')
    launch.add_argument('--locale', default='C')
    launch.add_argument('command', nargs=argparse.REMAINDER)
    host_fuse = sub.add_parser('run-host-fuse', help='run one isolated T2 host FUSE probe')
    host_fuse.add_argument('--out', required=True, type=Path)
    host_fuse.add_argument('--seconds', type=int, default=90)
    host_fuse.add_argument('--probe', required=True, type=Path)
    dmabuf = sub.add_parser('run-host-dmabuf', help='authorized Intel renderD128 readback only')
    dmabuf.add_argument('--out', required=True, type=Path)
    dmabuf.set_defaults(seconds=90)
    for mode in ('guard', 'worker'):
        sub.add_parser(mode).add_argument('spec', type=Path)
    args = parser.parse_args(argv)
    if args.mode in {'run', 'run-host-fuse', 'run-host-dmabuf'}:
        scope = 'offline' if args.mode == 'run' else args.mode.removeprefix('run-')
        if scope == 'host-fuse':
            command = [*HOST_FUSE_COMMAND, str(args.probe.resolve())]
        elif scope == 'host-dmabuf':
            command = DMABUF_COMMAND
        else:
            command = args.command[1:] if args.command[:1] == ['--'] else args.command
        prefix = PREFIXES[scope]
        locale = args.locale if scope == 'offline' else 'C'
        memory_mib = args.memory_mib if scope == 'offline' else DEFAULT_MEMORY_MIB
        config = {'unit': prefix+uuid.uuid4().hex[:12], 'seconds': args.seconds,
                  'memory_mib': memory_mib, 'reserve_bytes': 1024**3, 'root': str(ROOT),
                  'command': command, 'environment': {'LC_ALL': locale, 'LANG': locale}}
        if scope == 'offline' and args.server_build:
            config.update(server_build=True, memory_mib=SERVER_BUILD_MEMORY_MIB)
        if scope != 'offline':
            config['scope'] = scope
        validate_spec(config)
        out = args.out.resolve()
        out.mkdir(mode=0o700)  # Existing attempts, especially aborts, are immutable.
        spec = out / 'spec.json'
        spec.write_text(json.dumps(config, ensure_ascii=False, indent=2))
        return subprocess.call(['systemd-run', '--user', '--wait', '--collect',
            '--unit='+config['unit']+'-guard', '--working-directory='+str(ROOT),
            '--property=MemoryMax=64M', '--property=MemoryHigh=48M',
            '--property=MemorySwapMax=0', '--property=TasksMax=16', '--property=CPUQuota=100%',
            '--property=KillMode=control-group', '--property=Restart=no',
            '--property=RuntimeMaxSec='+str(args.seconds+90),
            sys.executable, str(Path(__file__).resolve()), 'guard', str(spec)])
    SPEC = args.spec.resolve()
    C = json.loads(SPEC.read_text())
    OUT = SPEC.parent
    validate_spec(C)
    return guardian() if args.mode == 'guard' else worker()


if __name__ == '__main__':
    sys.exit(main())
