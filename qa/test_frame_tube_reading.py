"""Guards that keep one modelling pass from needing the user's correction rounds."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "desktop" / "ezdxf-1.4.4.zip"))
import ezdxf
from frame_tube_reading import reading, require_reading
from frame_units import drawing_unit_info


def band(gap, length=120., y=0.):
    """Two parallel walls joined by end caps, the way a round tube is drawn."""
    return [{"start": (0., y), "end": (length, y), "handle": "W1"},
            {"start": (length, y + gap), "end": (0., y + gap), "handle": "W2"},
            {"start": (length, y), "end": (length, y + gap), "handle": "C1"},
            {"start": (0., y + gap), "end": (0., y), "handle": "C2"}]


class TubeReading(unittest.TestCase):
    def test_constant_gap_band_reads_as_a_wall_pair(self):
        found = reading(band(16.))
        self.assertIsNotNone(found)
        self.assertAlmostEqual(found["gap_mm"], 16., places=3)
        self.assertEqual(found["walls"], ["W1", "W2"])

    def test_gap_is_matched_against_the_registered_sections(self):
        found = reading(band(16.), known=[("stay_width", 16.)])
        self.assertEqual(found["known"], ("stay_width", 16.))
        self.assertIsNone(reading(band(20.), known=[("stay_width", 16.)]))

    def test_unexplained_plate_reading_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "reads_as"):
            require_reading({}, band(16.), thickness_mm=4., known=[("stay_width", 16.)])

    def test_stated_reading_is_kept_for_the_record(self):
        found = require_reading({"reads_as": "round_tube"}, band(16.), thickness_mm=4.,
                                known=[("stay_width", 16.)])
        self.assertEqual(found["chosen"], "round_tube")

    def test_holes_excuse_a_plate_outline(self):
        self.assertIsNone(require_reading({}, band(16.), thickness_mm=4., holes=1,
                                          known=[("stay_width", 16.)]))

    def test_thick_part_is_not_a_wall_pair(self):
        self.assertIsNone(require_reading({}, band(16.), thickness_mm=16.,
                                          known=[("stay_width", 16.)]))


class AnnotationUnits(unittest.TestCase):
    def build(self, note, tolerance=True):
        document = ezdxf.new("R2010")
        document.units = 0
        sheet = document.modelspace()
        sheet.add_text(note, height=2.5)
        if tolerance:
            for text in (" 1000-3150 ±3.0", " 315-1000   ±2.0", " 6-30   ±0.5"):
                sheet.add_text(text, height=2.5)
        return document

    def test_value_unit_and_tolerance_table_agree(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "units.dxf"
            self.build("铰孔 %%C25.6*235mm").saveas(path)
            info = drawing_unit_info(path)
            self.assertEqual((info["status"], info["unit"]), ("resolved", "mm"))
            self.assertEqual(info["source"], "drawing_value_unit")

    def test_a_lone_unit_token_is_not_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "units.dxf"
            self.build("铰孔 %%C25.6*235mm", tolerance=False).saveas(path)
            self.assertEqual(drawing_unit_info(path)["status"], "unconfirmed")

    def test_annotation_reader_trusts_that_source_and_nothing_weaker(self):
        """The section reader has its own list of trusted unit sources; keep them in step."""
        from frame_infer_sections import _read_annotations
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "units.dxf"
            self.build("铰孔 %%C25.6*235mm").saveas(path)
            info = drawing_unit_info(path)
            dims, texts, raw = _read_annotations(path, unit_info=info)
            self.assertTrue(texts)
            with self.assertRaisesRegex(ValueError, "毫米单位"):
                _read_annotations(path, unit_info={**info, "source": "model_guess"})


if __name__ == "__main__":
    unittest.main()
