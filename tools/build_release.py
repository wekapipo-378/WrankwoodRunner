"""Wrankwood Runner 一键打包：PyInstaller -> release/WrankwoodRunner-v<版本>/，再压同名 zip 并执行自检门禁。

为什么逻辑放在 Python 里：.bat 在中文 Windows 上按 OEM 代码页解析，文件里任何
UTF-8 中文都会让 cmd 拆错行。所以批处理脚本只做纯 ASCII 入口，真实构建逻辑放在这里。

构建产物：
  - WrankwoodRunner.exe（主服务，入口 wwr/cli.py，内置 web/dist 静态前端、wwr/templates、wwr/resources）

缓存说明：
  - 头像模板缓存已改用 SHA-256 内容指纹校验（wwr/resources/manager.py），
    不再需要旧版的 os.utime 时间戳还原 hack。

默认随包带游戏资源（头像、地图、干员表，只带程序用到的，见 wwr/resources/pack.py），
没装 Git 的用户解压就能用。

用法：
    python tools/build_release.py
    python tools/build_release.py --build-web
    python tools/build_release.py --without-resources   # 不带游戏资源
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
PY = ROOT / ".venv" / "Scripts" / "python.exe"
DIST = ROOT / "release"
BUILD = ROOT / "build"
PKG = ROOT / "packaging"
ICON = PKG / "logo.ico"  # exe 图标
WEB_DIR = ROOT / "web"
WEB_DIST = WEB_DIR / "dist"
README = "使用说明.txt"

HIDDEN_IMPORTS: tuple[str, ...] = (
    "fastapi",
    "starlette.routing",
    "starlette.staticfiles",
    "starlette.responses",
    "starlette.middleware.cors",
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "websockets",
    "websockets.legacy",
    "websockets.legacy.server",
    "anyio._backends._asyncio",
    "pydantic",
)


def app_version() -> str:
    """从 wwr/__init__.py 读版本号，产物目录跟着它走。"""
    text = (ROOT / "wwr" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("读不到 wwr/__init__.py 里的 __version__")
    return m.group(1)


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[object], *, cwd: Path = ROOT) -> None:
    log("  > " + " ".join(str(c) for c in cmd))
    subprocess.run([str(c) for c in cmd], cwd=str(cwd), check=True)


def ensure_web_dist(build_web: bool) -> bool:
    """确保 web/dist/index.html 就绪；必要时调用 npm run build。"""
    index_html = WEB_DIST / "index.html"
    if build_web:
        npm = shutil.which("npm.cmd") or shutil.which("npm")
        if not npm:
            raise SystemExit("找不到 npm，无法执行前端构建（请先安装 Node.js 或提前在 web/ 下构建 dist）")
        log("[0/4] 构建前端静态产物 web/dist/")
        run([npm, "run", "build"], cwd=WEB_DIR)
    if index_html.exists():
        return True
    log("[警告] 未检测到 web/dist/index.html，WrankwoodRunner.exe 启动后首页将显示构建提示页。")
    log("       建议先执行 `cd web && npm install && npm run build` 或附加 `--build-web` 参数。")
    return False


def build(stamp: str, *, include_web_dist: bool) -> Path:
    """构建到 build/dist_<stamp>，不碰已有产物。"""
    out = BUILD / f"dist_{stamp}"

    log("[1/3] 构建 WrankwoodRunner.exe（本地服务主程序）")
    main_cmd: list[object] = [
        PY,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onedir",
        "--console",
        "--name",
        "WrankwoodRunner",
        "--icon",
        ICON,
        "--distpath",
        out,
        "--workpath",
        "build/pyinstaller",
        "--paths",
        ".",
        # RapidOCR 的 config.yaml / default_models.yaml / models/*.onnx 是包数据，
        # 不收集的话 exe 里 RapidOCR 初始化失败，会悄悄退回 WinRT OCR（读不出关卡代号）。
        "--collect-data",
        "rapidocr",
    ]

    data_specs: list[tuple[Path, str]] = [
        (ROOT / "wwr" / "resources", "wwr/resources"),
        (ROOT / "wwr" / "templates", "wwr/templates"),
    ]
    if include_web_dist and WEB_DIST.exists():
        data_specs.append((WEB_DIST, "web/dist"))

    for src, dst in data_specs:
        if src.exists():
            main_cmd.extend(["--add-data", f"{src.relative_to(ROOT).as_posix()};{dst}"])

    for mod in HIDDEN_IMPORTS:
        main_cmd.extend(["--hidden-import", mod])

    main_cmd.append("wwr/cli.py")
    run(main_cmd)
    return out


def _copy_ocr_licenses(app: Path) -> None:
    """把 RapidOCR / ONNX Runtime 的许可原文带进包（Apache-2.0 再分发要求）。"""
    from importlib import metadata

    dest = app / "LICENSES"
    dest.mkdir(exist_ok=True)
    for dist_name, prefix in (("rapidocr", "RapidOCR"), ("onnxruntime", "onnxruntime")):
        try:
            dist = metadata.distribution(dist_name)
            for rel in dist.files or ():
                if Path(str(rel)).name in ("LICENSE", "MODEL_LICENSES.md"):
                    src = dist.locate_file(rel)
                    if os.path.isfile(src):
                        shutil.copy2(src, dest / f"{prefix}-{Path(str(rel)).name}")
        except Exception:
            log(f"  [警告] 没取到 {dist_name} 的许可文件，包内 LICENSES/ 可能不全")


def assemble(out: Path, with_resources: bool, app: Path) -> None:
    log(f"[2/3] 组装到 release/{app.name}")
    src_app = out / "WrankwoodRunner"
    if not (src_app / "WrankwoodRunner.exe").exists():
        raise SystemExit(f"构建产物缺失：{src_app / 'WrankwoodRunner.exe'}")

    shutil.copytree(src_app, app, dirs_exist_ok=True)

    readme_src = PKG / README
    if readme_src.exists():
        shutil.copy2(readme_src, app / README)

    notices_src = ROOT / "THIRD_PARTY_NOTICES.txt"
    if notices_src.exists():
        shutil.copy2(notices_src, app / notices_src.name)

    _copy_ocr_licenses(app)

    # out/ 是运行期目录：上次跑过会留下日志、资源备份和 .git，重新组装时清掉
    shutil.rmtree(app / "out", ignore_errors=True)

    axes = app / "axes"
    axes.mkdir(exist_ok=True)

    if with_resources:
        from wwr.resources import manager, pack

        log("[extra] 随包带游戏资源（只带程序用到的头像、地图、干员表、头像缓存）")
        src = pack.PackSources(
            repo=manager.GAME_RESOURCE_ROOT,
            gamedata_root=manager.GAMEDATA_ROOT,
            cache_path=manager.CARD_CACHE_PATH,
        )
        try:
            n = pack.copy_into(str(app / "out"), src)
        except pack.ResourcePackError as exc:
            raise SystemExit(f"游戏资源没带上：{exc}（先在网页里下载资源，或加 --without-resources）") from exc
        log(f"  已带 {n} 个资源文件")


def make_zip(app: Path) -> Path:
    """把成品目录压成同名 zip，放在 release/ 下，方便直接发布。"""
    out = app.parent / f"{app.name}.zip"
    if out.exists():
        out.unlink()
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for base, dirs, files in os.walk(app):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(base, name)
                rel = os.path.relpath(full, app.parent)
                z.write(full, Path(rel).as_posix())
                n += 1
    log(f"[3/3] 打包 {out.name}（{n} 个文件）")
    return out


def selftest(app: Path) -> int:
    log("")
    log(f"自检门禁：release/{app.name}/WrankwoodRunner.exe --selftest")
    try:
        return subprocess.run(
            [str(app / "WrankwoodRunner.exe"), "--selftest"],
            cwd=str(app),
        ).returncode
    except Exception as exc:
        log(f"自检没跑起来：{exc!r}")
        return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wrankwood Runner Release 打包工具")
    ap.add_argument(
        "--without-resources",
        action="store_true",
        help="不随包带游戏资源（默认带头像、地图、干员表）",
    )
    ap.add_argument(
        "--build-web",
        action="store_true",
        help="打包前先在 web/ 目录执行 npm run build 生成静态产物",
    )
    args = ap.parse_args(argv)

    if not PY.exists():
        log("[错误] 找不到 .venv。请先创建虚拟环境并安装依赖：")
        log("        py -3.12 -m venv .venv")
        log("        .venv\\Scripts\\python.exe -m pip install -e .[dev]")
        return 1

    include_web_dist = ensure_web_dist(args.build_web)

    version = app_version()
    app = DIST / f"WrankwoodRunner-v{version}"
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = build(stamp, include_web_dist=include_web_dist)
    assemble(out, not args.without_resources, app)

    size_mb = sum(f.stat().st_size for f in app.rglob("*") if f.is_file()) // 1048576
    log("")
    log(f"完成：release/{app.name}/  （{size_mb} MB，构建目录 build/dist_{stamp}）")
    log(f"  启动：双击 release/{app.name}/WrankwoodRunner.exe（将启动本地 WebUI 服务并自动打开浏览器）")

    zip_path = make_zip(app)
    log(f"  发布包：release/{zip_path.name}（{zip_path.stat().st_size // 1048576} MB）")

    rc = selftest(app)
    if rc != 0:
        log("")
        log("[失败] 打包后自检门禁未全部通过，见上面 FAIL 行。")
        return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
