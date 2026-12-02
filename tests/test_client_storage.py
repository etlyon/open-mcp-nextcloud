import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import open_connectors.store as store_module
from open_connectors.store import Store, StoreError


class ClientStorage(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.box.name) / "connector.sqlite")

    def tearDown(self):
        self.store.close()
        self.box.cleanup()

    def client_ids(self):
        return {row[0] for row in self.store._db.execute("SELECT client_id FROM clients")}

    def test_only_client_fields_used_later_are_stored(self):
        self.store.save_client("dcr-one", "dcr", {
            "redirect_uris": ["https://assistant.example/callback"],
            "client_name": "Helper",
            "application_type": "web",
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "unused": "x" * 100_000,
        })
        self.assertEqual(self.store.get_client("dcr-one")[1], {
            "redirect_uris": ["https://assistant.example/callback"],
            "client_name": "Helper",
            "application_type": "web",
            "token_endpoint_auth_method": "none",
        })

        self.store.save_client("https://assistant.example/client.json", "cimd", {
            "client_id": "https://assistant.example/client.json",
            "redirect_uris": ["https://assistant.example/callback"],
            "client_name": "Helper",
            "token_endpoint_auth_method": "none",
            "token_endpoint_auth_methods_supported": ["none"],
            "_fetched": 10.0,
            "unused": "y" * 100_000,
        })
        self.assertEqual(self.store.get_client("https://assistant.example/client.json")[1], {
            "redirect_uris": ["https://assistant.example/callback"],
            "client_name": "Helper",
            "token_endpoint_auth_method": "none",
            "token_endpoint_auth_methods_supported": ["none"],
            "_fetched": 10.0,
        })

    def test_each_client_record_and_the_table_are_bounded(self):
        with self.assertRaises(StoreError):
            self.store.save_client("too-large", "dcr", {
                "redirect_uris": ["https://assistant.example/callback"],
                "client_name": "x" * 30_000,
                "application_type": "web",
                "token_endpoint_auth_method": "none",
            })
        self.assertNotIn("too-large", self.client_ids())

        with patch.object(store_module, "MAX_STORED_CLIENTS", 2, create=True):
            for name in ("one", "two"):
                self.store.save_client(name, "dcr", {"client_name": name})
            with self.assertRaises(StoreError):
                self.store.save_client("three", "dcr", {"client_name": "three"})
            self.store.save_client("one", "dcr", {"client_name": "changed"})
        self.assertEqual(self.store.get_client("one")[1]["client_name"], "changed")

    def test_sweep_keeps_only_recent_or_referenced_clients(self):
        for client_id in ("orphan", "flow", "code", "connection", "fresh"):
            self.store.save_client(client_id, "dcr", {"client_name": client_id})

        flow_id = self.store.new_flow({"client_id": "flow"})
        self.store.connect(app="app", server="https://server.example", remote_user="user",
                           client_id="code", resource="https://connector.example/mcp", display={}, secret={},
                           redirect_uri="https://assistant.example/callback", code_challenge="c" * 43, scope="read")
        self.store.connect(app="app", server="https://server.example", remote_user="user",
                           client_id="connection", resource="https://connector.example/mcp", display={}, secret={},
                           redirect_uri="https://assistant.example/callback", code_challenge="c" * 43, scope="read")
        with self.store._tx() as db:
            db.execute("DELETE FROM connections WHERE client_id='code'")
            db.execute("DELETE FROM codes WHERE client_id='connection'")
            db.execute("UPDATE clients SET created=0 WHERE client_id != 'fresh'")

        self.assertEqual(self.store.sweep(), 1)
        self.assertEqual(self.client_ids(), {"flow", "code", "connection", "fresh"})

        self.store.end_flow(flow_id)
        with self.store._tx() as db:
            db.execute("DELETE FROM codes WHERE client_id='code'")
            db.execute("DELETE FROM connections WHERE client_id='connection'")
        self.assertEqual(self.store.sweep(), 3)
        self.assertEqual(self.client_ids(), {"fresh"})


if __name__ == "__main__":
    unittest.main()
