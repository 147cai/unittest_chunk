#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Java 方法切分工具 — 纯 CLI 版（无 GUI 依赖，可直接 PyInstaller 打包）。

用法:
    JavaChunkSplitter.exe <Java文件路径> [--pkg 包名]

    # 打包后（EXE 目录下生成 chunk_out/）
    JavaChunkSplitter.exe C:\path\to\Foo.java --pkg com.x.y

    # 开发环境
    python chunk_cli.py examples/OmsPortalOrderServiceImpl.java --pkg com.macro.mall.portal.service.impl
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

# ── PyInstaller 兼容：打包后数据文件在 _MEIPASS ──────────────────────
if getattr(sys, "frozen", False):
    sys.path.insert(0, sys._MEIPASS)
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import python_chunker as pc  # noqa: E402

try:
    import javalang
    from javalang.tree import MethodDeclaration
except ImportError:
    sys.exit("缺少依赖 javalang，请确保打包时包含了 javalang")


# ══════════════════════════════════════════════════════════════════════
# 核心逻辑（与 split_for_llm.py / split_gui.py 一致）
# ══════════════════════════════════════════════════════════════════════

def _get_exe_dir() -> Path:
    """获取 EXE 所在目录（打包后）或脚本所在目录（开发环境）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    else:
        return Path(__file__).resolve().parent


def read_all_method_sources(class_file: str, method_names: List[str]) -> Dict[str, str]:
    src_path = Path(class_file)
    if not src_path.exists():
        raise FileNotFoundError(f"类文件不存在: {class_file}")
    text = src_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    try:
        tree = javalang.parse.parse(text)
    except javalang.parser.JavaSyntaxError as e:
        raise ValueError(f"javalang 解析失败: {class_file} — {e}")

    wanted = set(method_names)
    out: Dict[str, str] = {n: "" for n in method_names}
    for _, node in tree.filter(MethodDeclaration):
        if node.position is None or node.name not in wanted:
            continue
        if out[node.name]:
            continue
        start = node.position.line
        end = pc._method_end_line(lines, start)
        out[node.name] = "\n".join(lines[start - 1: end])
    return out


def attach_sources(class_file: str, methods) -> List[Dict]:
    sources = read_all_method_sources(class_file, [m.name for m in methods])
    return [
        {
            "name": m.name,
            "signature": m.signature,
            "source": sources.get(m.name, ""),
            "line_count": m.line_count,
            "complexity": m.complexity,
            "annotations": m.annotations,
            "is_trivial": m.is_trivial,
        }
        for m in methods
    ]


def process_one(java_file: Path, pkg: str, out_dir: Path) -> Dict:
    fqn = f"{pkg}.{java_file.stem}" if pkg else java_file.stem
    methods = pc.parse_class_methods(str(java_file))
    chunks = pc.chunk_methods(fqn, str(java_file), methods, config=None)

    chunk_payload = []
    for c in chunks:
        methods_with_src = attach_sources(str(java_file), c.methods)
        chunk_payload.append({
            "chunk_id": c.chunk_id,
            "reason": c.reason,
            "method_count": c.method_count,
            "estimated_output_lines": c.estimated_output_lines,
            "methods": methods_with_src,
        })

    result = {
        "file": java_file.name,
        "class_fqn": fqn,
        "total_methods": len(methods),
        "chunk_count": len(chunks),
        "chunks": chunk_payload,
    }
    out_file = out_dir / f"{java_file.stem}.llm_input.json"
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "file": java_file.name,
        "methods": len(methods),
        "chunks": len(chunks),
        "out_file": str(out_file),
        "chunk_payload": chunk_payload,
    }


# ══════════════════════════════════════════════════════════════════════
# 主入口
# ══════════════════════════════════════════════════════════════════════

def main() -> None:
    ap = argparse.ArgumentParser(description="Java 方法切分工具 — CLI 版")
    ap.add_argument("path", help="Java 源文件路径（.java）")
    ap.add_argument("--pkg", default="", help="类所在包名（可选），如 com.macro.mall.portal.service.impl")
    args = ap.parse_args()

    java_file = Path(args.path)
    if not java_file.exists():
        sys.exit(f"错误: 文件不存在 — {args.path}")
    if java_file.suffix.lower() != ".java":
        sys.exit(f"错误: 不是 .java 文件 — {args.path}")

    # 输出到 EXE/脚本 所在目录的 chunk_out/
    out_dir = _get_exe_dir() / "chunk_out"
    out_dir.mkdir(parents=True, exist_ok=True)

    pkg = args.pkg.strip()
    print(f"文件: {java_file.name}")
    print(f"包名: {pkg if pkg else '(未指定)'}")
    print(f"输出: {out_dir}")
    print("—" * 50)

    try:
        r = process_one(java_file, pkg, out_dir)
    except Exception as e:
        sys.exit(f"处理失败: {type(e).__name__}: {e}")

    print(f"方法数: {r['methods']}   →   Chunk 数: {r['chunks']}")
    print(f"JSON 输出: {r['out_file']}")
    print()

    # 打印每个 chunk 的方法列表
    for cp in r["chunk_payload"]:
        names = ", ".join(m["name"] for m in cp["methods"])
        cid = cp["chunk_id"].split("#")[-1]
        print(f"  {cid:<12} [{cp['reason']}]")
        print(f"              方法: {names}")
        print()

    print(f"完成! 输出目录: {out_dir}")


if __name__ == "__main__":
    main()
