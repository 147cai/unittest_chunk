#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Java 方法切分工具 — 可打包为 exe 的 GUI + CLI 双模式入口。

- **双击运行**：弹出 tkinter 窗口，选 Java 文件 → 填包名 → 输出 JSON
- **命令行运行**：行为与 split_for_llm.py 完全一致
- **拖放运行**：把 .java 文件拖到 exe 图标上，自动打开 GUI 并预填路径

用法:
    JavaChunkSplitter.exe                                          # GUI 模式
    JavaChunkSplitter.exe Foo.java                                 # 拖放：GUI 预填路径
    JavaChunkSplitter.exe Foo.java --pkg com.x.y --preview         # CLI 模式
    JavaChunkSplitter.exe dir/ --pkg com.x.y                       # CLI 目录批量
"""

import argparse
import json
import os
import sys
import traceback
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
# 核心逻辑（与 split_for_llm.py 一致）
# ══════════════════════════════════════════════════════════════════════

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
# CLI 模式
# ══════════════════════════════════════════════════════════════════════

def cli_main() -> None:
    ap = argparse.ArgumentParser(description="Java 切分+取码（喂大模型前的输入）")
    ap.add_argument("path", help="单个 .java 文件，或包含 .java 的目录")
    ap.add_argument("--pkg", default="", help="类所在包名（用于拼全限定名），可选")
    ap.add_argument("--out", default="chunk_out", help="输出目录，默认 ./chunk_out")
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
            r = process_one(jf, args.pkg, out_dir)
            print(f"[OK] {r['file']}: {r['methods']} 方法 → {r['chunks']} chunks → {r['out_file']}")
            if args.preview:
                for cp in r["chunk_payload"]:
                    names = ", ".join(m["name"] for m in cp["methods"])
                    cid = cp["chunk_id"].split("#")[-1]
                    print(f"     {cid:<10} [{cp['reason']}]  {names}")
        except Exception as e:
            print(f"[FAIL] {jf.name}: {type(e).__name__}: {e}")
            summary.append({"file": jf.name, "error": f"{type(e).__name__}: {e}"})

    summary_file = out_dir / "_summary.json"
    summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n汇总: {summary_file}")


# ══════════════════════════════════════════════════════════════════════
# GUI 模式（tkinter）
# ══════════════════════════════════════════════════════════════════════

def _has_cli_args() -> bool:
    """检测是否以 CLI 模式运行：sys.argv 中包含 --xxx 标志或 -h。"""
    cli_flags = {"--pkg", "--out", "--preview", "--help", "-h"}
    return bool(cli_flags & set(sys.argv[1:]))


def _is_java_file_arg() -> bool:
    """检测 sys.argv[1] 是否像拖放来的 .java 文件路径（无 CLI 标志）。"""
    if len(sys.argv) < 2:
        return False
    p = sys.argv[1]
    return p.lower().endswith(".java") and not p.startswith("-")


def gui_main(prefill_path: str = "") -> None:
    """启动 tkinter GUI。"""
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title("Java 方法切分工具")
    root.resizable(True, True)
    root.geometry("700x520")
    root.minsize(550, 400)

    # ── 样式 ──
    style = ttk.Style()
    style.theme_use("clam")

    # ── 标题 ──
    title = ttk.Label(root, text="Java 方法切分工具 — 生成 LLM 输入 JSON",
                      font=("Microsoft YaHei", 11, "bold"))
    title.pack(pady=(12, 8))

    # ── 文件选择行 ──
    file_frame = ttk.Frame(root)
    file_frame.pack(fill="x", padx=16, pady=4)
    ttk.Label(file_frame, text="Java 源文件:", width=12).pack(side="left")
    file_var = tk.StringVar(value=prefill_path)
    file_entry = ttk.Entry(file_frame, textvariable=file_var)
    file_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def browse_file():
        path = filedialog.askopenfilename(
            title="选择 Java 源文件",
            filetypes=[("Java 文件", "*.java"), ("所有文件", "*.*")],
        )
        if path:
            file_var.set(path)

    ttk.Button(file_frame, text="浏览...", command=browse_file, width=8).pack(side="right")
    ttk.Label(root, text="提示：也可以把 .java 文件直接拖到本程序的图标上",
              foreground="gray").pack(anchor="w", padx=28)

    # ── 包名 ──
    pkg_frame = ttk.Frame(root)
    pkg_frame.pack(fill="x", padx=16, pady=4)
    ttk.Label(pkg_frame, text="包名(可选):", width=12).pack(side="left")
    pkg_var = tk.StringVar()
    pkg_entry = ttk.Entry(pkg_frame, textvariable=pkg_var)
    pkg_entry.pack(side="left", fill="x", expand=True)
    ttk.Label(pkg_frame, text="如 com.macro.mall.service.impl",
              foreground="gray").pack(side="left", padx=(6, 0))

    # ── 预览 ──
    opt_frame = ttk.Frame(root)
    opt_frame.pack(fill="x", padx=16, pady=4)
    preview_var = tk.BooleanVar(value=True)
    ttk.Checkbutton(opt_frame, text="在输出区显示每个 chunk 的方法列表", variable=preview_var).pack(anchor="w")

    # ── 输出目录 ──
    out_frame = ttk.Frame(root)
    out_frame.pack(fill="x", padx=16, pady=4)
    ttk.Label(out_frame, text="输出目录:", width=12).pack(side="left")
    out_var = tk.StringVar(value=str(Path.cwd() / "chunk_out"))
    out_entry = ttk.Entry(out_frame, textvariable=out_var)
    out_entry.pack(side="left", fill="x", expand=True)

    def browse_out():
        path = filedialog.askdirectory(title="选择输出目录")
        if path:
            out_var.set(path)

    ttk.Button(out_frame, text="浏览...", command=browse_out, width=8).pack(side="right", padx=(6, 0))

    # ── 执行按钮 ──
    btn_frame = ttk.Frame(root)
    btn_frame.pack(fill="x", padx=16, pady=8)
    run_btn = ttk.Button(btn_frame, text="开始切分", width=20)
    run_btn.pack()

    # ── 输出区域 ──
    out_label = ttk.Label(root, text="输出：", font=("Microsoft YaHei", 9, "bold"))
    out_label.pack(anchor="w", padx=16)

    text_frame = ttk.Frame(root)
    text_frame.pack(fill="both", expand=True, padx=16, pady=(2, 12))
    output_text = tk.Text(text_frame, wrap="word", font=("Consolas", 9),
                          bg="#1e1e1e", fg="#d4d4d4", insertbackground="white")
    output_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=output_text.yview)
    output_text.configure(yscrollcommand=output_scroll.set)
    output_text.pack(side="left", fill="both", expand=True)
    output_scroll.pack(side="right", fill="y")

    # 配置 tag 样式
    output_text.tag_configure("ok", foreground="#4ec94e")
    output_text.tag_configure("fail", foreground="#f44747")
    output_text.tag_configure("info", foreground="#569cd6")
    output_text.tag_configure("dim", foreground="#888888")

    def log(tag: str, msg: str) -> None:
        output_text.insert("end", msg + "\n", tag)
        output_text.see("end")

    def clear_output() -> None:
        output_text.delete("1.0", "end")

    def do_split() -> None:
        clear_output()
        java_path = file_var.get().strip()
        if not java_path:
            messagebox.showwarning("提示", "请先选择或输入 Java 源文件路径")
            return
        jf = Path(java_path)
        if not jf.exists():
            messagebox.showerror("错误", f"文件不存在:\n{java_path}")
            return
        if jf.suffix.lower() != ".java":
            messagebox.showerror("错误", f"不是 .java 文件:\n{java_path}")
            return

        pkg = pkg_var.get().strip()
        out_dir = Path(out_var.get().strip())

        log("info", f"文件: {jf.name}")
        log("info", f"包名: {pkg if pkg else '(未指定)'}")
        log("info", f"输出: {out_dir}")
        log("info", "—" * 50)

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            r = process_one(jf, pkg, out_dir)
        except Exception:
            log("fail", f"✗ 处理失败: {traceback.format_exc()}")
            messagebox.showerror("错误", f"处理失败:\n{traceback.format_exc()}")
            return

        log("ok", f"✓ {r['file']}: {r['methods']} 个方法 → {r['chunks']} 个 chunk")
        log("ok", f"  JSON 已输出到: {r['out_file']}")
        log("info", "")

        if preview_var.get():
            for cp in r["chunk_payload"]:
                names = ", ".join(m["name"] for m in cp["methods"])
                cid = cp["chunk_id"].split("#")[-1]
                has_src = sum(1 for m in cp["methods"] if m["source"])
                log("info", f"  {cid:<10} [{cp['reason']}]")
                log("dim", f"           方法: {names}")
                log("dim", f"           源码覆盖率: {has_src}/{len(cp['methods'])}")
                log("dim", "")

        log("ok", f"✓ 完成! 输出目录: {out_dir}")
        messagebox.showinfo("完成",
                            f"切分完成!\n\n"
                            f"文件: {jf.name}\n"
                            f"方法数: {r['methods']}\n"
                            f"Chunk 数: {r['chunks']}\n\n"
                            f"JSON 输出: {r['out_file']}")

    run_btn.configure(command=do_split)

    # ── 启动 ──
    root.mainloop()


# ══════════════════════════════════════════════════════════════════════
# 入口
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    if _has_cli_args():
        # 显式 CLI 模式（带 --pkg / --preview / -h 等）
        cli_main()
    elif _is_java_file_arg():
        # 拖放 .java 文件到 exe → GUI 预填路径
        gui_main(prefill_path=sys.argv[1])
    else:
        gui_main()
