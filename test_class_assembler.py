# -*- coding: utf-8 -*-
"""把多个 chunk 的 LLM JSON 输出合并组装为完整 ``XxxTest.java`` 文件。

替代旧路径中 ut_test_merger 的 LLM 合并行为：纯 Python 字符串拼接，确定性、零 LLM 调用。

合并步骤：
    1. 类级别：合并 class_annotations / imports / fields（按 name 去重）
    2. setUp：拼接所有非空 before_each_body
    3. @Test 方法：按出现顺序保留；重名加 ``_2/_3/...`` 后缀
    4. 输出完整 ``.java`` 文本（含 package + imports + class 头 + fields + setUp + 所有 @Test + class 尾）
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger("test_class_assembler")


# ── 数据结构 ─────────────────────────────────────────────────────────────

@dataclass
class TestMethod:
    """单个 @Test 方法记录（来自 LLM JSON 的 test_methods[]）。"""
    test_name: str
    target_method: str
    scenario: str
    body: str
    imports_needed: List[str] = field(default_factory=list)


@dataclass
class TestField:
    """测试类字段（@Mock / @InjectMocks / @MockBean 等）。"""
    name: str
    type: str
    annotation: str   # 含 @ 前缀


@dataclass
class ChunkOutput:
    """单个 chunk LLM 输出的结构化形式。"""
    chunk_id: str
    class_fqn: str
    test_strategy_used: str
    class_annotations: List[str] = field(default_factory=list)
    imports: List[str] = field(default_factory=list)
    fields: List[TestField] = field(default_factory=list)
    before_each_body: str = ""
    test_methods: List[TestMethod] = field(default_factory=list)
    skipped_methods: List[Dict] = field(default_factory=list)
    notes: str = ""

    @classmethod
    def from_json(cls, data: Dict, fallback_chunk_id: str = "") -> "ChunkOutput":
        """从 LLM 输出的 JSON 字典构造。容错：缺失字段走空默认。"""
        fields_list = [
            TestField(
                name=f.get("name", ""),
                type=f.get("type", ""),
                annotation=f.get("annotation", ""),
            )
            for f in (data.get("fields") or [])
            if f.get("name") and f.get("type")
        ]
        methods_list = [
            TestMethod(
                test_name=m.get("test_name", ""),
                target_method=m.get("target_method", ""),
                scenario=m.get("scenario", ""),
                body=m.get("body", ""),
                imports_needed=m.get("imports_needed", []) or [],
            )
            for m in (data.get("test_methods") or [])
            if m.get("test_name") and m.get("body")
        ]
        return cls(
            chunk_id=data.get("chunk_id") or fallback_chunk_id,
            class_fqn=data.get("class_fqn", ""),
            test_strategy_used=data.get("test_strategy_used", "MOCKITO"),
            class_annotations=data.get("class_annotations") or [],
            imports=data.get("imports") or [],
            fields=fields_list,
            before_each_body=(data.get("before_each_body") or "").strip(),
            test_methods=methods_list,
            skipped_methods=data.get("skipped_methods") or [],
            notes=data.get("notes", ""),
        )


# ── 合并工具 ────────────────────────────────────────────────────────────

def _dedup_preserve_order(items) -> List:
    seen = set()
    out = []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


# 常见 JUnit / Mockito / AssertJ 静态方法白名单 —— 即使 LLM 漏写了 `static ` 前缀
# 也强制识别为静态导入。覆盖 mall 项目实测会用到的所有静态方法。
_STATIC_METHOD_WHITELIST = {
    # Mockito
    "when", "verify", "verifyNoInteractions", "verifyNoMoreInteractions",
    "verifyZeroInteractions", "mock", "spy", "doReturn", "doNothing",
    "doThrow", "doAnswer", "doCallRealMethod", "never", "times", "atLeast",
    "atLeastOnce", "atMost", "only", "reset", "inOrder", "mockStatic",
    # Mockito ArgumentMatchers
    "any", "anyInt", "anyLong", "anyDouble", "anyFloat", "anyByte",
    "anyShort", "anyBoolean", "anyChar", "anyString", "anyList", "anyMap",
    "anySet", "anyCollection", "anyIterable", "anyObject", "argThat", "eq",
    "isNull", "isNotNull", "notNull", "same", "refEq", "matches", "contains",
    "startsWith", "endsWith",
    # JUnit Jupiter Assertions
    "assertEquals", "assertNotEquals", "assertTrue", "assertFalse",
    "assertNull", "assertNotNull", "assertSame", "assertNotSame",
    "assertThrows", "assertDoesNotThrow", "assertArrayEquals", "assertAll",
    "assertLinesMatch", "assertTimeout", "assertTimeoutPreemptively",
    "assertIterableEquals", "assertInstanceOf", "fail",
    # AssertJ
    "assertThat", "catchThrowable", "tuple",
    # Hamcrest
    "is", "not", "equalTo", "nullValue", "notNullValue", "instanceOf",
    "hasSize", "hasItem", "hasItems", "empty", "containsInAnyOrder",
}


def _classify_import(imp: str) -> str:
    """判别 import 字符串是 'static' 还是 'regular'。

    判别优先级（按 Java 命名规范）：
        1. 已有 ``static `` 前缀 → ``static``
        2. 末段在 ``_STATIC_METHOD_WHITELIST`` 内（白名单兜底）→ ``static``
        3. 末段是 ``*`` 通配符：看倒数第二段
           - PascalCase（首字母大写）→ ``static`` (``ClassName.*``)
           - 小写包名 → ``regular`` (``com.x.pkg.*``)
        4. 末段以小写字母开头（Java 方法命名规范是 camelCase）→ ``static``
        5. 其他 → ``regular`` (默认当 class import)
    """
    s = imp.strip()
    if s.startswith("static "):
        return "static"
    parts = s.split(".")
    last = parts[-1]
    if last in _STATIC_METHOD_WHITELIST:
        return "static"
    if last == "*":
        if len(parts) >= 2 and parts[-2] and parts[-2][0].isupper():
            return "static"
        return "regular"
    # Java 类名规范：首字母大写；方法名规范：首字母小写
    if last and last[0].islower():
        return "static"
    return "regular"


# JUnit 5 / Mockito / 常用 Spring Boot Test 注解 + 类 → 完整 FQN
# 用于：assembler 拼装时扫源码自动补缺的 import；pipeline step6 修复也复用。
TEST_FRAMEWORK_IMPORTS: Dict[str, str] = {
    # JUnit 5
    "Test": "org.junit.jupiter.api.Test",
    "BeforeEach": "org.junit.jupiter.api.BeforeEach",
    "AfterEach": "org.junit.jupiter.api.AfterEach",
    "BeforeAll": "org.junit.jupiter.api.BeforeAll",
    "AfterAll": "org.junit.jupiter.api.AfterAll",
    "Disabled": "org.junit.jupiter.api.Disabled",
    "Nested": "org.junit.jupiter.api.Nested",
    "DisplayName": "org.junit.jupiter.api.DisplayName",
    "Tag": "org.junit.jupiter.api.Tag",
    "RepeatedTest": "org.junit.jupiter.api.RepeatedTest",
    "TestInfo": "org.junit.jupiter.api.TestInfo",
    "TestReporter": "org.junit.jupiter.api.TestReporter",
    "Order": "org.junit.jupiter.api.Order",
    "TestMethodOrder": "org.junit.jupiter.api.TestMethodOrder",
    "MethodOrderer": "org.junit.jupiter.api.MethodOrderer",
    "Assertions": "org.junit.jupiter.api.Assertions",
    "Assumptions": "org.junit.jupiter.api.Assumptions",
    "ExtendWith": "org.junit.jupiter.api.extension.ExtendWith",
    "RegisterExtension": "org.junit.jupiter.api.extension.RegisterExtension",
    # JUnit 5 参数化
    "ParameterizedTest": "org.junit.jupiter.params.ParameterizedTest",
    "ValueSource": "org.junit.jupiter.params.provider.ValueSource",
    "CsvSource": "org.junit.jupiter.params.provider.CsvSource",
    "MethodSource": "org.junit.jupiter.params.provider.MethodSource",
    "EnumSource": "org.junit.jupiter.params.provider.EnumSource",
    "NullSource": "org.junit.jupiter.params.provider.NullSource",
    "EmptySource": "org.junit.jupiter.params.provider.EmptySource",
    "Arguments": "org.junit.jupiter.params.provider.Arguments",
    # Mockito
    "Mock": "org.mockito.Mock",
    "InjectMocks": "org.mockito.InjectMocks",
    "Spy": "org.mockito.Spy",
    "Captor": "org.mockito.Captor",
    "ArgumentCaptor": "org.mockito.ArgumentCaptor",
    "ArgumentMatcher": "org.mockito.ArgumentMatcher",
    "ArgumentMatchers": "org.mockito.ArgumentMatchers",
    "Answers": "org.mockito.Answers",
    "InOrder": "org.mockito.InOrder",
    "MockedStatic": "org.mockito.MockedStatic",
    "MockedConstruction": "org.mockito.MockedConstruction",
    "Mockito": "org.mockito.Mockito",
    "MockitoExtension": "org.mockito.junit.jupiter.MockitoExtension",
    "MockitoAnnotations": "org.mockito.MockitoAnnotations",
    "MockitoSettings": "org.mockito.junit.jupiter.MockitoSettings",
    "Strictness": "org.mockito.quality.Strictness",
    # Spring Boot Test
    "SpringBootTest": "org.springframework.boot.test.context.SpringBootTest",
    "AutoConfigureMockMvc": "org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc",
    "MockBean": "org.springframework.boot.test.mock.mockito.MockBean",
    "Autowired": "org.springframework.beans.factory.annotation.Autowired",
    "MockMvc": "org.springframework.test.web.servlet.MockMvc",
    "MockMvcRequestBuilders": "org.springframework.test.web.servlet.request.MockMvcRequestBuilders",
    "MockMvcResultMatchers": "org.springframework.test.web.servlet.result.MockMvcResultMatchers",
    "MediaType": "org.springframework.http.MediaType",
}


# ── JUnit 版本适配（Profile）─────────────────────────────────────────────
# 背景：老 Java 项目（Spring Boot < 2.2）的测试 classpath 只有 JUnit 4 + 旧 Mockito，
# 没有 JUnit Jupiter / mockito-junit-jupiter。若仍按 JUnit 5 生成（org.junit.jupiter.*、
# @ExtendWith(MockitoExtension.class)）会整类编译失败（`package org.junit.jupiter.api
# does not exist`）。这里用 Profile 把"框架习语"按版本集中收口，生成/组装/import 修复
# 全部从 Profile 取值，避免版本假设散落各处。JUnit 5 的 Profile 与历史常量字节级一致。

# JUnit 4 专属的 SimpleName → FQN 覆盖（仅替换 JUnit-core 差异项；Mockito-core、
# Spring Test 注解在两版相同，沿用基表）。
_JUNIT4_NAME_OVERRIDES: Dict[str, str] = {
    "Test": "org.junit.Test",
    "Before": "org.junit.Before",
    "After": "org.junit.After",
    "BeforeClass": "org.junit.BeforeClass",
    "AfterClass": "org.junit.AfterClass",
    "Ignore": "org.junit.Ignore",
    "Assert": "org.junit.Assert",
    "RunWith": "org.junit.runner.RunWith",
    "MockitoJUnitRunner": "org.mockito.junit.MockitoJUnitRunner",
}

# JUnit 5 专属、在 JUnit 4 无等价物的 SimpleName（从 v4 映射表剔除，避免误把
# jupiter 类自动补进 v4 测试类的 import）。
_JUPITER_ONLY_NAMES = frozenset({
    "BeforeEach", "AfterEach", "BeforeAll", "AfterAll", "Disabled",
    "Assertions", "Assumptions", "ExtendWith", "RegisterExtension",
    "MockitoExtension", "MockitoSettings", "Strictness",
    "Nested", "DisplayName", "Tag", "RepeatedTest", "TestInfo", "TestReporter",
    "Order", "TestMethodOrder", "MethodOrderer",
    "ParameterizedTest", "ValueSource", "CsvSource", "MethodSource",
    "EnumSource", "NullSource", "EmptySource", "Arguments",
})


def _build_junit4_framework_imports() -> Dict[str, str]:
    m = {k: v for k, v in TEST_FRAMEWORK_IMPORTS.items() if k not in _JUPITER_ONLY_NAMES}
    m.update(_JUNIT4_NAME_OVERRIDES)
    return m


_JUNIT4_FRAMEWORK_IMPORTS: Dict[str, str] = _build_junit4_framework_imports()


@dataclass(frozen=True)
class JUnitProfile:
    """某个 JUnit 大版本下的测试框架习语集合。所有版本相关取值的唯一来源。"""
    version: int
    framework_imports: Dict[str, str]  # SimpleName → FQN（assembler 自动补 import 用）
    before_anno: str                   # setUp 方法注解 SimpleName：BeforeEach / Before
    mockito_runner_anno: str           # 类级 Mockito 启用注解
    supports_mockito_settings: bool    # 是否支持 @MockitoSettings(LENIENT)（v4 用 Silent runner 代替）


_JUNIT5_PROFILE = JUnitProfile(
    version=5,
    framework_imports=TEST_FRAMEWORK_IMPORTS,
    before_anno="BeforeEach",
    mockito_runner_anno="@ExtendWith(MockitoExtension.class)",
    supports_mockito_settings=True,
)

_JUNIT4_PROFILE = JUnitProfile(
    version=4,
    framework_imports=_JUNIT4_FRAMEWORK_IMPORTS,
    before_anno="Before",
    # Silent：等价于 v5 的 LENIENT，容忍未使用桩（spy/InjectMocks 场景必需）。
    mockito_runner_anno="@RunWith(MockitoJUnitRunner.Silent.class)",
    supports_mockito_settings=False,
)


def junit_profile(version: Optional[int]) -> JUnitProfile:
    """按 JUnit 大版本号取 Profile；None / 非 4 一律按 5（保持历史默认）。"""
    return _JUNIT4_PROFILE if version == 4 else _JUNIT5_PROFILE


def _scan_test_framework_symbols(
    *text_blocks: str, framework_imports: Optional[Dict[str, str]] = None,
) -> Set[str]:
    """扫文本块识别 JUnit/Mockito 框架 SimpleName 引用。

    匹配规则：
    - 注解 `@XxxYyy`（首字母大写）
    - 类型引用 `\\bXxxYyy\\b`（首字母大写，限制在已知映射内）
    """
    fw_imports = framework_imports if framework_imports is not None else TEST_FRAMEWORK_IMPORTS
    found: Set[str] = set()
    if not text_blocks:
        return found
    text = "\n".join(t for t in text_blocks if t)
    # 1. 所有注解
    for m in re.finditer(r"@([A-Z]\w*)", text):
        name = m.group(1)
        if name in fw_imports:
            found.add(name)
    # 2. 类型引用（仅匹配已知映射内的类名，避免误抓业务类型）
    for name in fw_imports:
        if name in found:
            continue
        if re.search(rf"\b{re.escape(name)}\b", text):
            found.add(name)
    return found


def _drop_static_specific_under_wildcard(
    imports: List[str],
) -> Tuple[List[str], List[str]]:
    """若 ``static X.*`` 通配存在，丢弃所有同前缀的具体 ``static X.Y``。

    典型 case（实测会触发编译错）：
        import static org.mockito.Mockito.when;   ← 被通配覆盖
        import static org.mockito.Mockito.verify; ← 被通配覆盖
        import static org.mockito.Mockito.*;      ← 通配
    Java 编译器允许同时存在，但有些场景会触发 ambiguous（如 any() 在
    Mockito.* 和 ArgumentMatchers.* 都存在）。统一去掉具体项更安全。

    同样处理重复行：完全相同的 import 出现多次只保留首个。

    Returns:
        (resolved_imports, dropped_imports)
    """
    wildcards = {
        imp[len("static "):-2]
        for imp in imports
        if imp.startswith("static ") and imp.endswith(".*")
    }
    kept: List[str] = []
    dropped: List[str] = []
    seen: Set[str] = set()
    for imp in imports:
        if imp in seen:
            dropped.append(imp)
            continue
        if imp.startswith("static ") and not imp.endswith(".*"):
            inner = imp[len("static "):]
            parent_parts = inner.split(".")
            if len(parent_parts) > 1:
                parent = ".".join(parent_parts[:-1])
                if parent in wildcards:
                    dropped.append(imp)
                    continue
        seen.add(imp)
        kept.append(imp)
    return kept, dropped


def _resolve_simple_name_conflicts(
    imports: List[str],
) -> Tuple[List[str], List[str]]:
    """同 SimpleName 多 import 时保留首个，剩余丢弃（避免 import 冲突编译错）。

    实测 LLM 在不同 chunk 里给同名类不同包路径（如
    ``com.x.util.JwtTokenUtil`` vs ``com.y.security.JwtTokenUtil``），
    若全部输出会编译失败"reference to JwtTokenUtil is ambiguous"。

    Returns:
        (resolved_imports, dropped_imports)
    """
    seen_simple: Dict[str, str] = {}
    resolved: List[str] = []
    dropped: List[str] = []
    for imp in imports:
        stripped = imp.strip()
        # static import 不参与同名冲突（方法静态导入 + 类导入不会冲突）
        if stripped.startswith("static "):
            resolved.append(stripped)
            continue
        parts = stripped.split(".")
        last = parts[-1] if parts else ""
        if last == "*" or not last:
            resolved.append(stripped)
            continue
        if last in seen_simple:
            if seen_simple[last] != stripped:
                logger.warning(
                    "同名类冲突，丢弃后到 import: %s（已保留 %s）",
                    stripped, seen_simple[last],
                )
                dropped.append(stripped)
            continue
        seen_simple[last] = stripped
        resolved.append(stripped)
    return resolved, dropped


def _normalize_method_body(body: str) -> str:
    """规范化 LLM 输出的方法体：剥离多余前后空白、去除围栏 markdown（如有）。"""
    s = body.strip()
    # 偶发：LLM 把 body 包在 ```java ... ``` 里
    if s.startswith("```"):
        s = re.sub(r"^```[a-z]*\n?", "", s)
        s = re.sub(r"\n?```\s*$", "", s)
    return s.strip()


def _ensure_test_annotation(body: str) -> str:
    """保证方法体首行有 @Test 注解；缺则补上。"""
    if "@Test" in body.splitlines()[0] if body else False:
        return body
    # 简单检测前几行，避免在 method body 内部误判
    head_lines = body.splitlines()[:3]
    if any("@Test" in ln for ln in head_lines):
        return body
    return "@Test\n" + body


# ── 主入口：合并 ────────────────────────────────────────────────────────

@dataclass
class AssembledTestClass:
    """assembler 产物：完整 .java 文本 + 元数据。"""
    test_class_name: str
    package: str
    file_path: str        # 相对路径建议 src/test/java/<pkg_path>/<TestName>.java
    java_source: str
    test_method_count: int
    duplicate_test_names: List[str]   # 去冲突后被重命名的 @Test
    skipped_methods: List[Dict]
    lint_fixes: List[str] = field(default_factory=list)
    """assembler 语义 lint 自动修复的清单（人工可读，用于报告/审计）。"""


def assemble_test_class(
    package: str,
    test_class_name: str,
    chunk_outputs: List[ChunkOutput],
    test_file_path_hint: str = "",
    target_decision: str = "inject_mocks_only",
    target_class_simple: str = "",
    wrapper_methods: Optional[List[Dict]] = None,
    junit_version: int = 5,
) -> AssembledTestClass:
    """合并多个 chunk 的 LLM 输出，生成完整 ``XxxTest.java`` 内容。

    Args:
        package: 测试类包名（与被测类同包，例: com.macro.mall.service.impl）
        test_class_name: 测试类简单名（例: UmsAdminServiceImplTest）
        chunk_outputs: 各 chunk 的结构化输出
        test_file_path_hint: 写入文件路径（仅记录到产物元数据，不影响内容）
        junit_version: 目标项目的 JUnit 大版本（4/5），决定框架习语（默认 5）

    Returns:
        AssembledTestClass，java_source 是完整可写入磁盘的 Java 文件文本。
    """
    if not chunk_outputs:
        raise ValueError("assemble_test_class: chunk_outputs 不能为空")
    profile = junit_profile(junit_version)

    # 1. test_strategy（取第一个非空 chunk 的策略，多 chunk 应一致）
    test_strategy = next(
        (c.test_strategy_used for c in chunk_outputs if c.test_strategy_used),
        "MOCKITO",
    )

    # 2. class 注解去重
    class_annotations = _dedup_preserve_order(
        ann for c in chunk_outputs for ann in c.class_annotations if ann.strip()
    )
    # target_decision=spy 时，setUp 中桩 wrapper 方法会让 Mockito strict 模式抛
    # UnnecessaryStubbingException（某些 @Test 用不到这个桩 → 严格模式视为冗余）。
    # JUnit 5：加 @MockitoSettings(LENIENT)。JUnit 4：无 @MockitoSettings，改用
    # @RunWith(MockitoJUnitRunner.Silent.class)（Silent 即 lenient）确保 spy 桩不报错。
    if target_decision == "spy":
        if profile.supports_mockito_settings:
            lenient_anno = "@MockitoSettings(strictness = Strictness.LENIENT)"
            if not any("MockitoSettings" in a for a in class_annotations):
                class_annotations.append(lenient_anno)
        elif not any("MockitoJUnitRunner" in a for a in class_annotations):
            class_annotations.append(profile.mockito_runner_anno)

    # 3. imports 收集 → 去重 → static 分类 → 同名冲突解决
    all_imports: List[str] = []
    for c in chunk_outputs:
        all_imports.extend(c.imports)
        for m in c.test_methods:
            all_imports.extend(m.imports_needed)
    # 去重
    imports_dedup = _dedup_preserve_order(
        i.strip() for i in all_imports if i and i.strip()
    )
    # 智能识别 static import（LLM 常漏写 `static ` 前缀）
    imports_classified = []
    for imp in imports_dedup:
        kind = _classify_import(imp)
        if kind == "static" and not imp.startswith("static "):
            imports_classified.append(f"static {imp}")
        else:
            imports_classified.append(imp)
    # 同名类冲突解决
    imports, dropped_imports = _resolve_simple_name_conflicts(imports_classified)
    if dropped_imports:
        logger.info("丢弃 %d 个同名冲突 import: %s", len(dropped_imports), dropped_imports)
    # static 通配遮蔽具体项 + 重复行去重
    imports, dropped_static = _drop_static_specific_under_wildcard(imports)
    if dropped_static:
        logger.info(
            "丢弃 %d 个被 static 通配遮蔽或重复的 import: %s",
            len(dropped_static), dropped_static,
        )

    # 自动补 JUnit / Mockito / Spring Boot Test 必需 import：
    # LLM 经常漏写注解 import（如 @BeforeEach 用了但没 import org.junit.jupiter.api.BeforeEach），
    # 这里扫所有 test_methods.body + before_each_body + class_annotations 识别用到的注解和类，
    # 不在 imports 里就自动补上。确定性兜底，不依赖 LLM 修复循环。
    body_text = "\n".join(c.before_each_body or "" for c in chunk_outputs) + "\n"
    body_text += "\n".join(m.body or "" for c in chunk_outputs for m in c.test_methods)
    body_text += "\n" + "\n".join(class_annotations)
    body_text += "\n" + "\n".join(
        f"{f.annotation} {f.type} {f.name};"
        for c in chunk_outputs for f in c.fields
    )
    # assembler 自己会发出 setUp 注解包裹 setUp（见组装段），所以一旦有非空
    # before_each_body 就要把该注解（v5=@BeforeEach / v4=@Before）算进扫描里。
    if any(c.before_each_body and c.before_each_body.strip() for c in chunk_outputs):
        body_text += f"\n@{profile.before_anno}"
    used_framework_simples = _scan_test_framework_symbols(
        body_text, framework_imports=profile.framework_imports,
    )

    imported_simples: Set[str] = set()
    for imp in imports:
        last = imp[len("static "):] if imp.startswith("static ") else imp
        imported_simples.add(last.split(".")[-1])
    added_framework: List[str] = []
    for simple in sorted(used_framework_simples):
        if simple in imported_simples:
            continue
        # Assertions 同名问题：JUnit Assertions 与 AssertJ Assertions 名字相同 → 优先 JUnit
        fqn = profile.framework_imports[simple]
        if fqn in imports:
            continue
        imports.append(fqn)
        imported_simples.add(simple)
        added_framework.append(fqn)
    if added_framework:
        logger.info(
            "assembler 自动补 %d 个 JUnit/Mockito 框架 import: %s",
            len(added_framework), added_framework,
        )

    # 4. fields 去重（按 name 去重，保留首次出现的类型和注解）
    lint_fixes: List[str] = []
    seen_field_names: Set[str] = set()
    fields_merged: List[TestField] = []
    for c in chunk_outputs:
        for f in c.fields:
            if f.name in seen_field_names:
                continue
            seen_field_names.add(f.name)
            fields_merged.append(f)

    # 4.1 [C3] 按 target_decision 强制纠正 target 字段注解
    # 不信 LLM 给的字段注解 —— 即使 prompt 写得再清楚，LLM 还是会自由发挥。
    # 这里 Python 兜底：被测类同名字段（type == target_class_simple）按决策强制标注。
    if target_class_simple:
        target_field_idx = None
        for i, f in enumerate(fields_merged):
            type_simple = (f.type or "").split("<")[0].split(".")[-1].replace("[]", "").strip()
            if type_simple == target_class_simple:
                target_field_idx = i
                break
        if target_field_idx is not None:
            f = fields_merged[target_field_idx]
            expected_anno = "@Spy @InjectMocks" if target_decision == "spy" else "@InjectMocks"
            cur_anno = (f.annotation or "").strip()
            if cur_anno != expected_anno:
                fields_merged[target_field_idx] = TestField(
                    name=f.name, type=f.type, annotation=expected_anno,
                )
                lint_fixes.append(
                    f"target 字段 {f.name} 注解 '{cur_anno}' → '{expected_anno}'"
                    f"（target_decision={target_decision}）"
                )
        elif target_decision == "spy":
            fields_merged.append(TestField(
                name="target", type=target_class_simple, annotation="@Spy @InjectMocks",
            ))
            lint_fixes.append(
                f"补全缺失的 target 字段：@Spy @InjectMocks {target_class_simple} target"
            )
        # 若 target_decision == "spy"，确保 imports 含 org.mockito.Spy
        if target_decision == "spy":
            if "org.mockito.Spy" not in imports:
                imports.append("org.mockito.Spy")

    # 5. before_each_body 拼接（多 chunk 的非空 body 串联）+ 整行去重
    # 多个 chunk 各自写 setUp 时常重复同一条 stub（如 5 个 chunk 都桩 getCacheService），
    # 直接拼会变成 5 行一模一样的 doReturn → 编译过但测试更乱。这里做整行级别去重，
    # 保留首次出现的语句（包含注释）。
    raw_before_blocks = [
        c.before_each_body for c in chunk_outputs if c.before_each_body.strip()
    ]
    before_blocks: List[str] = []
    seen_lines: Set[str] = set()
    for blk in raw_before_blocks:
        kept_lines: List[str] = []
        for ln in blk.splitlines():
            normalized = ln.strip()
            # 空行和注释行不去重（保留可读性）
            if not normalized or normalized.startswith("//") or normalized.startswith("/*"):
                kept_lines.append(ln)
                continue
            if normalized in seen_lines:
                continue
            seen_lines.add(normalized)
            kept_lines.append(ln)
        if kept_lines:
            before_blocks.append("\n".join(kept_lines))

    # 5.1 [C3] target_decision="spy" 时，确保 setUp 桩了所有 wrapper 方法
    # 即使 LLM 在 chunk 的 before_each_body 里没写，这里 Python 补齐。
    if target_decision == "spy" and wrapper_methods:
        # 找 target 字段名（默认 'target'，但 LLM 可能起别的名）
        target_name = "target"
        if target_class_simple:
            for f in fields_merged:
                type_simple = (f.type or "").split("<")[0].split(".")[-1].replace("[]", "").strip()
                if type_simple == target_class_simple:
                    target_name = f.name
                    break
        # 收集已存在的桩
        existing_stubs = "\n".join(before_blocks)
        added_stub_lines: List[str] = []
        for w in wrapper_methods:
            wm_name = w.get("name", "")
            if not wm_name:
                continue
            stub_re = re.compile(
                rf"doReturn\s*\([^)]+\)\s*\.when\s*\(\s*{re.escape(target_name)}\s*\)\s*\.\s*{re.escape(wm_name)}\s*\("
            )
            if stub_re.search(existing_stubs):
                continue
            # 推断对应 mock 字段名（通过返回类型匹配）
            return_type = w.get("return_type", "")
            return_simple = return_type.split("<")[0].split(".")[-1].replace("[]", "").strip()
            mock_name = ""
            for f in fields_merged:
                if (f.annotation or "").startswith("@Mock"):
                    type_simple = (f.type or "").split("<")[0].split(".")[-1].replace("[]", "").strip()
                    if type_simple == return_simple:
                        mock_name = f.name
                        break
            if not mock_name:
                # 没找到对应 @Mock 字段：自动生成一个 mock 名（首字母小写）
                mock_name = return_simple[:1].lower() + return_simple[1:] if return_simple else "mockReturn"
                # 加一个 @Mock 字段兜底
                if not any(ff.name == mock_name for ff in fields_merged):
                    fields_merged.insert(0, TestField(
                        name=mock_name, type=return_simple, annotation="@Mock",
                    ))
                    lint_fixes.append(
                        f"补全缺失的 @Mock 字段：@Mock {return_simple} {mock_name}（用于桩 {wm_name}()）"
                    )
            added_stub_lines.append(
                f"doReturn({mock_name}).when({target_name}).{wm_name}();"
            )
        if added_stub_lines:
            before_blocks.append("// 自动补：桩 wrapper 方法\n" + "\n".join(added_stub_lines))
            lint_fixes.append(
                f"在 setUp 自动补 {len(added_stub_lines)} 条 wrapper 桩：{[s.split('.')[-1].split('(')[0] for s in added_stub_lines]}"
            )

    # 6. @Test 方法收集 + 重名重命名
    test_methods_merged: List[TestMethod] = []
    name_count: Dict[str, int] = {}
    duplicate_renamed: List[str] = []
    skipped: List[Dict] = []
    for c in chunk_outputs:
        for m in c.test_methods:
            cleaned_body = _normalize_method_body(m.body)
            cleaned_body = _ensure_test_annotation(cleaned_body)
            original_name = m.test_name
            cnt = name_count.get(original_name, 0)
            if cnt > 0:
                new_name = f"{original_name}_{cnt + 1}"
                # 把 body 里的方法名也替换（简单正则按方法签名匹配）
                cleaned_body = re.sub(
                    rf"\b{re.escape(original_name)}\s*\(",
                    f"{new_name}(",
                    cleaned_body,
                    count=1,
                )
                duplicate_renamed.append(f"{original_name} → {new_name}")
                final_name = new_name
            else:
                final_name = original_name
            name_count[original_name] = cnt + 1
            test_methods_merged.append(
                TestMethod(
                    test_name=final_name,
                    target_method=m.target_method,
                    scenario=m.scenario,
                    body=cleaned_body,
                )
            )
        skipped.extend(c.skipped_methods)

    # 7. 组装 .java 文件
    src_lines: List[str] = []
    src_lines.append(f"package {package};")
    src_lines.append("")

    # imports
    # 区分 static / regular，static 排在最后（Java 习惯反过来，但生成代码不影响编译）
    regular_imports = [i for i in imports if not i.startswith("static ")]
    static_imports = [i for i in imports if i.startswith("static ")]
    for imp in regular_imports:
        src_lines.append(f"import {imp};")
    if static_imports:
        src_lines.append("")
        for imp in static_imports:
            src_lines.append(f"import {imp};")
    src_lines.append("")

    # class 头 + 注解
    for ann in class_annotations:
        src_lines.append(ann)
    src_lines.append(f"public class {test_class_name} {{")
    src_lines.append("")

    # fields
    for f in fields_merged:
        src_lines.append(f"    {f.annotation}")
        src_lines.append(f"    private {f.type} {f.name};")
        src_lines.append("")

    # before_each
    if before_blocks:
        src_lines.append(f"    @{profile.before_anno}")
        src_lines.append("    public void setUp() {")
        for blk in before_blocks:
            for ln in blk.splitlines():
                src_lines.append(f"        {ln}")
        src_lines.append("    }")
        src_lines.append("")

    # @Test methods（每个 body 已含 @Test 注解 + public void）
    for m in test_methods_merged:
        for ln in m.body.splitlines():
            src_lines.append(f"    {ln}" if ln else "")
        src_lines.append("")

    src_lines.append("}")
    src_lines.append("")

    java_source = "\n".join(src_lines)

    # 8. [C4] 语义 lint：检测 when(field)./do*().when(field) 模式
    # 字段必须是 @Spy（或 @Spy @InjectMocks）才能被 Mockito stub，
    # 否则运行时 NotAMockException。检出后自动升级注解。
    java_source, extra_fixes = _lint_mock_stubbing_misuse(java_source, fields_merged)
    if extra_fixes:
        lint_fixes.extend(extra_fixes)

    return AssembledTestClass(
        test_class_name=test_class_name,
        package=package,
        file_path=test_file_path_hint,
        java_source=java_source,
        test_method_count=len(test_methods_merged),
        duplicate_test_names=duplicate_renamed,
        skipped_methods=skipped,
        lint_fixes=lint_fixes,
    )


def _lint_mock_stubbing_misuse(
    java_source: str,
    fields: List[TestField],
) -> Tuple[str, List[str]]:
    """检测 stub @InjectMocks（非 @Spy）的典型误用，发现则自动升级注解为 @Spy @InjectMocks。

    检测模式：
    - `when(<name>)...` 但不是 `when(<name>.someMethod())`（即直接 stub 实例本身）
    - `doReturn(...)/doThrow/doNothing/doAnswer(...).when(<name>)...`

    其中 <name> 是测试类字段。如果该字段当前是纯 @InjectMocks（无 @Spy）→ 升级。

    Returns: (修改后的 java_source, 修复说明列表)
    """
    fixes: List[str] = []
    if not fields:
        return java_source, fixes

    # 字段名 → 索引（仅关心当前是 @InjectMocks 且无 @Spy 的字段）
    inject_mocks_only: Dict[str, int] = {}
    for i, f in enumerate(fields):
        anno = (f.annotation or "").strip()
        if "@InjectMocks" in anno and "@Spy" not in anno:
            inject_mocks_only[f.name] = i
    if not inject_mocks_only:
        return java_source, fixes

    # 检测两种典型误用模式
    misused_names: Set[str] = set()
    for name in inject_mocks_only:
        # `do(Return|Throw|Nothing|Answer).....when(name).method(`
        do_pattern = re.compile(
            rf"do(?:Return|Throw|Nothing|Answer)\s*\([^;]*?\)\s*\.\s*when\s*\(\s*{re.escape(name)}\s*\)"
        )
        if do_pattern.search(java_source):
            misused_names.add(name)
            continue
        # `when(name).method(` （直接 stub 实例，对 @InjectMocks 也会炸）
        when_pattern = re.compile(
            rf"\bwhen\s*\(\s*{re.escape(name)}\s*\)\s*\."
        )
        if when_pattern.search(java_source):
            misused_names.add(name)

    if not misused_names:
        return java_source, fixes

    # 升级注解：@InjectMocks → @Spy\n    @InjectMocks（保持原有缩进逻辑由 assembler 处理）
    new_source = java_source
    for name in misused_names:
        # 找该字段在源码中的声明行，把 `@InjectMocks` 换成 `@Spy\n    @InjectMocks`
        # 字段段格式（由 assembler 生成）：
        #     @InjectMocks
        #     private TypeName name;
        field_re = re.compile(
            rf"(@InjectMocks\s*\n\s*private\s+\S+\s+{re.escape(name)}\s*;)"
        )
        m = field_re.search(new_source)
        if m:
            replaced = m.group(1).replace("@InjectMocks", "@Spy\n    @InjectMocks", 1)
            new_source = new_source.replace(m.group(1), replaced, 1)
            fixes.append(
                f"lint 升级：字段 {name} 被 stub（when/doReturn）→ 注解 @InjectMocks 自动升级为 @Spy + @InjectMocks"
            )
            # 补 import org.mockito.Spy
            if "import org.mockito.Spy;" not in new_source:
                new_source = re.sub(
                    r"(import org\.mockito\.InjectMocks;)",
                    r"\1\nimport org.mockito.Spy;",
                    new_source, count=1,
                )

    return new_source, fixes


# ── 单方法重新生成（编译修复用） ───────────────────────────────────────

def replace_test_method_in_source(
    java_source: str,
    test_method_name: str,
    new_body: str,
) -> Optional[str]:
    """在已组装好的 ``.java`` 文本中按方法名定位 @Test 方法并替换其方法体。

    用于 Step 7 编译修复：只重生成失败的一个 @Test，其他保留。

    Args:
        java_source: 已组装的 .java 完整文本
        test_method_name: 要替换的方法名（无括号）
        new_body: 新方法体（含 @Test 注解 + public void <name>(...) { ... }）

    Returns:
        替换后的完整 .java 文本；找不到方法返回 None。
    """
    lines = java_source.splitlines()
    # 找方法声明所在行（含可能在上一行的 @Test 注解）
    sig_pattern = re.compile(
        rf"\b(public|protected|private)\s+void\s+{re.escape(test_method_name)}\s*\("
    )
    start_idx = None
    for i, ln in enumerate(lines):
        if sig_pattern.search(ln):
            start_idx = i
            # 回退把上方的 @Test 注解也一起替换（最多回退 3 行）
            for back in range(1, 4):
                j = i - back
                if j < 0:
                    break
                stripped = lines[j].strip()
                if stripped.startswith("@"):
                    start_idx = j
                else:
                    break
            break

    if start_idx is None:
        logger.warning("replace_test_method: 未找到方法 %s", test_method_name)
        return None

    # 找方法结束 } —— 从 start_idx 开始花括号配对
    depth = 0
    seen_open = False
    end_idx = None
    for k in range(start_idx, len(lines)):
        for ch in lines[k]:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth == 0:
                    end_idx = k
                    break
        if end_idx is not None:
            break

    if end_idx is None:
        logger.warning("replace_test_method: 未找到方法 %s 的结束 }", test_method_name)
        return None

    # 缩进：原方法行的缩进
    indent_match = re.match(r"^(\s*)", lines[start_idx])
    indent = indent_match.group(1) if indent_match else "    "

    # new_body 加缩进
    new_body_lines = [
        f"{indent}{ln}" if ln else ""
        for ln in _normalize_method_body(new_body).splitlines()
    ]

    return "\n".join(lines[:start_idx] + new_body_lines + lines[end_idx + 1 :])
