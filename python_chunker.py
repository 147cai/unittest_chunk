# -*- coding: utf-8 -*-
"""Python AST 确定性 chunker —— 按动态策略把 Java 类的方法切成多个 chunk。

不调用 LLM；javalang 解析后按 4 条规则切分，每个 chunk 后续作为一次
ut_chunk_test_generator LLM 调用的输入。

切分规则（按优先级递减）：
    1. 类方法数 ≤ ``small_class_threshold`` → 不切，整类 1 chunk
    2. 单方法行数 > ``large_method_line_threshold`` 或圈复杂度
       > ``complexity_threshold`` → 该方法独占 chunk
    3. 行数 ≤ ``trivial_method_line_threshold`` 的方法（getter/setter/
       简单 helper）允许打包至 ``trivial_methods_per_chunk`` 个/chunk
    4. 其余普通方法按 ``target_methods_per_chunk`` 切

所有阈值均从 config 读取，函数签名只接受默认兜底值 —— 不硬编码业务参数。
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import javalang
from javalang.tree import MethodDeclaration

logger = logging.getLogger("python_chunker")


# ── 数据结构 ─────────────────────────────────────────────────────────────

@dataclass
class MethodInfo:
    """单方法元信息（chunker 内部 + 后续 method_source_reader 都用）。"""
    name: str
    signature: str          # 形如 "public UmsAdmin register(UmsAdminParam param)"
    return_type: str
    parameters: List[Dict[str, str]] = field(default_factory=list)
    annotations: List[str] = field(default_factory=list)
    modifiers: List[str] = field(default_factory=list)
    start_line: int = 0
    end_line: int = 0
    line_count: int = 0
    complexity: int = 1     # 圈复杂度估算
    is_trivial: bool = False  # getter/setter / 短小 helper

    @property
    def fqn_method_part(self) -> str:
        """用于日志：方法名（不含类）。"""
        return self.name


@dataclass
class ChunkSpec:
    """单个 chunk —— 一次 LLM 调用的输入边界。"""
    chunk_id: str
    class_fqn: str
    class_file: str
    methods: List[MethodInfo]
    estimated_output_lines: int   # 预估 LLM 输出测试代码行数
    reason: str                    # 切分依据，便于调试

    @property
    def method_count(self) -> int:
        return len(self.methods)


# ── 配置读取（不硬编码业务参数） ────────────────────────────────────────

_DEFAULTS = {
    "small_class_threshold": 4,
    "target_methods_per_chunk": 4,
    "large_method_line_threshold": 100,
    "complexity_threshold": 10,
    "trivial_method_line_threshold": 5,
    "trivial_methods_per_chunk": 8,
    "max_chunk_output_lines": 400,
    "estimated_lines_per_method": 70,   # 平均每被测方法生成约 70 行测试代码
}


def _resolve_cfg(config: Optional[Dict[str, Any]]) -> Dict[str, int]:
    """从 config.yaml.chunking 段取值；缺失字段走兜底默认。"""
    chunking = ((config or {}).get("chunking") or {})
    out = {}
    for k, v in _DEFAULTS.items():
        raw = chunking.get(k, v)
        try:
            out[k] = int(raw)
        except (TypeError, ValueError):
            out[k] = v
    return out


def _estimate_method_output(m: "MethodInfo", est_per_method: int) -> int:
    """估算单个被测方法将生成的测试代码行数（② 体积装箱用）。

    trivial 方法断言简单按 20 行；普通方法 = 基础量 + 方法自身规模
    （方法越长/分支越多，需要的测试越多）—— 让大方法在装箱时占更多体积，
    避免"4 个大方法挤一块导致 LLM 输出撑爆/截断"。
    """
    if m.is_trivial:
        return 20
    return est_per_method + m.line_count


# ── javalang 解析 + 圈复杂度估算 ─────────────────────────────────────────

# 控制流关键字 → 每命中一次圈复杂度 +1
_COMPLEXITY_PATTERNS = [
    re.compile(r"\bif\b"),
    re.compile(r"\belse\s+if\b"),
    re.compile(r"\bcase\s+"),
    re.compile(r"\bfor\b"),
    re.compile(r"\bwhile\b"),
    re.compile(r"\bcatch\b"),
    re.compile(r"\?\s*[^:]"),     # 三元运算 ?:
    re.compile(r"\&\&"),
    re.compile(r"\|\|"),
]


def _estimate_complexity(method_body_text: str) -> int:
    """对方法源文本做简单正则计数估算圈复杂度（McCabe）。
    不追求绝对准确，足够分流"复杂方法独占 chunk"决策即可。"""
    if not method_body_text:
        return 1
    score = 1
    for pat in _COMPLEXITY_PATTERNS:
        score += len(pat.findall(method_body_text))
    return score


def _method_end_line(lines: List[str], start_line: int) -> int:
    """从方法声明行按花括号配对找方法体结束行；无方法体（接口/抽象）按分号收尾。"""
    depth = 0
    seen_open = False
    for i in range(start_line - 1, len(lines)):
        for ch in lines[i]:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth == 0:
                    return i + 1
        if not seen_open and ";" in lines[i]:
            return i + 1
    return len(lines)


def _type_to_str(type_node) -> str:
    if type_node is None:
        return "void"
    name = getattr(type_node, "name", None) or str(type_node)
    args = getattr(type_node, "arguments", None)
    if args:
        inner = ", ".join(
            _type_to_str(a.type) if hasattr(a, "type") and a.type else "?"
            for a in args
        )
        name = f"{name}<{inner}>"
    dims = getattr(type_node, "dimensions", None) or []
    return name + "[]" * len(dims)


def _build_signature(node: MethodDeclaration) -> str:
    modifiers = " ".join(sorted(node.modifiers)) if node.modifiers else ""
    ret = _type_to_str(node.return_type) if node.return_type else "void"
    params = ", ".join(
        f"{_type_to_str(p.type)} {p.name}" for p in node.parameters
    )
    sig = f"{ret} {node.name}({params})"
    return f"{modifiers} {sig}".strip()


def parse_class_methods(class_file: str) -> List[MethodInfo]:
    """解析 Java 类文件，返回所有方法的元信息列表。

    跳过 private 但保留 protected（unit test 可能需要测 protected helper）；
    完全忽略 ``@Override`` 链上的 ``equals/hashCode/toString``（Lombok 生成或继承的，无测试价值）。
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

    skip_names = {"equals", "hashCode", "toString"}
    methods: List[MethodInfo] = []
    for _, node in tree.filter(MethodDeclaration):
        if node.position is None:
            continue
        if node.name in skip_names:
            continue
        # private 方法不直接测，但保留信息（可能被公共方法间接覆盖）
        # 这里仍然加入，由后续是否生成测试由 dependency_mapper 决策
        start = node.position.line
        end = _method_end_line(lines, start)
        body_text = "\n".join(lines[start - 1 : end])
        line_count = end - start + 1
        complexity = _estimate_complexity(body_text)
        params = [
            {"type": _type_to_str(p.type), "name": p.name}
            for p in node.parameters
        ]
        ret = _type_to_str(node.return_type) if node.return_type else "void"
        annotations = [f"@{a.name}" for a in (node.annotations or [])]
        methods.append(
            MethodInfo(
                name=node.name,
                signature=_build_signature(node),
                return_type=ret,
                parameters=params,
                annotations=annotations,
                modifiers=sorted(node.modifiers) if node.modifiers else [],
                start_line=start,
                end_line=end,
                line_count=line_count,
                complexity=complexity,
                is_trivial=False,  # 由 chunker 主入口按配置判定
            )
        )

    return methods


# ── 切分主入口 ──────────────────────────────────────────────────────────

def chunk_methods(
    class_fqn: str,
    class_file: str,
    methods: List[MethodInfo],
    config: Optional[Dict[str, Any]] = None,
) -> List[ChunkSpec]:
    """把方法列表按动态策略切成多个 chunk。

    输入的 methods 是 ``parse_class_methods`` 的输出；本函数纯结构变换，
    不再触碰文件系统。返回的 chunks 保留输入顺序（同源文件中相邻的方法
    倾向同 chunk，方便共享 fixture 上下文）。

    Args:
        class_fqn: 被测类全限定名（仅用于 chunk_id 和日志）
        class_file: 类源文件绝对路径（写入 ChunkSpec.class_file 透传给下游）
        methods: 待切分方法列表
        config: 完整 config 字典；缺失字段走 ``_DEFAULTS`` 兜底

    Returns:
        按上述规则切分后的 ChunkSpec 列表。空 methods 返回空列表。
    """
    if not methods:
        return []

    cfg = _resolve_cfg(config)
    small_thr = cfg["small_class_threshold"]
    target = cfg["target_methods_per_chunk"]
    large_line_thr = cfg["large_method_line_threshold"]
    complexity_thr = cfg["complexity_threshold"]
    trivial_line_thr = cfg["trivial_method_line_threshold"]
    trivial_per_chunk = cfg["trivial_methods_per_chunk"]
    max_output = cfg["max_chunk_output_lines"]
    est_per_method = cfg["estimated_lines_per_method"]
    # ② 体积装箱开关：默认开启（温和增强，小方法行为不变，仅大方法提前切）
    pack_by_volume = bool(
        ((config or {}).get("chunking") or {}).get("pack_by_volume", True)
    )

    # 标注 trivial 标志（方法 ≤ trivial_line_thr 行且不复杂）
    for m in methods:
        m.is_trivial = (
            m.line_count <= trivial_line_thr
            and m.complexity <= 2
            and not m.name.startswith("test")
        )

    # 规则 1：小类不切
    if len(methods) <= small_thr:
        est = sum(est_per_method for _ in methods)
        return [
            ChunkSpec(
                chunk_id=f"{class_fqn}#chunk-1of1",
                class_fqn=class_fqn,
                class_file=class_file,
                methods=list(methods),
                estimated_output_lines=min(est, max_output * 2),
                reason=f"小类不切（方法数 {len(methods)} ≤ {small_thr}）",
            )
        ]

    chunks: List[ChunkSpec] = []
    current_normal: List[MethodInfo] = []
    current_trivial: List[MethodInfo] = []

    def _flush_normal(reason: str) -> None:
        if not current_normal:
            return
        idx = len(chunks) + 1
        chunks.append(
            ChunkSpec(
                chunk_id=f"{class_fqn}#chunk-{idx}",
                class_fqn=class_fqn,
                class_file=class_file,
                methods=list(current_normal),
                estimated_output_lines=min(
                    sum(_estimate_method_output(x, est_per_method) for x in current_normal),
                    max_output * 2,
                ),
                reason=reason,
            )
        )
        current_normal.clear()

    def _flush_trivial(reason: str) -> None:
        if not current_trivial:
            return
        idx = len(chunks) + 1
        # trivial 方法每个估算 20 行测试代码（断言简单）
        chunks.append(
            ChunkSpec(
                chunk_id=f"{class_fqn}#chunk-{idx}",
                class_fqn=class_fqn,
                class_file=class_file,
                methods=list(current_trivial),
                estimated_output_lines=min(
                    len(current_trivial) * 20, max_output
                ),
                reason=reason,
            )
        )
        current_trivial.clear()

    for m in methods:
        # 规则 2：复杂方法独占
        if m.line_count > large_line_thr or m.complexity > complexity_thr:
            _flush_normal("达到目标方法数")
            _flush_trivial("trivial 打包")
            idx = len(chunks) + 1
            est = max(est_per_method, m.line_count // 2)
            chunks.append(
                ChunkSpec(
                    chunk_id=f"{class_fqn}#chunk-{idx}",
                    class_fqn=class_fqn,
                    class_file=class_file,
                    methods=[m],
                    estimated_output_lines=min(est, max_output * 2),
                    reason=(
                        f"复杂方法独占 (line_count={m.line_count}, "
                        f"complexity={m.complexity})"
                    ),
                )
            )
            continue

        # 规则 3：trivial 方法打包
        if m.is_trivial:
            current_trivial.append(m)
            if len(current_trivial) >= trivial_per_chunk:
                _flush_trivial(f"trivial 打包 ({trivial_per_chunk} 个/chunk)")
            continue

        # 规则 4：普通方法切 —— 体积装箱（达 target 个 或 累计估算超上限，先到先切）
        current_normal.append(m)
        cur_est = sum(_estimate_method_output(x, est_per_method) for x in current_normal)
        if len(current_normal) >= target or (pack_by_volume and cur_est >= max_output):
            reason = (
                f"体积装箱 (累计≈{cur_est}行 ≥ {max_output})"
                if pack_by_volume and cur_est >= max_output
                else f"达到目标方法数 ({target}/chunk)"
            )
            _flush_normal(reason)

    _flush_normal("尾部 chunk")
    _flush_trivial("尾部 trivial chunk")

    # 编号重整：上面用了 len(chunks)+1 但 trivial/normal 交错会有 idx 重复
    # （flush 时 idx 由 len(chunks)+1 推 — flush 顺序保证唯一，无需重整）
    return chunks


# ── 顶层入口（外部调用方使用） ─────────────────────────────────────────

def chunk_class(
    class_fqn: str,
    class_file: str,
    config: Optional[Dict[str, Any]] = None,
) -> List[ChunkSpec]:
    """整合 ``parse_class_methods`` + ``chunk_methods`` 的便捷入口。"""
    methods = parse_class_methods(class_file)
    chunks = chunk_methods(class_fqn, class_file, methods, config)
    logger.info(
        "chunker: %s → %d 方法切成 %d chunks",
        class_fqn, len(methods), len(chunks),
    )
    for c in chunks:
        logger.info(
            "  %s | %d methods | est=%d lines | %s",
            c.chunk_id, c.method_count, c.estimated_output_lines, c.reason,
        )
    return chunks
