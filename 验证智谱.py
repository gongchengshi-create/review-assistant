"""一键验证智谱连接：填好 Key 后跑一下，看通不通、哪个模型能用。

用法
    python 验证智谱.py                 # 用 .env 里已保存的 Key 测试
    python 验证智谱.py 你的Key          # 临时测一个新 Key（会问是否保存）
    python 验证智谱.py --models        # 只列出候选模型，不发请求

它做的事：
    1. 读 .env（没有就用你传的 Key）
    2. 依次试几个候选模型，测通一个就停，并记住它
    3. 把结果写回 .env，页面启动后直接使用
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"
DEFAULT_BASE = "https://open.bigmodel.cn/api/paas/v4"
CANDIDATES = ["glm-4-flash", "glm-4.5-flash", "glm-4-air", "glm-4-plus", "glm-4.6", "glm-4"]


def read_env() -> dict:
    data = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            data[key.strip()] = value.strip()
    return data


def write_env(data: dict) -> None:
    lines = [
        "# 智谱开放平台密钥（open.bigmodel.cn → API Key）",
        "# 本文件是本机的，不要提交到公开仓库、不要发群里",
        f"ZHIPU_KEY={data.get('ZHIPU_KEY', '')}",
    ]
    if data.get("ZHIPU_MODEL"):
        lines.append(f"# 上次测通的模型，程序会用这个")
        lines.append(f"ZHIPU_MODELS={data['ZHIPU_MODEL']}," + ",".join(c for c in CANDIDATES if c != data["ZHIPU_MODEL"]))
    if data.get("ZHIPU_BASE_URL"):
        lines.append(f"ZHIPU_BASE_URL={data['ZHIPU_BASE_URL']}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def probe(key: str, model: str, base: str) -> tuple[bool, str, float]:
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "回复一个“好”字"}],
            "max_tokens": 8,
            "temperature": 0,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = (body.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
        return True, content or "（空回复，但接口通了）", time.time() - started
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "ignore")
        reason = {
            401: "401 密钥无效：检查有没有复制全、有没有多余空格",
            403: "403 无权限：控制台里给这个 Key 开了对应模型吗",
            404: "404 模型名不存在",
            429: "429 被限流：等一分钟再试，或换模型",
        }.get(exc.code, f"HTTP {exc.code}")
        return False, f"{reason}｜{detail[:160]}", time.time() - started
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}", time.time() - started


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    env = read_env()
    key = (args[0] if args else env.get("ZHIPU_KEY", "")).strip()
    base = env.get("ZHIPU_BASE_URL", DEFAULT_BASE).rstrip("/")
    models = [m.strip() for m in env.get("ZHIPU_MODELS", "").split(",") if m.strip()] or CANDIDATES
    models = list(dict.fromkeys(models + CANDIDATES))

    if "--models" in sys.argv:
        print("候选模型（按顺序试）：" + "、".join(models))
        print("模型名以你账号控制台里能看到的为准，改 .env 的 ZHIPU_MODELS 即可。")
        return 0

    if not key or key.startswith("你的"):
        print("还没有密钥。两种给法，任选：")
        print("  1) 运行：python 验证智谱.py 你的Key")
        print("  2) 手动把 .env.example 复制成 .env，把 ZHIPU_KEY= 后面填上")
        print("\n密钥在哪：open.bigmodel.cn → 登录 → API Key → 创建，串中间带一个点，属正常格式。")
        return 1

    print(f"接口地址：{base}/chat/completions")
    print(f"密钥：{key[:6]}…{key[-4:]}（共 {len(key)} 位）")
    print("正在逐个试模型，会有几秒等待…\n")

    for model in models:
        ok, detail, cost = probe(key, model, base)
        mark = "✅" if ok else "❌"
        print(f"  {mark} {model:<16} {cost * 1000:5.0f} ms  {detail[:70]}")
        if ok:
            env["ZHIPU_KEY"] = key
            env["ZHIPU_MODEL"] = model
            write_env(env)
            print(f"\n已保存到 .env：ZHIPU_MODEL={model}")
            print("现在运行 python history_app.py，页面右上角点“测试连接”确认，状态应变成“已接入模型”。")
            return 0

    print("\n全部候选都没通。按上面第一条错误处理：401 看密钥，403 看控制台权限，404 换模型名。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
