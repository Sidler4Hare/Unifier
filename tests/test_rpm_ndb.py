"""Leap NDB v0 readers use only private database fixtures and faked storage."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import select
import struct
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch
import zlib

from unifier import rpm_ndb
from unifier.errors import UnifierError
from unifier.inventory_backends import backend_for
from unifier.inventory_probe import probe
from unifier.package_inventory import InventoryUnsupported
from unifier.rpm_inventory import rpm_decoder

try:
    import rpm
except ImportError:
    rpm = None


TARGET = 'opensuse-leap161'
PAGE = 4096
TAGS = (1000, 1117, 1016, 1049, 1047, 1054, 1090, 1066, 1118, 1128,
        261, 269, 5069, 5079, 5046, 5049, 5052, 5055)


def create_database(root):
    db = root / 'usr/lib/sysimage/rpm'
    db.mkdir(parents=True)
    (db / '.rpm.lock').touch()
    primary = bytearray(32) + bytearray(b'Slot' + bytes(12)) * 254
    struct.pack_into('<4s4I', primary, 0, b'RpmP', 0, 5, 1, 3)
    for number, arch in enumerate(('x86_64', 'i686'), 1):
        header = rpm.hdr()
        for key, value in dict(name='a', version='1.0', release='1', arch=arch).items():
            header[key] = value
        payload = header.unload()
        blob = struct.pack('<4s3I', b'BlbS', number, number, len(payload)) + payload
        blob += bytes(-(len(blob) + 12) % 16)
        blob += struct.pack('<II4s', zlib.adler32(blob), len(payload), b'BlbE')
        struct.pack_into('<4sIII', primary, 16 * (1 + number), b'Slot', number,
                         len(primary) // 16, len(blob) // 16)
        primary.extend(blob)
    (db / 'Packages.db').write_bytes(primary)

    index = bytearray(32) + bytearray(b'Slo\0' + bytes(12)) * 254
    struct.pack_into('<4s5I', index, 0, b'RpmX', 0, 19, 1, PAGE, 5)
    for ordinal, tag in enumerate(TAGS):
        start = len(index) // PAGE
        table = bytearray(PAGE)
        count = 8
        used = 2 if tag == 1000 else 0
        struct.pack_into('<4s9I', table, 0, b'RpmI', 0, 3, count, used, 0,
                         0, 3 if used else 1, 0, 0)
        if tag == 1000:
            # Two architectures share a Name key, with two distinct primary IDs.
            table[64 + 12 * count + 1:64 + 12 * count + 3] = b'\x01a'
            first = 5  # NDB hash of ASCII 'a' = 0x8bca2515.
            for slot, number in ((first, 1), ((first + 7) % count, 2)):
                struct.pack_into('<II', table, 64 + slot * 8, 1, number)
        struct.pack_into('<4sIII', index, 32 + 16 * ordinal, b'Slo\0', tag, start, 1)
        index.extend(table)
    (db / 'Index.db').write_bytes(index)
    return db


def change(path, offset, data):
    with path.open('r+b') as stream:
        stream.seek(offset)
        stream.write(data)


@contextmanager
def held_lock(path, operation):
    # POSIX record locks are per-process; an independent holder is essential.
    script = """
import fcntl, sys
with open(sys.argv[1], 'r+b') as stream:
    getattr(fcntl, sys.argv[2])(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print('locked', flush=True)
    sys.stdin.buffer.read(1)
"""
    with subprocess.Popen([sys.executable, '-c', script, str(path), operation],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as holder:
        try:
            if not select.select([holder.stdout], [], [], 4)[0] or holder.stdout.readline() != b'locked\n':
                raise RuntimeError('private RPM lock holder did not become ready')
            yield
        finally:
            holder.stdin.close()
            holder.wait(timeout=4)


@unittest.skipIf(rpm is None, 'native host Python rpm decoder unavailable')
class RpmNdb(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = create_database(self.root)
        self.root_fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.root_fd)

    def read(self, **options):
        return rpm_ndb.read_ndb_database(self.root_fd, **options)

    def test_inventory_identity_counts_and_source_files(self):
        def hashes():
            return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.db.iterdir()}
        before = hashes()
        text, evidence = self.read()
        self.assertEqual(text, 'a\t1.0-1.i686\na\t1.0-1.x86_64\n')
        self.assertEqual(evidence['generation'], 5)  # XDB's own generation is 19.
        self.assertEqual(evidence['package_count'], 2)
        self.assertEqual(evidence['secondary_indexes'], 18)
        self.assertTrue(evidence['name_index_verified'])
        self.assertEqual(hashes(), before)

    def test_both_native_writer_locks_refuse_and_release(self):
        for name, operation, reason in (('.rpm.lock', 'lockf', 'native database lock'),
                                        ('Packages.db', 'flock', 'Packages.db lock')):
            with self.subTest(name=name):
                with held_lock(self.db / name, operation), self.assertRaisesRegex(UnifierError, reason):
                    self.read()
                self.assertEqual(self.read()[1]['package_count'], 2)

    def test_generation_mismatch_does_not_repair_source(self):
        path = self.db / 'Index.db'
        change(path, 20, struct.pack('<I', 4))
        with self.assertRaisesRegex(UnifierError, 'index generation mismatch'):
            self.read()
        self.assertEqual(struct.unpack_from('<I', path.read_bytes(), 20)[0], 4)

    def test_primary_and_index_corruption_rejected(self):
        cases = (
            ('Packages.db', PAGE + 16, b'bbbb', 'checksum'),
            ('Packages.db', 32 + 4, struct.pack('<I', 2), 'duplicate'),
            ('Packages.db', 48 + 8, struct.pack('<I', PAGE // 16), 'overlapping'),
            ('Index.db', 32 + 3, b'\x01', 'rebuild'),
            ('Index.db', 48, b'Slo\0' + bytes(12), 'missing'),
            ('Index.db', PAGE + 28, struct.pack('<I', 2**32 - 1), 'bounds'),
            ('Index.db', PAGE + 64 + 8 * 12 + 2, b'b', 'index key'),
        )
        for name, offset, replacement, reason in cases:
            with self.subTest(name=name, reason=reason):
                path = self.db / name
                original = path.read_bytes()
                change(path, offset, replacement)
                with self.assertRaisesRegex(UnifierError, reason):
                    self.read()
                path.write_bytes(original)

    def test_wrong_reference_and_unreachable_name_rejected(self):
        path = self.db / 'Index.db'
        start = PAGE + 64
        first = 5
        original = path.read_bytes()
        change(path, start + first * 8 + 4, struct.pack('<I', 3))
        with self.assertRaisesRegex(UnifierError, 'package identity'):
            self.read()
        path.write_bytes(original)
        change(path, start + first * 8, bytes(8))
        change(path, start + ((first + 1) % 8) * 8, struct.pack('<II', 1, 1))
        with self.assertRaisesRegex(UnifierError, 'unreachable'):
            self.read()

    def test_missing_files_symlinks_and_mixed_layout(self):
        spare = self.db / 'rpmdb.sqlite'
        spare.touch()
        with self.assertRaisesRegex(InventoryUnsupported, 'unexpected file'):
            self.read()
        spare.unlink()
        path = self.db / 'Index.db'
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.read()
        path.symlink_to(self.db / 'Packages.db')
        with self.assertRaises(OSError):
            self.read()
        (self.db / '.rpm.lock').unlink()
        with self.assertRaisesRegex(UnifierError, 'lock'):
            self.read()
        self.assertFalse((self.db / '.rpm.lock').exists())

    def test_file_replaced_during_decode_is_rejected(self):
        native = rpm_decoder()
        def replace(blob):
            path = self.db / 'Index.db'
            other = self.root / 'replacement'
            other.write_bytes(path.read_bytes())
            other.replace(path)
            return native(blob)
        with patch.object(rpm_ndb, 'rpm_decoder', return_value=replace):
            with self.assertRaisesRegex(UnifierError, 'changed during observation'):
                self.read()

    def test_uncommitted_primary_blob_between_slots_or_after_last_slot(self):
        path = self.db / 'Packages.db'
        original = path.read_bytes()
        second = struct.unpack_from('<I', original, 48 + 8)[0]
        for at in (second * 16, len(original)):
            with self.subTest(offset=at):
                sample = bytearray(original)
                sample[at:at] = bytes(16)
                if at < len(original):
                    struct.pack_into('<I', sample, 48 + 8, second + 1)
                path.write_bytes(sample)
                self.assertEqual(self.read()[1]['package_count'], 2)
                change(path, at, b'BlbS')
                with self.assertRaisesRegex(UnifierError, 'unreferenced data'):
                    self.read()

    def test_streamed_desktop_database_keeps_a_combined_limit(self):
        inventory, _ = self.read()
        index_size = (self.db / 'Index.db').stat().st_size
        primary = self.db / 'Packages.db'
        # Sparse, zero-filled free space after the final live package slot.
        for total in (42_724_160, 64 * 1024**2):
            with self.subTest(total=total):
                os.truncate(primary, total - index_size)
                current, evidence = self.read()
                self.assertEqual(current, inventory)
                self.assertEqual(evidence['database_bytes'], total)
        os.truncate(primary, 64 * 1024**2 - index_size + 16)
        with self.assertRaisesRegex(UnifierError, 'combined byte budget'):
            self.read()

    def test_aggregate_size_header_count_output_and_deadline(self):
        total = sum(p.stat().st_size for p in self.db.iterdir())
        for limit, value in (('MAX_DATABASE_BYTES', total - 1), ('MAX_HEADER_BYTES', 8),
                             ('MAX_PACKAGES', 1), ('MAX_INVENTORY_BYTES', 4)):
            with self.subTest(limit=limit), patch.object(rpm_ndb, limit, value):
                with self.assertRaisesRegex(UnifierError, 'budget'):
                    self.read()
        with self.assertRaisesRegex(UnifierError, 'deadline'):
            self.read(seconds=0)

    def test_storage_helper_uses_registered_leap_backend(self):
        fixture = Path(__file__).resolve().parents[1] / 'fixtures/opensuse-leap161/target-candidate.toml'
        spec = tomllib.loads(fixture.read_text())['targets'][TARGET]
        record = {'id': 'peer', 'target': TARGET, 'system': spec,
                  'generation': 1, 'environment_uuid': 'd4cc9d8f-5baa-4fd1-93c6-8a69361a36fd',
                  'runtime': {'project': str(self.root), 'container_id': 'a' * 64}}
        self.assertEqual(backend_for(record)[0], "rpm-ndb")
        calls = []
        def storage(argv, **kwargs):
            operation = argv[1]
            calls.append(operation)
            self.assertEqual(argv[-1], 'a' * 64)
            if operation == 'inspect':
                data = {'Id': argv[-1], 'Config': {'Labels': {'multilinux.project': str(self.root),
                        'multilinux.env': 'peer', 'multilinux.role': 'environment'}},
                        'State': {'Running': False, 'Status': 'exited'}, 'Mounts': []}
                output = json.dumps([data])
            elif operation == 'mount':
                output = str(self.root)
            else:
                self.assertEqual(operation, 'umount')
                output = ''
            return subprocess.CompletedProcess(argv, 0, output, '')
        result = probe(record, self.root / 'journal', 'private-test', run=storage)
        self.assertEqual(result.status, 'supported', result.reason)
        self.assertEqual(result.database, 'rpm-ndb')
        self.assertEqual(result.inventory, self.read()[0])
        self.assertEqual(calls, ['inspect', 'mount', 'inspect', 'inspect', 'umount'])
