"""Tests for fetching the tunnel binary.

The download writes an executable into the Hermes home directory, so the two
things worth pinning are that a malicious archive cannot escape the destination
and that a lookup prefers anything already installed.
"""

import io
import pathlib
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from hermes_plivo_voice import setup


class _FakeResponse(io.BytesIO):
    """Stands in for urlopen's context manager."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _tar_with(name: str) -> bytes:
    """A .tgz holding one member at *name*, which may try to escape."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        payload = b"#!/bin/sh\nexit 0\n"
        info = tarfile.TarInfo(name)
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class ArchiveSafetyTests(unittest.TestCase):
    def test_a_traversing_member_is_refused(self):
        """CVE-2007-4559: extract() without filter= lets an archive escape."""
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / "evil.tgz"
            archive.write_bytes(_tar_with("../../cloudflared"))
            with tarfile.open(archive) as tar:
                member = tar.getmembers()[0]
                with self.assertRaises(tarfile.OutsideDestinationError):
                    tar.extract(member, tmp, filter="data")

    def test_a_normal_member_extracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = pathlib.Path(tmp) / "ok.tgz"
            archive.write_bytes(_tar_with("cloudflared"))
            with tarfile.open(archive) as tar:
                tar.extract(tar.getmembers()[0], tmp, filter="data")
            self.assertTrue((pathlib.Path(tmp) / "cloudflared").is_file())

    def test_the_download_extracts_with_the_data_filter(self):
        """Asserts the argument, not the source text.

        A previous version grepped the function for filter="data" and passed
        with the call reverted, because the string is also in a comment. Testing
        where a traversing member lands is no better, since the function makes
        its own temporary directory.
        """
        seen = {}
        real_open = tarfile.open

        class _Spy:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._tar = self._inner.__enter__()
                outer = self

                class _Proxy:
                    def getmembers(self):
                        return outer._tar.getmembers()

                    def extract(self, member, path, **kw):
                        seen.update(kw)
                        return outer._tar.extract(member, path, **kw)

                return _Proxy()

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

        archive = _tar_with("cloudflared")
        with tempfile.TemporaryDirectory() as home, (
            patch.object(setup.platform, "system", return_value="Darwin")
        ), (
            patch.object(setup.platform, "machine", return_value="arm64")
        ), patch.object(
            setup, "_hermes_bin_dir", return_value=pathlib.Path(home) / "bin"
        ), patch.object(
            setup.urllib.request, "urlopen", return_value=_FakeResponse(archive)
        ), patch.object(
            setup.tarfile, "open", lambda *a, **k: _Spy(real_open(*a, **k))
        ):
            setup._download_cloudflared()
        self.assertEqual(
            seen.get("filter"), "data",
            "extraction ran without filter=\"data\", so an archive can escape",
        )

    def test_the_download_installs_a_well_formed_archive(self):
        archive = _tar_with("cloudflared")
        with tempfile.TemporaryDirectory() as home:
            bin_dir = pathlib.Path(home) / "bin"
            with (
                patch.object(setup.platform, "system", return_value="Darwin"),
                patch.object(setup.platform, "machine", return_value="arm64"),
                patch.object(setup, "_hermes_bin_dir", return_value=bin_dir),
                patch.object(setup.urllib.request, "urlopen",
                             return_value=_FakeResponse(archive)),
            ):
                result = setup._download_cloudflared()
            self.assertIsNotNone(result)
            installed = pathlib.Path(result)
            self.assertTrue(installed.is_file())
            mode = installed.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, "owner cannot execute it")
            self.assertFalse(mode & stat.S_IXGRP, "group execute was granted")
            self.assertFalse(mode & stat.S_IXOTH, "world execute was granted")


class LookupOrderTests(unittest.TestCase):
    def test_a_binary_on_path_is_preferred_over_downloading(self):
        import asyncio

        with (
            patch.object(setup.shutil, "which", return_value="/usr/local/bin/cloudflared"),
            patch.object(setup, "_download_cloudflared") as dl,
        ):
            found = asyncio.run(setup.ensure_cloudflared())
        self.assertEqual(found, "/usr/local/bin/cloudflared")
        dl.assert_not_called()

    def test_an_already_downloaded_binary_is_reused(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            local = pathlib.Path(tmp) / "cloudflared"
            local.write_text("#!/bin/sh\n")
            local.chmod(local.stat().st_mode | stat.S_IXUSR)
            with (
                patch.object(setup.shutil, "which", return_value=None),
                patch.object(setup, "_hermes_bin_dir", return_value=pathlib.Path(tmp)),
                patch.object(setup, "_download_cloudflared") as dl,
            ):
                found = asyncio.run(setup.ensure_cloudflared())
            self.assertEqual(found, str(local))
            dl.assert_not_called()

    def test_an_unsupported_platform_does_not_download(self):
        with (
            patch.object(setup.platform, "system", return_value="Plan9"),
            patch.object(setup.platform, "machine", return_value="mips"),
        ):
            self.assertIsNone(setup._download_cloudflared())


if __name__ == "__main__":
    unittest.main()
