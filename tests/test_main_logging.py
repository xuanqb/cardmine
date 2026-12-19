import io
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine.main import _configure_logging  # noqa: E402


class MainLoggingTestCase(unittest.TestCase):
    def setUp(self):
        self.root_logger = logging.getLogger()
        self.app_logger = logging.getLogger("cardmine")
        self._saved_root_handlers = list(self.root_logger.handlers)
        self._saved_app_handlers = list(self.app_logger.handlers)
        self._saved_app_level = self.app_logger.level
        self._saved_app_propagate = self.app_logger.propagate
        self.addCleanup(self._restore)

    def _restore(self):
        for handler in list(self.app_logger.handlers):
            self.app_logger.removeHandler(handler)
            if handler not in self._saved_app_handlers:
                handler.close()
        for handler in self._saved_app_handlers:
            self.app_logger.addHandler(handler)
        self.app_logger.setLevel(self._saved_app_level)
        self.app_logger.propagate = self._saved_app_propagate
        self.root_logger.handlers[:] = self._saved_root_handlers

    def test_configure_logging_enables_info_and_is_idempotent(self):
        self.root_logger.handlers[:] = []
        self.app_logger.handlers[:] = []
        self.app_logger.setLevel(logging.NOTSET)

        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr):
            _configure_logging()
            _configure_logging()
            logging.getLogger("cardmine.anki.backup").info("reflink ok")

        self.assertEqual(self.app_logger.level, logging.INFO)
        self.assertEqual(len(self.app_logger.handlers), 1)
        self.assertTrue(self.app_logger.propagate)
        output = stderr.getvalue()
        self.assertIn("INFO cardmine.anki.backup: reflink ok", output)

    def test_configure_logging_respects_existing_root_handler_and_level(self):
        self.app_logger.handlers[:] = []
        self.app_logger.setLevel(logging.DEBUG)
        root_handler = logging.NullHandler()
        self.root_logger.handlers[:] = [root_handler]

        _configure_logging()

        self.assertEqual(self.app_logger.level, logging.DEBUG)
        self.assertEqual(self.app_logger.handlers, [])
