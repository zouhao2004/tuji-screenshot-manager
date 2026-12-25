from pathlib import Path

import pytest

from tuji import config as cfg
from tuji.errors import StorageError


def test_custom_data_dir_writable(tmp_path: Path) -> None:
    paths = cfg.resolve_paths(tmp_path / "custom_data")
    assert paths.data_dir_mode == "custom"
    assert paths.cache_dir.is_dir() and paths.log_dir.is_dir()
    assert paths.db_path.name == "app.db"


def test_portable_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "executable_base_dir", lambda: tmp_path)
    monkeypatch.delenv("TUJI_DATA_DIR", raising=False)
    paths = cfg.resolve_paths(None)
    assert paths.data_dir_mode == "portable"
    assert paths.data_dir == tmp_path / "data"
    assert paths.data_dir_notice is None


def test_fallback_data_dir_when_portable_unwritable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cfg, "executable_base_dir", lambda: tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalApp"))
    monkeypatch.delenv("TUJI_DATA_DIR", raising=False)
    calls = iter([False, True])
    monkeypatch.setattr(cfg, "_can_write_dir", lambda p: next(calls))
    paths = cfg.resolve_paths(None)
    assert paths.data_dir_mode == "fallback"
    assert paths.data_dir_notice is not None and "回退" in paths.data_dir_notice
    assert paths.data_dir == (tmp_path / "LocalApp" / "Tuji").resolve()


def test_unwritable_explicit_dir_raises_storage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cfg, "_can_write_dir", lambda p: False)
    with pytest.raises(StorageError) as ei:
        cfg.resolve_paths(tmp_path / "locked")
    assert ei.value.code == "DATA_DIR_UNWRITABLE"
