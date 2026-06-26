#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中间步骤④：拿工具A产出的 prompt 真实调用大模型，输出各块 JSON。

- 模型/key 从「使用者自己的环境」读取（环境变量 / 同目录 .env），不随工具分发。
- 复用项目 unit_test.json_extract 抠 JSON（容错 ```json fence / reasoning）。
用法: python run_llm.py            # 跑 llm_io/prompts/*.txt → llm_outputs/*.json
"""
import json
import re
import sys
import time
from pathlib import Path
from typing import Optional

import requests


def extract_json(text: str) -> Optional[dict]:
    """从 LLM 返回里抠出第一个完整 JSON 对象（容错 ```json fence / 前后废话）。"""
    candidates = []
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    if m:
        candidates.append(m.group(1))
    # 平衡括号扫描：从第一个 { 起，跟踪字符串/转义找配对 }
    start = text.find("{")
    if start != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidates.append(text[start:i + 1])
                        break
    for c in candidates:
        try:
            return json.loads(c)
        except json.JSONDecodeError:
            continue
    return None

PROMPTS = Path(__file__).parent / "llm_io" / "prompts"
OUT = Path(__file__).parent / "llm_outputs"


def load_llm_config() -> dict:
    """读取 LLM 配置。**key 绝不随工具分发**，必须由使用者自己的环境提供。

    查找优先级：环境变量 LLM_API_KEY > RULETEST_ENV 指定的 .env > 脚本同目录 .env。
    都找不到就明确报错退出，不会去碰任何写死的本机路径。
    """
    import os
    cfg = {}
    candidates = []
    if os.environ.get("RULETEST_ENV"):
        candidates.append(os.environ["RULETEST_ENV"])
    candidates.append(str(Path(__file__).parent / ".env"))   # 同目录 .env（默认不存在）
    for p in candidates:
        if Path(p).exists():
            for line in Path(p).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break
    key = os.environ.get("LLM_API_KEY") or cfg.get("LLM_API_KEY")
    if not key:
        sys.exit(
            "未找到 LLM_API_KEY。请用以下任一方式提供（key 不写进本工具）：\n"
            "  1) export LLM_API_KEY=你的key\n"
            "  2) 在本脚本同目录放一个 .env，内含 LLM_API_KEY=...\n"
            "  3) export RULETEST_ENV=/你的/.env"
        )
    base = (os.environ.get("LLM_BASE_URL") or cfg.get(
        "LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")).rstrip("/")
    return {
        "api_key": key,
        "model": os.environ.get("LLM_MODEL_NAME") or cfg.get("LLM_MODEL_NAME", "qwen3.7-plus"),
        "url": f"{base}/chat/completions",
    }


def call_llm(prompt: str, conf: dict, retries: int = 2) -> str:
    body = {
        "model": conf["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.2,
    }
    headers = {"Authorization": f"Bearer {conf['api_key']}", "Content-Type": "application/json"}
    last = None
    for attempt in range(retries + 1):
        try:
            r = requests.post(conf["url"], headers=headers, json=body, timeout=300)
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        except Exception as e:        # 网络/超时可重试，区别于业务错误
            last = e
            if attempt < retries:
                time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"LLM 调用失败（已重试 {retries} 次）: {last}")


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompts", default=str(PROMPTS))
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    prompts_dir = Path(a.prompts)
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    conf = load_llm_config()

    files = sorted(prompts_dir.glob("*.prompt.txt"),
                   key=lambda p: int(p.stem.split("-")[1].split(".")[0]))
    print(f"模型 {conf['model']} | {len(files)} 个 chunk | 输出 {out_dir}\n")
    ok = 0
    for pf in files:
        cid = pf.stem.replace(".prompt", "")
        t0 = time.time()
        try:
            raw = call_llm(pf.read_text(encoding="utf-8"), conf)
            (out_dir / f"{cid}.raw.txt").write_text(raw, encoding="utf-8")   # 先存盘，防解析失败白跑
            data = extract_json(raw)
            if not data:
                raise ValueError("返回里没抠到合法 JSON（raw 已存盘可离线重试）")
            (out_dir / f"{cid}.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            n = len(data.get("test_methods") or [])
            print(f"[OK]   {cid}: {n} 个 @Test  ({time.time()-t0:.0f}s)")
            ok += 1
        except Exception as e:
            print(f"[FAIL] {cid}: {e}  ({time.time()-t0:.0f}s)")
    print(f"\n成功 {ok}/{len(files)} 块 → {out_dir}")


if __name__ == "__main__":
    main()
