# Java 测试切分小工具

把一个 Java 类按方法切成多个「块（chunk）」，每块作为一次大模型调用的输入边界，
用于自动生成单元测试。本目录提供两层能力：

- **【基础】切分**：只看 Java 类，输出「方法怎么分组 + 每个方法的源码」。自包含，任何机器装个 `javalang` 就能跑。
- **【进阶】端到端生成测试**：切分 → 取调用上下文 → 组装 prompt → 喂大模型 → 拼成完整测试类。依赖 RuleTest 项目 + 大模型 API。

---

## 一、环境准备

```bash
pip install javalang        # 基础切分必需
pip install requests        # 仅进阶第④步（调大模型）需要
```

所有工具均为自包含，无需外部项目依赖。Python 3.6 用户需额外安装 `dataclasses` backport：

```bash
pip install dataclasses     # Python 3.6 才需要，3.7+ 自带
```

---

## 二、文件清单

| 文件                         | 作用                               | 是否自包含          |
| -------------------------- | -------------------------------- | -------------- |
| `python_chunker.py`        | 切分核心（4 条规则，纯决策）                  | 是              |
| `method_source_reader.py`  | 取码 + 调用上下文提取（内联模块）               | 是（仅需 javalang） |
| `test_class_assembler.py`  | 拼接器核心（确定性字符串拼接，零 LLM）            | 是（纯 stdlib）    |
| `split_for_llm.py`         | **基础切分工具**：切分 + 取码，输出含源码的 JSON   | 是（仅需 javalang） |
| `prepare_llm_input.py`     | 进阶①②：切分 + 取码 + 组装 prompt（带调用上下文） | 是（仅需 javalang） |
| `run_llm.py`               | 进阶④：拿 prompt 调大模型，输出各块 JSON      | 自包含（需 API key） |
| `assemble_from_outputs.py` | 进阶⑤：把各块 JSON 拼成完整 `XxxTest.java` | 是（纯 stdlib）    |
| `examples/`                | 示例 Java 类                        | —              |

---

## 三、基础用法（只看切分结果）

```bash
# 切单个类
python3 split_for_llm.py examples/OmsPortalOrderServiceImpl.java \
    --pkg com.macro.mall.portal.service.impl --preview

# 切一个目录下所有 .java
python3 split_for_llm.py <某目录> --pkg com.x.y
```

输出到 `chunk_out/<类名>.llm_input.json`，每块包含每个方法的：方法名、签名、**完整源码**、行号区间、复杂度。
加 `--preview` 会在终端打印每块含哪些方法。

---

## 四、进阶用法（端到端生成测试类）

```bash
# ① 切分 + 取码 + 组装 prompt（自动带「调用上下文」）
python3 prepare_llm_input.py examples/OmsPortalOrderServiceImpl.java \
    --pkg com.macro.mall.portal.service.impl --junit 4
#   产出 llm_io/prompts/chunk-*.prompt.txt

# ② 把每个 prompt 喂大模型，返回的 JSON 存到 llm_outputs/chunk-N.json
#    用自带的 run_llm.py（key 从你自己的环境读，见下方「安全说明」）：
export LLM_API_KEY=你的key        # 或在本目录放一个 .env
python3 run_llm.py --prompts llm_io/prompts --out llm_outputs

# ③ 把各块 JSON 拼成 1 个完整可编译的测试类
python3 assemble_from_outputs.py llm_outputs \
    --pkg com.macro.mall.portal.service.impl \
    --test-class OmsPortalOrderServiceImplTest \
    --target-simple OmsPortalOrderServiceImpl --junit 4
#   产出 OmsPortalOrderServiceImplTest.java
```

要点：**N 个块 → N 个 JSON（喂大模型得到）→ 拼成 1 个测试类**。切分本身不产 Java 代码，只产「分组 + 行号地址」；源码是取码步骤按行号抠出来的。

---

## 五、当前切分规则（`python_chunker.py`）

切分分两个阶段。

### 阶段 1：解析

javalang 解析整个类，逐方法提取元信息：

- **跳过** `equals` / `hashCode` / `toString`（无测试价值）；
- private 方法**保留**；
- 算出每个方法的行号区间、行数、**圈复杂度**（数 `if / else if / case / for / while / catch / ?: / && / ||`，基数 1）。

### 阶段 2：切分（4 条规则，按源码顺序遍历）

| 规则               | 触发条件                                                                       | 动作                                                                                  |
| ---------------- | -------------------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| **1 小类不切**       | 方法数 ≤ `small_class_threshold`（默认 4）                                        | 整类 1 块                                                                              |
| **2 复杂方法独占**     | 行数 > `large_method_line_threshold`（100） 或 复杂度 > `complexity_threshold`（10） | 该方法单独 1 块                                                                           |
| **3 trivial 打包** | 行数 ≤ 5 且 复杂度 ≤ 2（getter/setter 等）                                          | 最多 `trivial_methods_per_chunk`（8）个/块                                                |
| **4 普通方法**       | 其余                                                                         | 达 `target_methods_per_chunk`（4）个 **或** 累计估算体积 ≥ `max_chunk_output_lines`（400）行，先到先切 |

**本独立工具默认使用 `python_chunker.py` 里写死的内置默认值**（4 / 100 / 10 / 8 / 400 等），不读取任何外部配置文件——可放心分发，不依赖、也不泄露你项目里的 `config.yaml`。（线上 RuleTest pipeline 才会从 `config.yaml` 的 `chunking` 段覆盖这些阈值；本工具如需调阈值，改 `python_chunker.py` 里的 `_DEFAULTS` 即可。）

一句话：**小类整切 → 大/复杂方法独占 → 琐碎方法成批打包 → 其余按数量和体积装箱**，全程保留方法在源码里的出现顺序。

> 注：当前规则只看「方法数 / 行数 / 复杂度 / 是否琐碎」，**不按方法间的调用依赖分组**。私有 helper 可能被切到与其调用者不同的块——进阶工具用「调用上下文」（告诉大模型该私有方法被谁、在哪一行调用）来弥补这一点。

---

## 六、安全说明（分发前必读）

- 本工具**不包含任何 API key**，目录里也没有 `.env`。`run_llm.py` 只在运行时从**使用者自己的环境**读 key，查找顺序：环境变量 `LLM_API_KEY` → `RULETEST_ENV` 指定的 `.env` → 脚本同目录 `.env`（默认不存在）。都没有就明确报错退出。
- 所以**把本目录整个发给别人不会泄露你的 key**。别人要用进阶第④步，需自己 `export LLM_API_KEY=...`。
- 基础切分（`split_for_llm.py`）**完全不联网、不需要 key**。
- 若你在本目录临时放过 `.env` 来测试，**分发前记得删掉**。
