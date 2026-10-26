"""Tests fuer CLI-Steuerung ohne GTK-Hauptschleife."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mdviewer.app import ApplicationController, EXIT_ERROR, EXIT_OK
from mdviewer.settings import Settings


class _FakeWindow:
    def __init__(self) -> None:
        self.render_callback = None
        self.export_callback = None
        self.export_target = None

    def open_path(self, _source, *, new_tab, on_rendered):
        self.render_callback = on_rendered
        return object()

    def export_html_to(self, target, tab, *, on_done):
        self.export_target = target
        self.export_callback = on_done


class ApplicationControllerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(Path(self.tmp.name) / "settings.json").load()
        self.timeout_callback = None
        self.removed_sources = []
        self.timeout_seconds = None
        glib = SimpleNamespace(
            timeout_add_seconds=self._timeout_add,
            source_remove=self.removed_sources.append,
        )
        self.application = SimpleNamespace(quit_calls=0, quit=self._quit)
        self.controller = ApplicationController(
            self.application,
            SimpleNamespace(GLib=glib),
            self.settings,
            export_target="/tmp/output.html",
        )
        self.window = _FakeWindow()
        self.controller.window = self.window

    def tearDown(self):
        self.tmp.cleanup()

    def _timeout_add(self, seconds, callback):
        self.timeout_seconds = seconds
        self.timeout_callback = callback
        return 42

    def _quit(self):
        self.application.quit_calls += 1

    def test_export_timeout_beendet_mit_fehlersignal(self):
        self.controller.request_export("/tmp/source.md")
        self.assertEqual(self.timeout_seconds, 20)
        self.assertIsNotNone(self.window.render_callback)

        self.timeout_callback()

        self.assertEqual(self.controller.exit_code, EXIT_ERROR)
        self.assertEqual(self.application.quit_calls, 1)
        self.assertEqual(self.removed_sources, [])

    def test_erfolgreicher_export_entfernt_timeout(self):
        self.controller.request_export("/tmp/source.md")
        self.window.render_callback(object())
        self.assertEqual(self.window.export_target, "/tmp/output.html")
        self.assertEqual(self.removed_sources, [42])

        self.window.export_callback(True)

        self.assertEqual(self.controller.exit_code, EXIT_OK)
        self.assertEqual(self.application.quit_calls, 1)

    def test_fehlgeschlagener_export_liefert_fehler_exitcode(self):
        self.controller.request_export("/tmp/source.md")
        self.window.render_callback(object())
        self.window.export_callback(False)

        self.assertEqual(self.controller.exit_code, EXIT_ERROR)
        self.assertEqual(self.application.quit_calls, 1)


if __name__ == "__main__":
    unittest.main()
