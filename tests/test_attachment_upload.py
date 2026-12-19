import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app.adapters import AdapterError, BusinessAdapter
from app.config import Settings


class AttachmentResponseTests(unittest.TestCase):
    @patch("app.adapters.httpx.put")
    @patch("app.adapters.httpx.post")
    def test_upload_accepts_deployed_and_nested_url_envelopes(self, post, put):
        url = "http://storage.local/report.jpg?signature=private"
        for payload in (
            {"code": 200, "data": None, "msg": "", "error": "", "url": url},
            {"code": 200, "url": url},
            {"code": 200, "data": {"url": url}},
        ):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "report.jpg"
                path.write_bytes(b"image")
                post.return_value = Mock(json=Mock(return_value=payload))
                put.reset_mock()
                adapter = BusinessAdapter(Settings(system_api_url="http://system"))
                metadata = adapter.attach_metadata("case", path, {"code": "LIB"}, forms=[])
                put.assert_called_once()
                self.assertEqual(put.call_args.args[0], url)
                self.assertEqual(metadata["url"], "http://storage.local/report.jpg")
                self.assertEqual(metadata["form_codes"], [])

    @patch("app.adapters.httpx.put")
    @patch("app.adapters.httpx.post")
    def test_error_envelope_cannot_upload_even_with_url(self, post, put):
        post.return_value = Mock(json=Mock(return_value={
            "code": 500, "data": None, "url": "http://storage.local/report.jpg"
        }))
        adapter = BusinessAdapter(Settings(system_api_url="http://system"))
        with self.assertRaises(AdapterError):
            adapter.attach_metadata("case", Path("report.jpg"), {"code": "LIB"}, forms=[])
        put.assert_not_called()
