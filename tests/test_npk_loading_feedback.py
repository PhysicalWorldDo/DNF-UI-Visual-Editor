import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


class NpkLoadingFeedbackTests(unittest.TestCase):
    def test_load_npk_action_warns_when_pydnfex_is_unavailable(self):
        composer = importlib.import_module("dnf_ui_composer")
        previous_has_pydnfex = composer.HAS_PYDNFEX
        composer.HAS_PYDNFEX = False
        window = composer.UIComposerWindow.__new__(composer.UIComposerWindow)

        try:
            with (
                patch.object(composer.QMessageBox, "warning") as warning,
                patch.object(composer.QFileDialog, "getOpenFileNames") as picker,
            ):
                composer.UIComposerWindow.load_npk_action(window)

            picker.assert_not_called()
            warning.assert_called_once()
            self.assertIs(warning.call_args.args[0], window)
            self.assertIn("pydnfex", warning.call_args.args[2])
        finally:
            composer.HAS_PYDNFEX = previous_has_pydnfex


if __name__ == "__main__":
    unittest.main()
