"""资源包（用户 2026-12-17 定）：只带程序用到的文件；导入时检查、解到旁边，全成功才换，失败旧资源不动。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from wwr.resources import pack
from wwr.resources.manager import ResourceManager

CHAR_TABLE = {"char_002_amiya": {"name": "阿米娅"}}


def _make_source(root: Path, *, avatar: str = "new-avatar") -> pack.PackSources:
    """一份本机资源：程序用到的文件 + 程序不读的文件（不该进包）。"""
    repo = root / "ArknightsGameResource"
    (repo / "avatar").mkdir(parents=True)
    (repo / "avatar" / "char_002_amiya.png").write_bytes(avatar.encode())
    (repo / "levels.json").write_text('{"levels": "new"}', encoding="utf-8")
    (repo / "LICENSE").write_text("license", encoding="utf-8")
    (repo / "map.json").write_text("not used", encoding="utf-8")
    (repo / "enemy").mkdir()
    (repo / "enemy" / "e.png").write_bytes(b"not used")
    gamedata = root / "gamedata"
    gamedata.mkdir()
    (gamedata / "character_table.json").write_text(json.dumps(CHAR_TABLE), encoding="utf-8")
    (gamedata / "token_table.json").write_text("{}", encoding="utf-8")
    cache = root / "card_templates_v2.npz"
    cache.write_bytes(b"cache")
    return pack.PackSources(repo=str(repo), gamedata_root=str(gamedata), cache_path=str(cache))


def _target(root: Path) -> tuple[ResourceManager, Path]:
    """导入的一方：已经有一份旧资源（没有 .git）。"""
    repo = root / "ArknightsGameResource"
    (repo / "avatar").mkdir(parents=True)
    (repo / "avatar" / "char_002_amiya.png").write_bytes(b"old-avatar")
    (repo / "levels.json").write_text("old", encoding="utf-8")
    mgr = ResourceManager(
        repo=str(repo),
        gamedata_root=str(root / "gamedata"),
        mapping_path=str(root / "gamedata" / "operator_mapping.json"),
        state_path=str(root / "state.json"),
        card_cache_path=str(root / "card_templates_v2.npz"),
    )
    return mgr, repo


def test_pack_only_has_files_the_program_reads(tmp_path: Path) -> None:
    src = _make_source(tmp_path / "src")
    zip_path = tmp_path / "pack.zip"
    info = pack.write_pack(str(zip_path), src)
    names = sorted(zipfile.ZipFile(zip_path).namelist())
    assert names == [
        "ArknightsGameResource/LICENSE",
        "ArknightsGameResource/avatar/char_002_amiya.png",
        "ArknightsGameResource/levels.json",
        "card_templates_v2.npz",
        "gamedata/character_table.json",
        "gamedata/token_table.json",
        pack.MARKER_NAME,
    ]
    assert info["files"] == len(names)


def test_pack_without_avatars_is_refused(tmp_path: Path) -> None:
    src = _make_source(tmp_path / "src")
    shutil.rmtree(Path(src.repo) / "avatar")
    with pytest.raises(pack.ResourcePackError, match="没有头像"):
        pack.write_pack(str(tmp_path / "pack.zip"), src)
    assert not (tmp_path / "pack.zip").exists()


def test_import_replaces_old_resources(tmp_path: Path) -> None:
    zip_path = tmp_path / "pack.zip"
    pack.write_pack(str(zip_path), _make_source(tmp_path / "src"))
    mgr, repo = _target(tmp_path / "user")

    seen: list[dict[str, object]] = []
    result = mgr.import_pack(str(zip_path), on_progress=seen.append)

    assert result["status"] == "imported", result
    assert (repo / "avatar" / "char_002_amiya.png").read_bytes() == b"new-avatar"
    assert (repo / "levels.json").read_text(encoding="utf-8") == '{"levels": "new"}'
    assert not (repo / "map.json").exists()
    assert (tmp_path / "user" / "card_templates_v2.npz").read_bytes() == b"cache"
    mapping = json.loads((tmp_path / "user" / "gamedata" / "operator_mapping.json").read_text("utf-8"))
    assert mapping["阿米娅"] == "char_002_amiya"
    assert mgr.status()["pack"]["format"] == pack.PACK_FORMAT  # type: ignore[index]
    # 旧资源的文件新的都有 -> 旧的删掉，不留临时目录
    assert sorted(p.name for p in repo.parent.iterdir()) == ["ArknightsGameResource", "card_templates_v2.npz", "gamedata", "state.json"]
    assert seen[-1]["stage"] == "done"


def _assert_untouched(mgr: ResourceManager, repo: Path) -> None:
    assert (repo / "levels.json").read_text(encoding="utf-8") == "old"
    assert (repo / "avatar" / "char_002_amiya.png").read_bytes() == b"old-avatar"
    assert not (repo.parent / "ArknightsGameResource.importing").exists()
    assert not (repo.parent / "gamedata").exists()


def test_broken_zip_keeps_old_resources(tmp_path: Path) -> None:
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"this is not a zip")
    mgr, repo = _target(tmp_path / "user")
    result = mgr.import_pack(str(bad))
    assert result["status"] == "error"
    assert "打不开资源包" in str(result["message"])
    _assert_untouched(mgr, repo)


def test_zip_missing_files_keeps_old_resources(tmp_path: Path) -> None:
    zip_path = tmp_path / "pack.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr(pack.MARKER_NAME, json.dumps({"format": pack.PACK_FORMAT}))
        z.writestr("ArknightsGameResource/levels.json", "{}")
    mgr, repo = _target(tmp_path / "user")
    result = mgr.import_pack(str(zip_path))
    assert result["status"] == "error"
    assert "缺文件" in str(result["message"]) and "avatar" in str(result["message"])
    _assert_untouched(mgr, repo)


def test_zip_that_is_not_a_wwr_pack_is_refused(tmp_path: Path) -> None:
    zip_path = tmp_path / "other.zip"
    with zipfile.ZipFile(zip_path, "w") as z:
        z.writestr("ArknightsGameResource/levels.json", "{}")
    mgr, repo = _target(tmp_path / "user")
    result = mgr.import_pack(str(zip_path))
    assert "不是 WWR 资源包" in str(result["message"])
    _assert_untouched(mgr, repo)


def test_corrupt_file_inside_zip_keeps_old_resources(tmp_path: Path) -> None:
    zip_path = tmp_path / "pack.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:  # 不压缩，好找到头像内容去改
        z.writestr(pack.MARKER_NAME, json.dumps({"format": pack.PACK_FORMAT}))
        z.writestr("ArknightsGameResource/levels.json", "{}")
        z.writestr("ArknightsGameResource/avatar/a.png", "A" * 4000)
        z.writestr("gamedata/character_table.json", "{}")
        z.writestr("gamedata/token_table.json", "{}")
    raw = bytearray(zip_path.read_bytes())
    raw[raw.find(b"A" * 100) + 50] ^= 0xFF  # 头像内容坏了一个字节，CRC 对不上
    zip_path.write_bytes(bytes(raw))
    mgr, repo = _target(tmp_path / "user")
    result = mgr.import_pack(str(zip_path))
    assert result["status"] == "error"
    _assert_untouched(mgr, repo)


def test_unexpected_paths_in_zip_are_not_extracted(tmp_path: Path) -> None:
    zip_path = tmp_path / "pack.zip"
    pack.write_pack(str(zip_path), _make_source(tmp_path / "src"))
    with zipfile.ZipFile(zip_path, "a") as z:
        z.writestr("ArknightsGameResource/avatar/../../evil.txt", "x")
        z.writestr("../evil.txt", "x")
        z.writestr("ArknightsGameResource/map.json", "x")
    mgr, repo = _target(tmp_path / "user")
    assert mgr.import_pack(str(zip_path))["status"] == "imported"
    assert not list(tmp_path.rglob("evil.txt"))
    assert not (repo / "map.json").exists()


def test_import_refused_while_update_running(tmp_path: Path) -> None:
    mgr, repo = _target(tmp_path / "user")
    mgr._async_active = True
    assert mgr.import_pack(str(tmp_path / "x.zip"))["status"] == "busy"
    _assert_untouched(mgr, repo)


def test_copy_into_matches_pack(tmp_path: Path) -> None:
    """发布包里带的资源和资源包是同一份清单。"""
    src = _make_source(tmp_path / "src")
    out = tmp_path / "release" / "out"
    pack.copy_into(str(out), src)
    files = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert files == [
        "ArknightsGameResource/LICENSE",
        "ArknightsGameResource/avatar/char_002_amiya.png",
        "ArknightsGameResource/levels.json",
        f"ArknightsGameResource/{pack.MARKER_NAME}",
        "card_templates_v2.npz",
        "gamedata/character_table.json",
        "gamedata/token_table.json",
    ]


def test_startup_check_skipped_for_pack_resources(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, _repo = _target(tmp_path / "user")
    monkeypatch.setattr(mgr, "_clone_fresh", lambda *_a, **_k: pytest.fail("不该自动下载"))
    result = mgr.update(force=False)
    assert result["status"] == "skipped"
    assert "资源包" in str(result["message"])


def test_startup_check_skipped_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, repo = _target(tmp_path / "user")
    (repo / ".git").mkdir()
    monkeypatch.setattr(ResourceManager, "find_git", staticmethod(lambda: None))
    result = mgr.update(force=False)
    assert result["status"] == "skipped"
    assert "没装 Git" in str(result["message"])


def test_manual_update_without_git_points_to_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mgr, _repo = _target(tmp_path / "user")
    monkeypatch.setattr(ResourceManager, "find_git", staticmethod(lambda: None))
    result = mgr.update(force=True)
    assert result["status"] == "error"
    assert "导入资源包" in str(result["message"])


@pytest.mark.skipif(shutil.which("git") is None, reason="没装 git")
def test_real_clone_only_checks_out_avatars(tmp_path: Path) -> None:
    """装了 Git 的用户也只下程序用到的：根目录文件 + avatar，别的目录不检出。"""
    origin = tmp_path / "origin"
    excel = ("gamedata/excel/character_table.json", "gamedata/excel/token_table.json")
    for rel in ("levels.json", "avatar/a.png", "enemy/e.png", *excel):
        (origin / rel).parent.mkdir(parents=True, exist_ok=True)
        (origin / rel).write_text("{}", encoding="utf-8")
    ident = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for args in (
        ("init", "-q"),
        ("config", "uploadpack.allowFilter", "true"),
        ("add", "."),
        (*ident, "commit", "-q", "-m", "x"),
    ):
        subprocess.run(["git", "-C", str(origin), *args], check=True, capture_output=True)
    repo = tmp_path / "ArknightsGameResource"
    mgr = ResourceManager(repo=str(repo), gamedata_root=str(tmp_path / "gamedata"))
    mgr._clone_fresh(origin.as_uri())
    assert (repo / "levels.json").is_file()
    assert (repo / "avatar" / "a.png").is_file()
    assert not (repo / "enemy").exists()
    assert not (repo / "gamedata").exists()
    mgr._extract_gamedata()  # 干员表不检出，用 git show 现取
    assert os.path.isfile(tmp_path / "gamedata" / "character_table.json")
