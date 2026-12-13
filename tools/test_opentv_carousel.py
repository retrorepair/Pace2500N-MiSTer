"""Synthetic transport regression for the OpenTV preservation reader."""
import struct
import tempfile
import unittest
from pathlib import Path

from inspect_opentv_carousel import directory, recover
from pace_transport import Packetizer, crc32_mpeg


def fragment(offset, data, total=6, version=0):
    body = struct.pack(">HBBBIIII", 1, 0xc1 | (version << 1), 0, 0, 1, 2, offset, total) + data
    header = bytes([0x90]) + (0xb000 | (len(body) + 4)).to_bytes(2, "big")
    return header + body + crc32_mpeg(header + body).to_bytes(4, "big")


class CarouselTests(unittest.TestCase):
    def test_complete_incomplete_and_conflicting_objects(self):
        packets = Packetizer()
        payload = bytearray()
        for args in [(3, b"def"), (0, b"abc"), (0, b"abc"), (0, b"abc", 6, 1),
                     (0, b"abc", 6, 2), (0, b"ABC", 6, 2), (3, b"def", 6, 2)]:
            payload.extend(packets.section(60, fragment(*args)))
        damaged = bytearray(packets.section(60, fragment(0, b"abc", version=3)))
        damaged[30] ^= 1
        payload.extend(damaged)
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "carousel.ts"
            capture.write_bytes(payload)
            out = Path(tmp) / "objects"
            report = recover(capture, {60: {0x90}}, out)
            self.assertEqual([row["status"] for row in report["objects"]],
                             ["complete", "incomplete", "conflicting fragments"])
            self.assertEqual(report["rejected_sections"], 1)
            self.assertEqual([p.read_bytes() for p in out.iterdir()], [b"abcdef"])

    def test_directory(self):
        header = bytearray(44)
        struct.pack_into(">HH", header, 0, 50, 46)
        struct.pack_into(">I", header, 24, 1)
        struct.pack_into(">HHIII", header, 28, 44, 7, 20, 40, 0x10)
        data = header + b"M\0app\0" + bytes(20) + b"provider\0"
        result = directory(data)
        self.assertEqual((result["application"], result["provider"]), ("app", "provider"))
        self.assertEqual(result["entries"][0]["module"], 7)
        with self.assertRaises(ValueError):
            directory(data[:-1])


if __name__ == "__main__":
    unittest.main()
