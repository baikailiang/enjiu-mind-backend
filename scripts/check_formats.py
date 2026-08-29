"""
文档解析自检：看当前环境的 docling 到底认哪些格式，以及给定文件能不能真的解析出来。

必须在**装了 docling 的那个环境**里跑（也就是跑 celery worker 的环境），
API 进程的环境不一定有。

用法：
    # 只看当前 docling 支持哪些输入格式，不需要样本文件
    python scripts/check_formats.py --list

    # 拿真实文件试解析（可以给文件，也可以给目录）
    python scripts/check_formats.py 样本/微信聊天记录导出操作指南.docx
    python scripts/check_formats.py 样本目录/

解析产物写到临时目录，跑完自动删，不会碰 uploads/ 和 parsed/。
"""
import argparse
import shutil
import sys
import tempfile
import time
from pathlib import Path

# 允许直接 python scripts/check_formats.py 执行
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.services.document_formats import (  # noqa: E402
    DOCLING_FORMAT_NAMES,
    SUPPORTED_EXTENSIONS,
    rejection_reason,
)


def _require_docling() -> bool:
    """在没装 docling 的环境里跑是最常见的误用，给一句人话而不是抛栈。"""
    try:
        import docling  # noqa: F401
    except ModuleNotFoundError:
        print(
            "当前 Python 环境没有 docling，本脚本必须在跑 celery worker 的那个环境里执行。\n"
            f"  当前解释器: {sys.executable}\n"
            "  安装: pip install docling==2.121.0"
        )
        return False
    return True


def cmd_list() -> int:
    """打印 docling 实际拥有的 InputFormat 成员，以及我们声明要用的那些的匹配情况。"""
    if not _require_docling():
        return 1

    from docling.datamodel.base_models import InputFormat

    import docling

    version = getattr(docling, "__version__", "未知")

    all_members = sorted(m.name for m in InputFormat)
    print(f"docling 版本: {version}")
    print(f"该版本全部 InputFormat 成员（{len(all_members)} 个）:")
    print("  " + ", ".join(all_members))
    print()

    print("本项目声明要启用的格式:")
    missing = []
    for name in DOCLING_FORMAT_NAMES:
        ok = getattr(InputFormat, name, None) is not None
        print(f"  {'[ok]' if ok else '[--]'} {name}")
        if not ok:
            missing.append(name)
    print()

    print(f"上传接口放行的扩展名（{len(SUPPORTED_EXTENSIONS)} 个）:")
    print("  " + " ".join(sorted(SUPPORTED_EXTENSIONS)))
    print()

    if missing:
        print(
            "注意：以上打 [--] 的格式当前 docling 不认识，"
            "document_parser 会跳过它们并在 worker 日志里告警。\n"
            "  对应扩展名虽然能通过上传校验，但解析阶段会失败——"
            f"建议从 DOCLING_FORMAT_NAMES 里去掉：{', '.join(missing)}"
        )
        return 1

    print("声明的格式当前 docling 全部支持。")
    return 0


def cmd_parse(targets: list[str]) -> int:
    if not _require_docling():
        return 1

    from app.services import document_parser

    files: list[Path] = []
    for target in targets:
        path = Path(target)
        if path.is_dir():
            files.extend(sorted(p for p in path.rglob("*") if p.is_file()))
        elif path.is_file():
            files.append(path)
        else:
            print(f"跳过（不存在）: {target}")

    if not files:
        print("没有可试的文件")
        return 1

    workdir = Path(tempfile.mkdtemp(prefix="fmtcheck_"))
    failed = 0
    try:
        for path in files:
            reason = rejection_reason(path.name)
            if reason:
                print(f"[跳过] {path.name}\n        上传校验就会拒绝：{reason}")
                continue

            started = time.time()
            try:
                result = document_parser.parse_document(
                    path, workdir / path.stem
                )
            except Exception as exc:  # noqa: BLE001 - 自检脚本要把失败原因原样打出来
                failed += 1
                print(f"[失败] {path.name}\n        {type(exc).__name__}: {exc}")
                continue

            elapsed = time.time() - started
            preview = " ".join(result.markdown.split())[:80]
            print(
                f"[成功] {path.name}  {elapsed:.1f}s  "
                f"markdown {len(result.markdown)} 字符  图片 {len(result.image_paths)} 张"
            )
            print(f"        开头: {preview or '(空)'}")
            if not result.markdown.strip():
                print("        ! 解析没报错但正文是空的，多半是扫描件缺 OCR 依赖")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print()
    print(f"失败 {failed} 个" if failed else "全部成功")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("targets", nargs="*", help="要试解析的文件或目录")
    parser.add_argument(
        "--list", action="store_true", dest="list_formats",
        help="只列出当前 docling 支持的输入格式",
    )
    args = parser.parse_args()

    if args.list_formats:
        return cmd_list()
    if not args.targets:
        parser.print_help()
        return 1
    return cmd_parse(args.targets)


if __name__ == "__main__":
    raise SystemExit(main())
