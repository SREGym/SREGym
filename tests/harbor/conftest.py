import pytest


@pytest.fixture
def without_kubectl(monkeypatch, tmp_path):
    """Exercise the no-cluster diagnostics path when a fake session fails setup."""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
