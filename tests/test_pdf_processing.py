import tempfile
import unittest
from pathlib import Path

import fitz

from app.main import merge_page_candidates, processing_images


class PdfProcessingTests(unittest.TestCase):
    def test_pdf_yields_one_jpeg_per_page_and_cleans_them_up(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "report.pdf"
            document = fitz.open()
            for page_number in range(3):
                page = document.new_page()
                page.insert_text((72, 72), f"page {page_number + 1}")
            document.save(source)
            document.close()

            with processing_images(source) as pages:
                rendered = list(pages)
                self.assertEqual([page for _, page in rendered], [1, 2, 3])
                self.assertEqual([path.name for path, _ in rendered], [
                    "report_page_0001.jpg",
                    "report_page_0002.jpg",
                    "report_page_0003.jpg",
                ])
                self.assertTrue(all(path.suffix == ".jpg" and path.stat().st_size > 0 for path, _ in rendered))
            self.assertTrue(all(not path.exists() for path, _ in rendered))

    def test_image_is_passed_through_as_one_page(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "photo.jpg"
            source.write_bytes(b"image")

            with processing_images(source) as pages:
                self.assertEqual(list(pages), [(source, 1)])

    def test_numbered_screenshot_series_yields_each_original_page(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "page-001.png"
            for page_number in range(1, 4):
                (Path(directory) / f"page-{page_number:03}.png").write_bytes(f"page {page_number}".encode())

            with processing_images(source) as pages:
                self.assertEqual(list(pages), [
                    (Path(directory) / "page-001.png", 1),
                    (Path(directory) / "page-002.png", 2),
                    (Path(directory) / "page-003.png", 3),
                ])

    def test_incomplete_screenshot_series_remains_independent_images(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "page-001.png"
            source.write_bytes(b"page 1")
            (Path(directory) / "page-003.png").write_bytes(b"page 3")

            with processing_images(source) as pages:
                self.assertEqual(list(pages), [(source, 1)])

    def test_page_candidate_with_higher_confidence_wins(self):
        merged = {}
        merge_page_candidates(merged, [{
            "field_id": "name",
            "normalized_value": "first",
            "confidence": 0.8,
        }], 1)
        merge_page_candidates(merged, [{
            "field_id": "name",
            "normalized_value": "second",
            "confidence": 0.95,
        }], 2)

        self.assertEqual(merged["name"]["normalized_value"], "second")
        self.assertEqual(merged["name"]["source_page"], 2)


if __name__ == "__main__":
    unittest.main()
