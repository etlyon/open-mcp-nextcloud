"""One unsigned static APT tree for a connector's own Pages site.

The tree is the Debian archive layout: the package file, a Packages index, and
a Release file. Signing Release is a later step. This module does not publish.
"""

from __future__ import annotations

import gzip
import hashlib
import subprocess
from pathlib import Path


def write_tree(dest: Path, debs: list[Path], *, origin: str, now: str) -> None:
    """Write ``dest`` as an unsigned APT tree listing ``debs``."""
    by_arch: dict[str, list[str]] = {}
    for deb in debs:
        arch = _field(deb, "Architecture")
        target = dest / "pool" / "main" / deb.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(deb.read_bytes())
        by_arch.setdefault(arch, []).append(_stanza(deb, target))
    listed: list[tuple[str, bytes]] = []
    for arch, stanzas in by_arch.items():
        body = "".join(stanzas).encode()
        folder = dest / "dists" / "stable" / "main" / f"binary-{arch}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Packages").write_bytes(body)
        packed_path = folder / "Packages.gz"
        packed_path.write_bytes(gzip.compress(body))
        listed.append((f"main/binary-{arch}/Packages", body))
        listed.append((f"main/binary-{arch}/Packages.gz", packed_path.read_bytes()))
    (dest / "dists" / "stable" / "Release").write_text(_release(origin, now, by_arch, listed), encoding="utf-8")


def _field(deb: Path, name: str) -> str:
    out = subprocess.check_output(["dpkg-deb", "-f", str(deb), name], text=True)
    return out.splitlines()[0].strip()


def _stanza(deb: Path, target: Path) -> str:
    data = target.read_bytes()
    relative = target.relative_to(target.parents[2]).as_posix()
    lines = [
        f"Package: {_field(deb, 'Package')}",
        f"Version: {_field(deb, 'Version')}",
        f"Architecture: {_field(deb, 'Architecture')}",
        f"Maintainer: {_field(deb, 'Maintainer')}",
        f"Filename: {relative}",
        f"Size: {len(data)}",
        f"SHA256: {hashlib.sha256(data).hexdigest()}",
        f"MD5sum: {hashlib.md5(data).hexdigest()}",
        f"Description: {_field(deb, 'Description')}",
        "",
    ]
    return "\n".join(lines) + "\n"


def _release(origin: str, now: str, by_arch: dict[str, list[str]], listed: list[tuple[str, bytes]]) -> str:
    archs = " ".join(sorted(by_arch))
    head = (
        f"Origin: {origin}\n"
        f"Label: {origin}\n"
        "Suite: stable\n"
        "Codename: stable\n"
        f"Architectures: {archs}\n"
        "Components: main\n"
        f"Date: {now}\n"
        "SHA256:\n"
    )
    sums = "".join(f" {hashlib.sha256(body).hexdigest()} {len(body)} {name}\n" for name, body in listed)
    return head + sums
