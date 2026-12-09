import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from uploader.bilibili_uploader import runtime
from uploader.bilibili_uploader.runtime import (
    build_biliup_runtime_path,
    download_biliup_asset,
    ensure_biliup_binary,
    run_biliup_command,
)


class BiliupRuntimeTests(unittest.TestCase):
    def test_build_biliup_runtime_path_returns_platform_path(self):
        path = build_biliup_runtime_path("Windows")
        self.assertTrue(str(path).endswith("biliup.exe"))

    @patch("uploader.bilibili_uploader.runtime.fetch_latest_release")
    def test_ensure_biliup_binary_downloads_when_missing(self, mock_release):
        mock_release.return_value = {
            "tag_name": "v1.0.0",
            "asset_url": "https://example.invalid/biliup.exe",
            "asset_name": "biliup.exe",
        }
        with patch("uploader.bilibili_uploader.runtime.read_local_biliup_version", return_value=None):
            with patch("pathlib.Path.exists", return_value=False):
                with patch("uploader.bilibili_uploader.runtime.download_biliup_asset") as mock_download:
                    with patch("uploader.bilibili_uploader.runtime.write_local_biliup_version") as mock_write_version:
                        ensure_biliup_binary(force_check=True)
        mock_download.assert_called_once()
        mock_write_version.assert_called_once_with("v1.0.0")

    @patch("uploader.bilibili_uploader.runtime.fetch_latest_release")
    def test_ensure_biliup_binary_reuses_local_when_up_to_date(self, mock_release):
        mock_release.return_value = {
            "tag_name": "v1.0.0",
            "asset_url": "https://example.invalid/biliup.exe",
            "asset_name": "biliup.exe",
        }
        with patch("uploader.bilibili_uploader.runtime.read_local_biliup_version", return_value="v1.0.0"):
            with patch("pathlib.Path.exists", return_value=True):
                with patch("uploader.bilibili_uploader.runtime.download_biliup_asset") as mock_download:
                    with patch("uploader.bilibili_uploader.runtime.write_local_biliup_version") as mock_write_version:
                        ensure_biliup_binary(force_check=True)
        mock_download.assert_not_called()
        mock_write_version.assert_not_called()

    @patch("uploader.bilibili_uploader.runtime.subprocess.run")
    @patch("uploader.bilibili_uploader.runtime.ensure_biliup_binary")
    def test_run_biliup_command_returns_completed_process(self, mock_ensure_binary, mock_run):
        mock_ensure_binary.return_value = build_biliup_runtime_path("Windows")
        mock_run.return_value = Mock(returncode=0, stdout="ok", stderr="")
        result = run_biliup_command(["login"])
        self.assertEqual(result.returncode, 0)

    @patch("uploader.bilibili_uploader.runtime.subprocess.run")
    @patch("uploader.bilibili_uploader.runtime.ensure_biliup_binary")
    def test_run_biliup_command_login_uses_interactive_stdio(self, mock_ensure_binary, mock_run):
        mock_ensure_binary.return_value = Path("C:/mock/biliup.exe")
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        run_biliup_command(["login"], interactive=True)
        _, kwargs = mock_run.call_args
        self.assertNotIn("capture_output", kwargs)


def _tar_xz_bytes(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as tar_file:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar_file.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _fake_download(payload: bytes):
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [payload]
    return response


class BiliupDownloadSafetyTests(unittest.TestCase):
    def setUp(self):
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.destination = self.root / "runtime" / "biliup"

    def tearDown(self):
        self._temp_dir.cleanup()

    def _download(self, asset_name: str, payload: bytes) -> Path:
        release = {"asset_url": "https://example.invalid/asset", "asset_name": asset_name}
        with patch("uploader.bilibili_uploader.runtime.requests.get", return_value=_fake_download(payload)):
            return download_biliup_asset(release, self.destination)

    def test_installs_binary_from_tar_archive(self):
        payload = _tar_xz_bytes({"biliupR-v1/biliup": b"binary"})
        installed = self._download("biliupR-v1-x86_64-linux.tar.xz", payload)
        self.assertEqual(installed.read_bytes(), b"binary")

    def test_rejects_tar_member_outside_extract_directory(self):
        payload = _tar_xz_bytes({"../escaped": b"x", "biliup": b"binary"})
        with self.assertRaises(Exception):
            self._download("biliupR-v1-x86_64-linux.tar.xz", payload)
        self.assertFalse(self.destination.exists())

    def test_rejects_absolute_tar_member(self):
        payload = _tar_xz_bytes({str(self.root / "absolute"): b"x", "biliup": b"binary"})
        with self.assertRaises(Exception):
            self._download("biliupR-v1-x86_64-linux.tar.xz", payload)
        self.assertFalse((self.root / "absolute").exists())

    def test_rejects_tar_member_outside_extract_directory_without_data_filter(self):
        payload = _tar_xz_bytes({"../escaped": b"x", "biliup": b"binary"})
        with patch.object(runtime.tarfile, "data_filter", create=True):
            del runtime.tarfile.data_filter
            with self.assertRaises(RuntimeError):
                self._download("biliupR-v1-x86_64-linux.tar.xz", payload)

    def test_rejects_asset_name_with_path_components(self):
        for asset_name in ("../biliup.tar.xz", "sub/biliup.tar.xz", "..\\biliup.zip", "..", ""):
            with self.subTest(asset_name=asset_name):
                with patch("uploader.bilibili_uploader.runtime.requests.get") as mock_get:
                    with self.assertRaises(RuntimeError):
                        download_biliup_asset(
                            {"asset_url": "https://example.invalid/asset", "asset_name": asset_name},
                            self.destination,
                        )
                mock_get.assert_not_called()
