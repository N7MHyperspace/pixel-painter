import json
import tempfile
import unittest
from pathlib import Path

from whiteboard.config import (
    AppConfig,
    WCAG_TEXT_CONTRAST_MINIMUM,
    WCAG_UI_CONTRAST_MINIMUM,
    contrast_ratio,
)


ROOT = Path(__file__).resolve().parents[1]


class UIContrastTests(unittest.TestCase):
    def test_default_palette_meets_wcag_aa_text_and_control_contrast(self):
        config = AppConfig.load(ROOT / "config.json")
        ui = config.ui

        self.assertGreaterEqual(
            contrast_ratio(ui["text"], ui["panel"]),
            WCAG_TEXT_CONTRAST_MINIMUM,
        )
        self.assertGreaterEqual(
            contrast_ratio(ui["text"], ui["button"]),
            WCAG_TEXT_CONTRAST_MINIMUM,
        )
        self.assertGreaterEqual(
            contrast_ratio(ui["border"], ui["panel"]),
            WCAG_UI_CONTRAST_MINIMUM,
        )
        self.assertGreaterEqual(
            contrast_ratio(ui["border"], ui["button"]),
            WCAG_UI_CONTRAST_MINIMUM,
        )
        self.assertGreaterEqual(
            contrast_ratio(
                (*ui["accent"][:3], 220), (250, 250, 250, 255)
            ),
            WCAG_UI_CONTRAST_MINIMUM,
        )
        self.assertGreaterEqual(
            contrast_ratio((*ui["accent"][:3], 230), (255, 255, 255, 255)),
            WCAG_UI_CONTRAST_MINIMUM,
        )

    def test_config_rejects_text_colors_below_wcag_aa(self):
        with (ROOT / "config.json").open("r", encoding="utf-8") as file:
            data = json.load(file)
        data["ui"]["text"] = [190, 190, 190, 255]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "low-contrast.json"
            path.write_text(json.dumps(data), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "WCAG 2.2 AA"):
                AppConfig.load(path)

    def test_config_rejects_low_contrast_control_boundaries_and_accents(self):
        with (ROOT / "config.json").open("r", encoding="utf-8") as file:
            data = json.load(file)
        data["ui"]["border"] = [200, 200, 200, 255]
        data["ui"]["accent"] = [200, 200, 200, 255]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "low-contrast-controls.json"
            path.write_text(json.dumps(data), encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "ui.border"):
                AppConfig.load(path)

            data["ui"]["border"] = [115, 115, 115, 255]
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ui.accent"):
                AppConfig.load(path)

    def test_contrast_ratio_uses_the_wcag_black_white_reference(self):
        self.assertAlmostEqual(
            contrast_ratio((0, 0, 0, 255), (255, 255, 255, 255)),
            21.0,
        )


if __name__ == "__main__":
    unittest.main()
