"""资源管理器自愈：目录在但没有 .git 时挪走再克隆，而不是永远报错。"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_clone_fresh_renames_leftover_without_git(tmp_path: Path) -> None:
    from waa.resources.manager import ResourceManager

    repo = tmp_path / "ArknightsGameResource"
    repo.mkdir()
    (repo / "levels.json").write_text("{}", encoding="utf-8")

    mgr = ResourceManager(repo=str(repo))
    with pytest.raises(RuntimeError) as excinfo:
        mgr._clone_fresh("https://example.invalid/repo.git")

    # 绝不该再是「已存在但不是 git 仓库」——残留目录应被挪成 .bak-* 再克隆
    assert "不是 git 仓库" not in str(excinfo.value)
    assert any(p.name.startswith("ArknightsGameResource.bak-") for p in tmp_path.iterdir())
