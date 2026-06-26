# -*- coding: utf-8 -*-
"""预读单类内所有方法的源码 —— 一次 javalang 解析全收齐。

替代旧路径中 ut_test_writer ReAct 反复调 ``read_method_source`` 的盲读行为：
pipeline 在 Step 4 调本模块一次，把整个类所有方法的完整源码塞进 chunk 的
``input_data``，LLM 直接拿来用，0 工具调用。
"""

import logging
import re
from pathlib import Path
from typing import Dict, List

import javalang
from javalang.tree import MethodDeclaration, MethodInvocation

from python_chunker import MethodInfo, _method_end_line

logger = logging.getLogger("method_source_reader")


def read_all_method_sources(
    class_file: str,
    method_names: List[str],
) -> Dict[str, str]:
    """读出类文件中指定 method_names 的完整源码（含方法声明行 + 大括号方法体）。

    Args:
        class_file: 被测类源文件绝对路径
        method_names: 需要读取的方法名列表（来自 chunker 输出的 MethodInfo.name）

    Returns:
        ``{method_name: full_source}`` 字典；找不到的方法名映射到空串。
        方法重载只取第一个匹配（与 code_reader.read_method_source 一致）。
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
        if out[node.name]:
            # 重载：已有第一个匹配，跳过
            continue
        start = node.position.line
        end = _method_end_line(lines, start)
        out[node.name] = "\n".join(lines[start - 1 : end])

    missing = [n for n, v in out.items() if not v]
    if missing:
        logger.warning(
            "method_source_reader: 类 %s 中未找到方法 %s",
            class_file, missing,
        )
    return out


def attach_sources_to_methods(
    class_file: str,
    methods: List[MethodInfo],
) -> List[Dict]:
    """把方法源码 attach 到 chunker 输出的 MethodInfo 上，组装成 LLM input 友好格式。

    返回结构与 ``ut_chunk_test_generator.md`` Input Data Schema 中
    ``methods[]`` 数组一一对应：
    ``{name, signature, source, line_count, complexity, annotations}``
    """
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


def _build_call_graph(
    class_file: str,
    method_names: List[str],
) -> Dict[str, List]:
    """提取类内方法调用关系：``{被调方法: [(调用方, 调用点源码行)]}``。

    只统计无限定符 / ``this`` 限定的本类调用（``foo()`` / ``this.foo()``），
    排除外部对象调用（``someService.foo()``）——靠 ``inv.qualifier`` 过滤 +
    ``callee 必须在本类方法名集合里`` 双重保险。javalang 按名字匹配，
    重载/同名会合并，对"提示调用场景"够用（多提示无害）。
    """
    names = set(method_names)
    sources = read_all_method_sources(class_file, method_names)
    graph: Dict[str, List] = {}
    tree = javalang.parse.parse(Path(class_file).read_text(encoding="utf-8"))
    for _, node in tree.filter(MethodDeclaration):
        if node.name not in names:
            continue
        caller_src = sources.get(node.name, "")
        seen = set()
        for _, inv in node.filter(MethodInvocation):
            callee = inv.member
            if (callee in names and callee != node.name
                    and inv.qualifier in ("", "this", None) and callee not in seen):
                seen.add(callee)
                site = next(
                    (ln.strip() for ln in caller_src.splitlines()
                     if re.search(r"\b" + re.escape(callee) + r"\s*\(", ln)),
                    f"{callee}(...)",
                )
                graph.setdefault(callee, []).append((node.name, site))
    return graph


def attach_call_context(
    class_file: str,
    methods_payload: List[Dict],
) -> List[Dict]:
    """给 ``attach_sources_to_methods`` 的输出每个方法补 ``call_context`` 字段。

    ``call_context = [{caller, call_site}]``：该方法在类内被谁、在哪一行调用。
    用途：消除 private helper 被切到独立 chunk 后"丢失调用场景"的问题 ——
    LLM 据此为私有方法构造合理入参，或改测调用它的公共入口间接覆盖。

    解析失败静默返回原 payload（调用上下文是辅助提示，不阻塞生成主流程；
    缺失只是退回"无上下文"的旧行为，不会让 chunk 生成失败）。
    """
    try:
        graph = _build_call_graph(class_file, [m["name"] for m in methods_payload])
    except (FileNotFoundError, ValueError, javalang.parser.JavaSyntaxError) as e:
        logger.warning("attach_call_context: 调用图提取失败，退回无上下文 — %s", e)
        return methods_payload
    for m in methods_payload:
        m["call_context"] = [
            {"caller": c, "call_site": s} for c, s in graph.get(m["name"], [])
        ]
    return methods_payload
