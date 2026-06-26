#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工具A：输入准备器 —— 切分 + 取码 + 组装 prompt（验证线上①②）。

全部【直接复用线上 unit_test 包】，零漂移：
    ① 携带调用上下文 = 线上 method_source_reader.attach_call_context
    ② 按体积装箱     = 线上 python_chunker.chunk_methods（默认已开启）
加 --no-call-context 可关掉①，生成"无上下文基线"用于对照。

用法:
    python prepare_llm_input.py <Java文件> --pkg com.x.y [--out 目录] [--no-call-context]
"""
import argparse
import json
from pathlib import Path

# 切分 + 取码 + 调用上下文均从本目录内联模块导入（零外部依赖）。
import python_chunker as pc
from method_source_reader import attach_sources_to_methods, attach_call_context

PROMPT_HEADER = """你是资深 Java 测试工程师。为下面这个类的【本块方法】生成 JUnit{junit} + Mockito 单元测试。
被测类: {fqn}
本块切分依据: {reason}

要求:
- 只为【本块方法】写 @Test；其它方法不在本块职责内。
- 充分覆盖正常/边界/异常分支；mock 外部依赖。
- 私有方法若有【调用上下文】，请参照其真实调用场景来覆盖（构造贴近的入参，或测调用它的公共方法间接覆盖）。
- 严格按文末 JSON Schema 输出，不要输出多余文字。
"""

OUTPUT_SCHEMA = """
## 输出 JSON Schema（必须严格遵守）
{
  "chunk_id": "<本块id>", "class_fqn": "<被测类全限定名>", "test_strategy_used": "inject_mocks_only",
  "class_annotations": ["@RunWith(MockitoJUnitRunner.Silent.class)"],
  "imports": ["org.junit.Test", "..."],
  "fields": [{"name":"xxxMapper","type":"XxxMapper","annotation":"@Mock"}],
  "before_each_body": "",
  "test_methods": [
    {"test_name":"testXxx_normal","target_method":"xxx","scenario":"正常","body":"@Test\\npublic void testXxx_normal(){ ... }","imports_needed":[]}
  ], "skipped_methods": []
}
"""


def render_prompt(chunk, methods_payload, fqn, junit) -> str:
    parts = [PROMPT_HEADER.format(junit=junit, fqn=fqn, reason=chunk.reason)]
    parts.append(f"\n## 本块待测方法（共 {len(methods_payload)} 个）\n")
    for m in methods_payload:
        parts.append(f"### 方法 `{m['name']}`")
        parts.append(f"签名: {m['signature']}  （{m['line_count']} 行, 复杂度 {m['complexity']}）")
        parts.append("源码:\n```java\n" + (m["source"] or "// (未取到源码)") + "\n```")
        # ① 线上 attach_call_context 写入的字段
        ctx = m.get("call_context") or []
        if ctx:
            lines = [f"   - 被 `{c['caller']}` 调用：`{c['call_site']}`" for c in ctx]
            parts.append("【调用上下文】本方法在类内被以下方法调用（测试时参考其调用场景）:\n" + "\n".join(lines))
        parts.append("")
    parts.append(OUTPUT_SCHEMA)
    return "\n".join(parts)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("java_file")
    ap.add_argument("--pkg", default="")
    ap.add_argument("--out", default=str(Path(__file__).parent / "llm_io"))
    ap.add_argument("--junit", type=int, default=5)
    ap.add_argument("--no-call-context", action="store_true", help="关闭①，生成无上下文基线")
    args = ap.parse_args()

    jf = Path(args.java_file)
    fqn = f"{args.pkg}.{jf.stem}" if args.pkg else jf.stem
    out_dir = Path(args.out)
    (out_dir / "prompts").mkdir(parents=True, exist_ok=True)

    methods = pc.parse_class_methods(str(jf))
    chunks = pc.chunk_methods(fqn, str(jf), methods, config=None)   # ② 线上切分（默认开体积装箱）

    manifest = {"class_fqn": fqn, "call_context": not args.no_call_context, "chunks": []}
    for c in chunks:
        payload = attach_sources_to_methods(c.class_file, c.methods)
        if not args.no_call_context:
            payload = attach_call_context(c.class_file, payload)   # ① 线上携带调用上下文
        cid = c.chunk_id.split("#")[-1]
        (out_dir / "prompts" / f"{cid}.prompt.txt").write_text(
            render_prompt(c, payload, fqn, args.junit), encoding="utf-8")
        ctx_cnt = sum(1 for m in payload if m.get("call_context"))
        manifest["chunks"].append({"chunk_id": c.chunk_id, "methods": [m.name for m in c.methods],
                                   "with_context": ctx_cnt})
        print(f"[OK] {cid}: {len(c.methods)} 方法, {ctx_cnt} 带调用上下文")

    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n模式: {'无①基线' if args.no_call_context else '①+②优化'} → {out_dir}")


if __name__ == "__main__":
    main()
