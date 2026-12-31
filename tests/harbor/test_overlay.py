"""Tasks for problems missing from the base image carry the changed SREGym files."""

import subprocess

import pytest

from sregym.harbor import adapter


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "sregym" / "problems").mkdir(parents=True)
    (root / "sregym" / "problems" / "public.py").write_text("PUBLIC = 1\n")
    (root / "sregym" / "problems" / "old.py").write_text("OLD = 1\n")
    (root / "mcp_server").mkdir()
    (root / "mcp_server" / "sregym_mcp_server.py").write_text("HEADERS = {}\n")
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("notes\n")
    (root / "docker").mkdir()
    (root / "docker" / "images.lock.json").write_text('{"a": "x@sha256:1"}\n')
    (root / "docker" / "Dockerfile").write_text("FROM x\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    _git(root, "init", "-q")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "sregym" / "problems" / "private.py").write_text("PRIVATE = 1\n")
    (root / "sregym" / "problems" / "public.py").write_text("PUBLIC = 2\n")
    (root / "sregym" / "problems" / "old.py").unlink()
    (root / "mcp_server" / "sregym_mcp_server.py").write_text('HEADERS = {"X-Pod-Policy": "restricted"}\n')
    (root / "mcp_server" / "test_client.py").write_text("CLIENT = 1\n")
    (root / "docs" / "notes.md").write_text("more notes\n")
    (root / "docker" / "images.lock.json").write_text('{"a": "x@sha256:1", "b": "y@sha256:2"}\n')
    (root / "docker" / "Dockerfile").write_text("FROM y\n")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "private")
    monkeypatch.setattr(adapter, "REPO_ROOT", root)
    return root, base


def test_overlay_lists_changed_and_deleted_package_files(repo):
    root, base = repo
    changed, deleted = adapter.overlay_changes(base)
    assert sorted(changed) == [
        "docker/images.lock.json",
        "mcp_server/sregym_mcp_server.py",
        "sregym/problems/private.py",
        "sregym/problems/public.py",
    ]
    assert deleted == ["sregym/problems/old.py"]


def test_overlay_is_written_into_the_task_environment(repo, tmp_path):
    root, base = repo
    generator = adapter.SREGymAdapter(tmp_path / "out", overlay_base=base)
    environment = tmp_path / "task" / "environment"
    environment.mkdir(parents=True)
    (environment / "Dockerfile").write_text("FROM base\n")
    generator._write_overlay(environment)
    overlay = environment / adapter.OVERLAY_DIR
    assert (overlay / "sregym/problems/private.py").read_text() == "PRIVATE = 1\n"
    assert (overlay / "sregym/problems/public.py").read_text() == "PUBLIC = 2\n"
    assert (overlay / "mcp_server/sregym_mcp_server.py").read_text() == 'HEADERS = {"X-Pod-Policy": "restricted"}\n'
    assert not (overlay / "mcp_server/test_client.py").exists()
    assert not (overlay / "docs").exists()
    assert (overlay / adapter.OVERLAY_DELETIONS).read_text() == "sregym/problems/old.py\n"
    assert "COPY overlay/ /opt/sregym/" in (environment / "Dockerfile").read_text()


def test_no_changes_leave_the_dockerfile_alone(repo, tmp_path):
    root, _ = repo
    head = _git(root, "rev-parse", "HEAD")
    generator = adapter.SREGymAdapter(tmp_path / "out", overlay_base=head)
    environment = tmp_path / "environment"
    environment.mkdir()
    (environment / "Dockerfile").write_text("FROM base\n")
    generator._write_overlay(environment)
    assert (environment / "Dockerfile").read_text() == "FROM base\n"
    assert not (environment / adapter.OVERLAY_DIR).exists()


def test_dependency_changes_need_a_new_base_image(repo):
    root, base = repo
    (root / "pyproject.toml").write_text("[project]\nname = 'y'\n")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "deps")
    with pytest.raises(ValueError, match="new base image"):
        adapter.overlay_changes(base)


def test_overlay_cannot_use_prebuilt_task_images(tmp_path):
    with pytest.raises(ValueError, match="cannot be combined"):
        adapter.SREGymAdapter(tmp_path, overlay_base="HEAD", task_image_repo="ghcr.io/x/y")
