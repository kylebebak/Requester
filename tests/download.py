"""Usage: from repo root, run `python -m unittest Requester.tests.download -v`"""

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from collections import defaultdict
from unittest.mock import MagicMock, patch

sublime = MagicMock()
sublime.load_settings = lambda *args, **kwargs: {
    "chunk_size": 1024,
    "only_download_for_200": True,
    "fmt": "indent_sort",
    "scheme": "http",
    "timeout": 15,
    "allow_redirects": True,
}
error_messages = []
sublime.error_message = lambda msg: error_messages.append(msg)
sublime.platform = lambda: "linux"
sys.modules["sublime"] = sublime

sublime_plugin = types.ModuleType("sublime_plugin")
for command_name in ("TextCommand", "WindowCommand", "ApplicationCommand", "EventListener"):
    setattr(sublime_plugin, command_name, type(command_name, (), {}))
sys.modules["sublime_plugin"] = sublime_plugin

from Requester.commands import download
from Requester.core import responses as responses_module
from Requester.core.responses import ResponseThreadPool, prepare_request


def load_real_handle_special():
    # use a fresh module copy so the global mock installed by tests.core can't affect this test
    spec = importlib.util.spec_from_file_location("Requester.core.responses_test_copy", responses_module.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ResponseThreadPool.handle_special


REAL_HANDLE_SPECIAL = load_real_handle_special()


class View:
    def __init__(self):
        self._status = defaultdict(list)

    def set_status(self, key, value):
        self._status[key].append(value)

    def file_name(self):
        return ""


class FakeResponse:
    def __init__(self, chunks, url="http://example.test/1.html", status_code=200, error=None, text=""):
        self.chunks = chunks
        self.url = url
        self.status_code = status_code
        self.error = error
        self.text = text
        self.headers = {"content-length": str(sum(len(chunk) for chunk in chunks))}

    def iter_content(self, chunk_size):
        self.chunk_size = chunk_size
        for chunk in self.chunks:
            yield chunk
        if self.error is not None:
            raise self.error


class TestDownloadOverwrite(unittest.TestCase):
    def setUp(self):
        global error_messages
        error_messages = []
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.target = os.path.join(self.dir, "1.html")
        with open(self.target, "wb") as f:
            f.write(b"old")
        self.view = View()
        download.Download.CANCELLED = False
        sublime.active_window = lambda: types.SimpleNamespace(active_view=lambda: self.view)
        self.download = download.Download.__new__(download.Download)
        self.download.view = self.view
        self.download.config = sublime.load_settings("Requester.sublime-settings")

    def tearDown(self):
        self.tmp.cleanup()
        download.Download.CANCELLED = False

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def make_request(self, path, overwrite=True):
        path = path.replace("\\", "/")
        request = "get('http://example.test/1.html', filename='{}', overwrite={})".format(path, overwrite)
        return prepare_request(request, {}, 0)

    def run_download(self, req, res):
        with (
            patch.object(download.requests, "get", return_value=res) as get,
            patch.object(download.Download, "handle_response"),
            patch.object(download.Download, "handle_responses"),
            patch.object(download.Download, "persist_requests"),
        ):
            download.Download(req, req.skwargs["filename"], req.skwargs.get("overwrite", False))
        return get

    def test_default_directory_download_adds_suffix(self):
        self.download.download_file(FakeResponse([b"new"]), self.dir)
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(self.read(os.path.join(self.dir, "1-1.html")), b"new")
        self.assertEqual(error_messages, [])

    def test_directory_overwrite_replaces_inferred_name(self):
        self.download.download_file(FakeResponse([b"new", b"!"]), self.dir, overwrite=True)
        self.assertEqual(self.read(self.target), b"new!")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertEqual(error_messages, [])

    def test_explicit_overwrite_replaces_existing_file(self):
        self.download.download_file(FakeResponse([b"new", b"!"]), self.target, overwrite=True)
        self.assertEqual(self.read(self.target), b"new!")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertEqual(
            self.view._status["requester.download"][-1],
            "Requester Download Completed: {}".format(self.target),
        )

    def test_explicit_overwrite_false_preserves_existing_file(self):
        self.download.download_file(FakeResponse([b"new"]), self.target, overwrite=False)
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertTrue(any("Download Error" in msg for msg in error_messages))

    def test_cancel_preserves_existing_file(self):
        class CancellingResponse(FakeResponse):
            def iter_content(self, chunk_size):
                yield b"partial"
                download.Download.CANCELLED = True
                yield b"never written"

        res = CancellingResponse([b"partial", b"never written"])
        self.download.download_file(res, self.target, overwrite=True)
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertIn("Cancelled", self.view._status["requester.download"][-1])

    def test_stream_error_preserves_existing_file(self):
        self.download.download_file(FakeResponse([b"partial"], error=RuntimeError("boom")), self.target, overwrite=True)
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertTrue(any("boom" in msg for msg in error_messages))

    def test_download_pipeline_does_not_send_requester_kwargs_to_requests(self):
        req = self.make_request(self.target, overwrite=True)
        get = self.run_download(req, FakeResponse([b"new"]))
        kwargs = get.call_args[1]
        self.assertTrue(kwargs["stream"])
        self.assertNotIn("filename", kwargs)
        self.assertNotIn("overwrite", kwargs)
        self.assertEqual(self.read(self.target), b"new")
        self.assertEqual(os.listdir(self.dir), ["1.html"])

    def test_non_200_response_does_not_touch_existing_file(self):
        req = self.make_request(self.target, overwrite=True)
        self.run_download(req, FakeResponse([b"server error"], status_code=500, text="server error"))
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertTrue(any("not 200" in msg for msg in error_messages))

    def test_non_200_with_overwrite_does_not_replace_existing_file(self):
        req = self.make_request(self.target, overwrite=True)
        res = FakeResponse([b"server error"], status_code=500, text="server error")
        settings = {
            "chunk_size": 1024,
            "only_download_for_200": False,
            "fmt": "indent_sort",
            "scheme": "http",
            "timeout": 15,
            "allow_redirects": True,
        }
        with patch.object(sublime, "load_settings", return_value=settings):
            self.run_download(req, res)
        self.assertEqual(self.read(self.target), b"old")
        self.assertEqual(os.listdir(self.dir), ["1.html"])
        self.assertTrue(any("not 200" in msg for msg in error_messages))

    def test_handle_special_passes_overwrite_to_download(self):
        pool = ResponseThreadPool([], {}, 1, None)
        req = prepare_request("get('http://example.test/1.html', filename='/tmp/1.html', overwrite=True)", {}, 0)
        with patch.object(download, "Download") as mock_download:
            handled = REAL_HANDLE_SPECIAL(pool, req)
        self.assertTrue(handled)
        mock_download.assert_called_once_with(req, "/tmp/1.html", True)

        req = prepare_request("get('http://example.test/1.html', filename='/tmp/1.html')", {}, 0)
        with patch.object(download, "Download") as mock_download:
            handled = REAL_HANDLE_SPECIAL(pool, req)
        self.assertTrue(handled)
        mock_download.assert_called_once_with(req, "/tmp/1.html", False)


if __name__ == "__main__":
    unittest.main()
