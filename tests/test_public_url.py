"""The connector's own address is stored the way a client sends it. No network."""
import tempfile
import unittest
from pathlib import Path

from open_connectors.config import load
from open_connectors.oauth.server import AuthServer
from open_connectors.store import Store


class PublicUrl(unittest.TestCase):
    def loaded(self, public_url: str):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        path = Path(box.name) / "connector.toml"
        path.write_text(
            f'public_url = "{public_url}"\nstate_dir = "{box.name}"\n'
            'source_url = "https://example.org/source"\n',
            encoding="utf-8",
        )
        settings = load(path)
        auth = AuthServer(settings, Store(Path(box.name) / "x.sqlite"), type("App", (), {"NAME": "nextcloud"})())
        return settings, auth

    def test_capitals_and_the_default_port_still_match_the_canonical_address(self):
        """Capitals or :443 in the public address are the same address a client sends."""
        settings, auth = self.loaded("https://Example.COM:443")
        self.assertEqual(settings.public_url, "https://example.com")
        self.assertEqual(settings.issuer, "https://example.com")
        self.assertEqual(auth.parse_resource("https://example.com/mcp"), (True, None))

        settings, auth = self.loaded("https://Straße.Example:443")
        self.assertEqual(settings.public_url, "https://xn--strae-oqa.example")
        self.assertEqual(auth.parse_resource("https://xn--strae-oqa.example/mcp"), (True, None))

        settings, auth = self.loaded("https://Example.COM:8443")
        self.assertEqual(settings.public_url, "https://example.com:8443")
        self.assertEqual(auth.parse_resource("https://example.com:8443/mcp"), (True, None))


if __name__ == "__main__":
    unittest.main()
