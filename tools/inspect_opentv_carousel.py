"""Recover clear OpenTV objects from explicitly selected 188-byte TS streams.

Example for the TSDuck Sky UK 12.110 GHz capture:
  python tools/inspect_opentv_carousel.py sky_282E_12110.ts 0x887:0x90 0x901:0xc0 0x90f:0x90 --output recovered
"""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import struct

from pace_transport import PACKET_SIZE, SectionAssembler, validate_section


def directory(data):
    """Read the self-relative names and module records in a captured directory."""
    if len(data) < 28:
        raise ValueError("short directory")
    provider_record, app_offset = struct.unpack_from(">HH", data)
    count = int.from_bytes(data[24:28], "big")
    strings_start = 28 + 16 * count
    if strings_start > len(data):
        raise ValueError("module table extends past directory")

    def name(offset):
        if not strings_start <= offset < len(data):
            raise ValueError("name outside directory string area")
        end = data.find(b"\0", offset)
        if end < 0:
            raise ValueError("unterminated directory name")
        return data[offset:end].decode("ascii")

    entries = []
    for index in range(count):
        offset, module, stored, expanded, flags = struct.unpack_from(">HHIII", data, 28 + index * 16)
        entries.append(dict(module=module, name=name(offset), stored=stored, expanded=expanded, flags=flags))
    return dict(application=name(app_offset), provider=name(provider_record + 20), entries=entries)


def recover(path, streams, output=None):
    assembler = SectionAssembler()
    fragments = defaultdict(dict)
    conflicts = set()
    rejected = 0
    with path.open("rb") as source:
        while chunk := source.read(PACKET_SIZE * 4096):
            if len(chunk) % PACKET_SIZE:
                raise ValueError("partial transport packet at end of input")
            selected = bytearray()
            for pos in range(0, len(chunk), PACKET_SIZE):
                if chunk[pos] != 0x47:
                    raise ValueError("input must contain aligned 188-byte transport packets")
                pid = ((chunk[pos + 1] & 31) << 8) | chunk[pos + 2]
                if pid in streams:
                    selected.extend(chunk[pos:pos + PACKET_SIZE])
            for pid, section in assembler.feed(selected):
                if section[0] not in streams[pid]:
                    continue
                try:
                    validate_section(section)
                    if len(section) < 29 or not section[1] & 0x80:
                        raise ValueError("missing long-section header or fragment")
                    module, version = struct.unpack_from(">HB", section, 3)
                    if module == 0xffff or not version & 1:
                        continue
                    owner, instance, offset, length = struct.unpack_from(">IIII", section, 8)
                    piece = section[24:-4]
                    if offset + len(piece) > length:
                        raise ValueError("fragment exceeds declared object size")
                except ValueError:
                    rejected += 1
                    continue
                key = (pid, section[0], owner, instance, module, (version >> 1) & 31)
                pieces = fragments[key]
                if offset in pieces and pieces[offset] != (length, piece):
                    conflicts.add(key)
                pieces[offset] = (length, piece)
    objects = []
    for key, pieces in sorted(fragments.items()):
        pid, table, owner, instance, module, version = key
        item = dict(pid=pid, table=table, owner=owner, instance=instance, module=module, version=version)
        objects.append(item)
        cursor = 0
        gap = False
        lengths = set()
        for offset, (length, piece) in sorted(pieces.items()):
            lengths.add(length)
            if offset < cursor:
                conflicts.add(key)
            gap |= offset > cursor
            cursor = offset + len(piece)
        if len(lengths) != 1 or key in conflicts:
            item["status"] = "conflicting fragments"
            continue
        item["size"] = lengths.pop()
        if gap or cursor != item["size"]:
            item["status"] = "incomplete"
            continue
        data = b"".join(pieces[offset][1] for offset in sorted(pieces))
        item.update(status="complete", sha256=hashlib.sha256(data).hexdigest())
        if module == 0:
            try:
                item["directory"] = directory(data)
            except ValueError as error:
                item["directory_error"] = str(error)
        if output is not None:
            output.mkdir(parents=True, exist_ok=True)
            name = f"{pid:04x}-{table:02x}-{owner:08x}-{instance:08x}-{module:04x}-v{version}-{item['sha256']}.bin"
            (output / name).write_bytes(data)
            item["file"] = name
    return dict(objects=objects, rejected_sections=rejected, packet_errors=assembler.errors)


def stream_pair(value):
    try:
        pid, table = (int(field, 0) for field in value.split(":"))
        if 0 <= pid < 0x1fff and 0 <= table <= 0xff:
            return pid, table
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("expected PID:table_id, e.g. 0x887:0x90")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("streams", nargs="+", type=stream_pair, metavar="PID:TID")
    parser.add_argument("--output", type=Path, help="write complete objects using content-based names")
    args = parser.parse_args()
    streams = defaultdict(set)
    for pid, table in args.streams:
        streams[pid].add(table)
    print(json.dumps(recover(args.capture, streams, args.output), indent=2))
