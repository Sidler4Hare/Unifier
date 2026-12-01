"""AMD offline prefetch, Metalink, refresh, and DNF receipt verifiers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import time


def amd_offline_libraries(guard):
    parent = Path(guard.AMD_DNF_RETRY_COMMAND[2]).parent
    guard.owned_directory(parent, private=True)
    for name, digest in guard.AMD_DNF_LIBRARIES.items():
        if hashlib.sha256(guard.bound_bytes(parent / name)).hexdigest() != digest:
            raise RuntimeError('AMD isolated DNF controller dependency changed: ' + name)
    return runpy.run_path(str(parent / 'fedora-cache-controller.py'))


def verify_amd_host_prefetch_exit(guard, directory, exit_code, current):
    guard.owned_directory(directory, private=True)
    for name in ('abort.json', 'start-intent.json', 'live-binding.json'):
        guard.absent(directory / name)
    spec = guard.bound_read(directory / 'spec.json')
    command = guard.bound_read(directory / 'command-result.json')
    receipt = guard.bound_read(directory / 'receipt.json')
    cleanup = guard.bound_read(directory / 'cleanup.json')
    if (guard.validate_spec(spec) != guard.FIXTURES['amd'] or spec.get('phase') != 'prepare'
            or 'guest_profile' in spec or 'package_plan' in spec
            or command.get('exit_code') != exit_code or receipt.get('reason') is not None
            or receipt.get('command_result') != command or receipt.get('cleanup') != cleanup
            or cleanup.get('status') != 'NO_START' or cleanup['worker_final'].get('MainPID') != '0'
            or cleanup['worker_final'].get('ControlGroup') != ''
            or guard.bound_read(directory / 'native-after.json') != current):
        raise RuntimeError('AMD guarded host prefetch did not finish with the unchanged stopped fixture')


def verify_amd_prefetch_continuation(guard, report):
    previous = {}
    for name, digest in guard.AMD_DNF_PREFETCH_PREVIOUS_HASHES.items():
        raw = guard.bound_bytes(guard.AMD_DNF_PREFETCH_ORIGINAL / name)
        if hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeError('AMD prefetch interrupted receipt bytes changed: ' + name)
        previous[name] = json.loads(raw)
    original = previous['result.json']
    if (original.get('status') != 'BLOCKED' or original.get('formal_stop') != 'NO_START'
            or original.get('error') != {'type': 'ValueError', 'detail': guard.AMD_DNF_PREFETCH_TIMEOUT}
            or report.get('valid_until_unix') != original.get('valid_until_unix')
            or report.get('valid_until_unix') != guard.AMD_DNF_PREFETCH_EXPIRY
            or report.get('official') != original.get('official')
            or report.get('metalink_receipt_sha256') != original.get('metalink_receipt_sha256')):
        raise RuntimeError('AMD prefetch continuation does not preserve the stopped timeout and official cutoff')
    continuation = report['continuation']
    if ({key: value for key, value in continuation.items() if key != 'preserved_partial'} != {
            'schema': 1, 'original_out': str(guard.AMD_DNF_PREFETCH_ORIGINAL),
            'original_sha256': guard.AMD_DNF_PREFETCH_PREVIOUS_HASHES, 'original_verified_packages': 26,
            'original_verified_bytes': 55473306,
            'original_timed_out_transport': guard.AMD_DNF_PREFETCH_TIMEOUT_TRANSFER,
            'new_packages': 2, 'new_payload_bytes': 12497961, 'one_shot': True,
    } or report.get('metalink_receipt') != str(guard.AMD_DNF_METALINK)):
        raise RuntimeError('AMD prefetch continuation is missing its exact source and one-shot receipts')
    original_bytes = continuation_bytes = 0
    for row in report['packages']:
        transfer = row['transport']
        pending = row['name'] in guard.AMD_DNF_PREFETCH_REMAINING
        expected_source = 'continuation' if pending else 'original-prefetch'
        if transfer.get('source') != expected_source:
            raise RuntimeError('AMD prefetch continuation changed the allowed remaining package set')
        directory = guard.AMD_DNF_PREFETCH.parent if pending else guard.AMD_DNF_PREFETCH_ORIGINAL
        guard.verify_amd_prefetch_transfer(directory, row, transfer)
        if pending:
            continuation_bytes += row['download_bytes']
        else:
            original_bytes += row['download_bytes']
    if original_bytes != 55473306 or continuation_bytes != 12497961:
        raise RuntimeError('AMD original and continuation RPM byte totals differ')
    timed_out = next(row for row in report['packages'] if row['name'] == 'python3-libs')
    guard.verify_amd_prefetch_transfer(guard.AMD_DNF_PREFETCH_ORIGINAL, timed_out, guard.AMD_DNF_PREFETCH_TIMEOUT_TRANSFER)
    guard.verify_amd_prefetch_residue(Path(timed_out['file'] + '.partial'), continuation['preserved_partial'])


def verify_amd_prefetch_transfer(guard, directory, row, transfer):
    name = Path(row['location']).name
    audit = directory / 'transfers' / row['repository']
    guard.owned_directory(audit, private=True)
    raw = {}
    for suffix, key in (('.attempt.json', 'attempt_sha256'), ('.curl', 'curl_sha256')):
        content = guard.bound_bytes(audit / (name + suffix))
        if hashlib.sha256(content).hexdigest() != transfer.get(key):
            raise RuntimeError('AMD RPM transfer evidence changed: ' + name)
        raw[key] = content
    attempt = json.loads(raw['attempt_sha256'])
    curl, declared_length, encoding = raw['curl_sha256'].decode().splitlines()
    curl = json.loads(curl)
    expected_exit = 28 if transfer == guard.AMD_DNF_PREFETCH_TIMEOUT_TRANSFER else 0
    if (attempt.get('returncode') != expected_exit or curl.get('exitcode') != expected_exit
            or attempt.get('error') is not None or curl.get('http_code') != 200
            or curl.get('ssl_verify_result') != 0 or curl.get('num_redirects') != 0
            or attempt.get('url') != row['url'] or curl.get('url') != row['url']
            or curl.get('url_effective') != row['url'] or encoding not in {'', 'identity'}
            or declared_length not in {'', str(row['download_bytes'])}
            or attempt.get('payload_bytes') != transfer['size_download']
            or curl.get('size_download') != transfer['size_download']
            or curl.get('size_header') != transfer['size_header']
            or attempt.get('completed_unix') != transfer['completed_unix']):
        raise RuntimeError('AMD RPM pinned transport receipt differs: ' + name)


def verify_amd_prefetch_residue(guard, source, residue):
    directory = guard.AMD_DNF_PREFETCH.parent / 'residue'
    guard.owned_directory(directory, private=True)
    destination = directory / source.name
    identity = guard.AMD_DNF_PREFETCH_PARTIAL_ID
    digest = residue['sha256']
    if (residue != {'source': str(source), 'destination': str(destination), 'bytes': identity[4],
                    'device': identity[0], 'inode': identity[1], 'sha256': digest, 'same_inode': True,
                    'source_unlinked_after_preservation': True}
            or not re.fullmatch(r'[0-9a-f]{64}', digest)
            or guard.bound_read(directory / 'migration-intent.json') != {
                'source': str(source), 'destination': str(destination),
                'identity': list(identity), 'sha256': digest}):
        raise RuntimeError('AMD prefetch preserved timeout residue provenance differs')
    guard.absent(source)
    fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if ((before.st_dev, before.st_ino, before.st_mode, before.st_uid,
             before.st_size, before.st_mtime_ns) != identity or before.st_nlink != 1):
            raise RuntimeError('AMD prefetch timeout residue inode or size differs')
        observed = hashlib.sha256()
        remaining = identity[4]
        while remaining:
            block = stream.read(min(remaining, 256 * 1024))
            if not block:
                raise RuntimeError('AMD prefetch timeout residue became shorter')
            observed.update(block)
            remaining -= len(block)
        after = os.fstat(stream.fileno())
        if (stream.read(1) or observed.hexdigest() != digest or after.st_ctime_ns != before.st_ctime_ns
                or after.st_mtime_ns != before.st_mtime_ns or after.st_size != before.st_size):
            raise RuntimeError('AMD prefetch timeout residue changed during verification')


def validate_amd_package_receipts(guard, query, query_digest, primary_raw, prefetch_raw, metalink_raw, now,
                                  *, historical_at=None):
    primary_digest = hashlib.sha256(primary_raw).hexdigest()
    prefetch_digest = hashlib.sha256(prefetch_raw).hexdigest()
    metalink_digest = hashlib.sha256(metalink_raw).hexdigest()
    primary, prefetch, link = map(json.loads, (primary_raw, prefetch_raw, metalink_raw))
    stage_digest = query['stage_marker_sha256']
    expiry = prefetch.get('valid_until_unix')
    if type(expiry) not in {int, float}:
        raise RuntimeError('AMD offline inputs have an invalid snapshot deadline')
    if historical_at is None:
        if not now + guard.AMD_DNF_INSTALL_NATIVE_TIMEOUT + guard.AMD_DNF_INSTALL_FINISH_RESERVE < expiry <= now + 1800:
            raise RuntimeError('AMD offline inputs are stale for installation')
        authenticated_at = now
    else:
        if (type(historical_at) not in {int, float} or not historical_at <= now
                or not historical_at < expiry <= historical_at + 1800):
            raise RuntimeError('AMD archived prefetch did not complete before its recorded deadline')
        authenticated_at = historical_at
    if (primary_digest != guard.AMD_DNF_PRIMARY_SHA256 or query_digest != guard.AMD_DNF_QUERY_SHA256
            or primary.get('status') != 'VERIFIED'
            or primary.get('scope') != 'archived-primary-package-checksums'
            or primary.get('install_eligible') is not False
            or primary.get('snapshot_policy') != 'archived-offline-query-only'
            or primary.get('cid') != guard.AMD_BOOTSTRAP_CID or primary.get('query_sha256') != query_digest
            or primary.get('stage_marker_sha256') != stage_digest
            or set(primary.get('primary', {})) != set(guard.AMD_DNF_MIRRORS)
            or prefetch.get('schema') != 1 or prefetch.get('status') != 'VERIFIED'
            or prefetch.get('cid') != guard.AMD_BOOTSTRAP_CID
            or prefetch.get('environment_uuid') != guard.AMD_DNF_BINDING['environment_uuid']
            or type(prefetch.get('generation')) is not int or prefetch['generation'] != 1
            or prefetch.get('scoped_for') != 'amd-fedora44-prefetch'
            or prefetch.get('formal_stop') != 'NO_START'
            or prefetch.get('payload_root') != str(guard.AMD_DNF_PAYLOAD)
            or prefetch.get('package_plan') != guard.AMD_DNF_EXACT_PLAN
            or prefetch.get('package_signatures') != 'pending-native-gpg-verification'
            or prefetch.get('latest') is not False or prefetch.get('query_sha256') != query_digest
            or prefetch.get('stage_marker_sha256') != stage_digest
            or prefetch.get('primary_manifest_sha256') != primary_digest
            or prefetch.get('metalink_receipt_sha256') != metalink_digest
            or prefetch.get('official') != link.get('repos') or link.get('schema') != 1
            or link.get('valid_until_unix') != prefetch.get('valid_until_unix')
            or link.get('latest') is not False):
        raise RuntimeError('AMD offline inputs are stale or unbound to the verified query')
    closure = {row['nevra']: row for row in query['plan']['closure']}
    checked = {row['nevra']: row for row in primary['packages']}
    fetched = {row['nevra']: row for row in prefetch['packages']}
    if (len(closure) != 28 or len(primary['packages']) != 28 or len(prefetch['packages']) != 28
            or closure.keys() != checked.keys() or closure.keys() != fetched.keys()):
        raise RuntimeError('AMD query, primary metadata and prefetch must cover the same 28 RPMs')
    result = []
    approved_paths = set()
    for nevra, row in closure.items():
        manifest = checked[nevra]
        repo, relative = manifest['repository'], manifest['location']
        if (repo not in guard.AMD_DNF_MIRRORS
                or not re.fullmatch(r'Packages/[A-Za-z0-9]/[A-Za-z0-9_.+~^%-]+[.]rpm', relative)
                or not re.fullmatch(r'[0-9a-f]{64}', manifest['sha256'])
                or row['location'] != manifest['dnf_location']
                or any(row[key] != manifest[key]
                       for key in ('name', 'repository', 'download_bytes', 'installed_bytes'))):
            raise RuntimeError('AMD RPM metadata differs from the native cached solver')
        path = guard.AMD_DNF_PAYLOAD / repo / Path(relative).name
        expected = {key: value for key, value in manifest.items() if key != 'dnf_location'}
        expected.update(file=str(path), url=guard.AMD_DNF_MIRRORS[repo] + relative)
        observed = fetched[nevra]
        transfer = observed.get('transport', {})
        started = max(row['completed_unix'] for row in link['repos'].values())
        if ({key: value for key, value in observed.items() if key != 'transport'} != expected
                or transfer.get('size_download') != row['download_bytes']
                or type(transfer.get('size_header')) is not int or not 0 < transfer['size_header'] <= 512 * 1024
                or type(transfer.get('completed_unix')) is not int
                or not started <= transfer['completed_unix'] <= authenticated_at or path in approved_paths):
            raise RuntimeError('AMD prefetched RPM differs from authenticated primary metadata')
        approved_paths.add(path)
        result.append(expected)
    return {'query_sha256': query_digest, 'stage_marker_sha256': stage_digest,
            'primary_sha256': primary_digest, 'prefetch_sha256': prefetch_digest,
            'metalink_sha256': metalink_digest, 'valid_until_unix': prefetch['valid_until_unix'],
            'budget': prefetch['budget'],
            'packages': result}


def verify_amd_fresh_metalinks(guard, receipt, proof, shared, now, *, source=None,
                               ttl=1800, allow_primary_updates=False):
    if source is None:
        source = guard.AMD_DNF_METALINK.parent
    library = guard.amd_offline_libraries()['CACHE']
    staged = shared / 'fedora-raw-vetted-20261115a'
    guard.owned_directory(staged, private=True)
    raw = guard.bound_bytes(staged / 'verified.json')
    if hashlib.sha256(raw).hexdigest() != proof['stage_marker_sha256']:
        raise RuntimeError('original authenticated RPM metadata staging marker changed')
    marker = json.loads(raw)
    repos = receipt['repos']
    if (repos.keys() != library['REPOS'].keys() or receipt.get('source') != marker['source']
            or receipt['valid_until_unix'] != min(row['completed_unix'] + ttl
                                                for row in repos.values())):
        raise RuntimeError('AMD offline package Metalink receipt has the wrong repository set or deadline')
    for repo, row in repos.items():
        alias, key, historical_size, repomd_size, _ = library['REPOS'][repo]
        live = guard.bound_bytes(source / (repo + '.xml'))
        for directory in (staged / key, staged / key / 'repodata'):
            guard.owned_directory(directory, private=True)
        historical = guard.bound_bytes(staged / key / 'metalink.xml')
        repomd = guard.bound_bytes(staged / key / 'repodata/repomd.xml')
        for rel, content, size in ((key + '/metalink.xml', historical, historical_size),
                                  (key + '/repodata/repomd.xml', repomd, repomd_size)):
            if marker['files'].get(rel) != {'size': size, 'sha256': hashlib.sha256(content).hexdigest()
                                           } or len(content) != size:
                raise RuntimeError('staged AMD repomd or historical Metalink changed: ' + repo)
        library['verify_receipt_row'](row, live, alias, now)
        current_updates = allow_primary_updates and repo == 'updates' and row.get('source_kind') == 'primary'
        alternate = library['verify_repo_snapshot'](repo, not current_updates, live, historical, repomd, row)
        if current_updates:
            node = library['metalink_repomd'](live)
            approved = library['UPDATES_ALTERNATE']
            if (library['metalink_timestamp'](node) != approved['timestamp']
                    or library['metalink_hashes'](node) != {key: approved[key] for key in library['HASH_LENGTHS']}):
                raise RuntimeError('AMD fresh updates primary does not match the exact pinned snapshot')
        mirror = guard.AMD_DNF_MIRRORS.get(repo)
        if (row.get('repomd_sha256') != hashlib.sha256(repomd).hexdigest()
                or row.get('repomd_size') != repomd_size
                or row.get('mirror_base') != mirror or row.get('updates_alternate') != alternate
                or row.get('source_kind') != ('alternate' if alternate else 'primary')):
            raise RuntimeError('AMD official Metalink does not prove the pinned repomd: ' + repo)
        if mirror:
            ns = library['METALINK_NS']
            urls = library['one'](library['metalink_repomd'](live), ns + 'resources').findall(ns + 'url')
            if sum(url.get('protocol') == 'https'
                   and (url.text or '').strip() == mirror + 'repodata/repomd.xml' for url in urls) != 1:
                raise RuntimeError('AMD fixed HTTPS mirror absent from the fresh official Metalink: ' + repo)


def validate_amd_refresh_receipt(guard, report, metalink, metalink_raw, history, old_packages, cutoff, now):
    bound_names = ('result.json', 'receipt.json', 'cleanup.json', 'command-result.json',
                   'native-after.json', 'amd-offline-install-before.json')
    retry = {'out': str(guard.AMD_DNF_INSTALL_RETRY_FROM), 'status': 'FAIL', 'no_submission': True,
             'sha256': {name: guard.AMD_DNF_INSTALL_RETRY_FAILURE_HASHES[name] for name in bound_names}}
    expiry = report.get('valid_until_unix')
    repos = metalink['repos']
    needed = guard.AMD_DNF_INSTALL_NATIVE_TIMEOUT + guard.AMD_DNF_INSTALL_FINISH_RESERVE
    mib = guard.MIB
    if (report.get('schema') != 1 or report.get('status') != 'VERIFIED'
            or report.get('formal_stop') != 'NO_START' or report.get('cid') != guard.AMD_BOOTSTRAP_CID
            or report.get('latest') is not False or metalink.get('latest') is not False
            or report.get('environment_uuid') != guard.AMD_DNF_BINDING['environment_uuid']
            or type(report.get('generation')) is not int or report['generation'] != 1
            or report.get('prior_install_retry') != retry
            or report.get('prefetch_result_sha256') != history['prefetch_sha256']
            or report.get('historical_metalink_sha256') != history['metalink_sha256']
            or report.get('query_sha256') != history['query_sha256']
            or report.get('primary_manifest_sha256') != history['primary_sha256']
            or report.get('stage_marker_sha256') != history['stage_marker_sha256']
            or report.get('metalink_receipt_sha256') != hashlib.sha256(metalink_raw).hexdigest()
            or report.get('official') != repos or report.get('package_plan') != guard.AMD_DNF_EXACT_PLAN
            or report.get('packages') != old_packages or report.get('rpm_download_bytes') != 0
            or report.get('package_signatures') != 'pending-native-gpg-verification'
            or metalink.get('schema') != 1 or metalink.get('valid_until_unix') != expiry
            or type(expiry) is not int or not now + needed < expiry <= now + 1200
            or any(not cutoff < row['completed_unix'] <= now for row in repos.values())):
        raise RuntimeError('AMD refresh lacks current independent official authority for the same payload')
    budget, old = report['budget'], history['budget']
    body = sum(row['size_download'] for row in repos.values())
    headers = budget['metadata_refresh_response_header_bytes']
    download = 1_966_080
    write = download + 2 * mib
    retry_evidence = 2 * mib
    if (budget['previous_reserved_download_bytes'] != old['reserved_download_bytes']
            or budget['previous_reserved_write_bytes'] != old['reserved_write_bytes']
            or budget['metadata_refresh_reserved_download_bytes'] != download
            or budget['metadata_refresh_reserved_write_bytes'] != write
            or budget['metadata_refresh_rpm_download_bytes'] != 0
            or budget['prior_retry_evidence_reserved_write_bytes'] != retry_evidence
            or budget['metadata_refresh_payload_bytes'] != body
            or type(headers) is not int or not 0 < headers <= download - body
            or budget['reserved_download_bytes'] != old['reserved_download_bytes'] + download
            or budget['reserved_write_bytes'] != old['reserved_write_bytes'] + write + retry_evidence
            or budget['future_native_payload_and_install_estimate']
                != old['future_native_payload_and_install_estimate'] + write + retry_evidence
            or budget['measured_download_with_response_headers']
                != old['measured_download_with_response_headers'] + body + headers
            or budget['prior_write_bytes'] != old['prior_write_bytes']
            or budget['reserved_download_bytes'] > 200 * mib or budget['reserved_write_bytes'] > 1024 * mib):
        raise RuntimeError('AMD refresh receipts do not account for the new official metadata traffic')
    return expiry


def amd_install_submission_time(guard, attempt):
    ready = guard.bound_read(attempt.out / 'ready.json')
    before = guard.bound_read(attempt.out / 'amd-offline-install-before.json')
    needed = guard.AMD_DNF_INSTALL_NATIVE_TIMEOUT + guard.AMD_DNF_INSTALL_FINISH_RESERVE
    if (ready['phase_deadline'] - time.monotonic() < needed
            or before['valid_until_unix'] - time.time() < needed):
        raise RuntimeError('insufficient remaining AMD phase or snapshot time for formal installation')
    attempt.check_acl_watch(needed + guard.ACL_QUEUE_RESERVE)


def amd_install_marker(guard, profile):
    return {
        guard.AMD_DNF_INSTALL_PROFILE: guard.AMD_DNF_INSTALL_MARKER,
        guard.AMD_DNF_INSTALL_RETRY_PROFILE: guard.AMD_DNF_INSTALL_RETRY_MARKER,
        guard.AMD_DNF_INSTALL_REFRESH_PROFILE: guard.AMD_DNF_INSTALL_REFRESH_MARKER,
    }[profile]


def amd_install_controller(guard, profile):
    return {
        guard.AMD_DNF_INSTALL_PROFILE: (guard.AMD_DNF_INSTALL_COMMAND, guard.AMD_DNF_INSTALL_CONTROLLER_SHA256),
        guard.AMD_DNF_INSTALL_RETRY_PROFILE: (guard.AMD_DNF_INSTALL_RETRY_COMMAND, guard.AMD_DNF_INSTALL_RETRY_CONTROLLER_SHA256),
        guard.AMD_DNF_INSTALL_REFRESH_PROFILE: (guard.AMD_DNF_INSTALL_REFRESH_COMMAND, guard.AMD_DNF_INSTALL_REFRESH_CONTROLLER_SHA256),
    }[profile]


def validate_amd_dnf_option_failure(guard, transaction):
    steps = transaction['native']
    expected_error = ('setopt: "package_gpgcheck=1": Option "package_gpgcheck" not found. '
                      'Add "--help" for more information about the arguments.')
    if (transaction['id'] != guard.AMD_DNF_INSTALL_TRANSACTION or transaction['operation'] != 'install'
            or transaction['phase'] != 'failed' or transaction['failure_phase'] != 'native-command'
            or transaction['inventory_status'] != 'verified' or transaction['recovery_required'] is not False
            or len(steps) != 1 or steps[0]['state'] != 'finished' or steps[0]['exit_code'] != 2
            or steps[0]['stdout_tail'] != '' or steps[0]['stderr_tail'].splitlines()[-1:] != [expected_error]):
        raise RuntimeError('AMD retry is scoped to the exact unsupported DNF gpgcheck option')
