from tests.bambu_test_base import *  # noqa: F401,F403
from bambu_cli.errors import BambuError


class _FakeResp:
    """Minimal urllib-response stand-in usable as a context manager.

    ``read(n)`` yields the queued chunks then b"", ``getheader`` maps header
    names to values (missing -> None like the real API), and ``geturl`` returns
    the post-redirect URL (or None when there was no redirect).
    """

    def __init__(self, chunks, headers=None, final_url=None):
        self._chunks = list(chunks)
        self._headers = headers or {}
        self._final_url = final_url

    def read(self, n=None):
        return self._chunks.pop(0) if self._chunks else b""

    def getheader(self, name):
        return self._headers.get(name)

    def geturl(self):
        return self._final_url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestBambuCmdDownload(unittest.TestCase):
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_invalid_output_dir(self, mock_logger):
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "http://example.com/test.stl"
        args.output = "-invalid_dir"

        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        mock_logger.error.assert_called_with("Invalid output directory: -invalid_dir")

    @patch("urllib.request.Request")
    @patch("bambu_cli.logging_utils._BACKEND")
    @patch("builtins.open", new_callable=mock_open)
    def test_cmd_download_sanitization_fallback(self, mock_file, mock_logger, mock_req):
        from bambu_cli.commands import cmd_download
        import urllib.request

        args = MagicMock()
        # Create a URL where os.path.basename(unquote(path)) evaluates to something invalid
        # For instance, URL path is just /.. or /... -> basename evaluates to ..
        args.url = "http://example.com/.."
        args.output = "/tmp/out"
        args.name = None

        mock_opener = MagicMock()
        mock_resp = MagicMock()
        mock_resp.read.side_effect = [b"data", b""]
        mock_opener.open.return_value.__enter__.return_value = mock_resp

        self._run_download(args, opener=mock_opener)

        # Path should fall back to model.stl, then get appended to output
        mock_file.assert_called_with(os.path.join("/tmp/out", "model.stl"), "wb")
        mock_logger.info.assert_any_call("⬇️  Downloading model.stl...")

    def setUp(self):
        self.mock_safe_opener = MagicMock()
        self.mock_safe_opener.open = MagicMock()
        self.exists_patcher = patch("os.path.exists", return_value=False)
        self.mock_exists = self.exists_patcher.start()
        self.makedirs_patcher = patch("os.makedirs")
        self.mock_makedirs = self.makedirs_patcher.start()
        self.getsize_patcher = patch("os.path.getsize", return_value=1024)
        self.mock_getsize = self.getsize_patcher.start()
        self._resolve = MagicMock(return_value=(None, None))
        self._noncolliding = lambda p: p

    def tearDown(self):
        self.exists_patcher.stop()
        self.makedirs_patcher.stop()
        self.getsize_patcher.stop()

    def _run_download(self, args, opener=None, resolve=None, noncolliding=None):
        from bambu_cli.commands import cmd_download

        return cmd_download(
            args,
            opener_factory=lambda: opener if opener is not None else self.mock_safe_opener,
            resolve_printables=resolve if resolve is not None else self._resolve,
            noncolliding_path=noncolliding if noncolliding is not None else self._noncolliding,
        )

    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_with_printables_url(self, mock_logger, mock_open, mock_getsize):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        # Mock resolve to return a resolved URL and filename
        self._resolve.return_value = ("https://download.example.com/part1.stl", "part1.stl")

        args = MagicMock()
        args.url = "https://www.printables.com/model/12345"
        args.output = "."
        args.name = None

        mock_response = MagicMock()
        mock_response.read.side_effect = [b"test data", b""]
        self.mock_safe_opener.open.return_value.__enter__.return_value = mock_response
        mock_urlopen.return_value.__enter__.return_value = mock_response

        mock_getsize.return_value = 1024

        self._run_download(args)

        self._resolve.assert_called_once_with("https://www.printables.com/model/12345")
        mock_urlopen.assert_called_once()

        # Check success message
        self.assertTrue(any("✅ Downloaded: ./part1.stl" in call[0][0] for call in mock_logger.info.call_args_list))

    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_direct_url_success(self, mock_logger, mock_open, mock_getsize):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://example.com/model.stl"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        mock_response = MagicMock()
        mock_response.read.side_effect = [b"test data", b""]
        self.mock_safe_opener.open.return_value.__enter__.return_value = mock_response
        mock_urlopen.return_value.__enter__.return_value = mock_response

        mock_getsize.return_value = 1024

        self._run_download(args)

        self._resolve.assert_called_once_with("https://example.com/model.stl")
        mock_urlopen.assert_called_once()

        # Check success message
        self.assertTrue(
            any("✅ Downloaded: ./model.stl (1KB)" in call[0][0] for call in mock_logger.info.call_args_list)
        )

    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_custom_name(self, mock_logger, mock_open, mock_getsize):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://example.com/model.stl"
        args.output = "."
        args.name = "custom.stl"

        self._resolve.return_value = (None, None)

        mock_response = MagicMock()
        mock_response.read.side_effect = [b"test data", b""]
        self.mock_safe_opener.open.return_value.__enter__.return_value = mock_response
        mock_urlopen.return_value.__enter__.return_value = mock_response

        mock_getsize.return_value = 1024

        self._run_download(args)

        self._resolve.assert_called_once_with("https://example.com/model.stl")
        mock_urlopen.assert_called_once()

        # Check success message
        self.assertTrue(
            any("✅ Downloaded: ./custom.stl (1KB)" in call[0][0] for call in mock_logger.info.call_args_list)
        )

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_printables_fail(self, mock_logger):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://www.printables.com/model/12345"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        self._resolve.assert_called_once_with("https://www.printables.com/model/12345")
        mock_urlopen.assert_not_called()

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_http_error(self, mock_logger):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download
        import urllib.error

        args = MagicMock()
        args.url = "https://example.com/model.stl"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        mock_urlopen.side_effect = urllib.error.HTTPError(
            url="https://example.com/model.stl", code=404, msg="Not Found", hdrs={}, fp=None
        )

        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)

        self._resolve.assert_called_once_with("https://example.com/model.stl")
        mock_urlopen.assert_called_once()

        self.assertTrue(
            any("Download failed: HTTP Error 404" in call[0][0] for call in mock_logger.error.call_args_list)
        )

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_generic_error(self, mock_logger):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://example.com/model.stl"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        mock_urlopen.side_effect = urllib.error.URLError("Connection refused")

        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)

        self._resolve.assert_called_once_with("https://example.com/model.stl")
        mock_urlopen.assert_called_once()

        self.assertTrue(
            any(
                "Network error during download: <urlopen error Connection refused>" in call[0][0]
                for call in mock_logger.error.call_args_list
            )
        )

    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_missing_extension(self, mock_logger, mock_open, mock_getsize):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "https://example.com/model"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        mock_response = MagicMock()
        mock_response.read.side_effect = [b"test data", b""]
        self.mock_safe_opener.open.return_value.__enter__.return_value = mock_response
        mock_urlopen.return_value.__enter__.return_value = mock_response

        mock_getsize.return_value = 1024

        self._run_download(args)

        self._resolve.assert_called_once_with("https://example.com/model")
        mock_urlopen.assert_called_once()

        # Check success message with .stl appended
        self.assertTrue(
            any("✅ Downloaded: ./model.stl (1KB)" in call[0][0] for call in mock_logger.info.call_args_list)
        )

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_invalid_scheme(self, mock_logger):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        args = MagicMock()
        args.url = "file:///etc/passwd"
        args.output = "."
        args.name = None

        self._resolve.return_value = (None, None)

        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(args)
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)

        # urllib.request.urlopen should NOT be called
        mock_urlopen.assert_not_called()

        # Check for invalid scheme error message
        self.assertTrue(any("Invalid URL scheme: file" in call[0][0] for call in mock_logger.error.call_args_list))

    @patch("os.path.getsize")
    @patch("builtins.open", new_callable=unittest.mock.mock_open)
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_path_traversal_sanitization(self, mock_logger, mock_open, mock_getsize):
        mock_urlopen = self.mock_safe_opener.open
        from bambu_cli.commands import cmd_download

        # A URL containing an encoded path traversal attempt
        args = MagicMock()
        args.url = "https://example.com/models/file.stl%2f..%2f..%2fetc%2fpasswd"
        args.output = "/tmp"
        args.name = None

        self._resolve.return_value = (None, None)
        mock_response = MagicMock()
        mock_response.read.side_effect = [b"test data", b""]
        self.mock_safe_opener.open.return_value.__enter__.return_value = mock_response
        mock_urlopen.return_value.__enter__.return_value = mock_response
        mock_getsize.return_value = 1024

        self._run_download(args)

        expected_filename = "passwd.stl"
        expected_path = os.path.join("/tmp", expected_filename)

        # open() is called with the sanitized native path (native separators).
        mock_open.assert_called_once_with(expected_path, "wb")

        # The success log normalizes separators to '/' via _path_for_message, so
        # compare against a separately-normalized display string. This keeps the
        # native-path mock_open check above intact while matching the log on Windows.
        expected_display = expected_path.replace(os.sep, "/")
        self.assertTrue(
            any(f"✅ Downloaded: {expected_display}" in call[0][0] for call in mock_logger.info.call_args_list)
        )


class TestDownloadLoopBranches(unittest.TestCase):
    """Error/limit branches of the _cmd_download HTTP loop, driven with a fake
    response so no network or real filesystem writes occur."""

    def setUp(self):
        self.mock_safe_opener = MagicMock()
        self.mock_open = self.mock_safe_opener.open
        self._resolve = MagicMock(return_value=(None, None))
        self.exists_patcher = patch("os.path.exists", return_value=False)
        self.exists_patcher.start()
        self.makedirs_patcher = patch("os.makedirs")
        self.makedirs_patcher.start()
        self.getsize_patcher = patch("os.path.getsize", return_value=1024)
        self.mock_getsize = self.getsize_patcher.start()
        self._noncolliding = lambda p: p
        self.file_patcher = patch("builtins.open", new_callable=mock_open)
        self.file_patcher.start()

    def tearDown(self):
        for p in (self.file_patcher, self.getsize_patcher, self.makedirs_patcher, self.exists_patcher):
            p.stop()

    def _run_download(self, args, opener=None, resolve=None, noncolliding=None):
        from bambu_cli.commands import cmd_download

        return cmd_download(
            args,
            opener_factory=lambda: opener if opener is not None else self.mock_safe_opener,
            resolve_printables=resolve if resolve is not None else self._resolve,
            noncolliding_path=noncolliding if noncolliding is not None else self._noncolliding,
        )

    def _args(self, url="https://example.com/model.stl", **over):
        args = MagicMock()
        args.url = url
        args.output = "."
        args.name = None
        for k, v in over.items():
            setattr(args, k, v)
        return args

    def _respond(self, resp):
        self.mock_open.return_value = resp

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_content_length_over_limit_rejected(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self._respond(_FakeResp([b"", b""], headers={"Content-Length": str(5 * 1024 * 1024)}))
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args(max_download_mb=1))
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertTrue(any("too large" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_streaming_over_limit_rejected(self, mock_logger):
        from bambu_cli.commands import cmd_download

        # No Content-Length; a single chunk larger than the 1 MB cap trips the
        # in-loop guard.
        self._respond(_FakeResp([b"x" * (2 * 1024 * 1024), b""]))
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args(max_download_mb=1))
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertTrue(any("exceeded the" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_empty_download_rejected(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self.mock_getsize.return_value = 0
        self._respond(_FakeResp([b"data", b""]))
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args())
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertTrue(any("empty" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_truncated_download_rejected(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self._respond(_FakeResp([b"x" * 10, b""], headers={"Content-Length": "1000"}))
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args())
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        self.assertTrue(any("ended early" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_ssrf_urlerror_reported_as_security_violation(self, mock_logger):
        import urllib.error
        from bambu_cli.commands import cmd_download

        from bambu_cli.netsafety import BlockedAddressError

        # urllib wraps the guard's refusal from connect() in a second URLError.
        self.mock_open.side_effect = urllib.error.URLError(BlockedAddressError("blocked.example", ["10.0.0.7"]))
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args())
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 5)
        self.assertTrue(any("--allow-private-ips" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_oserror_reported_as_local_file_error(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self.mock_open.side_effect = OSError("No space left on device")
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args())
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertTrue(any("Local file error" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_generic_exception_reported(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self.mock_open.side_effect = RuntimeError("kaboom")
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args())
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 2)
        self.assertTrue(any("Download failed: kaboom" in c[0][0] for c in mock_logger.error.call_args_list))

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_html_page_without_model_link_fails(self, mock_logger):
        from bambu_cli.commands import cmd_download

        self._respond(
            _FakeResp(
                [b"<html><body>no model links here</body></html>", b""],
                headers={"Content-Type": "text/html"},
            )
        )
        with self.assertRaises((SystemExit, BambuError)) as cm:
            self._run_download(self._args(url="https://example.com/page"))
        self.assertEqual(getattr(cm.exception, "exit_code", getattr(cm.exception, "code", None)), 3)
        self.assertTrue(
            any("did not contain a direct model file link" in c[0][0] for c in mock_logger.error.call_args_list)
        )

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_html_page_without_model_link_prints_once_with_a_next_step(self, mock_logger):
        """One ERROR line (marked logged so cli.main does not repeat it) that names a good source."""
        self._respond(
            _FakeResp(
                [b"<html><body>no model links here</body></html>", b""],
                headers={"Content-Type": "text/html"},
            )
        )
        with self.assertRaises(BambuError) as cm:
            self._run_download(self._args(url="https://example.com/page"))
        message = str(cm.exception)
        self.assertIn("did not contain a direct model file link", message)
        self.assertIn("https://example.com/model.stl", message)
        self.assertIn("Printables model page", message)
        self.assertIn("local file", message)
        self.assertTrue(cm.exception.logged)
        errors = [c[0][0] for c in mock_logger.error.call_args_list if "direct model file link" in c[0][0]]
        self.assertEqual(errors, [message])

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_redirect_url_is_revalidated_and_used(self, mock_logger):
        from bambu_cli.commands import cmd_download

        # geturl() reports a post-redirect URL; the loop must re-validate it and
        # recompute the output filename from the final URL.
        self._respond(
            _FakeResp(
                [b"stl bytes", b""],
                final_url="https://example.com/final.stl",
            )
        )
        self._run_download(self._args(url="https://example.com/start.stl"))
        self.assertTrue(any("final.stl" in c[0][0] for c in mock_logger.info.call_args_list))

    @patch("bambu_cli.download.downloader._resolve_html_model_link")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_html_page_resolving_to_model_link_downloads_it(self, mock_logger, mock_resolve_html):
        mock_resolve_html.return_value = ("https://example.com/found.stl", "found.stl")
        html = _FakeResp([b"<html>link</html>", b""], headers={"Content-Type": "text/html"})
        stl = _FakeResp([b"stl bytes", b""], headers={"Content-Type": "application/octet-stream"})
        self.mock_open.side_effect = [html, stl]
        self._run_download(self._args(url="https://example.com/page"))
        # Second loop iteration fetches the resolved direct link.
        self.assertTrue(any("Found model file link" in c[0][0] for c in mock_logger.info.call_args_list))
        self.assertTrue(any("found.stl" in c[0][0] for c in mock_logger.info.call_args_list))

    def test_cmd_download_empty_downloaded_file(self):
        args = self._args(url="https://example.com/empty.stl")
        self._respond(_FakeResp([b""]))
        with patch("os.path.getsize", return_value=0):
            with self.assertRaises(BambuError) as cm:
                self._run_download(args)
            self.assertEqual(cm.exception.exit_code, 3)

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_http_403_forbidden(self, mock_logger):
        args = self._args(url="https://example.com/forbidden.stl")
        import urllib.error

        self.mock_safe_opener.open.side_effect = urllib.error.HTTPError(
            url=args.url, code=403, msg="Forbidden", hdrs={}, fp=None
        )
        with self.assertRaises(BambuError) as cm:
            self._run_download(args)
        self.assertEqual(cm.exception.exit_code, 2)
        self.assertTrue(any("Access is forbidden" in c[0][0] for c in mock_logger.info.call_args_list))

    def test_cmd_download_ssrf_security_violation(self):
        args = self._args(url="https://127.0.0.1/private.stl")
        import urllib.error
        from bambu_cli.netsafety import BlockedAddressError

        self.mock_safe_opener.open.side_effect = BlockedAddressError("127.0.0.1", ["127.0.0.1"])
        with self.assertRaises(BambuError) as cm:
            self._run_download(args)
        self.assertEqual(cm.exception.exit_code, 5)
        self.assertEqual(cm.exception.failed_step, "validate")

    def test_cmd_download_local_oserror(self):
        args = self._args(url="https://example.com/model.stl")
        self._respond(_FakeResp([b"some bytes"]))
        with patch("builtins.open", side_effect=OSError("Disk full")):
            with self.assertRaises(BambuError) as cm:
                self._run_download(args)
            self.assertEqual(cm.exception.exit_code, 3)

    def test_cmd_download_generic_exception(self):
        args = self._args(url="https://example.com/model.stl")
        self.mock_safe_opener.open.side_effect = RuntimeError("unhandled socket death")
        with self.assertRaises(BambuError) as cm:
            self._run_download(args)
        self.assertEqual(cm.exception.exit_code, 2)

    def test_cmd_download_ensure_parent_dir_failure(self):
        args = self._args(url="https://example.com/model.stl", output="/no/perm/dir")
        with patch(
            "bambu_cli.download.downloader._ensure_output_dir", side_effect=BambuError("mkdir error", exit_code=3)
        ):
            with self.assertRaises(BambuError) as cm:
                self._run_download(args)
            self.assertEqual(cm.exception.exit_code, 3)

    @patch("bambu_cli.download.downloader._extract_zip_model")
    def test_cmd_download_archive_extraction_errors(self, mock_extract):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            args = self._args(url="https://example.com/model.zip", output=td)
            self._respond(_FakeResp([b"PK zip bytes"], headers={"Content-Type": "application/zip"}))

            # OSError during extraction
            mock_extract.side_effect = OSError("CRC check failed")
            with self.assertRaises(BambuError) as cm:
                self._run_download(args)
            self.assertEqual(cm.exception.exit_code, 3)

            # ValueError during extraction (no printable 3D files in archive)
            self._respond(_FakeResp([b"PK zip bytes"], headers={"Content-Type": "application/zip"}))
            mock_extract.side_effect = ValueError("Archive contains no model files")
            with self.assertRaises(BambuError) as cm:
                self._run_download(args)
            self.assertEqual(cm.exception.exit_code, 3)

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_cmd_download_with_progress_bar(self, mock_logger):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            args = self._args(url="https://example.com/model.stl", output=td, json=False, progress=True)
            self._respond(_FakeResp([b"chunk1", b"chunk2", b""], headers={"Content-Length": "12"}))
            with patch("builtins.open", mock_open()):
                out = self._run_download(args)
                self.assertTrue(out.endswith("model.stl"))


class TestDownloadWave5B1Regressions(unittest.TestCase):
    """Offline regression tests for Wave 5B-1 download/list-files/cancellation fixes."""

    def _run_download(self, args, opener, *, control=None):
        from bambu_cli.commands import cmd_download

        return cmd_download(
            args,
            opener_factory=lambda: opener,
            resolve_printables=lambda _url, **_kw: (None, None),
            noncolliding_path=lambda p: p,
            control=control,
        )

    def _args(self, url="https://example.com/parts.zip", **overrides):
        import types

        base = {
            "url": url,
            "output": None,
            "name": None,
            "file": None,
            "list_files": False,
            "max_download_mb": 100,
            "allow_private_ips": False,
            "json": False,
            "progress": False,
        }
        base.update(overrides)
        return types.SimpleNamespace(**base)

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_operation_cancelled_during_archive_download_removes_temp_zip(self, _mock_logger):
        from bambu_cli.operation import OperationCancelled, OperationControl

        with tempfile.TemporaryDirectory() as outdir:
            control_box = []

            def _on_progress(stage, _pct, _detail):
                if stage == "Downloading":
                    control_box[0].cancel()

            control = OperationControl(on_progress=_on_progress)
            control_box.append(control)

            opener = MagicMock()
            opener.open.return_value = _FakeResp(
                [b"PK\x03\x04chunk1", b"chunk2", b""],
                headers={"Content-Type": "application/zip"},
            )
            args = self._args(url="https://example.com/parts.zip", output=outdir)

            with self.assertRaises(OperationCancelled):
                self._run_download(args, opener, control=control)

            self.assertEqual(os.listdir(outdir), [])

    @patch("bambu_cli.download.downloader._extract_zip_model")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_operation_cancelled_before_extraction_removes_archive_temp(self, _mock_logger, mock_extract):
        import zipfile
        from bambu_cli.operation import OperationCancelled, OperationControl

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("cube.stl", b"solid cube\nendsolid cube\n")
        payload = buf.getvalue()

        with tempfile.TemporaryDirectory() as outdir:
            control_box = []

            def _on_progress(stage, pct, _detail):
                if stage == "Downloading" and pct == 100:
                    control_box[0].cancel()

            control = OperationControl(on_progress=_on_progress)
            control_box.append(control)

            opener = MagicMock()
            opener.open.return_value = _FakeResp(
                [payload, b""],
                headers={"Content-Type": "application/zip", "Content-Length": str(len(payload))},
            )
            args = self._args(url="https://example.com/parts.zip", output=outdir)

            with self.assertRaises(OperationCancelled):
                self._run_download(args, opener, control=control)

            mock_extract.assert_not_called()
            self.assertEqual(os.listdir(outdir), [])

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_operation_cancelled_during_stl_download_removes_part_and_placeholder(self, _mock_logger):
        from bambu_cli.operation import OperationCancelled, OperationControl

        with tempfile.TemporaryDirectory() as outdir:
            control_box = []

            def _on_progress(stage, _pct, _detail):
                if stage == "Downloading":
                    control_box[0].cancel()

            control = OperationControl(on_progress=_on_progress)
            control_box.append(control)

            opener = MagicMock()
            opener.open.return_value = _FakeResp(
                [b"solid cube\n", b"endsolid cube\n", b""],
                headers={"Content-Type": "model/stl"},
            )
            args = self._args(url="https://example.com/model.stl", output=outdir)

            with self.assertRaises(OperationCancelled):
                self._run_download(args, opener, control=control)

            self.assertEqual(os.listdir(outdir), [])

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_list_files_http_error_closes_exc_and_reports_network_error(self, _mock_logger):
        import urllib.error
        from bambu_cli.constants import EXIT_NETWORK_ERROR

        class _TrackedHTTPError(urllib.error.HTTPError):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.close_called = False

            def close(self):
                self.close_called = True
                super().close()

        fp = io.BytesIO(b"bad gateway")
        http_err = _TrackedHTTPError("https://example.com/parts.zip", 502, "Bad Gateway", {}, fp)
        opener = MagicMock()
        opener.open.side_effect = http_err
        args = self._args(url="https://example.com/parts.zip", list_files=True, json=True)

        with self.assertRaises(BambuError) as cm:
            self._run_download(args, opener)

        self.assertTrue(http_err.close_called)
        self.assertTrue(fp.closed)
        self.assertEqual(cm.exception.exit_code, EXIT_NETWORK_ERROR)
        self.assertEqual(cm.exception.failed_step, "download")
        payload = cm.exception.to_error_payload("download")
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["exit_code"], EXIT_NETWORK_ERROR)
        self.assertEqual(payload["failed_step"], "download")
        self.assertEqual(payload["http_status"], 502)

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_list_files_http_exception_caught_as_network_error(self, _mock_logger):
        import http.client
        from bambu_cli.constants import EXIT_NETWORK_ERROR

        opener = MagicMock()
        opener.open.side_effect = http.client.RemoteDisconnected("Remote end closed connection without response")
        args = self._args(url="https://example.com/parts.zip", list_files=True, json=True)

        with self.assertRaises(BambuError) as cm:
            self._run_download(args, opener)

        self.assertEqual(cm.exception.exit_code, EXIT_NETWORK_ERROR)
        self.assertEqual(cm.exception.failed_step, "download")
        payload = cm.exception.to_error_payload("download")
        self.assertEqual(payload["exit_code"], EXIT_NETWORK_ERROR)
        self.assertEqual(payload["failed_step"], "download")

    @patch("bambu_cli.logging_utils._BACKEND")
    def test_list_files_blocked_address_unwrapped_as_command_error(self, _mock_logger):
        import urllib.error
        from bambu_cli.constants import EXIT_COMMAND_ERROR
        from bambu_cli.netsafety import BlockedAddressError

        opener = MagicMock()
        opener.open.side_effect = urllib.error.URLError(BlockedAddressError("blocked.example", ["10.0.0.7"]))
        args = self._args(url="https://blocked.example/parts.zip", list_files=True, json=True)

        with self.assertRaises(BambuError) as cm:
            self._run_download(args, opener)

        self.assertEqual(cm.exception.exit_code, EXIT_COMMAND_ERROR)
        self.assertEqual(cm.exception.failed_step, "validate")
        self.assertEqual(cm.exception.extra.get("blocked_addresses"), ["10.0.0.7"])
        payload = cm.exception.to_error_payload("download")
        self.assertEqual(payload["exit_code"], EXIT_COMMAND_ERROR)
        self.assertEqual(payload["failed_step"], "validate")
        self.assertEqual(payload["blocked_addresses"], ["10.0.0.7"])

    @patch("bambu_cli.download.downloader._extract_zip_model")
    @patch("bambu_cli.logging_utils._BACKEND")
    def test_archive_extraction_oserror_compacts_home_in_json_error(self, _mock_logger, mock_extract):
        import contextlib
        import errno
        from bambu_cli import paths as paths_mod
        from bambu_cli import utils as utils_mod
        from bambu_cli.constants import EXIT_FILE_ERROR

        with tempfile.TemporaryDirectory() as fake_home:
            outdir = os.path.join(fake_home, "out")
            os.makedirs(outdir)
            target = os.path.join(fake_home, "prints", "model.stl")
            mock_extract.side_effect = OSError(errno.EACCES, "Permission denied", target)

            opener = MagicMock()
            opener.open.return_value = _FakeResp([b"PK\x03\x04zip", b""], headers={"Content-Type": "application/zip"})
            args = self._args(url="https://example.com/parts.zip", output=outdir, json=True)

            with (
                patch.object(paths_mod, "_HOME_DIR", fake_home),
                patch.object(paths_mod, "_NORM_HOME_DIR", None),
                patch.object(utils_mod, "_HOME_DIR", fake_home),
            ):
                with self.assertRaises(BambuError) as cm:
                    self._run_download(args, opener)

                stdout_buf = io.StringIO()
                with contextlib.redirect_stdout(stdout_buf):
                    utils_mod.write_error_envelope(
                        args,
                        "download",
                        cm.exception.exit_code,
                        str(cm.exception),
                        failed_step=cm.exception.failed_step,
                        **cm.exception.extra,
                    )

            raw_json = stdout_buf.getvalue()
            payload = json.loads(raw_json)
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["command"], "download")
            self.assertEqual(payload["exit_code"], EXIT_FILE_ERROR)
            self.assertEqual(payload["failed_step"], "extract")
            self.assertIn("~/prints/model.stl", payload["error"])
            self.assertNotIn(fake_home, raw_json)
            self.assertEqual(os.listdir(outdir), [])


if __name__ == "__main__":
    unittest.main()
