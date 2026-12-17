"""做资源包：把本机 out/ 里程序用到的头像、地图、干员表打成一个 zip，发给没装 Git 的用户导入。

用法（在 WWR 文件夹里）：
    .venv\\Scripts\\python.exe tools\\make_resource_pack.py
    .venv\\Scripts\\python.exe tools\\make_resource_pack.py --out D:\\WWR资源包.zip

做好的包在 out\\WWR资源包_<日期>.zip。用户在网页「设置 → 数据与维护 → 导入资源包」里选它。
做包前先在网页里点「检查更新」，确认本机资源是最新的。
"""

from __future__ import annotations

import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from wwr.resources import manager, pack  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="做 WWR 资源包（头像、地图、干员表）")
    ap.add_argument("--out", help="资源包存到哪（默认 out\\WWR资源包_<日期>.zip）")
    args = ap.parse_args(argv)

    out = args.out or os.path.join(ROOT, "out", f"WWR资源包_{time.strftime('%Y%m%d')}.zip")
    src = pack.PackSources(
        repo=manager.GAME_RESOURCE_ROOT,
        gamedata_root=manager.GAMEDATA_ROOT,
        cache_path=manager.CARD_CACHE_PATH,
    )
    try:
        info = pack.write_pack(out, src)
    except pack.ResourcePackError as exc:
        print(f"[失败] {exc}")
        print("先在网页「设置 → 数据与维护」里下载资源，再做资源包。")
        return 1
    size_mb = os.path.getsize(out) / 1048576
    print(f"资源包做好了：{out}")
    print(f"  {info['files']} 个文件，{size_mb:.0f} MB，资源版本 {str(info['resource_version'])[:12] or '未知'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
