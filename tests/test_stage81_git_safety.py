from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from discovery.config import PROJECT_ROOT
from discovery.patterns.config import Stage8Config


def _config(tmp_path, **overrides) -> Stage8Config:
    values = {"_env_file": None, "thumbnail_storage_dir": tmp_path / "thumbs"}
    values.update(overrides)
    return Stage8Config(**values)


def test_storage_dir_inside_repository_must_be_under_ignored_data_or_media(tmp_path):
    default = _config(tmp_path, thumbnail_storage_dir=Path("data/thumbnails"))
    assert default.thumbnail_storage_dir == Path("data/thumbnails")

    under_data = _config(
        tmp_path, thumbnail_storage_dir=PROJECT_ROOT / "data" / "custom_thumbs"
    )
    assert under_data.thumbnail_storage_dir == PROJECT_ROOT / "data" / "custom_thumbs"
    under_media = _config(
        tmp_path, thumbnail_storage_dir=PROJECT_ROOT / "media" / "thumbs"
    )
    assert under_media.thumbnail_storage_dir == PROJECT_ROOT / "media" / "thumbs"

    # Inside the repo but outside ignored data/, media/: rejected so that
    # `git add -A` cannot stage runtime thumbnails.
    for unsafe in (
        PROJECT_ROOT / "thumbnails",
        PROJECT_ROOT / "custom_thumb_cache",
        PROJECT_ROOT,
        tmp_path / "outside-repo-is-fine",  # sanity: this one must be allowed
    ):
        if unsafe == tmp_path / "outside-repo-is-fine":
            assert _config(tmp_path, thumbnail_storage_dir=unsafe).thumbnail_storage_dir == unsafe
            continue
        with pytest.raises(ValueError, match="data/ or media/"):
            _config(tmp_path, thumbnail_storage_dir=unsafe)

    # External configured directory (common local-disk use case) stays allowed.
    external = _config(tmp_path, thumbnail_storage_dir=tmp_path / "thumbs")
    assert external.thumbnail_storage_dir == tmp_path / "thumbs"


def test_thumbnail_limits_are_bounded_for_bomb_protection(tmp_path):
    with pytest.raises(ValueError):
        _config(tmp_path, thumbnail_max_pixels=16_000_001)
    with pytest.raises(ValueError):
        _config(tmp_path, thumbnail_max_width=100, thumbnail_max_height=100, thumbnail_max_pixels=20_000)
    config = _config(tmp_path)
    assert config.thumbnail_max_pixels == 4_000_000
    assert config.thumbnail_max_width == 4096
    assert config.thumbnail_max_height == 4096


def _git_check_ignore(relative_path: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", "--", relative_path],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_gitignore_protects_thumbnail_storage_tmp_and_secrets_but_not_fixtures():
    if shutil.which("git") is None or not (PROJECT_ROOT / ".git").exists():
        pytest.skip("git repository is not available")
    must_be_ignored = (
        "data/thumbnails/aa/bb/deadbeef.jpg",
        "data/thumbnails/aa/bb/deadbeef.png",
        "data/thumbnails/aa/bb/deadbeef.webp",
        "data/thumbnails/.tmp/deadbeef.tmp",
        "thumbnails/aa/bb/deadbeef.jpg",
        "thumbs/aa/bb/deadbeef.png",
        "media/thumbnails/aa/bb/deadbeef.webp",
        "backups/thumbnails/deadbeef.jpg",
        "data/discovery.db",
        "data/discovery.db-wal",
        "data/discovery.db-shm",
        "data/backups/pre_0012.sqlite",
        ".env",
        "some-cache/file.tmp",
    )
    for path in must_be_ignored:
        result = _git_check_ignore(path)
        assert result.returncode == 0, f"{path} must be ignored by git: {result.stderr}"

    # Ordinary test fixture images are intentionally NOT globally ignored;
    # only runtime storage directories/temp/db/secret patterns are.
    for path in (
        "tests/fixtures/sample.jpg",
        "tests/fixtures/sample.png",
        "tests/fixtures/sample.webp",
        "docs/images/architecture.png",
    ):
        result = _git_check_ignore(path)
        assert result.returncode == 1, f"{path} must remain committable if intended: {result.stderr}"
