"""Check the Compose repository mount without running the container stack."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _compose_command() -> list[str]:
    if shutil.which("docker-compose"):
        return ["docker-compose"]
    if (
        shutil.which("docker")
        and subprocess.run(
            ["docker", "compose", "version"], capture_output=True, check=False
        ).returncode
        == 0
    ):
        return ["docker", "compose"]
    pytest.skip("Docker Compose CLI not installed")


def _render(
    tmp_path: Path, repository_path: str | None
) -> subprocess.CompletedProcess[str]:
    command = _compose_command()
    config = tmp_path / "docker-compose.yml"
    shutil.copyfile(PROJECT_ROOT / "docker-compose.yml", config)
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    (tmp_path / ".env.local").write_text("", encoding="utf-8")
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "REPOSITORY_PATH" and not k.startswith("COMPOSE_")
    }
    if repository_path is not None:
        env["REPOSITORY_PATH"] = repository_path
    return subprocess.run(
        [
            *command,
            "--env-file",
            str(env_file),
            "-f",
            str(config),
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("value", [None, ""])
def test_compose_requires_explicit_repository_path(
    tmp_path: Path, value: str | None
) -> None:
    result = _render(tmp_path, value)
    assert result.returncode != 0
    assert "REPOSITORY_PATH" in result.stderr


def test_compose_mounts_explicit_repository_read_only(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    result = _render(tmp_path, str(source))
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    mount = next(
        v for v in config["services"]["api"]["volumes"] if v["target"] == "/repository"
    )
    assert Path(mount["source"]) == source
    assert mount["read_only"] is True
    assert mount.get("bind", {}).get("create_host_path", False) is False
    assert (
        config["services"]["api"]["environment"]["RDR_REPOSITORY_ROOT"] == "/repository"
    )


def test_example_does_not_default_to_project_directory() -> None:
    line = next(
        line
        for line in (PROJECT_ROOT / ".env.example").read_text().splitlines()
        if line.startswith("REPOSITORY_PATH=")
    )
    assert line == "REPOSITORY_PATH="
