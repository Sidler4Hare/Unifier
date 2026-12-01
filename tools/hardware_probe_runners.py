"""GPU probe runners and normalized observation builders for hardware_test_guard."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re


def cuda_probe_argv(guard, attempt):
    cuda = attempt.fixture.cuda
    probe, cubin = guard.V100_PROBE, guard.V100_CUBIN
    if 'tensor_sha256' in attempt.spec:
        probe, cubin = (attempt.tensor_guest_path() + '/' + name for name in guard.V100_TENSOR_FILES)
    return [probe, cuda.uuid, cuda.pci, f'nvidia{cuda.minor}', cubin]


def run_cuda_probe(guard, attempt):
    guard.verify_hardware_permission(attempt)
    attempt.require_clean_packages()
    fixture = attempt.fixture
    config = attempt.active_config()
    service = attempt.service()
    binding = {'environment_id': fixture.env_id, 'environment_uuid': config['environment_uuid'],
               'generation': config['generation'], 'container_id': config['cid']}
    report = {'cid': config['cid'], 'expected': fixture.cuda.identity(), 'status': 'INVALID'}
    tensor = 'tensor_sha256' in attempt.spec
    started = copied = False

    def guest(argv):
        return service.runtime.exec(config['cid'], argv, project=str(fixture.root), env_id=fixture.env_id,
                                    workdir=None, env={}, capture=True, timeout=10)

    try:
        service.start(fixture.env_id, expected_binding=binding)
        started = True
        argv = guard.cuda_probe_argv(attempt)
        if tensor:
            scratch = attempt.tensor_guest_path()
            absent = guest(['/bin/sh', '-c', 'test ! -e "$1" && test ! -L "$1"', 'probe', scratch])
            if absent.returncode:
                raise RuntimeError('Tensor Core guest probe path is occupied')
            source = attempt.cuda_payload('tensor')
            guard.verify_hardware_permission(attempt)
            copied = True
            service.runtime._check_copy(source, config['cid'], scratch)
            digests = attempt.spec['tensor_sha256']
            check = guest(['/usr/bin/sha256sum', '--', argv[0], argv[-1]])
            if (check.returncode or check.stdout.splitlines() != [
                    digests[name] + '  ' + scratch + '/' + name for name in guard.V100_TENSOR_FILES]):
                raise RuntimeError('Tensor Core guest probe digest mismatch')
            report['tensor_probe_sha256'] = digests
        result = guest(argv)
        report.update({'exit_code': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr})
        if result.returncode:
            report['status'] = 'FAIL'
            return 1
        value = json.loads(result.stdout)
        count = 256 if tensor else 16
        expected = {'uuid': fixture.cuda.uuid, 'sm': 70, 'devices': 1,
                    'libcuda': '/run/unifier-cuda/libcuda.so.1', 'device_bytes': 40 * count,
                    'integer': count, 'fp32': count, 'fp64': count, 'fp16_input_fp32_matrix': count,
                    'context_destroyed': True}
        if (any(value.get(key) != item for key, item in expected.items())
                or value.get('pci', '').lower() != fixture.cuda.pci
                or type(value.get('driver_api')) is not int or value['driver_api'] < 12090):
            raise RuntimeError('CUDA output differs from the pinned oracle')
        report['probe'] = value
        report['status'] = 'PASS'
        return 0
    except Exception as exc:
        report['error'] = str(exc)
        raise
    finally:
        try:
            try:
                if copied and guest(['/usr/bin/rm', '-rf', '--', scratch]).returncode:
                    raise RuntimeError('Tensor Core guest probe cleanup failed')
            finally:
                if started:
                    service.stop(fixture.env_id)
                    report['formal_stop'] = 'STOPPED'
        except Exception as exc:
            report.update(status='INVALID', cleanup_error=str(exc))
            raise
        finally:
            guard.reuse.put(attempt.out / 'result.json', report)


def run_egl_probe(guard, attempt):
    guard.verify_hardware_permission(attempt)
    attempt.require_clean_packages()
    fixture, config = attempt.fixture, attempt.active_config()
    service = attempt.service()
    binding = {'environment_id': fixture.env_id, 'environment_uuid': config['environment_uuid'],
               'generation': config['generation'], 'container_id': config['cid']}
    report = {'cid': config['cid'], 'probe_sha256': guard.EGL_PROBE_SHA256, 'status': 'INVALID'}
    started = False
    guard._remember_drm_probe_device(attempt, 'egl')
    try:
        service.start(fixture.env_id, expected_binding=binding)
        started = True
        native = service.runtime.exec(
            config['cid'], attempt.egl_argv(), project=str(fixture.root), env_id=fixture.env_id,
            workdir=None, env=attempt.egl_environment(), capture=True, timeout=8)
        (attempt.out / 'egl.stdout').write_text(native.stdout)
        (attempt.out / 'egl.stderr').write_text(native.stderr)
        report['exit_code'] = native.returncode
        probe = json.loads(native.stdout)
        codes = {'PASS': 0, 'FAIL': 1, 'BLOCKED': 2, 'INVALID': 3, 'UNKNOWN': 4}
        if codes.get(probe['status']) != native.returncode:
            raise RuntimeError('EGL verdict and process exit disagree')
        report.update(status=probe['status'], probe=probe)
        return native.returncode
    except Exception as exc:
        report.update(status='INVALID', error=str(exc))
        raise
    finally:
        try:
            if started:
                service.stop(fixture.env_id)
                report['formal_stop'] = 'STOPPED'
        except Exception as exc:
            report.update(status='INVALID', cleanup_error=str(exc))
            raise
        finally:
            guard.reuse.put(attempt.out / 'result.json', report)


def run_vulkan_probe(guard, attempt):
    guard.verify_hardware_permission(attempt)
    attempt.require_clean_packages()
    fixture = attempt.fixture
    config = attempt.active_config()
    source = attempt.vulkan_binary()
    guard._remember_drm_probe_device(attempt, 'vulkan')
    service = attempt.service()
    binding = {'environment_id': fixture.env_id, 'environment_uuid': config['environment_uuid'],
               'generation': config['generation'], 'container_id': config['cid']}
    report = {'cid': config['cid'], 'probe_sha256': attempt.spec['probe_sha256'], 'status': 'INVALID'}
    guest_path = attempt.vulkan_guest_path()
    started = copied = False

    def guest(argv, env):
        return service.runtime.exec(config['cid'], argv, project=str(fixture.root), env_id=fixture.env_id,
                                    workdir=None, env=env, capture=True, timeout=10)

    try:
        service.start(fixture.env_id, expected_binding=binding)
        started = True
        if guest(attempt.vulkan_empty_path_command(), {}).returncode != 0:
            raise RuntimeError('Vulkan probe scratch file is not new')
        service.runtime.copy_in(config['cid'], str(source), guest_path,
                                project=str(fixture.root), env_id=fixture.env_id)
        copied = True
        result = guest([guest_path], attempt.vulkan_environment())
        report.update(exit_code=result.returncode, icd_manifest=guard.vulkan_probe.ICD)
        (attempt.out / 'vulkan.stdout').write_text(result.stdout)
        (attempt.out / 'vulkan.stderr').write_text(result.stderr)
        if result.returncode:
            report['status'] = 'FAIL'
            return 1
        report['probe'] = guard.vulkan_probe.check_readback(result.stdout)
        report['status'] = 'PASS'
        return 0
    except Exception as exc:
        report['error'] = str(exc)
        raise
    finally:
        try:
            try:
                if copied:
                    if guest(['/usr/bin/rm', '--', guest_path], {}).returncode != 0:
                        raise RuntimeError('Vulkan probe scratch removal failed')
                    report['probe_removed'] = True
            finally:
                if started:
                    service.stop(fixture.env_id)
                    report['formal_stop'] = 'STOPPED'
        except Exception as exc:
            report.update(status='INVALID', cleanup_error=str(exc))
            raise
        finally:
            guard.reuse.put(attempt.out / 'result.json', report)


def _stopped_probe_cleanup(row, cid):
    state = row['state']
    worker = row['worker_final']
    return (row['cid'] == cid and row['status'] == 'STOPPED'
            and state['Running'] is False and type(state['Pid']) is int and state['Pid'] == 0
            and worker['MainPID'] == '0' and not worker['ControlGroup'])


def _completed_probe(guard, attempt):
    """Return the registered binding and native result after guard cleanup."""
    out = attempt.out
    if os.path.lexists(out / 'abort.json'):
        return None
    config = attempt.active_config()
    cid = config['cid']
    record = guard.bound_read(attempt.record_path)
    if guard.validate_record(attempt.fixture, cid, record) != {
            key: config[key] for key in ('cid', 'environment_uuid', 'generation')}:
        return None
    binding = guard.binding_for(record)
    live = guard.bound_read(out / 'live-binding.json')
    ready = guard.bound_read(out / 'ready.json')
    start = guard.bound_read(out / 'start-intent.json')
    receipt = guard.bound_read(out / 'receipt.json')
    rescue = guard.bound_read(out / 'rescue.json')
    report = guard.bound_read(out / 'result.json')
    boot_id = guard.validate_uuid(live['init']['boot_id'], 'probe boot ID')
    if (live['cid'] != cid or live['coverage_verified'] is not True
            or start['cid'] != cid or start['before']['Running'] is not False
            or ready['cid'] not in (None, cid) or ready['monitor'] != receipt['monitor']
            or ready['monitor']['boot_id'] != boot_id
            or receipt['reason'] is not None or type(receipt['command_result']['exit_code']) is not int
            or receipt['command_result']['exit_code'] != 0
            or not guard._stopped_probe_cleanup(receipt['cleanup'], cid)
            or not guard._stopped_probe_cleanup(rescue, cid)
            or report['cid'] != cid or report['status'] != 'PASS'
            or report['formal_stop'] != 'STOPPED' or type(report['exit_code']) is not int
            or report['exit_code'] != 0):
        return None
    proof = {
        'schema_version': guard.HARDWARE_REPORT_SCHEMA_VERSION,
        'environment_binding': binding, 'target': record['target'], 'boot_id': boot_id,
        'source': 'result.json', 'capability_state': 'available', 'result': 'PASS',
        'cleanup_state': 'verified', 'software_fallback': False,
    }
    return proof, report


def _completed_cuda_device(guard, attempt):
    gpu_after = guard.bound_read(attempt.out / 'gpu-after.json')
    device = attempt.fixture.cuda.identity()
    if (gpu_after['uuid'] != device['uuid']
            or not isinstance(gpu_after['pci'], str)
            or gpu_after['pci'].lower() not in (device['pci'], '0000' + device['pci'])
            or gpu_after['compute_pids'] != []):
        return None
    return device, gpu_after


def cuda_observation(guard, attempt):
    """Normalize a completed CUDA calculation using existing guarded receipts."""
    completed = guard._completed_probe(attempt)
    if completed is None or (gpu := guard._completed_cuda_device(attempt)) is None:
        return None
    proof, report = completed
    device, _telemetry = gpu
    if report['expected'] != device:
        return None
    probe = report['probe']
    tensor = 'tensor_sha256' in attempt.spec
    if tensor and report.get('tensor_probe_sha256') != attempt.spec['tensor_sha256']:
        return None
    if (probe['uuid'] != device['uuid'] or not isinstance(probe['pci'], str)
            or probe['pci'].lower() != device['pci']
            or type(probe['devices']) is not int or probe['devices'] != 1 or probe['sm'] != 70
            or probe['libcuda'] != '/run/unifier-cuda/libcuda.so.1'
            or type(probe['driver_api']) is not int or probe['driver_api'] < 12090
            or probe['context_destroyed'] is not True):
        return None
    return {
        **proof,
        'kind': 'cuda', 'selector': device['uuid'], 'device_identity': device,
        'backend': 'cuda-driver-api', 'backend_version': str(probe['driver_api']),
        'capability': 'cuda-sm70-tensor-known-answer' if tensor else 'cuda-sm70-known-answer',
    }


def cuda_media_observation(guard, attempt):
    completed = guard._completed_probe(attempt)
    if completed is None or (gpu := guard._completed_cuda_device(attempt)) is None:
        return None
    proof, report = completed
    device, telemetry = gpu
    manifest = attempt.spec['video_sha256']
    if (report['gpu'] != device or report['probe_removed'] is not True
            or report['probe_sha256'] != manifest):
        return None
    version = telemetry['driver_version']
    during = guard.bound_read(attempt.out / 'gpu-admission.json')
    if (not isinstance(version, str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', version)
            or any(during[key] != telemetry[key] for key in ('uuid', 'pci', 'driver_version'))):
        return None
    runtime = report['media_runtime']
    scratch = '/var/tmp/' + attempt.spec['unit'] + '-video'
    if (runtime['schema_version'] != 1 or runtime['ffmpeg']['path'] != scratch + '/ffmpeg'
            or runtime['ffmpeg']['sha256'] != manifest['ffmpeg']
            or runtime['cuda_driver'] != {'host_library': device['library'],
                                           'guest_library': guard.v100_media_probe.CUDA_LIBRARY,
                                           'origin': 'pinned-host-mount', 'load_evidence': 'ld-debug-init'}):
        return None
    for codec, library in (('NVDEC', 'libnvcuvid.so.1'), ('NVENC', 'libnvidia-encode.so.1')):
        backend = runtime['backends'][codec]
        if (backend['guest_library'] != scratch + '/' + library or backend['sha256'] != manifest[library]
                or backend['load_evidence'] != 'ld-debug-init' or backend['origin'] != 'verified-guest-copy'):
            return None
    cases = report['cases']
    count = guard.v100_media_probe.FRAMES
    scores = cases['NVENC']['psnr_db']
    if (any(type(cases[name]['exit']) is not int or cases[name]['exit'] != 0
            for name in ('NVDEC', 'NVENC', 'software-readback'))
            or cases['NVDEC']['frames'] != count or cases['NVDEC']['exact'] is not True
            or cases['NVENC']['frames'] != count or len(scores) != count
            or any(score is not None and (type(score) not in (int, float) or not math.isfinite(score) or score < 30)
                   for score in scores)):
        return None
    return {
        **proof, 'kind': 'cuda', 'selector': device['uuid'], 'device_identity': device,
        'backend': 'nvidia-video-codecs', 'backend_version': version,
        'capability': 'h264-nvdec-nvenc-known-answers', 'media_runtime': runtime,
        'oracle': {'decode_exact_frames': count, 'encode_readback_psnr_db': scores},
    }


def _drm_probe_device(guard, attempt):
    """Corroborate the guarded node with its actual physical sysfs path."""
    native = guard.observe_device(attempt.fixture)
    node = guard.resolve_render_node(guard.NODE)
    if (node.device, node.inode, node.rdev) != (native['dev'], native['inode'], native['rdev']):
        raise RuntimeError('DRM node changed while recording hardware evidence')
    physical = guard.render_node_identity(node)
    if (Path(physical['sysfs_device']).name != native['pci']
            or physical.get('vendor') != '0x' + native['vendor']
            or physical.get('device') != '0x' + native['device']):
        raise RuntimeError('DRM physical identity differs from the guard observation')
    return {'native': native, 'physical': physical}


def _remember_drm_probe_device(guard, attempt, backend):
    try:
        guard.reuse.put(attempt.out / f'{backend}-device-before.json', guard._drm_probe_device(attempt))
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        # Missing optional identity corroboration only suppresses the sidecar.
        pass


def _completed_drm_device(guard, attempt, backend):
    out = attempt.out
    before = guard.bound_read(out / f'{backend}-device-before.json')
    after = guard._drm_probe_device(attempt)
    native = after['native']
    guest = guard.bound_read(out / 'guest-device.json')
    if (before != after or native != guard.bound_read(out / 'device-before.json')
            or guest != {'mapping': ['0', str(attempt.fixture.uid), '1'], 'rdev': native['rdev']}):
        return None
    return after


def egl_observation(guard, attempt):
    """Normalize the fixed GBM/EGL render and its full-frame readback."""
    completed = guard._completed_probe(attempt)
    if completed is None:
        return None
    proof, report = completed
    out = attempt.out
    if (report['probe_sha256'] != guard.EGL_PROBE_SHA256
            or guard.bound_read(out / 'egl-probe-intent.json') !=
            {'cid': proof['environment_binding']['container_id'], 'probe_sha256': guard.EGL_PROBE_SHA256}):
        return None
    after = guard._completed_drm_device(attempt, 'egl')
    if after is None:
        return None
    native, physical = after['native'], after['physical']
    probe = json.loads(guard.bound_bytes(out / 'egl.stdout'))
    if (probe != report['probe'] or probe.get('cleanup_errors')
            or (probe['mode'], probe['status'], probe['reason'], probe['requested_pci']) !=
            ('render', 'PASS', 'verified', native['pci'])):
        return None
    device, backend = probe['device'], probe['backend']
    renderer = backend['gl_renderer'].lower()
    software = ('llvmpipe', 'softpipe', 'swrast', 'software', 'swiftshader', 'lavapipe')
    if (device != {'node': native['path'], 'pci': native['pci'], 'vendor': native['vendor'],
                   'device': native['device'], 'major': physical['major'], 'minor': physical['minor'],
                   'kernel_driver': native['driver'], 'open_mode': 'rw', 'euid': 0}
            or backend['platform'] != 'gbm' or backend['gbm_fd_matches'] is not True
            or backend['surfaceless'] is not True or backend['egl_render_node'] != native['path']
            or backend['mesa_driver'] != 'iris' or 'Mesa' not in backend['egl_vendor']
            or 'intel' not in renderer or any(marker in renderer for marker in software)
            or not backend['gl_version'].startswith('OpenGL ES ') or backend['egl_version'] != '1.5'
            or probe['frame'] != {'width': 256, 'height': 256, 'rgba8_bytes': 262144,
                                 'clear_count': 2, 'sha256': guard.EGL_FRAME_SHA256}):
        return None
    guard.reuse.put(out / 'egl-device-after.json', after)
    return {
        **proof,
        'kind': 'render-node', 'selector': native['path'], 'device_identity': physical,
        'backend': 'egl-iris', 'backend_version': backend['gl_version'],
        'api_version': backend['egl_version'], 'renderer': backend['gl_renderer'],
        'capability': 'egl-offscreen-rgba8-known-answer', 'probe_sha256': guard.EGL_PROBE_SHA256,
        'oracle': {'image_sha256': probe['frame']['sha256']},
    }


def vulkan_observation(guard, attempt):
    """Validate native graphics and compute results on the admitted Intel device."""
    completed = guard._completed_probe(attempt)
    if completed is None:
        return None
    proof, report = completed
    out = attempt.out
    if (report['probe_removed'] is not True or report['probe_sha256'] != attempt.spec['probe_sha256']
            or report['icd_manifest'] != guard.vulkan_probe.ICD):
        return None
    after = guard._completed_drm_device(attempt, 'vulkan')
    if after is None:
        return None
    native, physical = after['native'], after['physical']
    probe = guard.vulkan_probe.check_readback(guard.bound_bytes(out / 'vulkan.stdout').decode('utf-8'))
    if (probe != report['probe'] or probe['pci'] != native['pci']
            or probe['vendor'] != native['vendor'] or probe['device'] != native['device']
            or probe['render'] != f"{physical['major']}:{physical['minor']}"):
        return None
    guard.reuse.put(out / 'vulkan-device-after.json', after)
    return {
        **proof,
        'kind': 'render-node', 'selector': native['path'], 'device_identity': physical,
        'backend': 'vulkan-anv', 'backend_version': probe['driver_info'],
        'capability': 'vulkan-graphics-compute-known-answers',
        'api_version': probe['api'], 'probe_sha256': report['probe_sha256'],
        'oracle': {'image_sha256': probe['image']['sha256'], 'compute_sha256': probe['compute']['sha256']},
    }
