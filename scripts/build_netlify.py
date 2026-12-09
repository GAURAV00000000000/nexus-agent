"""Build the static Mission Control UI for Netlify."""

from __future__ import annotations

import os
import re
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = ROOT / "nexus" / "web" / "static"
PUBLISH_DIR = ROOT / "netlify-dist"


def _backend_origin(value: str) -> str:
    value = value.strip()
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not re.fullmatch(r"[A-Za-z0-9.-]+", parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
        or any(character.isspace() for character in value)
    ):
        raise ValueError(
            "NEXUS_BACKEND_URL must be an HTTPS origin without a path, query, or fragment."
        )
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("NEXUS_BACKEND_URL contains an invalid port.") from exc
    return f"https://{parsed.netloc.lower()}"


def build_site(static_dir: Path, publish_dir: Path, backend_url: str) -> None:
    origin = _backend_origin(backend_url)
    index_file = static_dir / "index.html"
    if not index_file.is_file():
        raise FileNotFoundError(f"Static UI index was not found: {index_file}")
    if publish_dir.is_symlink():
        raise ValueError(f"Refusing to replace symlinked publish directory: {publish_dir}")
    if publish_dir.exists():
        shutil.rmtree(publish_dir)

    publish_dir.mkdir(parents=True)
    shutil.copy2(index_file, publish_dir / "index.html")
    asset_dir = publish_dir / "static"
    asset_dir.mkdir()
    for source in static_dir.iterdir():
        if source.name == "index.html":
            continue
        destination = asset_dir / source.name
        if source.is_dir():
            shutil.copytree(source, destination)
        else:
            shutil.copy2(source, destination)

    (asset_dir / "runtime-config.js").write_text(
        "\n".join(
            (
                f"window.NEXUS_API_BASE_URL = {json.dumps(origin)};",
                'window.NEXUS_AUTH_MODE = "bearer";',
                'window.NEXUS_EVENT_MODE = "polling";',
                "",
            )
        ),
        encoding="utf-8",
    )


def main() -> None:
    backend_url = os.environ.get("NEXUS_BACKEND_URL", "")
    try:
        build_site(STATIC_DIR, PUBLISH_DIR, backend_url)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(f"Netlify build configuration error: {exc}") from exc


if __name__ == "__main__":
    main()
