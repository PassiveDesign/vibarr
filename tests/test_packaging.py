"""Packaging: the Unraid template, the compose file, the icon and the docs.

The template cannot be installed on a live Unraid box from CI, so what *can* be checked is
checked: the XML parses, every mandated field is present, every ``VIBARR_*`` variable it
sets is accepted by :func:`vibarr.config.load_settings`, and the icon is a real 256×256 PNG.
"""

from __future__ import annotations

import struct
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from vibarr import __version__
from vibarr.config import RUNTIME_FIELDS, Settings, load_settings

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "unraid" / "vibarr.xml"
DOCKERFILE = ROOT / "Dockerfile"
CI = ROOT / ".github" / "workflows" / "ci.yml"
EJS_VERSION = "0.9.0"
PYPROJECT = ROOT / "pyproject.toml"
UV_LOCK = ROOT / "uv.lock"
UV_INSTALL = "pip install uv==0.14.0"
PLUGIN_COMMIT = "9b8f5e8d9a1eb936134eb995d6702716b895e1e4"


def _template() -> ET.Element:
    return ET.parse(TEMPLATE).getroot()


def test_template_is_a_v2_container_with_the_mandated_identity() -> None:
    root = _template()
    assert root.tag == "Container"
    assert root.get("version") == "2"
    assert root.findtext("Name") == "vibarr"
    assert root.findtext("Repository") == "ghcr.io/passivedesign/vibarr:latest"
    assert (
        root.findtext("Registry") == "https://github.com/passivedesign/vibarr/pkgs/container/vibarr"
    )
    assert root.findtext("Privileged") == "false"
    assert root.findtext("Support") or root.findtext("Project")


def test_template_mounts_and_port() -> None:
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    expected = {
        "/config": "/mnt/user/appdata/vibarr",
        "/music": "/mnt/user/Music",
        "/musicvideos": "/mnt/user/Media/MusicVideos",
    }
    for target, default in expected.items():
        assert target in configs, target
        assert configs[target].get("Type") == "Path"
        assert configs[target].get("Default") == default
        assert configs[target].get("Mode") in {"rw", "ro"}

    port = configs["8484"]
    assert port.get("Type") == "Port"
    assert port.get("Default") == "8484"
    assert port.get("Mode") == "tcp"

    # The optional cookie mount must not be required, or the template cannot be applied as-is.
    assert configs["/cookies"].get("Required") == "false"


def test_template_pins_the_unraid_ownership_ids() -> None:
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    assert configs["VIBARR_PUID"].get("Default") == "99"
    assert configs["VIBARR_PGID"].get("Default") == "100"


def test_template_declares_the_three_unraid_labels() -> None:
    labels = {
        variable.findtext("Name"): variable.findtext("Value")
        for variable in _template().findall("Labels/Variable")
    }
    assert labels["net.unraid.docker.managed"] == "dockerman"
    assert labels["net.unraid.docker.webui"] == "http://[IP]:[PORT:8484]"
    assert labels["net.unraid.docker.icon"].endswith("/docs/icon.png")


def test_template_webui_and_icon_agree_with_the_template_url() -> None:
    root = _template()
    assert root.findtext("WebUI") == "http://[IP]:[PORT:8484]/ui/library"
    assert root.findtext("TemplateURL").endswith("/unraid/vibarr.xml")


def test_every_template_variable_is_one_the_service_accepts() -> None:
    known = {f"VIBARR_{name.upper()}" for name in Settings.model_fields}
    targets = [
        config.get("Target") or ""
        for config in _template().findall("Config")
        if config.get("Type") == "Variable"
    ]
    unknown = sorted(target for target in targets if target not in known)
    assert unknown == [], f"template sets variables the service does not read: {unknown}"

    environ = {
        config.get("Target") or "": config.get("Default") or ""
        for config in _template().findall("Config")
        if config.get("Type") == "Variable" and config.get("Default")
    }
    environ["VIBARR_API_KEY"] = "template-check"
    settings = load_settings(environ)
    assert settings.port == 8484
    assert settings.puid == 99
    assert settings.pgid == 100
    assert str(settings.music_dir) == "/music"
    assert str(settings.musicvideos_dir) == "/musicvideos"


def test_icon_is_a_256_square_png() -> None:
    data = (ROOT / "docs" / "icon.png").read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (256, 256)


def test_compose_file_wires_the_three_volumes_and_the_port() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ghcr.io/passivedesign/vibarr" in text
    assert "container_name: vibarr" in text
    assert '"8484:8484"' in text
    assert ":/config" in text
    assert ":/music" in text
    assert ":/musicvideos" in text
    assert "env_file: .env" in text


def test_docs_and_changelog_ship() -> None:
    for name in (
        "README.md",
        "CHANGELOG.md",
        "docs/plex-integration.md",
        "docs/operations.md",
        "docs/troubleshooting.md",
        "docs/DECISIONS.md",
        "unraid/vibarr.xml",
    ):
        assert (ROOT / name).is_file(), name
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [0.1.0]" in changelog


def test_template_declares_the_pot_provider_url_field() -> None:
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    field = configs["VIBARR_POT_PROVIDER_URL"]
    assert field.get("Default") == ""
    assert field.get("Required") == "false"
    assert field.get("Type") == "Variable"


def test_template_declares_the_nfo_profile_and_video_section_fields() -> None:
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    profile = configs["VIBARR_NFO_PROFILE"]
    assert profile.get("Default") == "kodi"
    assert profile.get("Required") == "false"
    assert profile.get("Type") == "Variable"
    video_section = configs["VIBARR_PLEX_VIDEO_SECTION_ID"]
    assert video_section.get("Default") == "0"
    assert video_section.get("Required") == "false"
    assert video_section.get("Type") == "Variable"


def test_third_party_notice_covers_the_po_token_plugin() -> None:
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for needle in (
        "bgutil-ytdlp-pot-provider",
        "GPL-3.0",
        "9b8f5e8d9a1eb936134eb995d6702716b895e1e4",
        "Deno",
    ):
        assert needle in text


def test_image_group_pins_the_ejs_solver_with_yt_dlp() -> None:
    group = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["dependency-groups"]["image"]
    assert "yt-dlp==2026.12.06" in group
    assert f"yt-dlp-ejs=={EJS_VERSION}" in group
    assert not any(item.startswith("yt-dlp[") for item in group)
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert dockerfile.count(UV_INSTALL) == 1
    assert "COPY pyproject.toml uv.lock " in dockerfile
    assert "uv sync --locked --no-editable --group image" in dockerfile


def test_dockerfile_keeps_the_deno_pin_and_the_lock_the_bgutil_commit() -> None:
    assert "denoland/deno:bin-2.9.8" in DOCKERFILE.read_text(encoding="utf-8")
    locked = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))["package"]
    packages = {package["name"]: package for package in locked}
    assert packages["yt-dlp-ejs"]["version"] == EJS_VERSION
    assert packages["bgutil-ytdlp-pot-provider"]["source"]["git"].endswith(f"#{PLUGIN_COMMIT}")


def test_ci_build_job_guards_the_ejs_solver_and_keeps_existing_checks() -> None:
    text = CI.read_text(encoding="utf-8")
    assert "image carries the EJS challenge solver (yt-dlp-ejs 0.9.0)" in text
    assert "m.version('yt-dlp-ejs')" in text
    assert "import yt_dlp_ejs" in text
    assert f"assert v == '{EJS_VERSION}'" in text
    for needle in ("/api/health", 'test "$uid" = "1000"', "400000000"):
        assert needle in text
    assert text.count(UV_INSTALL) == 3
    assert text.count("uv sync --locked --extra dev --python 3.12") == 3


def test_third_party_notice_covers_the_ejs_solver() -> None:
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    for needle in ("yt-dlp-ejs", EJS_VERSION, "Unlicense"):
        assert needle in text


def test_template_declares_the_require_track_match_field() -> None:
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    field = configs["VIBARR_REQUIRE_TRACK_MATCH"]
    assert field.get("Default") == ""
    assert field.get("Required") == "false"
    assert field.get("Type") == "Variable"


def test_shipped_templates_leave_runtime_settings_unset() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    configs = {config.get("Target"): config for config in _template().findall("Config")}
    for name in RUNTIME_FIELDS:
        variable = f"VIBARR_{name.upper()}"
        assert any(line.startswith(f"# {variable}=") for line in lines), variable
        assert not any(line.startswith(f"{variable}=") for line in lines), variable
        if variable in configs:
            assert configs[variable].get("Default") == "", variable
            assert not (configs[variable].text or "").strip(), variable


def test_every_file_names_the_same_version() -> None:
    version = "0.11.0"
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["version"] == version
    locked = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))["package"]
    assert next(p for p in locked if p["name"] == "vibarr")["version"] == version
    assert __version__ == version
    agent = (ROOT / "vibarr" / "adapters" / "base.py").read_text(encoding="utf-8")
    assert f"Vibarr/{version}" in agent
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"Status: **v{version}**" in readme
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    releases = [line for line in changelog.splitlines() if line.startswith("## [")]
    assert releases[1].startswith(f"## [{version}]")
    assert (_template().findtext("Changes") or "").startswith(f"v{version} ")
