"""The local health answer proves both persisted databases can read and write."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from open_connectors import journal
from open_connectors.config import Settings
from open_connectors.server import APP, Application
from open_connectors.store import StoreError


class App:
    NAME = APP


async def tools(scope, receive, send):
    return None


class PersistedHealthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.box = tempfile.TemporaryDirectory()
        self.root = Path(self.box.name)
        self.saved_journal = os.environ.get(journal.JOURNAL_ENV)
        self.journal_path = self.root / "journal.sqlite"
        os.environ[journal.JOURNAL_ENV] = str(self.journal_path)
        settings = Settings(
            public_url="https://connector.example.org",
            state_dir=self.root,
            source_url="https://example.org/source",
            app=APP,
        )
        self.application = Application(settings, adapter=App(), tools_app=tools)

    async def asyncTearDown(self):
        self.application.store.close()
        if self.saved_journal is None:
            os.environ.pop(journal.JOURNAL_ENV, None)
        else:
            os.environ[journal.JOURNAL_ENV] = self.saved_journal
        self.box.cleanup()

    async def test_health_reads_and_writes_both_versioned_databases(self):
        response = await self.application.healthz(None)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.application.store._db.execute("PRAGMA user_version").fetchone()[0], 1)
        with sqlite3.connect(self.journal_path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)

    async def test_health_refuses_when_the_connection_store_cannot_write(self):
        self.application.store._db.execute("PRAGMA query_only=ON")
        response = await self.application.healthz(None)
        self.assertEqual(response.status_code, 503)

    async def test_health_refuses_when_the_keyed_call_journal_is_unavailable(self):
        os.environ[journal.JOURNAL_ENV] = str(self.root / "missing" / "journal.sqlite")
        response = await self.application.healthz(None)
        self.assertEqual(response.status_code, 503)

    async def test_application_refuses_an_unexpected_schema_version(self):
        for database, error in (("connector.sqlite", StoreError), ("journal.sqlite", journal.JournalUnavailable)):
            with self.subTest(database=database), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                with sqlite3.connect(root / database) as db:
                    db.execute("PRAGMA user_version=2")
                saved = os.environ.get(journal.JOURNAL_ENV)
                os.environ[journal.JOURNAL_ENV] = str(root / "journal.sqlite")
                settings = Settings(
                    public_url="https://connector.example.org",
                    state_dir=root,
                    source_url="https://example.org/source",
                    app=APP,
                )
                try:
                    with self.assertRaises(error):
                        application = Application(settings, adapter=App(), tools_app=tools)
                        application.store.close()
                finally:
                    if saved is None:
                        os.environ.pop(journal.JOURNAL_ENV, None)
                    else:
                        os.environ[journal.JOURNAL_ENV] = saved


if __name__ == "__main__":
    unittest.main()
