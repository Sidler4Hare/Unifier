"""Bounded inventory of Leap's stopped RPM NDB v0, using pinned read-only FDs.

RPM serializes transactions on .rpm.lock and protects both NDB files with
flock on Packages.db. The Name index must agree with the primary headers.
Other secondary indexes are checked for layout, not used for inventory.
"""
import fcntl
import os
import struct
import zlib

from unifier.errors import UnifierError
from unifier.package_inventory import (
    InventoryUnsupported, MAX_INVENTORY_BYTES, MAX_PACKAGES, normalize_inventory,
)
from unifier.rpm_inventory import MAX_HEADER_BYTES, RpmDatabaseFiles, rpm_decoder, rpm_inventory_row


NDB_PATHS = ('/usr/lib/sysimage/rpm',)
# A Leap GTK/PipeWire installation already needs ~41 MiB across both files.
# NDB reads individual blobs and pages. Keep the smaller shared limit for
# backends that copy their entire database before decoding it.
MAX_DATABASE_BYTES = 64 * 1024**2
PAGE = 4096  # Slot pages in Packages.db and the supported amd64 Index.db.
SLOT = struct.Struct('<4sIII')
NAME_TAG = 1000  # RPMTAG_NAME
UINT32_MAX = 0xffffffff
# RPM 4.20 dbiTags, also present in the pinned base image when an index is empty.
REQUIRED_INDEX_TAGS = frozenset((
    NAME_TAG, 1117, 1016, 1049, 1047, 1054, 1090, 1066, 1118, 1128, 261, 269,
    5069, 5079, 5046, 5049, 5052, 5055,
))


def _read(fd, size, offset):
    data = os.pread(fd, size, offset)
    if len(data) != size:
        raise UnifierError('truncated RPM NDB file')
    return data


def _slots(fd, size, pages, unit, marker, limit, check):
    """Map each occupied slot ID to a disjoint, in-file byte extent."""
    table_end = pages * PAGE
    if not pages or table_end > size or size % unit:
        raise UnifierError('invalid RPM NDB slot table bounds')
    extents = {}
    for offset in range(0, table_end, PAGE):
        check()
        page = _read(fd, PAGE, offset)
        for magic, number, start, length in SLOT.iter_unpack(page[32:] if offset == 0 else page):
            if magic != marker:
                raise UnifierError('invalid RPM NDB slot marker or unfinished index rebuild')
            if not start and not number and not length:
                continue
            begin, end = start * unit, (start + length) * unit
            if not number or number in extents or not table_end <= begin < end <= size:
                raise UnifierError('invalid or duplicate RPM NDB slot')
            if len(extents) >= limit:
                raise UnifierError('RPM NDB slot count exceeds budget')
            extents[number] = (begin, end)
    previous = table_end
    for begin, end in sorted(extents.values()):
        if begin < previous:
            raise UnifierError('overlapping RPM NDB slots')
        previous = end
    return extents


def _package_blob(fd, number, begin, end):
    size = end - begin
    # 16-byte prefix, 12-byte trailer and at most 15 bytes of alignment.
    if not 32 <= size <= MAX_HEADER_BYTES + 43:
        raise UnifierError('RPM NDB header exceeds byte budget or is corrupt')
    block = _read(fd, size, begin)
    magic, identity, _, length = SLOT.unpack_from(block)
    checksum, tail_length, tail_magic = struct.unpack_from('<II4s', block, size - 12)
    if (magic != b'BlbS' or identity != number or tail_magic != b'BlbE'
            or not 0 < length <= MAX_HEADER_BYTES or length != tail_length
            or (16 + length + 12 + 15) // 16 != size // 16):
        raise UnifierError('invalid RPM NDB package header or trailer')
    if zlib.adler32(memoryview(block)[:-12]) != checksum:
        raise UnifierError('RPM NDB package checksum mismatch')
    return block[16:16 + length]


def _check_free_space(fd, begin, end, check):
    # RPM writes a new blob before committing its slot and clears the old
    # blob afterwards. Nonzero unreferenced data can be an interrupted write.
    while begin < end:
        check()
        chunk = _read(fd, min(65536, end - begin), begin)
        if chunk.count(0) != len(chunk):
            raise UnifierError('unreferenced data in RPM NDB; native recovery required')
        begin += len(chunk)


def _packages(fd, size, check, decode):
    magic, version, generation, pages, next_id = struct.unpack('<4s4I', _read(fd, 20, 0))
    if (magic, version) != (b'RpmP', 0):
        raise InventoryUnsupported('unsupported RPM NDB Packages.db format')
    slots = _slots(fd, size, pages, 16, b'Slot', MAX_PACKAGES, check)
    rows = {}
    output_bytes = 0
    previous = pages * PAGE
    for number, (begin, end) in sorted(slots.items(), key=lambda item: item[1]):
        check()
        if number >= next_id:
            raise UnifierError('RPM NDB package ID exceeds allocation counter')
        _check_free_space(fd, previous, begin, check)
        row = rpm_inventory_row(_package_blob(fd, number, begin, end), decode)
        output_bytes += len(row) + 1  # RPM identity fields were checked as ASCII.
        if output_bytes > MAX_INVENTORY_BYTES:
            raise UnifierError('RPM inventory exceeds output budget')
        rows[number] = row
        previous = end
    _check_free_space(fd, previous, size, check)
    return generation, rows


def _name_hash(name):
    # NDB's 32-bit Murmur variant mixes the final short word the same way.
    multiplier = 0x5bd1e995
    value = len(name) * multiplier & UINT32_MAX
    for offset in range(0, len(name), 4):
        word = int.from_bytes(name[offset:offset + 4], 'little')
        value = (value + word) * multiplier & UINT32_MAX
        value ^= value >> 16
    value = value * multiplier & UINT32_MAX
    value = (value ^ (value >> 10)) * multiplier & UINT32_MAX
    return value ^ (value >> 17)


def _name_owner(data, fd, overflow_offset):
    # Name has one value per header (tag array index zero). NDB encodes
    # larger header numbers in a wider field or in a separate overflow slot.
    if data == 0x80000000:
        return struct.unpack('<I', _read(fd, 4, overflow_offset))[0]
    if data >> 24 == 0x40:
        return data & 0xffffff
    if data < 0x100000:
        return data
    raise UnifierError('invalid RPM NDB Name index reference')


def _reachable_slot(fd, start, count, hashed, target, check):
    position = hashed & (count - 1)
    step = 7
    # A probed slot must precede the first empty slot in the native search.
    while position != target:
        check()
        if step >= 7 + count * 2 or _read(fd, 4, start + position * 8) == bytes(4):
            raise UnifierError('unreachable RPM NDB Name index entry')
        position = (position + step) & (count - 1)
        step += 1


def _verify_names(fd, begin, fields, rows, check):
    count, used, deleted, mask, key_end = fields
    slots = begin + 64
    overflow = slots + count * 8
    keys = overflow + count * 4
    if used - deleted != len(rows):
        raise UnifierError('RPM NDB Name index count disagrees with Packages.db')
    seen = set()
    key_offsets = {}
    dummy = 0
    for base in range(0, count, 512):
        check()
        entries = _read(fd, 8 * min(512, count - base), slots + 8 * base)
        for slot, (key, data) in enumerate(struct.iter_unpack('<II', entries), base):
            if key == 0:
                continue
            if key == UINT32_MAX:
                if data != UINT32_MAX:
                    raise UnifierError('invalid deleted RPM NDB Name index entry')
                dummy += 1
                continue
            number = _name_owner(data, fd, overflow + 4 * slot)
            if number not in rows or number in seen:
                raise UnifierError('RPM NDB Name index disagrees with package identity')
            name = rows[number].partition('\t')[0].encode('ascii')
            hashed = _name_hash(name)
            offset = key & ~mask
            encoded = ((bytes([len(name)]) if len(name) < 255 else
                        b'\xff' + struct.pack('<H', len(name))) + name)
            if (not offset or offset + len(encoded) > key_end or (key ^ hashed) & mask
                    or _read(fd, len(encoded), keys + offset) != encoded
                    or key_offsets.setdefault(name, offset) != offset):
                raise UnifierError('RPM NDB Name index key disagrees with package header')
            _reachable_slot(fd, slots, count, hashed, slot, check)
            seen.add(number)
    if dummy != deleted or len(seen) != len(rows):
        raise UnifierError('incomplete RPM NDB Name index')


def _index_header(fd, begin, end):
    header = struct.unpack('<4s9I', _read(fd, 40, begin))
    magic, version, _, count, used, deleted, mask, key_end, excess, obsolete = header
    if (magic, version) != (b'RpmI', 0) or obsolete:
        raise InventoryUnsupported('unsupported or obsolete RPM NDB secondary index')
    offset_mask = UINT32_MAX ^ mask
    if (not count or count & (count - 1) or not deleted <= used < count
            or offset_mask & (offset_mask + 1) or key_end - 1 > offset_mask
            or not 0 < key_end <= end - begin - 64 - 12 * count or excess >= key_end):
        raise UnifierError('invalid RPM NDB secondary index bounds')
    return count, used, deleted, mask, key_end


def _verify_indexes(fd, size, generation, rows, check):
    header = struct.unpack('<4s5I', _read(fd, 24, 0))
    magic, version, _, pages, page_size, user_generation = header
    if (magic, version, page_size) != (b'RpmX', 0, PAGE):
        raise InventoryUnsupported('unsupported RPM NDB Index.db layout')
    if user_generation != generation:
        raise UnifierError('RPM NDB index generation mismatch; native recovery required')
    indices = _slots(fd, size, pages, PAGE, b'Slo\0', size // PAGE, check)
    if not REQUIRED_INDEX_TAGS.issubset(indices):
        raise UnifierError('missing RPM NDB secondary index')
    for tag, (begin, end) in indices.items():
        check()
        fields = _index_header(fd, begin, end)
        if tag == NAME_TAG:
            _verify_names(fd, begin, fields, rows, check)
    return len(indices)


def read_ndb_database(root_fd: int, *, seconds: float = 5.0) -> tuple[str, dict]:
    files = RpmDatabaseFiles(root_fd, seconds)
    try:
        db, path = files.locate_db_dir(NDB_PATHS)
        directory_stamp = files.fingerprint(os.fstat(db))
        files.lock_transaction(db)
        primary = files.open_at(db, 'Packages.db')
        try:
            fcntl.flock(primary, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            raise UnifierError('RPM NDB Packages.db lock busy or unavailable') from exc
        index = files.open_at(db, 'Index.db')
        with os.scandir(db) as entries:
            if any(entry.name not in {'.rpm.lock', 'Packages.db', 'Index.db'} for entry in entries):
                raise InventoryUnsupported('unexpected file in RPM NDB directory; check database layout or recovery')
        primary_size = os.fstat(primary).st_size
        index_size = os.fstat(index).st_size
        if primary_size + index_size > MAX_DATABASE_BYTES:
            raise UnifierError('RPM NDB databases exceed combined byte budget')
        generation, rows = _packages(primary, primary_size, files.check, rpm_decoder())
        index_count = _verify_indexes(index, index_size, generation, rows, files.check)
        inventory = normalize_inventory('\n'.join(rows.values()))
        if files.fingerprint(os.fstat(db)) != directory_stamp:
            raise UnifierError('RPM NDB directory changed during observation')
        files.verify_paths()
        return inventory, {
            'database': 'rpm-ndb', 'database_path': path, 'method': 'locked-stopped-database',
            'native_lock': 'rpm-posix-shared+ndb-flock-shared', 'generation': generation,
            'database_bytes': primary_size + index_size, 'package_count': len(rows),
            'secondary_indexes': index_count, 'name_index_verified': True,
            'scope': 'stopped instance; NDB v0 primary records and Name index; cooperative RPM writers',
        }
    finally:
        files.close()
