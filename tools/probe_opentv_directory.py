"""Run the V080B firmware's directory accessors on a local recovered object."""
import argparse
import json
from pathlib import Path

from pace_probe_research import ResearchProbe


def inspect(flash, ram, data):
    # Scratch addresses belong to the isolated probe's 16 MiB RAM copy.
    base = 0x80e00000
    return_pc = 0x80ffff00
    if len(ram) != 16 * 1024 * 1024 or not 28 <= len(data) <= 0xf0000:
        raise ValueError("expected a 16 MiB RAM snapshot and a directory that fits in scratch RAM")
    probe = ResearchProbe(flash)
    probe.ram[:] = ram
    probe.ram[0xe00000:0xe00000 + len(data)] = data

    def call(pc):
        probe.pc = pc
        probe.mode16 = True
        probe.r = [0] * 32
        probe.r[4], probe.r[29], probe.r[31] = base, 0x80eff000, return_pc
        for _ in range(100):
            if probe.pc == return_pc:
                return probe.r[2]
            if probe.mode16:
                probe.step16()
            else:
                probe.step32()
        raise ValueError(f"firmware accessor at {pc:#x} did not return")

    def string(pointer):
        offset = pointer - base
        if not 0 <= offset < len(data):
            raise ValueError("firmware returned a pointer outside the directory")
        end = data.index(0, offset)
        return data[offset:end].decode("ascii")

    return dict(provider=string(call(0x8008db88) + 20), application=string(call(0x8008db94)),
                count=call(0x8008dc2c))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("flash", type=Path)
    parser.add_argument("ram_snapshot", type=Path)
    parser.add_argument("directory", type=Path, nargs="+")
    args = parser.parse_args()
    flash = args.flash.read_bytes()
    ram = args.ram_snapshot.read_bytes()
    for path in args.directory:
        print(json.dumps(dict(file=str(path), **inspect(flash, ram, path.read_bytes()))))
