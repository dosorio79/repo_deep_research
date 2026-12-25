"""Tests for local repository discovery and filtering."""

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from repo_research.ingestion import (
    discover_repository,
    http_ingest_address,
    http_repository_path,
    materialize_repository_address,
)
from repo_research.repository_files import scan_directory


def test_discover_filters_ignored_binary_and_large_files(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("value = 1\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("value = 2\n", encoding="utf-8")
    (tmp_path / "binary.py").write_bytes(b"\x00not source")
    (tmp_path / "large.md").write_text("x" * 20, encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "hidden.py").write_text("value = 3\n", encoding="utf-8")

    identity, files = discover_repository(tmp_path, max_file_size_bytes=10)

    assert identity.name == tmp_path.name
    assert [path.name for path in files] == ["keep.py"]


@pytest.mark.parametrize("ignored", [False, True])
def test_discover_skips_unreadable_child_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ignored: bool
) -> None:
    from repo_research import ingestion

    restricted = tmp_path / "restricted"
    restricted.mkdir()
    (restricted / "hidden.py").write_text("hidden = 1\n")
    (tmp_path / "keep.py").write_text("keep = 1\n")
    if ignored:
        (tmp_path / ".gitignore").write_text("restricted/\n")
    real_scan = scan_directory

    @contextmanager
    def scan(path: Path) -> Iterator[int | Path]:
        if path == restricted:
            raise PermissionError("restricted")
        with real_scan(path) as handle:
            yield handle

    monkeypatch.setattr(ingestion, "scan_directory", scan)
    _, files = discover_repository(tmp_path, max_file_size_bytes=1024)
    assert files == [tmp_path / "keep.py"]


def test_discover_revalidates_root_after_child_permission_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_research import ingestion

    restricted = tmp_path / "restricted"
    restricted.mkdir()
    real_scan = scan_directory
    child_failed = False

    @contextmanager
    def scan(path: Path) -> Iterator[int | Path]:
        nonlocal child_failed
        if path == restricted:
            child_failed = True
            raise PermissionError("restricted")
        if path == tmp_path and child_failed:
            raise PermissionError("root no longer accessible")
        with real_scan(path) as handle:
            yield handle

    monkeypatch.setattr(ingestion, "scan_directory", scan)
    with pytest.raises(ValueError, match="not allowed"):
        discover_repository(tmp_path, max_file_size_bytes=1024)


def test_discover_rejects_replaced_child_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_research import ingestion

    child = tmp_path / "child"
    child.mkdir()
    real_scan = scan_directory

    @contextmanager
    def scan(path: Path) -> Iterator[int | Path]:
        if path == child:
            child.rmdir()
            child.symlink_to(tmp_path, target_is_directory=True)
        with real_scan(path) as handle:
            yield handle

    monkeypatch.setattr(ingestion, "scan_directory", scan)
    with pytest.raises(ValueError, match="not allowed"):
        discover_repository(tmp_path, max_file_size_bytes=1024)


def test_http_repository_path_checks_the_directory_boundary(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    child = root / "repository"
    child.mkdir(parents=True)
    adjacent = tmp_path / "workspace-archive"
    adjacent.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()

    assert http_repository_path(None, root, cache) == root
    assert http_repository_path(Path("repository"), root, cache) == child
    assert http_repository_path(child, root, cache) == child
    with pytest.raises(ValueError, match="not allowed"):
        http_repository_path(adjacent, root, cache)
    with pytest.raises(ValueError, match="not allowed"):
        http_repository_path(cache, root, cache)


def test_materialize_repository_address_returns_local_path(tmp_path: Path) -> None:
    assert materialize_repository_address(str(tmp_path), tmp_path / "cache") == tmp_path


def test_materialize_repository_address_clones_public_github_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(
        args: list[str],
        *,
        check: bool,
        capture_output: bool,
        text: bool,
        cwd: Path,
        env: dict[str, str],
    ) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        target = Path(args[-1])
        (target / ".git").mkdir(parents=True)
        return subprocess.CompletedProcess(args=args, returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)

    checkout = materialize_repository_address(
        "https://github.com/DataTalksClub/llm-zoomcamp.git",
        tmp_path / "cache",
    )

    assert checkout.name.startswith("DataTalksClub-llm-zoomcamp-")
    assert (checkout / ".git").is_dir()

    assert (
        http_repository_path(checkout, tmp_path / "local", tmp_path / "cache")
        == checkout
    )
    assert (
        materialize_repository_address(
            "https://github.com/DataTalksClub/llm-zoomcamp.git", tmp_path / "cache"
        )
        == checkout
    )
    (checkout / ".git" / "rdr-origin").unlink()
    with pytest.raises(ValueError, match="not allowed"):
        http_repository_path(checkout, tmp_path / "local", tmp_path / "cache")
    with pytest.raises(ValueError, match="not allowed"):
        http_ingest_address(
            "https://github.com/DataTalksClub/llm-zoomcamp.git",
            tmp_path / "local",
            tmp_path / "cache",
        )
    assert calls == [
        [
            "git",
            "-c",
            "http.followRedirects=false",
            "clone",
            "--depth",
            "1",
            "--",
            "https://github.com/DataTalksClub/llm-zoomcamp.git",
            str(checkout),
        ]
    ]


@pytest.mark.parametrize(
    "address",
    [
        "https://example.com/owner/repo",
        "http://github.com/owner/repo",
        "https://github.com/owner/repo/tree/main",
        "https://gitlab.com/owner/repo",
    ],
)
def test_materialize_repository_address_rejects_non_github_url(
    tmp_path: Path,
    address: str,
) -> None:
    with pytest.raises(ValueError, match="only public github.com"):
        materialize_repository_address(address, tmp_path)
