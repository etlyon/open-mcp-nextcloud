"""A static Pages tree lists a package. No network, no signing key."""
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path

from open_connectors.apt_tree import write_tree


def stand_in(directory: Path) -> Path:
    root = directory / "pkg"
    (root / "DEBIAN").mkdir(parents=True)
    (root / "DEBIAN" / "control").write_text(
        "Package: open-mcp-nextcloud\n"
        "Version: 0.0.0\n"
        "Architecture: all\n"
        "Maintainer: Test <test@example.org>\n"
        "Description: stand-in\n",
        encoding="utf-8",
    )
    deb = directory / "open-mcp-nextcloud_0.0.0_all.deb"
    subprocess.run(["dpkg-deb", "--build", str(root), str(deb)], check=True, capture_output=True)
    return deb


class AptTree(unittest.TestCase):
    def test_a_stand_in_package_is_listed_in_the_pages_tree(self):
        """The Pages tree names the package, its size and its digest, and does not sign it."""
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        deb = stand_in(Path(box.name))
        dest = Path(box.name) / "pages"
        write_tree(dest, [deb], origin="open-mcp-nextcloud", now="Thu, 01 Jan 2026 00:00:00 +0000")
        listed = dest / "pool" / "main" / deb.name
        packages = (dest / "dists" / "stable" / "main" / "binary-all" / "Packages").read_text(encoding="utf-8")
        release = (dest / "dists" / "stable" / "Release").read_text(encoding="utf-8")
        self.assertTrue(listed.is_file())
        self.assertIn("Package: open-mcp-nextcloud\n", packages)
        self.assertIn("Version: 0.0.0\n", packages)
        self.assertIn(f"Filename: pool/main/{deb.name}\n", packages)
        self.assertIn(f"Size: {listed.stat().st_size}\n", packages)
        self.assertIn(f"SHA256: {hashlib.sha256(listed.read_bytes()).hexdigest()}\n", packages)
        self.assertIn("Components: main\n", release)
        self.assertNotIn("BEGIN PGP", release)
        self.assertFalse((dest / "dists" / "stable" / "Release.gpg").exists())


if __name__ == "__main__":
    unittest.main()
