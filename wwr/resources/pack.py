"""资源包：程序真正用到的头像、地图、干员表，打成一个 zip 发给没装 Git 的用户（用户 2026-12-17 定）。

同一份清单给两处用：
- ``tools/make_resource_pack.py`` 做资源包、``tools/build_release.py`` 随发布包带资源；
- 网页「导入资源包」读资源包（``ResourceManager.import_pack``）。

只带程序会读的文件：
- ``ArknightsGameResource/avatar/*``（认卡用的头像）、``levels.json``（地图）、``LICENSE``、``version``；
- ``gamedata/character_table.json``、``token_table.json``、``operator_mapping.json``（干员名字表）；
- ``card_templates_v2.npz``（头像识别缓存，指纹对不上程序会自己重建）。
不带 ``.git``、``map.json``、``file_dict.json`` 等程序不读的东西。
"""

from __future__ import annotations

import json
import os
import shutil
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass

PACK_FORMAT = 1
MARKER_NAME = "wwr_resource_pack.json"

REPO_DIR = "ArknightsGameResource"
GAMEDATA_DIR = "gamedata"
AVATAR_PREFIX = f"{REPO_DIR}/avatar/"
REPO_FILES = ("levels.json", "LICENSE", "version")
REPO_REQUIRED = ("levels.json",)
GAMEDATA_FILES = ("character_table.json", "token_table.json", "operator_mapping.json")
GAMEDATA_REQUIRED = ("character_table.json", "token_table.json")
CACHE_NAME = "card_templates_v2.npz"

# 解压后最多多大：正常约 200 MB，超出很多说明不是我们的资源包
MAX_UNPACKED_BYTES = 1 << 30


class ResourcePackError(RuntimeError):
    """资源包不能用（缺文件、损坏、不是资源包）；抛出时本地资源一点没动。"""


@dataclass(frozen=True)
class PackSources:
    """做资源包时去哪里拿文件。"""

    repo: str  # out/ArknightsGameResource
    gamedata_root: str  # out/gamedata
    cache_path: str  # out/card_templates_v2.npz


def collect_entries(src: PackSources) -> list[tuple[str, str]]:
    """列出要打包的文件：``[(本机路径, 包里的路径), ...]``。缺必需文件抛 ``ResourcePackError``。"""
    entries: list[tuple[str, str]] = []
    for name in REPO_FILES:
        path = os.path.join(src.repo, name)
        if os.path.isfile(path):
            entries.append((path, f"{REPO_DIR}/{name}"))
        elif name in REPO_REQUIRED:
            raise ResourcePackError(f"本地资源缺 {name}：{path}")
    avatar_dir = os.path.join(src.repo, "avatar")
    avatars = sorted(n for n in os.listdir(avatar_dir) if os.path.isfile(os.path.join(avatar_dir, n))) if os.path.isdir(avatar_dir) else []
    if not avatars:
        raise ResourcePackError(f"本地资源没有头像：{avatar_dir}")
    entries.extend((os.path.join(avatar_dir, n), AVATAR_PREFIX + n) for n in avatars)
    for name in GAMEDATA_FILES:
        path = os.path.join(src.gamedata_root, name)
        if os.path.isfile(path):
            entries.append((path, f"{GAMEDATA_DIR}/{name}"))
        elif name in GAMEDATA_REQUIRED:
            raise ResourcePackError(f"本地资源缺 {name}：{path}")
    if os.path.isfile(src.cache_path):
        entries.append((src.cache_path, CACHE_NAME))
    return entries


def _resource_version(repo: str) -> str:
    """资源是哪一版：优先 git 提交号，其次 version 文件，都没有返回空串。"""
    head = os.path.join(repo, ".git", "HEAD")
    try:
        with open(head, encoding="utf-8") as fh:
            ref = fh.read().strip()
        if ref.startswith("ref: "):
            with open(os.path.join(repo, ".git", *ref[5:].split("/")), encoding="utf-8") as fh:
                return fh.read().strip()
        return ref
    except OSError:
        pass
    marker = os.path.join(repo, MARKER_NAME)
    try:
        with open(marker, encoding="utf-8") as fh:
            return str(json.load(fh).get("resource_version") or "")
    except (OSError, ValueError, AttributeError):
        pass
    try:
        with open(os.path.join(repo, "version"), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def make_marker(src: PackSources) -> dict[str, object]:
    return {
        "format": PACK_FORMAT,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "resource_version": _resource_version(src.repo),
    }


def write_pack(zip_path: str, src: PackSources) -> dict[str, object]:
    """把程序用到的资源打成 zip。先写到旁边的临时文件，写完才改名。返回资源包信息。"""
    entries = collect_entries(src)
    marker = make_marker(src)
    os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
    partial = f"{zip_path}.writing"
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            z.writestr(MARKER_NAME, json.dumps(marker, ensure_ascii=False, indent=2))
            for path, arc in entries:
                z.write(path, arc)
        os.replace(partial, zip_path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)
    return {**marker, "files": len(entries) + 1}


def copy_into(out_dir: str, src: PackSources) -> int:
    """把同一份清单直接拷到 ``out_dir``（发布包的 out/），返回拷了几个文件。"""
    entries = collect_entries(src)
    for path, arc in entries:
        target = os.path.join(out_dir, *arc.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(path, target)
    with open(os.path.join(out_dir, REPO_DIR, MARKER_NAME), "w", encoding="utf-8") as fh:
        json.dump(make_marker(src), fh, ensure_ascii=False, indent=2)
    return len(entries)


def _allowed(name: str) -> bool:
    """包里这个文件该不该解出来：只认清单上的名字，头像不许带子目录或 ``..``。"""
    if name == MARKER_NAME or name == CACHE_NAME:
        return True
    if name in {f"{REPO_DIR}/{n}" for n in REPO_FILES}:
        return True
    if name in {f"{GAMEDATA_DIR}/{n}" for n in GAMEDATA_FILES}:
        return True
    if name.startswith(AVATAR_PREFIX):
        base = name[len(AVATAR_PREFIX):]
        return bool(base) and "/" not in base and "\\" not in base and base not in (".", "..")
    return False


@dataclass
class UnpackedPack:
    """资源包解到临时目录后的样子。"""

    repo_dir: str  # 新的 ArknightsGameResource（含 MARKER_NAME）
    gamedata: dict[str, bytes]  # 文件名 -> 内容
    cache: bytes | None
    marker: dict[str, object]
    avatar_count: int


def unpack(
    zip_path: str,
    staging_repo: str,
    on_step: Callable[[int, int], None] | None = None,
) -> UnpackedPack:
    """检查资源包并把 ``ArknightsGameResource`` 部分解到 ``staging_repo``（先清空）。

    不对的资源包抛 ``ResourcePackError``，并删掉解了一半的 ``staging_repo``。
    """
    if os.path.exists(staging_repo):
        shutil.rmtree(staging_repo)
    try:
        try:
            z = zipfile.ZipFile(zip_path)
        except (zipfile.BadZipFile, OSError) as exc:
            raise ResourcePackError(f"打不开资源包（不是 zip 或文件损坏）：{exc}") from exc
        with z:
            infos = [i for i in z.infolist() if not i.is_dir() and _allowed(i.filename)]
            names = {i.filename for i in infos}
            if MARKER_NAME not in names:
                raise ResourcePackError("这不是 WWR 资源包（里面没有 wwr_resource_pack.json）")
            missing = [f"{REPO_DIR}/{n}" for n in REPO_REQUIRED if f"{REPO_DIR}/{n}" not in names]
            missing += [f"{GAMEDATA_DIR}/{n}" for n in GAMEDATA_REQUIRED if f"{GAMEDATA_DIR}/{n}" not in names]
            avatar_count = sum(1 for n in names if n.startswith(AVATAR_PREFIX))
            if avatar_count == 0:
                missing.append(AVATAR_PREFIX)
            if missing:
                raise ResourcePackError("资源包缺文件：" + "、".join(missing))
            if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
                raise ResourcePackError("资源包解开后太大，不像 WWR 资源包")
            try:
                marker = json.loads(z.read(MARKER_NAME).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ResourcePackError(f"资源包说明文件坏了：{exc}") from exc
            if not isinstance(marker, dict) or int(marker.get("format") or 0) != PACK_FORMAT:
                raise ResourcePackError("资源包格式版本不对，请用同一版 WWR 做的资源包")

            gamedata: dict[str, bytes] = {}
            cache: bytes | None = None
            total = len(infos)
            try:
                for idx, info in enumerate(infos, 1):
                    name = info.filename
                    data = z.read(info)  # 读的时候核对 CRC，坏了会抛 BadZipFile
                    if name.startswith(f"{GAMEDATA_DIR}/"):
                        gamedata[name[len(GAMEDATA_DIR) + 1:]] = data
                    elif name == CACHE_NAME:
                        cache = data
                    else:
                        rel = name[len(REPO_DIR) + 1:] if name.startswith(f"{REPO_DIR}/") else name
                        target = os.path.join(staging_repo, *rel.split("/"))
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with open(target, "wb") as fh:
                            fh.write(data)
                    if on_step is not None and (idx % 200 == 0 or idx == total):
                        on_step(idx, total)
            except (zipfile.BadZipFile, EOFError) as exc:
                raise ResourcePackError(f"资源包里有文件坏了：{exc}") from exc
            if os.path.getsize(os.path.join(staging_repo, "levels.json")) == 0:
                raise ResourcePackError("资源包里的 levels.json 是空的")
    except BaseException:
        if os.path.exists(staging_repo):
            shutil.rmtree(staging_repo, ignore_errors=True)
        raise
    return UnpackedPack(
        repo_dir=staging_repo,
        gamedata=gamedata,
        cache=cache,
        marker=marker,
        avatar_count=avatar_count,
    )
