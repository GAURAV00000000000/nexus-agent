"""Tests for the Netlify static-site build."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.build_netlify import build_site


class NetlifyBuildTests(unittest.TestCase):
    def test_build_copies_ui_and_configures_same_origin_api_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            static_dir = root / "source"
            publish_dir = root / "published"
            static_dir.mkdir()
            (static_dir / "index.html").write_text(
                '<script src="/static/runtime-config.js"></script>',
                encoding="utf-8",
            )
            (static_dir / "app.js").write_text("init();", encoding="utf-8")
            (static_dir / "styles.css").write_text("body {}", encoding="utf-8")

            build_site(static_dir, publish_dir, "https://nexus-api.run.app/")

            self.assertTrue((publish_dir / "index.html").is_file())
            self.assertEqual(
                (publish_dir / "static" / "app.js").read_text(encoding="utf-8"),
                "init();",
            )
            self.assertEqual(
                (publish_dir / "static" / "runtime-config.js").read_text(
                    encoding="utf-8"
                ),
                'window.NEXUS_EVENT_MODE = "polling";\n',
            )
            self.assertEqual(
                (publish_dir / "_redirects").read_text(encoding="utf-8"),
                "/api/* https://nexus-api.run.app/api/:splat 200\n",
            )

    def test_build_rejects_non_origin_backend_urls(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            static_dir = root / "source"
            static_dir.mkdir()
            (static_dir / "index.html").write_text("index", encoding="utf-8")

            for url in (
                "http://nexus-api.run.app",
                "https://nexus-api.run.app/api",
                "https://user@nexus-api.run.app",
                "https://@nexus-api.run.app",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    build_site(static_dir, root / "published", url)

    def test_build_succeeds_without_backend_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            static_dir = root / "source"
            publish_dir = root / "published"
            static_dir.mkdir()
            (static_dir / "index.html").write_text(
                '<script src="/static/runtime-config.js"></script>',
                encoding="utf-8",
            )
            (static_dir / "app.js").write_text("init();", encoding="utf-8")
            (static_dir / "styles.css").write_text("body {}", encoding="utf-8")

            build_site(static_dir, publish_dir, "")

            self.assertTrue((publish_dir / "index.html").is_file())
            self.assertEqual(
                (publish_dir / "static" / "app.js").read_text(encoding="utf-8"),
                "init();",
            )
            self.assertFalse((publish_dir / "_redirects").exists())


if __name__ == "__main__":
    unittest.main()
