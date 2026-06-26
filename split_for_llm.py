#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""喂大模型前的「Java 切分 + 取码」独立演示脚本（研究/手动验证用）。

线上 pipeline 把这件事拆成两个模块、各司其职：
    - 切分器 python_chunker.py        → 纯决策：哪些方法分一组 + 各方法行号地址（不碰文件）
    - 取码器 method_source_reader.py  → IO：按行号回源文件抠出每个方法的真实源码

本脚本把这两步串成一个可直接运行的 CLI。其中：
    - 「切分规则」直接 import 线上的 python_chunker —— 零漂移，规则永远和 pipeline 一致；
    - 「取码」逻辑从 method_source_reader 原样内联（仅 20 行，依赖 chunker 的辅助函数）。

用法:
    python split_for_llm.py <Java文件或目录> [--pkg com.x.y] [--out 输出目录] [--preview]

输出:
    <out>/<类名>.llm_input.json   每块含每个方法的【完整源码 source】——即喂大模型前的样子
    <out>/_summary.json           所有类的分组概览
"""
import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

# ── 1) 切分核心 python_chunker.py 已随本工具放在同目录（自包含），仅需 javalang ──
sys.path.insert(0, str(Path(__file__).resolve().parent))
import python_chunker as pc  # noqa: E402

try:
    import javalang
    from javalang.tree import MethodDeclaration
except ImportError:
    sys.exit("缺少依赖 javalang，请先: pip install javalang")


# ── 2) 取码：从 method_source_reader.py 原样内联（复用 chunker 的 _method_end_line）──

def read_all_method_sources(class_file: str, method_names: List[str]) -> Dict[str, str]:
    """读出类文件中指定 method_names 的完整源码（含声明行 + 大括号方法体）。

    重载只取第一个匹配；找不到的方法名映射到空串。
    """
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
        if out[node.name]:           # 重载：已有第一个匹配，跳过
            continue
        start = node.position.line
        end = pc._method_end_line(lines, start)   # 复用切分器的花括号配对收尾
        out[node.name] = "\n".join(lines[start - 1: end])
    return out


def attach_sources(class_file: str, methods) -> List[Dict]:
    """把真实源码贴回 chunker 输出的方法元信息上 —— 即喂大模型的 methods[] 形态。"""
    sources = read_all_method_sources(class_file, [m.name for m in methods])
    return [
        {
            "name": m.name,
            "signature": m.signature,
            "source": sources.get(m.name, ""),   # ← 真实 Java 源码就在这一步贴上
            "line_count": m.line_count,
            "complexity": m.complexity,
            "annotations": m.annotations,
            "is_trivial": m.is_trivial,
        }
        for m in methods
    ]


# ── 3) 串起来：切分 → 取码 → 落盘 ───────────────────────────────────────────

def process_one(java_file: Path, pkg: str, out_dir: Path, preview: bool) -> Dict:
    fqn = f"{pkg}.{java_file.stem}" if pkg else java_file.stem
    methods = pc.parse_class_methods(str(java_file))          # 解析全部可测方法
    chunks = pc.chunk_methods(fqn, str(java_file), methods, config=None)  # 切分决策

    chunk_payload = []
    for c in chunks:
        methods_with_src = attach_sources(str(java_file), c.methods)      # 取码
        chunk_payload.append({
            "chunk_id": c.chunk_id,
            "reason": c.reason,
            "method_count": c.method_count,
            "estimated_output_lines": c.estimated_output_lines,
            "methods": methods_with_src,     # 含完整 source —— 喂大模型前的样子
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

    print(f"[OK] {java_file.name}: {len(methods)} 方法 → {len(chunks)} chunks → {out_file.name}")
    if preview:
        for cp in chunk_payload:
            names = ", ".join(m["name"] for m in cp["methods"])
            print(f"     {cp['chunk_id'].split('#')[-1]:<10} [{cp['reason']}]  {names}")
    return {"file": java_file.name, "methods": len(methods), "chunks": len(chunks)}


def main() -> None:
    ap = argparse.ArgumentParser(description="Java 切分+取码独立演示（喂大模型前的输入）")
    ap.add_argument("path", help="单个 .java 文件，或包含 .java 的目录")
    ap.add_argument("--pkg", default="", help="类所在包名（用于拼全限定名），可选")
    ap.add_argument("--out", default=str(Path(__file__).parent / "chunk_out"),
                    help="输出目录，默认 脚本目录/chunk_out")
    ap.add_argument("--preview", action="store_true", help="控制台打印每块含哪些方法")
    args = ap.parse_args()

    in_path = Path(args.path)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if in_path.is_dir():
        java_files = sorted(in_path.glob("*.java"))
    elif in_path.suffix == ".java":
        java_files = [in_path]
    else:
        sys.exit(f"输入既不是 .java 文件也不是目录: {in_path}")
    if not java_files:
        sys.exit(f"没找到 .java 文件: {in_path}")

    summary = []
    for jf in java_files:
        try:
            summary.append(process_one(jf, args.pkg, out_dir, args.preview))
        except Exception as e:   # 解析失败也记录，不静默吞
            print(f"[FAIL] {jf.name}: {type(e).__name__}: {e}")
            summary.append({"file": jf.name, "error": f"{type(e).__name__}: {e}"})

    (out_dir / "_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n汇总: {out_dir / '_summary.json'}")


if __name__ == "__main__":
    main()
