"""Historical provenance and reconciliation replay helpers for hardware_test_guard."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time


def _guard():
    return sys.modules.get('tools.hardware_test_guard') or sys.modules['__main__']


def intel_repair_environment():
    guard = _guard()
    return {**guard.native_env('debian13'), 'DPKG_DEB_THREADS_MAX': '1'}


def intel_reconciliation_sources(previous):
    guard = _guard()
    names = ('inventory-before', 'cache-stat-before', 'cache-sha256', 'cache-stat-after',
             'unpack', 'finish-cached-install', 'audit', 'inventory-after')
    return [
        guard.INTEL_REPAIR_PLAN, guard.INTEL_RECOVER_FROM / '06-apt-package-sizes.stdout',
        *(previous / name for name in ('native-maintenance.json', 'receipt.json',
                                       'cleanup.json', 'command-result.json', 'rescue.json')),
        *(previous / f'maintenance-{index:02d}-{name}.{stream}'
          for index, name in enumerate(names) for stream in ('stdout', 'stderr')),
    ]


def repair_cache_entries(closure):
    guard = _guard()
    entries = []
    for row in closure:
        name, version, arch, digest = (row[key] for key in ('name', 'version', 'arch', 'sha256'))
        size = row['download_bytes']
        if (not re.fullmatch(r'[a-z0-9][a-z0-9+.-]*', name)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+:~.-]*', version)
                or arch not in {'amd64', 'all'} or not guard.CID.fullmatch(digest)
                or type(size) is not int or size <= 0):
            raise RuntimeError('cache entry is outside the reviewed Debian package plan')
        path = f"/var/cache/apt/archives/{name}_{version.replace(':', '%3a')}_{arch}.deb"
        entries.append({'name': name, 'version': version, 'arch': arch,
                        'path': path, 'size': size, 'sha256': digest})
    if (len(entries) != 53 or len({entry['path'] for entry in entries}) != 53
            or sum(entry['size'] for entry in entries) != 70470836):
        raise RuntimeError('cache archive count or total differs from the signed plan')
    return entries


def verify_repair_cache_report(report, expected):
    closure = report.get('verified_closure', {})
    entries = closure.get('entries')
    if (closure.get('package_count') != 53 or closure.get('total_bytes') != 70470836
            or not isinstance(entries, list) or len(entries) != 53 or len(expected) != 53):
        raise RuntimeError('native repair cache is not the whole original 53-package plan')
    for entry, planned in zip(entries, expected):
        metadata = entry.get('stat', '').split()
        if ({key: value for key, value in entry.items() if key != 'stat'} != planned
                or len(metadata) != 6 or not stat.S_ISREG(int(metadata[0], 16))
                or metadata[3] != str(planned['size'])):
            raise RuntimeError('native repair cache entry differs from its signed archive')


def same_pending_transaction_after_stop(before, after):
    """An official lifecycle stop may add only the stop timestamp to a finished step."""
    stamp = after.get('container_stopped_at')
    return (isinstance(stamp, str) and bool(stamp)
            and {key: value for key, value in before.items() if key != 'container_stopped_at'}
            == {key: value for key, value in after.items() if key != 'container_stopped_at'})


class HardwareHistoricalReplayMixin:
    """Historical incident replay checks bound dynamically to hardware_test_guard globals."""

    def verify_resume_provenance(self, current):
        g = _guard()
        old = g.INTEL_RESUME_FROM
        cid = g.INTEL_RESUME_CID
        fixture = self.fixture
        g.owned_directory(old, private=True)
        for name in ('abort.json', 'start-intent.json', 'live-binding.json', 'official-binding.json'):
            g.absent(old / name)
        g.absent(self.resume_marker())
        g.absent(self.binding_path)
        g.absent(self.record_path)
        g.absent(fixture.root / '.lab/leases' / (fixture.env_id + '.json'))
        old_spec = g.bound_read(old / 'spec.json')
        original = g.bound_read(self.once)
        if (g.validate_spec(old_spec) != fixture or old_spec['phase'] != 'create'
                or original.get('attempt') != str(old) or original.get('fixture') != 'intel'
                or not g.reuse.same_execution(original.get('owner'), g.bound_read(old / 'command-identity.json'))):
            raise RuntimeError('original create intent is not bound to the approved Intel attempt')
        intent = g.bound_read(old / 'create-intent.json')
        event = g.bound_read(old / 'create-event.json')
        observed_events = [json.loads(line) for line in g.bound_bytes(old / 'events.jsonl').splitlines()]
        command = g.bound_read(old / 'command-result.json')
        receipt = g.bound_read(old / 'receipt.json')
        if (g.bound_read(old / 'created-container.json') != {'cid': cid}
                or intent.get('argv') != g.fixture_create_argv(fixture, self.hooks, g.fixture_create_spec(fixture))
                or observed_events != [event] or event.get('ID') != cid or event.get('Name') != fixture.name
                or event.get('Image') != fixture.reference or event.get('Status') != 'create'
                or event.get('Type') != 'container' or not g.matches_labels(fixture, event.get('Attributes'))
                or not intent['at_ns'] <= event['timeNano'] <= command['at'] * 1_000_000_000
                or command.get('exit_code') != 2 or receipt.get('reason') is not None
                or receipt.get('command_result') != command
                or receipt.get('cleanup', {}).get('status') != 'NO_START'
                or g.bound_read(old / 'rescue.json').get('status') != 'NO_START'
                or g.bound_bytes(old / 'command.log').strip()
                    != b'container identity or image differs from the approved fixture'):
            raise RuntimeError('original creation evidence is incomplete or indicates an unauthorized recovery')
        before = g.bound_read(old / 'non-target-before.json')
        after = g.bound_read(old / 'native-after.json')
        untouched = {'Status': 'created', 'Running': False, 'Pid': 0,
                     'StartedAt': '0001-01-01T00:00:00Z', 'FinishedAt': '0001-01-01T00:00:00Z',
                     'ExitCode': 0, 'OOMKilled': False, 'Restarting': False}
        if (cid in before or after.get(cid) != {'name': fixture.name, 'state': untouched, 'labels': fixture.labels}
                or {key: value for key, value in after.items() if key != cid} != before or current != after):
            raise RuntimeError('target was started or non-target state differs from the original attempt')
        proof = {'cid': cid, 'original_attempt': str(old), 'original_create_event': event,
                 'original_command': command}
        if 'retry_from' in self.spec:
            proof['locale_retry'] = self.verify_locale_retry(current, proof)
        if 'validator_retry_from' in self.spec:
            proof['validator_retry'] = self.verify_validator_retry(current, proof)
        return proof

    def resume_marker(self):
        if 'validator_retry_from' in self.spec:
            return self.base / 'resume-environment-retry-attempt.json'
        name = 'resume-locale-retry-attempt.json' if 'retry_from' in self.spec else 'resume-attempt.json'
        return self.base / name

    def verify_locale_retry(self, current, initial_proof):
        g = _guard()
        failed = g.INTEL_RETRY_FROM
        g.owned_directory(failed, private=True)
        for name in ('abort.json', 'live-binding.json', 'official-binding.json', 'create-intent.json'):
            g.absent(failed / name)
        spec = g.bound_read(failed / 'spec.json')
        marker = g.bound_read(self.base / 'resume-attempt.json')
        command = g.bound_read(failed / 'command-result.json')
        receipt = g.bound_read(failed / 'receipt.json')
        start = g.bound_read(failed / 'start-intent.json')
        log = (
            'podman start failed: conmon: option parsing failed: Invalid byte sequence in conversion input\n'
            f'Error: unable to start container "{g.INTEL_RESUME_CID}": {g.INTEL_RETRY_START_ERROR}'
        )
        before = start.get('before', {})
        if (g.validate_spec(spec) != self.fixture or spec['phase'] != 'resume' or 'retry_from' in spec
                or marker.get('attempt') != str(failed)
                or marker.get('original_attempt') != str(g.INTEL_RESUME_FROM)
                or marker.get('cid') != g.INTEL_RESUME_CID
                or not g.reuse.same_execution(marker.get('owner'), g.bound_read(failed / 'command-identity.json'))
                or g.bound_read(failed / 'resume-proof.json') != initial_proof
                or start.get('cid') != g.INTEL_RESUME_CID or start['at_ns'] > command['at'] * 1_000_000_000
                or before.get('Status') != 'created' or before.get('Running') is not False
                or before.get('Pid') != 0 or before.get('Error') != ''
                or before.get('StartedAt') != '0001-01-01T00:00:00Z'
                or before.get('FinishedAt') != '0001-01-01T00:00:00Z'
                or command.get('exit_code') != 2 or receipt.get('reason') is not None
                or receipt.get('command_result') != command
                or receipt.get('cleanup', {}).get('status') != 'NO_START'
                or g.bound_read(failed / 'rescue.json').get('status') != 'NO_START'
                or g.bound_bytes(failed / 'events.jsonl').strip()
                or g.bound_bytes(failed / 'command.log').decode('utf-8').strip() != log
                or g.bound_read(failed / 'non-target-before.json') != current
                or g.bound_read(failed / 'native-after.json') != current):
            raise RuntimeError('Intel retry requires the recorded no-start conmon locale failure')
        return {'attempt': str(failed), 'command': command, 'start_intent_at_ns': start['at_ns'],
                'expected_error': g.INTEL_RETRY_START_ERROR}

    def verify_validator_retry(self, current, locale_retry_proof):
        g = _guard()
        failed = g.INTEL_VALIDATOR_RETRY_FROM
        g.owned_directory(failed, private=True)
        for name in ('abort.json', 'start-intent.json', 'live-binding.json', 'official-binding.json',
                     'create-intent.json', 'created-container.json'):
            g.absent(failed / name)
        spec = g.bound_read(failed / 'spec.json')
        marker = g.bound_read(self.base / 'resume-locale-retry-attempt.json')
        command = g.bound_read(failed / 'command-result.json')
        receipt = g.bound_read(failed / 'receipt.json')
        cleanup = receipt.get('cleanup', {})
        worker = cleanup.get('worker_final', {})
        if (g.validate_spec(spec) != self.fixture or spec['phase'] != 'resume'
                or spec.get('retry_from') != str(g.INTEL_RETRY_FROM) or 'validator_retry_from' in spec
                or marker.get('attempt') != str(failed)
                or marker.get('original_attempt') != str(g.INTEL_RESUME_FROM)
                or marker.get('cid') != g.INTEL_RESUME_CID
                or not g.reuse.same_execution(marker.get('owner'), g.bound_read(failed / 'command-identity.json'))
                or g.bound_read(failed / 'resume-proof.json') != locale_retry_proof
                or command.get('exit_code') != 2 or receipt.get('reason') is not None
                or receipt.get('command_result') != command or cleanup.get('status') != 'NO_START'
                or worker.get('MainPID') != '0' or worker.get('ControlGroup') != ''
                or g.bound_read(failed / 'cleanup.json') != cleanup or g.bound_read(failed / 'rescue.json') != cleanup
                or g.bound_bytes(failed / 'events.jsonl').strip()
                or g.bound_bytes(failed / 'command.log').strip() != b'resume-create environment differs from the cached image'
                or g.bound_read(failed / 'non-target-before.json') != current
                or g.bound_read(failed / 'native-after.json') != current):
            raise RuntimeError('Intel validator retry requires the recorded pre-start environment failure')
        return {'attempt': str(failed), 'command': command}

    def verify_amd_bootstrap_provenance(self, current):
        g = _guard()
        old = g.AMD_BOOTSTRAP_FROM
        cid = g.AMD_BOOTSTRAP_CID
        f = self.fixture
        g.owned_directory(old, private=True)
        for path in (self.base / g.AMD_BOOTSTRAP_MARKER, self.binding_path, self.record_path,
                     g.EnvironmentStore(f.root).inventory_path(f.env_id),
                     f.root / '.lab/leases' / (f.env_id + '.json'),
                     old / 'official-binding.json', old / 'create-event.json'):
            g.absent(path)
        store = g.EnvironmentStore(f.root)
        if store.transactions_for(f.env_id) or store.launches_for(f.env_id):
            raise RuntimeError('AMD bootstrap already has package or launch history')
        spec = g.bound_read(old / 'spec.json')
        once = g.bound_read(self.once)
        create = g.bound_read(old / 'create-intent.json')
        start = g.bound_read(old / 'start-intent.json')
        abort = g.bound_read(old / 'abort.json')
        command = g.bound_read(old / 'command-result.json')
        receipt = g.bound_read(old / 'receipt.json')
        clean = g.bound_read(old / 'cleanup.json')
        live = g.bound_read(old / 'live-binding.json')
        ready = g.bound_read(old / 'ready.json')
        old_before = g.bound_read(old / 'non-target-before.json')
        old_after = g.bound_read(old / 'native-after.json')
        stopped = clean.get('state', {})
        worker = clean.get('worker_final', {})
        aggregate = ready['aggregate']
        former = start['before']
        if (g.validate_spec(spec) != f or spec['phase'] != 'create'
                or self.spec['acl_guard_unit'] == spec['acl_guard_unit'] or self.spec['unit'] == spec['unit']
                or once.get('attempt') != str(old) or once.get('fixture') != 'amd'
                or not g.reuse.same_execution(once.get('owner'), g.bound_read(old / 'command-identity.json'))
                or create.get('argv') != g.fixture_create_argv(f, self.hooks, g.fixture_create_spec(f))
                or g.bound_read(old / 'created-container.json') != {'cid': cid} or start.get('cid') != cid
                or former.get('Status') != 'created' or former.get('Running') is not False
                or former.get('Pid') != 0 or former.get('StartedAt') != '0001-01-01T00:00:00Z'
                or former.get('FinishedAt') != '0001-01-01T00:00:00Z'
                or abort.get('reason') != 'unexpected create event: ' + cid
                or receipt.get('reason') != abort['reason'] or receipt.get('cleanup') != clean
                or receipt.get('command_result') != command or command.get('exit_code') != 2
                or g.bound_bytes(old / 'command.log').strip() != b'cannot bind a stopped execution'
                or g.bound_read(old / 'rescue.json') != clean or clean.get('status') != 'STOPPED'
                or clean.get('cid') != cid or worker.get('MainPID') != '0' or worker.get('ControlGroup') != ''
                or stopped.get('Status') != 'exited' or stopped.get('Running') is not False
                or stopped.get('Pid') != 0 or stopped.get('ExitCode') != 143
                or stopped.get('OOMKilled') is not False or stopped.get('StoppedByUser') is not True
                or live.get('cid') != cid or live.get('coverage_verified') is not True
                or live.get('started_at') != stopped.get('StartedAt')
                or live['init']['boot_id'] != g.reuse.process(os.getpid())['boot_id']
                or live['scope'].get('Id') != 'libpod-' + cid + '.scope'
                or not live['scope'].get('InvocationID')
                or not g.reuse.under(live['init']['cgroup'], live['scope']['ControlGroup'])
                or not g.reuse.under(live['init']['cgroup'], aggregate)
                or not g.reuse.under(live['conmon']['cgroup'], aggregate)
                or live['guest_limits'].get('memory.max') != 384 * g.MIB
                or live['guest_limits'].get('memory.swap.max') != 128 * g.MIB
                or live['guest_limits'].get('pids.max') != 128
                or g.bound_read(old / 'guest-device.json') != {'mapping': ['0', '1001', '1'], 'rdev': os.makedev(226, 128)}
                or g.bound_read(old / 'image-before.json') != g.bound_read(self.out / 'image-before.json')
                or g.bound_read(old / 'device-before.json') != g.observe_device(f)
                or current != old_after or cid in old_before or cid not in current
                or current[cid]['name'] != f.name or not g.matches_labels(f, current[cid]['labels'])
                or {key: value for key, value in old_after.items() if key != cid} != old_before
                or any(current[cid]['state'].get(key) != stopped.get(key)
                       for key in ('Status', 'Running', 'Pid', 'StartedAt', 'FinishedAt', 'ExitCode', 'OOMKilled'))):
            raise RuntimeError('AMD bootstrap provenance or original stopped execution differs')
        old_events = [json.loads(line) for line in g.bound_bytes(old / 'events.jsonl').splitlines()]
        since = g.bound_read(old / 'event-since.json')['since']
        if since != '2026-11-15T12:11:52Z':
            raise RuntimeError('AMD bootstrap event selection differs from the original attempt')
        raw = g.reuse.call(['podman', 'events', '--stream=false', '--since', since,
                            '--filter', 'type=container', '--filter', 'container=' + cid,
                            '--format', 'json'], timeout=10)
        if len(raw) > 65536:
            raise RuntimeError('AMD bootstrap native history exceeds its bound')
        history = [json.loads(line) for line in raw.splitlines()]
        g.validate_amd_bootstrap_history(f, cid, old_events, history, create_intent=create['at_ns'],
                                         start_intent=start['at_ns'], aborted=int(abort['at'] * 1_000_000_000),
                                         stopped=stopped, command_end=int(command['at'] * 1_000_000_000))
        return {'cid': cid, 'original_attempt': str(old), 'native_history': history,
                'stopped': stopped, 'abort': abort, 'old_init': live['init']}

    def verify_arch_maintenance(self, observed):
        g = _guard()
        phase = self.phase
        controller = Path(self.spec['command'][1])
        previous = g.ARCH_EVIDENCE / 'install-graphics'
        abort = g.bound_read(previous / 'receipt.json')
        txn = self.fixture.root / '.lab/state/transactions' / (g.ARCH_RECOVERY_TXN + '.json')
        transaction = g.bound_bytes(txn)
        if (self.out != g.ARCH_EVIDENCE / ('recovery-' + phase)
                or hashlib.sha256(g.bound_bytes(controller)).hexdigest() != self.spec['controller_sha256']
                or hashlib.sha256(transaction).hexdigest() != g.ARCH_TRANSACTION_SHA
                or self.active_config()['cid'] != g.ARCH_RECOVERY_CID
                or g.binding_for(g.bound_read(self.record_path)) != json.loads(transaction)['environment_binding']
                or abort.get('reason') != 'GUEST_INVALID_HARD_LIMIT'
                or abort.get('cleanup', {}).get('cid') != g.ARCH_RECOVERY_CID
                or abort['cleanup'].get('status') != 'STOPPED'):
            raise RuntimeError('Arch maintenance provenance differs from the approved interruption')
        prior = abort
        if phase == 'replay-llvm':
            earlier = g.ARCH_EVIDENCE / 'recovery-replay'
            prior = g.bound_read(earlier / 'receipt.json')
            result = g.bound_read(earlier / 'result.json')
            if (prior.get('reason') is not None or (prior.get('command_result') or {}).get('exit_code') != 1
                    or result.get('cid') != g.ARCH_RECOVERY_CID
                    or 'llvm-libs-23.1.1-1/desc: No such file' not in result.get('error', '')
                    or os.path.lexists(earlier / 'lock-move-intent.json')):
                raise RuntimeError('LLVM isolation requires the exact stopped pre-lock failure')
        if phase == 'reconcile':
            earlier = g.ARCH_EVIDENCE / 'recovery-replay-llvm'
            prior = g.bound_read(earlier / 'receipt.json')
            result = g.bound_read(earlier / 'result.json')
            if (prior.get('reason') is not None or (prior.get('command_result') or {}).get('exit_code') != 0
                    or result.get('status') != 'PASS' or result.get('cid') != g.ARCH_RECOVERY_CID):
                raise RuntimeError('Arch reconciliation requires a verified native replay')
        proof = prior['cleanup']['state']
        if (prior['cleanup']['cid'] != g.ARCH_RECOVERY_CID or observed.get('Running') or observed.get('Pid') != 0
                or any(observed.get(key) != proof.get(key) for key in ('Status', 'StartedAt', 'FinishedAt'))):
            raise RuntimeError('Arch stopped execution changed since the recovery evidence')

    def verify_amd_dnf_retry(self, current):
        g = _guard()
        original = g.AMD_DNF_ABORT_FROM
        cid = g.AMD_BOOTSTRAP_CID
        g.owned_directory(original, private=True)
        g.absent(self.base / g.AMD_DNF_RETRY_MARKER)
        if hashlib.sha256(g.bound_bytes(Path(g.AMD_DNF_RETRY_COMMAND[2]))).hexdigest() != g.AMD_DNF_RETRY_CONTROLLER_SHA256:
            raise RuntimeError('AMD DNF retry controller differs from the reviewed source')
        record = g.bound_read(self.record_path)
        store = g.EnvironmentStore(self.fixture.root)
        if (g.binding_for(record) != g.AMD_DNF_BINDING or store.transactions_for(self.fixture.env_id)
                or store.launches_for(self.fixture.env_id) or record.get('package_recovery_required')):
            raise RuntimeError('AMD DNF retry requires the exact unchanged fixture without package or launch history')
        spec = g.bound_read(original / 'spec.json')
        abort = g.bound_read(original / 'abort.json')
        receipt = g.bound_read(original / 'receipt.json')
        cleanup = g.bound_read(original / 'cleanup.json')
        command = g.bound_read(original / 'command-result.json')
        live = g.bound_read(original / 'live-binding.json')
        old_before = g.bound_read(original / 'non-target-before.json')
        old_after = g.bound_read(original / 'native-after.json')
        stopped = cleanup.get('state', {})
        worker = cleanup.get('worker_final', {})
        if (g.validate_spec(spec) != self.fixture or spec['phase'] != 'prepare'
                or spec.get('command') != g.AMD_DNF_ABORT_COMMAND or 'guest_profile' in spec
                or self.spec['unit'] == spec['unit'] or self.spec['acl_guard_unit'] == spec['acl_guard_unit']
                or abort.get('reason') != 'GUEST_INVALID_HARD_LIMIT' or receipt.get('reason') != abort['reason']
                or command.get('exit_code') != 1 or receipt.get('command_result') != command
                or cleanup.get('status') != 'STOPPED' or cleanup.get('cid') != cid
                or receipt.get('cleanup') != cleanup or g.bound_read(original / 'rescue.json') != cleanup
                or stopped.get('Status') != 'exited' or stopped.get('Running') is not False
                or stopped.get('Pid') != 0 or stopped.get('OOMKilled') is not False
                or worker.get('MainPID') != '0' or worker.get('ControlGroup') != ''
                or live.get('cid') != cid or live.get('coverage_verified') is not True
                or live.get('started_at') != stopped.get('StartedAt')
                or live['init']['boot_id'] != g.reuse.process(os.getpid())['boot_id']
                or current != old_after or cid not in current
                or any(current[cid]['state'].get(key) != stopped.get(key)
                       for key in ('StartedAt', 'FinishedAt', 'Running', 'Pid', 'Status'))
                or {key: value for key, value in old_after.items() if key != cid}
                   != {key: value for key, value in old_before.items() if key != cid}):
            raise RuntimeError('AMD DNF retry does not match the recorded stopped hard-limit attempt')
        g.amd_dnf_effective_limits(live['guest_limits'], live['scope']['ControlGroup'])
        result = g.bound_read(original / 'result.json')
        rows = result['commands']
        imports = [row for row in rows if row.get('label') == 'import-verified-cache']
        solvers = [row for row in rows if row.get('label') == 'dnf-solver']
        manifest = g.bound_bytes(original / '03-import-verified-cache.stdout')
        files = [line.split() for line in manifest.decode('ascii').splitlines()]
        if (result.get('fixture') != 'amd' or result.get('mode') != 'query'
                or result.get('cid') != cid or result.get('status') != 'INVALID'
                or len(imports) != 1 or imports[0].get('exit_code') != 0
                or imports[0].get('stdout_bytes') != len(manifest)
                or len(files) != 12 or any(len(fields) != 3 or not fields[1].isdigit()
                                          or not g.CID.fullmatch(fields[2]) for fields in files)
                or len({fields[0] for fields in files}) != 12
                or sum(int(fields[1]) for fields in files) != 49794425
                or result.get('stage_marker_sha256')
                    != 'e60461a1eb726cd527e418d7cf5dd700d6440c87890ddde3b930a8d4c73ca7a6'
                or len(solvers) != 1 or solvers[0].get('exit_code') != 137
                or '--cacheonly' not in solvers[0].get('argv', [])
                or '--assumeno' not in solvers[0].get('argv', [])):
            raise RuntimeError('AMD DNF retry requires the verified cache import and original bounded solver abort')
        return {'original': str(original), 'binding': g.AMD_DNF_BINDING,
                'before': live['guest_limits'], 'stopped': stopped,
                'cache_import_sha256': hashlib.sha256(manifest).hexdigest(),
                'original_abort_sha256': hashlib.sha256(g.bound_bytes(original / 'abort.json')).hexdigest()}

    def claim_amd_dnf_retry(self):
        g = _guard()
        proof = g.bound_read(self.out / 'amd-dnf-retry-before.json')
        if self.check_preconditions() != g.bound_read(self.out / 'non-target-before.json'):
            raise RuntimeError('AMD native inventory changed before the one permitted retry')
        g.register_intent(self.base / g.AMD_DNF_RETRY_MARKER,
                          {'attempt': str(self.out), 'binding': g.AMD_DNF_BINDING,
                           'original_abort_sha256': proof['original_abort_sha256'],
                           'owner': g.reuse.process(os.getpid())})

    def verify_amd_install_query(self, current):
        g = _guard()
        source = g.AMD_DNF_SUCCEEDED_QUERY
        g.owned_directory(source, private=True)
        profile = self.spec.get('guest_profile')
        retry = profile != g.AMD_DNF_INSTALL_PROFILE
        g.absent(self.base / g.amd_install_marker(profile))
        g.absent(source / 'abort.json')
        record = g.bound_read(self.record_path)
        store = g.EnvironmentStore(self.fixture.root)
        transactions = store.transactions_for(self.fixture.env_id)
        if (g.binding_for(record) != g.AMD_DNF_BINDING
                or [txn['id'] for txn in transactions] != ([g.AMD_DNF_INSTALL_TRANSACTION] if retry else [])
                or store.launches_for(self.fixture.env_id) or record.get('package_recovery_required')):
            raise RuntimeError('AMD install requires the unchanged fixture without transaction or launch history')
        if retry:
            if profile == g.AMD_DNF_INSTALL_REFRESH_PROFILE:
                current = self.verify_amd_install_refresh(current)
            self.verify_amd_install_retry(current, record, transactions[0])
            current = g.bound_read(g.AMD_DNF_INSTALL_FROM / 'non-target-before.json')
        spec = g.bound_read(source / 'spec.json')
        command = g.bound_read(source / 'command-result.json')
        receipt = g.bound_read(source / 'receipt.json')
        stopped = g.bound_read(source / 'cleanup.json')
        stopped_state = stopped['state']
        after = g.bound_read(source / 'amd-guest-memory-after.json')
        marker = g.bound_read(self.base / g.AMD_DNF_RETRY_MARKER)
        if (g.validate_spec(spec) != self.fixture or spec.get('guest_profile') != g.AMD_DNF_PROFILE
                or spec.get('unit') == self.spec['unit'] or spec.get('acl_guard_unit') == self.spec['acl_guard_unit']
                or marker.get('attempt') != str(source) or marker.get('binding') != g.AMD_DNF_BINDING
                or not (g.AMD_DNF_ABORT_FROM / 'abort.json').is_file()
                or marker.get('original_abort_sha256')
                    != hashlib.sha256(g.bound_bytes(g.AMD_DNF_ABORT_FROM / 'abort.json')).hexdigest()
                or command.get('exit_code') != 0 or receipt.get('reason') is not None
                or receipt.get('command_result') != command or receipt.get('cleanup') != stopped
                or stopped.get('status') != 'STOPPED' or stopped.get('cid') != g.AMD_BOOTSTRAP_CID
                or stopped_state.get('Running') is not False or stopped_state.get('Pid') != 0
                or stopped['worker_final'].get('MainPID') != '0'
                or stopped['worker_final'].get('ControlGroup') != ''
                or after.get('cid') != g.AMD_BOOTSTRAP_CID or after.get('transient_scope_gone') is not True
                or after.get('saved_memory') != 384 * g.MIB or after.get('saved_memory_swap') != 512 * g.MIB
                or after['state'].get('StartedAt') != stopped_state.get('StartedAt')
                or after['state'].get('FinishedAt') != stopped_state.get('FinishedAt')
                or current != g.bound_read(source / 'native-after.json') or g.AMD_BOOTSTRAP_CID not in current
                or any(current[g.AMD_BOOTSTRAP_CID]['state'].get(key) != stopped_state.get(key)
                       for key in ('StartedAt', 'FinishedAt', 'Running', 'Pid', 'Status'))):
            raise RuntimeError('AMD install does not match the successful stopped query')
        raw = g.bound_bytes(source / 'result.json')
        query = json.loads(raw)
        if (query.get('cid') != g.AMD_BOOTSTRAP_CID or query.get('status') != 'PASS'
                or query.get('mode') != 'query-continuation' or query.get('formal_stop') != 'STOPPED'
                or query.get('snapshot_policy') != 'archived-offline-query-only'
                or query.get('install_eligible') is not False
                or query['plan'].get('package_plan') != g.AMD_DNF_EXACT_PLAN
                or len(query['plan'].get('closure', [])) != 28):
            raise RuntimeError('AMD query plan does not match the fixed installation closure')
        digest = hashlib.sha256(raw).hexdigest()
        if digest != g.AMD_DNF_QUERY_SHA256:
            raise RuntimeError('AMD successful query result differs from the reviewed bytes')
        return query, digest

    def verify_amd_install_inputs(self, query, digest, current):
        g = _guard()
        profile = self.spec.get('guest_profile')
        command, controller_sha = g.amd_install_controller(profile)
        controller = Path(command[2])
        for directory in (controller.parent, g.AMD_DNF_PRIMARY.parent, g.AMD_DNF_PREFETCH.parent,
                          g.AMD_DNF_METALINK.parent, g.AMD_DNF_PAYLOAD):
            g.owned_directory(directory, private=True)
        if hashlib.sha256(g.bound_bytes(controller)).hexdigest() != controller_sha:
            raise RuntimeError('AMD offline installer differs from the reviewed controller')
        primary_raw = g.bound_bytes(g.AMD_DNF_PRIMARY)
        prefetch_raw = g.bound_bytes(g.AMD_DNF_PREFETCH)
        metalink_raw = g.bound_bytes(g.AMD_DNF_METALINK)
        g.verify_amd_host_prefetch_exit(g.AMD_DNF_PREFETCH.parent, 0, current)
        g.verify_amd_host_prefetch_exit(g.AMD_DNF_PREFETCH_ORIGINAL, 1, current)
        now = time.time()
        historical_at = None
        if profile == g.AMD_DNF_INSTALL_REFRESH_PROFILE:
            historical_at = g.bound_read(g.AMD_DNF_PREFETCH.parent / 'command-result.json')['at']
        proof = g.validate_amd_package_receipts(
            query, digest, primary_raw, prefetch_raw, metalink_raw, now, historical_at=historical_at)
        g.verify_amd_prefetch_continuation(json.loads(prefetch_raw))
        g.verify_amd_fresh_metalinks(json.loads(metalink_raw), proof, self.fixture.shared,
                                     now if historical_at is None else historical_at)
        for row in proof['packages']:
            path = Path(row['file'])
            g.owned_directory(path.parent, private=True)
            file = path.lstat()
            if (not stat.S_ISREG(file.st_mode) or file.st_uid != self.fixture.uid
                    or file.st_mode & 0o022 or file.st_size != row['download_bytes']):
                raise RuntimeError('AMD prefetched RPM file type, owner or size differs')
        return proof

    def verify_amd_install_refresh(self, current):
        g = _guard()
        source = g.AMD_DNF_INSTALL_RETRY_FROM
        g.owned_directory(source, private=True)
        for name in ('abort.json', 'amd-offline-install-ready.json', 'package-transaction.json',
                     'admitted-package-step-0.json'):
            g.absent(source / name)
        receipts = {}
        for name, digest in g.AMD_DNF_INSTALL_RETRY_FAILURE_HASHES.items():
            raw = g.bound_bytes(source / name)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise RuntimeError('AMD no-submission attempt evidence changed: ' + name)
            if name.endswith('.json'):
                receipts[name] = json.loads(raw)
        result, spec = receipts['result.json'], receipts['spec.json']
        command, receipt, cleanup = (receipts[name] for name in
                                     ('command-result.json', 'receipt.json', 'cleanup.json'))
        previous = receipts['non-target-before.json']
        memory_after = receipts['amd-guest-memory-after.json']
        before = receipts['amd-offline-install-before.json']
        marker = g.bound_read(self.base / g.AMD_DNF_INSTALL_RETRY_MARKER)
        phases = [(row['label'], row['exit_code']) for row in result['commands']]
        expected_phases = [
            ('cache-allocated-before', 0), ('dnf-main', 0), ('dnf-repos', 0),
            ('import-tools', 0), ('rpm-trusted-key', 0), ('verify-cached-rpms', 0),
            ('rpm-signatures', 0), ('dnf-repos', 0), ('dnf-solver', 1),
            ('rpm-inventory', 0), ('dnf-package-sizes', 0),
        ]
        if (result.get('status') != 'FAIL' or result.get('formal_stop') != 'STOPPED'
                or result.get('recovery_required') is not False or result.get('cid') != g.AMD_BOOTSTRAP_CID
                or 'transaction' in result or result.get('error') != {
                    'type': 'RuntimeError',
                    'detail': 'insufficient remaining AMD phase or snapshot time for formal installation'}
                or result.get('plan') != g.bound_read(g.AMD_DNF_SUCCEEDED_QUERY / 'result.json')['plan']
                or phases != expected_phases or any('--setopt=gpgcheck=1' not in result['commands'][i]['argv']
                                                   for i in (1, 2, 7, 8, 10))
                or spec.get('guest_profile') != g.AMD_DNF_INSTALL_RETRY_PROFILE
                or spec.get('unit') == self.spec['unit'] or spec.get('acl_guard_unit') == self.spec['acl_guard_unit']
                or marker.get('attempt') != str(source) or marker.get('binding') != g.AMD_DNF_BINDING
                or marker.get('prefetch_sha256') != before.get('prefetch_sha256')
                or command.get('exit_code') != 1 or receipt.get('reason') is not None
                or not 0 < before['valid_until_unix'] - command['at'] < 150
                or receipt.get('command_result') != command or receipt.get('cleanup') != cleanup
                or receipts['rescue.json'] != cleanup or cleanup.get('status') != 'STOPPED'
                or cleanup.get('cid') != g.AMD_BOOTSTRAP_CID or cleanup['worker_final'].get('MainPID') != '0'
                or cleanup['worker_final'].get('ControlGroup') != ''
                or memory_after.get('cid') != g.AMD_BOOTSTRAP_CID or memory_after.get('transient_scope_gone') is not True
                or memory_after.get('saved_memory') != 384 * g.MIB or memory_after.get('saved_memory_swap') != 512 * g.MIB
                or current != receipts['native-after.json'] or current.keys() != previous.keys()
                or any(current[key] != previous[key] for key in current if key != g.AMD_BOOTSTRAP_CID)
                or any(current[g.AMD_BOOTSTRAP_CID]['state'][key] != cleanup['state'][key]
                       or cleanup['state'][key] != memory_after['state'][key]
                       for key in ('StartedAt', 'FinishedAt', 'Status', 'Running', 'Pid'))):
            raise RuntimeError('AMD refresh requires the stopped retry that reached the pre-submit time gate only')
        return previous

    def verify_amd_refreshed_inputs(self, history, current):
        g = _guard()
        g.verify_amd_host_prefetch_exit(g.AMD_DNF_REFRESH_FROM, 0, current)
        g.owned_directory(g.AMD_DNF_REFRESH_METALINK.parent, private=True)
        raw = g.bound_bytes(g.AMD_DNF_REFRESH_FROM / 'result.json')
        metalink_raw = g.bound_bytes(g.AMD_DNF_REFRESH_METALINK)
        report, metalink = json.loads(raw), json.loads(metalink_raw)
        now = time.time()
        old_packages = g.bound_read(g.AMD_DNF_PREFETCH)['packages']
        cutoff = g.bound_read(g.AMD_DNF_INSTALL_RETRY_FROM / 'command-result.json')['at']
        expiry = g.validate_amd_refresh_receipt(report, metalink, metalink_raw, history, old_packages, cutoff, now)
        g.verify_amd_fresh_metalinks(metalink, history, self.fixture.shared, now,
                                     source=g.AMD_DNF_REFRESH_METALINK.parent, ttl=1200,
                                     allow_primary_updates=True)
        observed_headers = 0
        for repo, row in metalink['repos'].items():
            transport = g.bound_read(g.AMD_DNF_REFRESH_METALINK.parent / (repo + '.curl.json'))
            keys = ('url', 'url_effective', 'http_code', 'ssl_verify_result', 'num_redirects',
                    'exitcode', 'size_download')
            size = transport.get('size_header')
            if (any(transport.get(key) != row.get(key) for key in keys)
                    or type(size) is not int or not 0 < size <= 512 * 1024):
                raise RuntimeError('AMD refresh raw official HTTPS transport evidence differs: ' + repo)
            observed_headers += size
        if observed_headers != report['budget']['metadata_refresh_response_header_bytes']:
            raise RuntimeError('AMD refresh official HTTP header accounting differs')
        return {**history, 'historical_valid_until_unix': history['valid_until_unix'],
                'valid_until_unix': expiry, 'refresh_sha256': hashlib.sha256(raw).hexdigest(),
                'refreshed_metalink_sha256': report['metalink_receipt_sha256'], 'budget': report['budget']}

    def verify_amd_install_retry(self, current, record, transaction):
        g = _guard()
        source = g.AMD_DNF_INSTALL_FROM
        g.owned_directory(source, private=True)
        g.absent(source / 'abort.json')
        proof = {}
        for name, digest in g.AMD_DNF_INSTALL_FAILURE_HASHES.items():
            raw = g.bound_bytes(source / name)
            if hashlib.sha256(raw).hexdigest() != digest:
                raise RuntimeError('AMD initial install evidence changed: ' + name)
            if name.endswith('.json'):
                proof[name] = json.loads(raw)
        old_ready = proof['amd-offline-install-ready.json']
        old_before = proof['amd-offline-install-before.json']
        marker = g.bound_read(self.base / g.AMD_DNF_INSTALL_MARKER)
        receipt, cleanup = proof['receipt.json'], proof['cleanup.json']
        command, old_spec = proof['command-result.json'], proof['spec.json']
        after = proof['amd-guest-memory-after.json']
        stopped = cleanup['state']
        before = g.bound_read(source / 'non-target-before.json')
        original = proof['package-transaction.json']
        inventory = g.bound_bytes(g.EnvironmentStore(self.fixture.root).inventory_path(self.fixture.env_id))
        if (transaction != original or transaction['environment_binding'] != g.AMD_DNF_BINDING
                or transaction['revision_before'] != transaction['revision_after']
                or transaction['revision_before']['package_inventory_sha256'] != g.AMD_DNF_INSTALL_UNCHANGED_INVENTORY
                or record.get('runtime_state') != 'stopped' or record.get('package_inventory_status') != 'verified'
                or record.get('content_revision') != transaction['revision_before']['content_revision']
                or record.get('writable_revision') != transaction['revision_before']['writable_revision']
                or record.get('package_inventory_count') != 147 or len(inventory.splitlines()) != 147
                or record.get('package_inventory_sha256') != g.AMD_DNF_INSTALL_UNCHANGED_INVENTORY
                or hashlib.sha256(inventory).hexdigest() != g.AMD_DNF_INSTALL_UNCHANGED_INVENTORY
                or marker.get('attempt') != str(source) or marker.get('binding') != g.AMD_DNF_BINDING
                or marker.get('prefetch_sha256') != old_ready.get('prefetch_sha256')
                or old_ready.get('prefetch_sha256') != old_before.get('prefetch_sha256')
                or old_ready.get('verified_rpms') != old_before.get('packages')
                or old_ready.get('signing_fingerprint') != g.AMD_DNF_SIGNING_FINGERPRINT
                or old_spec.get('guest_profile') != g.AMD_DNF_INSTALL_PROFILE
                or old_spec.get('unit') == self.spec['unit'] or old_spec.get('acl_guard_unit') == self.spec['acl_guard_unit']
                or command.get('exit_code') != 1 or receipt.get('reason') is not None
                or receipt.get('command_result') != command or receipt.get('cleanup') != cleanup
                or proof['rescue.json'] != cleanup
                or cleanup.get('status') != 'STOPPED' or cleanup.get('cid') != g.AMD_BOOTSTRAP_CID
                or stopped.get('Running') is not False or stopped.get('Pid') != 0
                or cleanup['worker_final'].get('MainPID') != '0'
                or after['cid'] != g.AMD_BOOTSTRAP_CID or after['transient_scope_gone'] is not True
                or after['saved_memory'] != 384 * g.MIB or after['saved_memory_swap'] != 512 * g.MIB
                or current != proof['native-after.json'] or current.keys() != before.keys()
                or any(current[cid] != before[cid] for cid in current if cid != g.AMD_BOOTSTRAP_CID)
                or any(current[g.AMD_BOOTSTRAP_CID]['state'][key] != stopped[key]
                       or stopped[key] != after['state'][key]
                       for key in ('StartedAt', 'FinishedAt', 'Running', 'Pid', 'Status'))):
            raise RuntimeError('AMD retry requires the exact stopped DNF option-parser failure and unchanged inventory')
        g.validate_amd_dnf_option_failure(transaction)

    def claim_amd_offline_install(self):
        g = _guard()
        if self.check_preconditions() != g.bound_read(self.out / 'non-target-before.json'):
            raise RuntimeError('AMD native inventory changed before the one permitted installation')
        proof = g.bound_read(self.out / 'amd-offline-install-before.json')
        claim = {'attempt': str(self.out), 'binding': g.AMD_DNF_BINDING,
                 'prefetch_sha256': proof['prefetch_sha256'], 'owner': g.reuse.process(os.getpid())}
        if self.spec.get('guest_profile') == g.AMD_DNF_INSTALL_REFRESH_PROFILE:
            claim['refresh_sha256'] = proof['refresh_sha256']
        g.register_intent(self.base / g.amd_install_marker(self.spec.get('guest_profile')), claim)

    def package_maintenance_marker(self):
        name = ('package-recovery-attempt.json' if self.phase == 'recover'
                else 'package-native-repair-attempt.json')
        return self.base / name

    def verify_recovery_provenance(self, current):
        g = _guard()
        previous = g.INTEL_RECOVER_FROM
        g.owned_directory(previous, private=True)
        g.absent(self.package_maintenance_marker())
        old_spec = g.bound_read(previous / 'spec.json')
        abort = g.bound_read(previous / 'abort.json')
        receipt = g.bound_read(previous / 'receipt.json')
        clean = g.bound_read(previous / 'cleanup.json')
        live = g.bound_read(previous / 'live-binding.json')
        earlier = g.bound_read(previous / 'non-target-before.json')
        after = g.bound_read(previous / 'native-after.json')
        stopped = clean.get('state', {})
        worker = clean.get('worker_final', {})
        cid = g.INTEL_RECOVER_BINDING['container_id']
        if (g.validate_spec(old_spec) != self.fixture or old_spec['phase'] != 'prepare'
                or abort.get('reason') != 'INVALID_HARD_LIMIT' or receipt.get('reason') != abort['reason']
                or receipt.get('cleanup') != clean or g.bound_read(previous / 'rescue.json') != clean
                or clean.get('status') != 'STOPPED' or clean.get('cid') != cid
                or stopped.get('Running') is not False or stopped.get('Pid') != 0
                or stopped.get('Status') != 'exited' or stopped.get('OOMKilled') is not False
                or live.get('cid') != cid or live.get('coverage_verified') is not True
                or live.get('started_at') != stopped.get('StartedAt')
                or worker.get('MainPID') != '0' or worker.get('ControlGroup') != ''
                or cid not in after
                or any(after[cid]['state'].get(key) != stopped.get(key)
                       for key in ('StartedAt', 'FinishedAt', 'Running', 'Pid', 'Status'))
                or {key: value for key, value in after.items() if key != cid}
                   != {key: value for key, value in earlier.items() if key != cid}):
            raise RuntimeError('Intel package abort or stopped native inventory differs')
        path = g.EnvironmentStore(self.fixture.root).transaction_path(g.INTEL_RECOVER_TRANSACTION)
        raw = g.bound_bytes(path)
        txn = json.loads(raw)
        record, pending = self.pending_transactions()
        steps = txn.get('native', [])
        install = g.bound_read(previous / 'admitted-package-step-1.json')
        if (g.binding_for(record) != g.INTEL_RECOVER_BINDING
                or pending != [txn] or txn.get('id') != g.INTEL_RECOVER_TRANSACTION
                or txn.get('environment_binding') != g.INTEL_RECOVER_BINDING
                or txn.get('phase') != 'running' or txn.get('operation') != 'install'
                or len(steps) != 2 or steps[0].get('exit_code') != 0
                or steps[1].get('argv') != install.get('logical_argv')
                or steps[1].get('exit_code') != 137 or install.get('plan') != old_spec.get('package_plan')):
            raise RuntimeError('Intel package recovery requires the exact interrupted transaction')
        plan = self.verify_repair_plan(old_spec['package_plan'])
        proof = {'source': str(previous), 'binding': g.INTEL_RECOVER_BINDING, 'transaction': txn,
                 'transaction_sha256': hashlib.sha256(raw).hexdigest(),
                 'abort_sha256': hashlib.sha256(g.bound_bytes(previous / 'abort.json')).hexdigest(),
                 'cleanup_sha256': hashlib.sha256(g.bound_bytes(previous / 'cleanup.json')).hexdigest(),
                 'signed_archive_plan_sha256': plan}
        if self.phase == 'recover':
            proof['native_repair'] = self.verify_native_repair(after, current, proof)
        elif current != after:
            raise RuntimeError('container state changed after the Intel package abort')
        return proof

    def verify_repair_plan(self, admitted):
        g = _guard()
        raw = g.bound_bytes(g.INTEL_REPAIR_PLAN)
        result = json.loads(raw)
        plan = result['plan']
        closure = plan['closure']
        g.repair_cache_entries(closure)
        archives = [row for row in closure if row.get('name') == 'libllvm19']
        expected = {'arch': 'amd64', 'version': '1:19.1.7-3+b1', 'download_bytes': g.INTEL_REPAIR_SIZE,
                    'sha256': g.INTEL_REPAIR_SHA256}
        if (result.get('status') != 'PASS' or result.get('cid') != g.INTEL_RESUME_CID
                or plan.get('package_plan') != admitted or admitted.get('requests') != g.INTEL_REPAIR_REQUESTS
                or len(archives) != 1
                or any(archives[0].get(key) != value for key, value in expected.items())):
            raise RuntimeError('native repair archive differs from the original signed plan')
        return hashlib.sha256(raw).hexdigest()

    def verify_native_repair(self, original_after, current, provenance):
        g = _guard()
        previous = g.INTEL_REPAIR_FROM
        g.owned_directory(previous, private=True)
        g.absent(previous / 'abort.json')
        spec = g.bound_read(previous / 'spec.json')
        claim = g.bound_read(self.base / 'package-native-repair-attempt.json')
        receipt = g.bound_read(previous / 'receipt.json')
        command = g.bound_read(previous / 'command-result.json')
        cleanup = g.bound_read(previous / 'cleanup.json')
        report = g.bound_read(previous / 'native-maintenance.json')
        admitted = g.bound_read(previous / 'recovery-before.json')
        worker = cleanup.get('worker_final', {})
        stopped = cleanup.get('state', {})
        cid = g.INTEL_RESUME_CID
        if (g.validate_spec(spec) != self.fixture or spec['phase'] != 'native-repair'
                or claim.get('attempt') != str(previous) or claim.get('binding') != g.INTEL_RECOVER_BINDING
                or claim.get('transaction') != g.INTEL_RECOVER_TRANSACTION
                or claim.get('transaction_sha256') != admitted.get('transaction_sha256')
                or not g.reuse.same_execution(claim.get('owner'), g.bound_read(previous / 'command-identity.json'))
                or {key: value for key, value in admitted.items() if key not in ('transaction', 'transaction_sha256')}
                   != {key: value for key, value in provenance.items() if key not in ('transaction', 'transaction_sha256')}
                or receipt.get('reason') is not None or receipt.get('command_result') != command
                or receipt.get('cleanup') != cleanup
                or g.bound_read(previous / 'rescue.json') != cleanup
                or cleanup.get('status') != 'STOPPED' or cleanup.get('cid') != cid
                or stopped.get('Running') is not False or stopped.get('Pid') != 0
                or worker.get('MainPID') != '0' or worker.get('ControlGroup') != ''
                or g.bound_read(previous / 'non-target-before.json') != original_after
                or g.bound_read(previous / 'native-after.json') != current or cid not in current
                or any(current[cid]['state'].get(key) != stopped.get(key)
                       for key in ('StartedAt', 'FinishedAt', 'Running', 'Pid', 'Status'))
                or {key: value for key, value in current.items() if key != cid}
                   != {key: value for key, value in original_after.items() if key != cid}):
            raise RuntimeError('required native repair did not cleanly stop the pinned Intel fixture')
        archive = report.get('verified_archive', {})
        if (report.get('kind') != 'native-maintenance-only'
                or report.get('binding') != g.INTEL_RECOVER_BINDING
                or report.get('transaction_id') != g.INTEL_RECOVER_TRANSACTION
                or report.get('package_recovery_completed') is not False
                or report.get('stopped') != {'cid': cid, 'pid': 0}
                or report.get('transaction_before') != admitted.get('transaction')
                or report.get('transaction_after') != provenance['transaction']
                or not g.same_pending_transaction_after_stop(admitted['transaction'], provenance['transaction'])
                or archive.get('path') != g.INTEL_REPAIR_ARCHIVE or archive.get('size') != g.INTEL_REPAIR_SIZE
                or archive.get('sha256') != g.INTEL_REPAIR_SHA256):
            raise RuntimeError('native repair receipt did not verify the original package plan')
        closure = g.bound_read(g.INTEL_REPAIR_PLAN)['plan']['closure']
        g.verify_repair_cache_report(report, g.repair_cache_entries(closure))
        actions = [step for step in report.get('commands', []) if step.get('native_package_exec') is True]
        if (len(actions) != len(g.INTEL_REPAIR_STEPS)
                or any(action.get('label') != label or action.get('argv') != argv
                       or action.get('state') != 'finished' or action.get('exit_code') != 0
                       or action.get('environment') != g.intel_repair_environment()
                       for (label, argv), action in zip(g.INTEL_REPAIR_STEPS.items(), actions))):
            raise RuntimeError('native repair commands did not complete the reviewed transaction repair')
        audit = actions[-1]
        audit_log = audit.get('stdout', '')
        if (not re.fullmatch(r'maintenance-[0-9]{2}-audit\.stdout', audit_log)
                or audit.get('stdout_bytes') != 0 or g.bound_bytes(previous / audit_log)):
            raise RuntimeError('native repair dpkg audit is not empty')
        result = {'attempt': str(previous), 'audit_stdout': audit_log, 'cid': cid,
                  'maintenance_sha256': hashlib.sha256(g.bound_bytes(previous / 'native-maintenance.json')).hexdigest()}
        if (command.get('exit_code') == 0
                and report.get('status') == 'NATIVE_REPAIRED_REQUIRES_PKG_RECOVER'
                and report.get('completed_original_closure') == 53):
            return result
        if (command.get('exit_code') != 1 or report.get('status') != 'FAILED'
                or report.get('error') != 'native repair changed packages outside the reviewed set or remains incomplete'):
            raise RuntimeError('native repair did not complete and is outside the exact reconciliation')
        result['readonly_reconciliation'] = self.verify_intel_reconciliation(previous, report)
        return result

    def verify_intel_reconciliation(self, previous, report):
        g = _guard()
        raw = g.bound_bytes(g.INTEL_RECONCILIATION)
        value = json.loads(raw)
        after_log = previous / 'maintenance-07-inventory-after.stdout'
        if (value.get('schema_version') != 1 or value.get('kind') != 'readonly-package-reconciliation'
                or value.get('status') != 'RECONCILED_REQUIRES_PKG_RECOVER'
                or value.get('source_attempt') != str(previous)
                or value.get('binding') != g.INTEL_RECOVER_BINDING
                or value.get('transaction_id') != g.INTEL_RECOVER_TRANSACTION
                or value.get('package_recovery_completed') is not False
                or value.get('original_exact_requests') != g.INTEL_REPAIR_REQUESTS
                or value.get('verified_closure') != report.get('verified_closure')
                or value.get('transaction_after') != report.get('transaction_after')
                or value.get('installed_original_closure') != 52
                or value.get('omitted_recommendation') != g.INTEL_OPTIONAL_RECOMMENDATION
                or value.get('inventory_after_sha256') != hashlib.sha256(g.bound_bytes(after_log)).hexdigest()):
            raise RuntimeError('read-only package reconciliation does not match the recorded optional omission')
        self.verify_reconciliation_sources(previous, value.get('source_files'))
        return {'path': str(g.INTEL_RECONCILIATION), 'sha256': hashlib.sha256(raw).hexdigest(),
                'installed_original_closure': 52, 'omitted_recommendation': g.INTEL_OPTIONAL_RECOMMENDATION}

    def verify_reconciliation_sources(self, previous, rows):
        g = _guard()
        expected = {str(path): path for path in g.intel_reconciliation_sources(previous)}
        if not isinstance(rows, list) or len(rows) != len(expected):
            raise RuntimeError('read-only package reconciliation source set differs')
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('path'), str):
                raise RuntimeError('read-only package reconciliation contains an unbound source')
            path = expected.pop(row['path'], None)
            if path is None:
                raise RuntimeError('read-only package reconciliation contains an unbound source')
            payload = g.bound_bytes(path)
            if (type(row.get('bytes')) is not int or row['bytes'] != len(payload)
                    or row.get('sha256') != hashlib.sha256(payload).hexdigest()):
                raise RuntimeError('read-only package reconciliation source fingerprint mismatch')

    def verify_recovery_claim(self):
        g = _guard()
        proof = g.bound_read(self.out / 'recovery-before.json')
        claim = g.bound_read(self.package_maintenance_marker())
        path = g.EnvironmentStore(self.fixture.root).transaction_path(g.INTEL_RECOVER_TRANSACTION)
        if (claim.get('attempt') != str(self.out) or claim.get('binding') != g.INTEL_RECOVER_BINDING
                or claim.get('transaction_sha256') != proof.get('transaction_sha256')
                or claim.get('transaction') != g.INTEL_RECOVER_TRANSACTION
                or not g.reuse.same_execution(claim.get('owner'), g.reuse.process(os.getpid()))
                or hashlib.sha256(g.bound_bytes(path)).hexdigest() != claim['transaction_sha256']):
            raise RuntimeError('Intel package recovery worker or original transaction changed')

    def media_recovery_proof(self):
        g = _guard()
        previous_stage = self.spec.get('previous_stage', 'install')
        original = self.out.parent / previous_stage
        g.owned_directory(original, private=True)
        g.absent(original / 'admitted-package-step-1.json')
        previous = g.bound_read(original / 'receipt.json')
        simulation = g.bound_read(original / 'apt-final-simulation.json')
        txn = g.bound_read(original / 'package-transaction.json')
        config = self.active_config()
        record = g.bound_read(self.record_path)
        pending = [item for item in g.EnvironmentStore(self.fixture.root).transactions_for(self.fixture.env_id)
                   if item.get('recovery_required')]
        if len(pending) != 1 or len(txn['native']) != 2:
            raise RuntimeError('Intel media recovery needs one interrupted install transaction')
        current = pending[0]
        stopped = {**txn, 'container_stopped_at': current.get('container_stopped_at'),
                   'native': [txn['native'][0], {**txn['native'][1], 'cleanup': 'container-stopped'}]}
        diagnostic = ('Unable to fetch some archives' if previous_stage == 'install'
                      else 'E: Unsupported file ')
        if (not g.bound_read(original / 'spec.json').get('intel_media_cache')
                or previous['cleanup']['status'] != 'STOPPED' or previous['reason'] is not None
                or simulation['exit_code'] != 100 or diagnostic not in simulation['stderr']
                or current != stopped or not current.get('container_stopped_at') or not txn.get('recovery_required')
                or txn['environment_binding'] != g.binding_for(record)
                or txn['environment_binding']['container_id'] != config['cid']
                or txn['revision_before'] != txn['revision_after']
                or txn['revision_before']['package_inventory_sha256'] != record['package_inventory_sha256']
                or txn['native'][0].get('exit_code') != 0
                or txn['native'][1].get('guest') is not None or txn['native'][1].get('exit_code') is not None):
            raise RuntimeError('Intel media recovery requires the exact failed pre-submission cache check')
        return txn

    def recover_intel_media(self):
        g = _guard()
        g.verify_hardware_permission(self)
        txn = self.media_recovery_proof()
        service = self.service()
        result = service.recover_packages(self.fixture.env_id)
        g.reuse.put(self.out / 'result.json', result)
        if (result.get('status') != 'recovered' or result.get('transactions') != [txn['id']]
                or result['package_inventory_sha256'] != txn['revision_before']['package_inventory_sha256']):
            raise RuntimeError('Intel media recovery inventory does not match the pre-write snapshot')

    def verify_cuda_setup_retry(self, current):
        g = _guard()
        previous = g.V100_A_SETUP_ATTEMPT
        receipt = g.bound_read(previous / 'receipt.json')
        setup = g.bound_read(self.base / 'create-attempt.json')
        for name in ('create-intent.json', 'created-container.json', 'start-intent.json', 'abort.json'):
            g.absent(previous / name)
        if (setup.get('attempt') != str(previous) or setup.get('fixture') != self.spec['fixture']
                or receipt['cleanup']['status'] != 'NO_START'
                or receipt['cleanup']['worker_final']['MainPID'] != '0'
                or receipt['cleanup']['worker_final']['ControlGroup'] != ''
                or receipt['reason'] is not None or receipt['command_result']['exit_code'] != 2
                or g.bound_bytes(previous / 'command.log').strip() != b"No module named 'multilinux'"
                or g.bound_bytes(previous / 'events.jsonl').strip()
                or current != g.bound_read(previous / 'native-after.json')):
            raise RuntimeError('V100 pre-submission failure does not match the retained setup evidence')
        for path in (self.fixture.root, self.fixture.shared, self.hooks):
            g.owned_directory(path, private=True)
            if next(path.iterdir(), None) is not None:
                raise RuntimeError('V100 setup retry requires the original empty project directories')
        from unifier.service import EnvironmentService as OfficialService
        if importlib.import_module('multilinux.service').EnvironmentService is not OfficialService:
            raise RuntimeError('V100 source snapshot is still incomplete')
