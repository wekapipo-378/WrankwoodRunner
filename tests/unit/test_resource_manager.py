"""资源目录在但没有 .git 时重新下载：下完才对调，任何一步失败旧资源都原样留着。"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from wwr.resources.manager import ResourceManager


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """能用、但没有 .git 的旧资源。"""
    path = tmp_path / "ArknightsGameResource"
    path.mkdir()
    (path / "levels.json").write_text("old", encoding="utf-8")
    return path


def _manager(
    repo: Path, monkeypatch: pytest.MonkeyPatch, *, rc: int = 0, files: tuple[str, ...] = ()
) -> ResourceManager:
    """git 换成假的：往目标目录写几个文件，返回 ``rc``。"""
    mgr = ResourceManager(repo=str(repo))

    def fake_git(*args: str, **_k: Any) -> tuple[int, str, str]:
        if "sparse-checkout" in args:  # 克隆完再检出头像目录：假 git 什么也不做
            return 0, "", ""
        target = Path(args[-1])
        assert target != repo  # 绝不能直接往正式目录里下
        assert (repo / "levels.json").read_text(encoding="utf-8") == "old"  # 下载时旧的还能用
        target.mkdir()
        for name in files:
            (target / name).write_text("new", encoding="utf-8")
            os.chmod(target / name, stat.S_IREAD)  # git 的对象文件就是只读的
        return rc, "", "no network" if rc else ""

    monkeypatch.setattr(mgr, "_run_git_streaming", fake_git)
    return mgr


def _names(repo: Path) -> list[str]:
    return sorted(p.name.split("-")[0] for p in repo.parent.iterdir())


def test_failed_download_keeps_old_resources(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _manager(repo, monkeypatch, rc=128, files=("half.pack",))
    with pytest.raises(RuntimeError, match="git clone 失败: no network"):
        mgr._clone_fresh("https://example.invalid/repo.git")
    assert mgr.is_present()
    assert _names(repo) == ["ArknightsGameResource"]  # 没下完的也清掉了


def test_incomplete_download_keeps_old_resources(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = _manager(repo, monkeypatch, files=("README.md",))
    with pytest.raises(RuntimeError, match="不完整"):
        mgr._clone_fresh("https://example.invalid/repo.git")
    assert (repo / "levels.json").read_text(encoding="utf-8") == "old"
    assert _names(repo) == ["ArknightsGameResource"]


def test_swap_failure_puts_old_resources_back(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _manager(repo, monkeypatch, files=("levels.json",))
    real = os.rename

    def flaky(src: str, dst: str) -> None:
        if str(src).endswith(".downloading"):
            raise PermissionError("占用中")
        real(src, dst)

    monkeypatch.setattr("wwr.resources.manager.os.rename", flaky)
    with pytest.raises(RuntimeError, match="换不上去"):
        mgr._clone_fresh("https://example.invalid/repo.git")
    assert (repo / "levels.json").read_text(encoding="utf-8") == "old"
    assert _names(repo) == ["ArknightsGameResource"]


def test_success_swaps_in_new_and_deletes_covered_old(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = repo.with_name("ArknightsGameResource.downloading")  # 上次下到一半被关掉
    stale.mkdir()
    (stale / "junk").write_text("x", encoding="utf-8")
    mgr = _manager(repo, monkeypatch, files=("levels.json",))
    mgr._clone_fresh("https://example.invalid/repo.git")
    assert (repo / "levels.json").read_text(encoding="utf-8") == "new"
    assert _names(repo) == ["ArknightsGameResource"]


def test_old_with_its_own_file_is_kept_whole(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "avatar").mkdir()
    (repo / "avatar" / "mine.png").write_text("用户自己放的", encoding="utf-8")
    mgr = _manager(repo, monkeypatch, files=("levels.json",))
    mgr._clone_fresh("https://example.invalid/repo.git")
    assert (repo / "levels.json").read_text(encoding="utf-8") == "new"
    backup = next(p for p in repo.parent.iterdir() if ".bak-" in p.name)
    assert (backup / "avatar" / "mine.png").is_file()
    assert (backup / "levels.json").read_text(encoding="utf-8") == "old"


def test_unreadable_old_is_kept(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """旧目录读不全就不知道有没有独有文件，不能删。"""
    mgr = _manager(repo, monkeypatch, files=("levels.json",))

    def denied(_top: str, *, onerror: Any) -> Any:
        onerror(PermissionError("拒绝访问"))
        return iter(())

    monkeypatch.setattr("wwr.resources.manager.os.walk", denied)
    mgr._clone_fresh("https://example.invalid/repo.git")
    assert (repo / "levels.json").read_text(encoding="utf-8") == "new"
    assert _names(repo) == ["ArknightsGameResource", "ArknightsGameResource.bak"]


@pytest.mark.skipif(shutil.which("git") is None, reason="没装 git")
def test_real_git_clone(repo: Path, tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    origin.mkdir()
    (origin / "levels.json").write_text("new", encoding="utf-8")
    ident = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for args in (("init", "-q"), ("add", "."), (*ident, "commit", "-q", "-m", "x")):
        subprocess.run(["git", "-C", str(origin), *args], check=True, capture_output=True)
    mgr = ResourceManager(repo=str(repo))
    mgr._clone_fresh(origin.as_uri())
    assert (repo / "levels.json").read_text(encoding="utf-8") == "new"
    assert (repo / ".git").is_dir()

    shutil.rmtree(repo / ".git", onexc=lambda f, p, _e: (os.chmod(p, stat.S_IWRITE), f(p)))
    with pytest.raises(RuntimeError, match="git clone 失败"):  # 真的下载失败
        mgr._clone_fresh((tmp_path / "missing").as_uri())
    assert mgr.is_present()
