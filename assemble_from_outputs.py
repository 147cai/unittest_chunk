#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工具B：输出拼接器 —— 把各块 LLM 输出 JSON 拼成完整可编译的 XxxTest.java。

对应线上流程第⑤步。【直接复用线上 test_class_assembler.assemble_test_class】，
零漂移、零 LLM 调用，纯确定性字符串拼接。

输入: 一个目录，里面每块一个 LLM 输出 JSON（字段见工具A prompt 末尾的 Schema）。
      文件名随意，按文件名排序决定 @Test 出现顺序。
用法:
    python assemble_from_outputs.py <llm_outputs目录> \\
        --pkg com.x.y --test-class XxxServiceImplTest [--junit 5] [--out 路径]
产出:
    <out>/<TestClass>.java   完整可写入 src/test/java 的测试类
"""
import argparse
import json
from pathlib import Path

# 拼装器已随工具放在同目录（自包含，零外部依赖）。
import test_class_assembler as tca


def main() -> None:
    ap = argparse.ArgumentParser(description="工具B：把各块 LLM 输出 JSON 拼成 XxxTest.java")
    ap.add_argument("outputs_dir", help="存放各块 LLM 输出 JSON 的目录")
    ap.add_argument("--pkg", required=True, help="测试类包名（与被测类同包）")
    ap.add_argument("--test-class", required=True, help="测试类简单名，如 XxxServiceImplTest")
    ap.add_argument("--target-simple", default="", help="被测类简单名，如 XxxServiceImpl")
    ap.add_argument("--junit", type=int, default=5)
    ap.add_argument("--out", default="", help="输出 .java 路径，默认 <outputs_dir>/../<TestClass>.java")
    args = ap.parse_args()

    out_dir = Path(args.outputs_dir)
    json_files = sorted(out_dir.glob("*.json"))
    if not json_files:
        sys.exit(f"目录里没有 LLM 输出 JSON: {out_dir}")

    chunk_outputs = []
    for jf in json_files:
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            sys.exit(f"{jf.name} 不是合法 JSON: {e}")
        chunk_outputs.append(tca.ChunkOutput.from_json(data, fallback_chunk_id=jf.stem))

    asm = tca.assemble_test_class(
        package=args.pkg,
        test_class_name=args.test_class,
        chunk_outputs=chunk_outputs,
        target_class_simple=args.target_simple,
        junit_version=args.junit,
    )

    out_path = Path(args.out) if args.out else out_dir.parent / f"{args.test_class}.java"
    out_path.write_text(asm.java_source, encoding="utf-8")
    print(f"[OK] 拼接 {len(chunk_outputs)} 块 → {out_path}")
    print(f"     @Test 方法数: {asm.test_method_count}")
    if asm.duplicate_test_names:
        print(f"     重名被改: {asm.duplicate_test_names}")
    if asm.lint_fixes:
        print(f"     assembler 自动修复: {len(asm.lint_fixes)} 处")
    if asm.skipped_methods:
        print(f"     跳过的方法: {len(asm.skipped_methods)}")


if __name__ == "__main__":
    main()
