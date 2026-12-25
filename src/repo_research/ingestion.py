"""Discover a local repository and turn supported files into evidence chunks."""

from __future__ import annotations

import ast
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlparse

from pathspec import PathSpec
from pathspec.patterns.gitwildmatch import GitWildMatchPattern

from repo_research.graph_extraction import build_repository_graph
from repo_research.graph_models import GraphSummary
from repo_research.models import (
    IngestionIssue,
    IngestSummary,
    ParsedChunk,
    ParsedFiles,
    RepositoryIdentity,
    create_chunk,
)
from repo_research.protocols import RepositoryGraphStore, RepositoryIndexer
from repo_research.repository_files import (
    DENIED,
    directory,
    open_file,
    read_source,
    require_safe_open,
    scan_directory,
)

SUPPORTED_SUFFIXES = {".json", ".md", ".py", ".toml", ".yaml", ".yml"}
IGNORED_DIRECTORY_NAMES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
    "venv",
}


def materialize_repository_address(address: str, cache_dir: Path) -> Path:
    """Return a local repository path for either a path or public GitHub URL."""
    stripped = address.strip()
    if not stripped:
        raise ValueError("repository address is required")
    if urlparse(stripped).scheme:
        return _clone_github_repository(stripped, cache_dir)
    return Path(stripped).expanduser().resolve()


def _checkout_name(url: str) -> str:
    match = re.fullmatch(
        r"https://github[.]com/([a-zA-Z0-9][a-zA-Z0-9-]{0,38})/([a-zA-Z0-9_.-]{1,104})/?",
        url,
    )
    if not match:
        raise ValueError("only public github.com HTTPS repository URLs are supported")
    owner, name = match.groups()
    repo = name.removesuffix(".git")
    if not repo.strip(".") or len(repo) > 100:
        raise ValueError(DENIED)
    key = sha256(url.encode()).hexdigest()[:16]
    return f"{owner}-{repo}-{key}"


def http_repository_path(requested: Path | None, root: Path, cache: Path) -> Path:
    """Permit local directories and exact, service-created GitHub checkouts."""
    require_safe_open()
    root = root.resolve()
    cache = cache.absolute()
    candidate = root / (requested or Path("."))
    if ".." in candidate.parts or "\x00" in str(candidate):
        raise ValueError(DENIED)
    # Check the normalized path at a directory boundary before opening any bytes.
    normalized = os.path.normpath(candidate)
    try:
        if normalized == str(cache):
            raise ValueError(DENIED)
        if normalized.startswith(str(cache).rstrip(os.sep) + os.sep):
            path = Path(normalized)
            if path.parent != cache:
                raise ValueError(DENIED)
            with open_file(path, path / ".git" / "rdr-origin") as marker:
                if _checkout_name(marker.read(256).decode()) != path.name:
                    raise ValueError(DENIED)
        elif normalized == str(root):
            path = root
        elif normalized.startswith(str(root).rstrip(os.sep) + os.sep):
            path = Path(normalized)
        else:
            raise ValueError(DENIED)
        with directory(path):
            return path
    except (OSError, ValueError) as error:
        raise ValueError(DENIED) from error


def http_ingest_address(address: str, root: Path, cache: Path) -> Path | str:
    """Check ingestion addresses both before queueing and in the worker."""
    require_safe_open()
    address = address.strip()
    if not address:
        raise ValueError(DENIED)
    if ":" in address:
        try:
            name = _checkout_name(address)
        except ValueError as error:
            raise ValueError(DENIED) from error
        cache = cache.absolute()
        if cache.is_relative_to(root.resolve()):
            raise ValueError(DENIED)
        target = cache / name
        if target.exists() or target.is_symlink():
            return http_repository_path(target, root, cache)
        return address
    return http_repository_path(Path(address), root, cache)


def discover_repository(
    root_path: Path, max_file_size_bytes: int
) -> tuple[RepositoryIdentity, list[Path]]:
    """Return repository identity and supported, readable source files."""
    root = root_path.absolute()
    try:
        with scan_directory(root):
            pass
        branch, commit = _git_revision(root)
        gitignore = _read_gitignore(root)
        files = sorted(_files(root, gitignore, max_file_size_bytes))
        if commit == "unknown-commit":
            commit = _unknown_revision(root, files, max_file_size_bytes)
        repository = RepositoryIdentity(
            name=root.name, root_path=root, branch=branch, commit_hash=commit
        )
    except OSError as error:
        raise ValueError(DENIED) from error
    return repository, files


def _unknown_revision(root: Path, files: list[Path], max_file_size_bytes: int) -> str:
    """Key graphs by source content when local Git metadata is unavailable."""
    revision = sha256()
    for path in files:
        revision.update(sha256(path.relative_to(root).as_posix().encode()).digest())
        try:
            with open_file(root, path) as source:
                content = source.read(max_file_size_bytes + 1)
        except OSError:
            revision.update(b"\x00")
        else:
            revision.update(b"\x01" + sha256(content).digest())
    return f"unknown-commit-{revision.hexdigest()}"


def _clone_github_repository(address: str, cache_dir: Path) -> Path:
    cache = cache_dir.absolute()
    target = cache / _checkout_name(address)
    if target.exists() or target.is_symlink():
        return http_repository_path(target, cache, cache)
    try:
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        with directory(cache):
            pass
        subprocess.run(
            [
                "git",
                "-c",
                "http.followRedirects=false",
                "clone",
                "--depth",
                "1",
                "--",
                address,
                str(target),
            ],
            check=True,
            capture_output=True,
            text=True,
            cwd=cache,
            env={
                "PATH": os.defpath,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CEILING_DIRECTORIES": str(cache.parent),
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_ALLOW_PROTOCOL": "https",
            },
        )
        with directory(target / ".git") as fd:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            with os.fdopen(
                os.open("rdr-origin", flags, 0o600, dir_fd=fd), "w"
            ) as marker:
                marker.write(address)
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError("Could not clone public GitHub repository.") from error
    return target


def parse_files(paths: list[Path], repository: RepositoryIdentity) -> ParsedFiles:
    """Parse files, retaining successful chunks when individual files fail."""
    chunks: list[ParsedChunk] = []
    skipped_files: list[IngestionIssue] = []
    for path in paths:
        try:
            chunks.extend(parse_file(path, repository))
        except (OSError, SyntaxError, UnicodeError) as error:
            skipped_files.append(
                IngestionIssue(
                    path=path.relative_to(repository.root_path).as_posix(),
                    error_type=type(error).__name__,
                    message=_error_message(error),
                )
            )
    return ParsedFiles(chunks=chunks, skipped_files=skipped_files)


def ingest_repository_if_needed(
    *,
    database: RepositoryIndexer,
    graph_store: RepositoryGraphStore,
    repository: RepositoryIdentity,
    files: list[Path],
) -> IngestSummary:
    """Parse and index a repository revision unless it is already indexed.

    Reused indexes report an empty skipped-files list because prior parse issues are
    not persisted with the current index metadata.
    """
    existing_chunk_count = database.indexed_chunk_count(
        repository.repository_id,
        repository.commit_hash,
    )
    graph_exists = graph_store.exists(repository.repository_id, repository.commit_hash)
    if can_reuse_index(repository.commit_hash, existing_chunk_count, graph_exists):
        reused_graph_summary = graph_store.load(
            repository.repository_id,
            repository.commit_hash,
        ).summary()
        return IngestSummary(
            repository=repository,
            indexed_chunks=existing_chunk_count,
            skipped_files=[],
            index_updated=False,
            graph_nodes=reused_graph_summary.node_count,
            graph_edges=reused_graph_summary.edge_count,
            graph_updated=False,
            graph_warning_count=len(reused_graph_summary.warnings),
        )
    parsed_files = parse_files(files, repository)
    index_updated = bool(parsed_files.chunks)
    graph_summary: GraphSummary | None = None
    if index_updated:
        graph = build_repository_graph(
            repository,
            files,
            parsed_files.chunks,
            skipped_files=[issue.path for issue in parsed_files.skipped_files],
        )
        graph_summary = graph_store.write(graph)
        database.replace(repository.repository_id, parsed_files.chunks)
    return IngestSummary(
        repository=repository,
        indexed_chunks=len(parsed_files.chunks),
        skipped_files=parsed_files.skipped_files,
        index_updated=index_updated,
        graph_nodes=graph_summary.node_count if graph_summary else 0,
        graph_edges=graph_summary.edge_count if graph_summary else 0,
        graph_updated=index_updated,
        graph_warning_count=len(graph_summary.warnings) if graph_summary else 0,
        graph_skipped_file_count=len(parsed_files.skipped_files)
        if graph_summary
        else 0,
    )


def can_reuse_index(
    commit_hash: str, indexed_chunk_count: int, graph_exists: bool = False
) -> bool:
    """Return whether a previously indexed commit can be reused."""
    return (
        indexed_chunk_count > 0
        and graph_exists
        and not commit_hash.startswith("unknown-")
    )


def parse_file(path: Path, repository: RepositoryIdentity) -> list[ParsedChunk]:
    """Parse one file relative to the repository root."""
    source = read_source(repository.root_path, path)
    relative_path = path.relative_to(repository.root_path).as_posix()
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _parse_python(source, relative_path, repository)
    if suffix == ".md":
        return _parse_markdown(source, relative_path, repository)
    return [
        create_chunk(
            repository=repository,
            path=relative_path,
            language={
                ".json": "json",
                ".toml": "toml",
                ".yaml": "yaml",
                ".yml": "yaml",
            }[suffix],
            chunk_type="configuration",
            start_line=1,
            end_line=max(1, len(source.splitlines())),
            content=source or " ",
        )
    ]


def _parse_python(
    source: str, path: str, repository: RepositoryIdentity
) -> list[ParsedChunk]:
    tree = ast.parse(source, filename=path)
    lines = source.splitlines(keepends=True)
    imports = [
        ast.unparse(node)
        for node in tree.body
        if isinstance(node, ast.Import | ast.ImportFrom)
    ]
    chunks = _module_chunk(tree, lines, path, repository, imports)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            chunks.extend(_class_chunks(node, lines, path, repository, imports))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            chunks.append(_function_chunk(node, lines, path, repository, imports))
    if not chunks and source.strip():
        chunks.append(
            create_chunk(
                repository=repository,
                path=path,
                language="python",
                chunk_type="module",
                start_line=1,
                end_line=len(lines),
                content=source,
                context={"imports": imports},
            )
        )
    return chunks


def _module_chunk(
    tree: ast.Module,
    lines: list[str],
    path: str,
    repository: RepositoryIdentity,
    imports: list[str],
) -> list[ParsedChunk]:
    nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.Import | ast.ImportFrom | ast.Expr)
    ]
    if not nodes:
        return []
    start_line = min(node.lineno for node in nodes)
    end_line = max(node.end_lineno or node.lineno for node in nodes)
    return [
        create_chunk(
            repository=repository,
            path=path,
            language="python",
            chunk_type="module",
            start_line=start_line,
            end_line=end_line,
            content=_source_slice(lines, start_line, end_line),
            context={"imports": imports},
        )
    ]


def _class_chunks(
    node: ast.ClassDef,
    lines: list[str],
    path: str,
    repository: RepositoryIdentity,
    imports: list[str],
) -> list[ParsedChunk]:
    end_line = node.end_lineno or node.lineno
    chunks = [
        create_chunk(
            repository=repository,
            path=path,
            language="python",
            chunk_type="class",
            symbol=node.name,
            start_line=node.lineno,
            end_line=end_line,
            content=_source_slice(lines, node.lineno, end_line),
            context={
                "imports": imports,
                "decorators": [ast.unparse(item) for item in node.decorator_list],
                "docstring": ast.get_docstring(node) or "",
            },
        )
    ]
    chunks.extend(
        _function_chunk(item, lines, path, repository, imports, node.name)
        for item in node.body
        if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
    )
    return chunks


def _function_chunk(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    path: str,
    repository: RepositoryIdentity,
    imports: list[str],
    parent_symbol: str | None = None,
) -> ParsedChunk:
    end_line = node.end_lineno or node.lineno
    symbol = f"{parent_symbol}.{node.name}" if parent_symbol else node.name
    return create_chunk(
        repository=repository,
        path=path,
        language="python",
        chunk_type="method" if parent_symbol else "function",
        symbol=symbol,
        parent_symbol=parent_symbol,
        start_line=node.lineno,
        end_line=end_line,
        content=_source_slice(lines, node.lineno, end_line),
        context={
            "imports": imports,
            "signature": ast.unparse(node.args),
            "decorators": [ast.unparse(item) for item in node.decorator_list],
            "docstring": ast.get_docstring(node) or "",
        },
    )


def _parse_markdown(
    source: str, path: str, repository: RepositoryIdentity
) -> list[ParsedChunk]:
    lines = source.splitlines(keepends=True)
    headings = [
        (index, len(line) - len(line.lstrip("#")), line.lstrip("#").strip())
        for index, line in enumerate(lines)
        if line.startswith("#") and line.lstrip("#").startswith(" ")
    ]
    if not headings:
        return [
            create_chunk(
                repository=repository,
                path=path,
                language="markdown",
                chunk_type="document",
                start_line=1,
                end_line=max(1, len(lines)),
                content=source or " ",
            )
        ]

    chunks: list[ParsedChunk] = []
    hierarchy: list[tuple[int, str]] = []
    for position, (start, level, title) in enumerate(headings):
        hierarchy = [item for item in hierarchy if item[0] < level]
        hierarchy.append((level, title))
        end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        chunks.append(
            create_chunk(
                repository=repository,
                path=path,
                language="markdown",
                chunk_type="heading",
                symbol=" > ".join(item[1] for item in hierarchy),
                start_line=start + 1,
                end_line=max(start + 1, end),
                content="".join(lines[start:end]),
                context={"heading_hierarchy": [item[1] for item in hierarchy]},
            )
        )
    return chunks


def _git_revision(root: Path) -> tuple[str, str]:
    """Inspect only this root's metadata, without invoking Git on untrusted trees."""
    unknown = ("unknown-branch", "unknown-commit")
    git = root / ".git"
    try:
        with open_file(root, git / "HEAD") as stream:
            commit = stream.read(1024).decode().strip()
        branch = "HEAD"
        if commit.startswith("ref: refs/heads/"):
            ref = commit.removeprefix("ref: ")
            branch = ref.removeprefix("refs/heads/")
            if not branch or ".." in ref or any(c.isspace() for c in ref):
                return unknown
            try:
                with open_file(root, git / ref) as stream:
                    commit = stream.read(128).decode().strip()
            except FileNotFoundError:
                with open_file(root, git / "packed-refs") as stream:
                    for line in stream:
                        fields = line.decode().split()
                        if len(fields) == 2 and fields[1] == ref:
                            commit = fields[0]
                            break
        if re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit):
            return branch, commit
    except (OSError, ValueError):
        pass
    return unknown


def _read_gitignore(root: Path) -> PathSpec:
    try:
        lines = read_source(root, root / ".gitignore").splitlines()
    except OSError:
        return PathSpec([])
    return PathSpec.from_lines(GitWildMatchPattern, lines)


def _files(root: Path, gitignore: PathSpec, limit: int) -> Iterator[Path]:
    pending = [root]
    while pending:
        folder = pending.pop()
        with ExitStack() as stack:
            try:
                handle = stack.enter_context(scan_directory(folder))
                entries = stack.enter_context(os.scandir(handle))
            except PermissionError:
                if folder == root:
                    raise
                with scan_directory(root):
                    pass
                continue
            for entry in entries:
                path = folder / entry.name
                if entry.is_dir(follow_symlinks=False):
                    if (
                        entry.name not in IGNORED_DIRECTORY_NAMES
                        and not entry.is_junction()
                    ):
                        pending.append(path)
                elif (
                    entry.is_file(follow_symlinks=False)
                    and path.suffix.lower() in SUPPORTED_SUFFIXES
                    and not gitignore.match_file(path.relative_to(root).as_posix())
                ):
                    with open_file(root, path) as stream:
                        size = os.fstat(stream.fileno()).st_size
                        if size <= limit and b"\x00" not in stream.read(8192):
                            yield path


def _source_slice(lines: list[str], start_line: int, end_line: int) -> str:
    return "".join(lines[start_line - 1 : end_line])


def _error_message(error: OSError | SyntaxError | UnicodeError) -> str:
    if isinstance(error, SyntaxError):
        return error.msg
    return str(error)
