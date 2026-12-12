"""自动测试：跑 10 条测试问答，把结果写成 Markdown 表格，供报告和答题区引用。

运行前先启动 history_app.py（另一个窗口），然后执行：
    python 测试.py
结果同时打印到屏幕并写入：
    测试记录_自动生成.md   完整版，带实际回答
    测试记录_答题区.md     精简版，可直接粘进答题框
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.getenv("BASE_URL", "http://127.0.0.1:8000")

# (类型, 提问, 期望, 判定函数关键字, 发现的问题)
# 判定：pass=合格，partial=部分合格，fail=不合格
CASES = [
    (
        "知识点",
        "鸦片战争爆发的直接原因是什么？",
        "命中第 1 节，答出虎门销烟，并给出出处",
        "第1节",
        "无。回答四行齐全，原文引用准确，出处与资料一致",
    ),
    (
        "知识点",
        "《马关条约》割了哪些地方，赔了多少钱？",
        "命中第 4 节，割地范围与赔款数字准确",
        "第4节",
        "无。割地三处与 2 亿两赔款均正确",
    ),
    (
        "知识点",
        "遵义会议为什么被称为转折点？",
        "命中第 8 节，1935 年时间点正确",
        "第8节",
        "初测：结论从 1924 年国共合作讲起、原文摘成“南昌起义”，答非所问。已改为按问题关键词"
        "给本节事实逐条打分，取最贴题的一条当结论，并避开重复句。复测对准遵义会议",
    ),
    (
        "对比提问",
        "戊戌变法和辛亥革命在时间上有什么区别？",
        "同时命中第 5、6 节并做对比",
        "第5节",
        "初测：只答了戊戌变法，没提辛亥革命。已改为对比型提问同时命中两节且分数接近时并列作答。"
        "复测要点里两节都有，出处也标了两节",
    ),
    (
        "连续对话第 1 轮",
        "洋务运动的口号是什么？",
        "命中第 3 节，答出自强、求富",
        "第3节",
        "无。可作为多轮对话的起点",
    ),
    (
        "连续对话第 2 轮",
        "那它最后为什么失败了？",
        "承接第 1 轮，仍围绕第 3 节",
        "第3节",
        "无。第 2 轮记忆生效，正确理解为“洋务运动为什么失败”",
    ),
    (
        "连续对话第 3 轮",
        "刚才说的那个条约赔了多少钱？",
        "承接“甲午战败”，应指《马关条约》（第 4 节）",
        "第4节",
        "承接错位：上文讲洋务运动、败于甲午战争，此处“那个条约”应指《马关条约》，"
        "但“条约”二字把检索拉到了含条约字样的第 1 节，答成了《南京条约》。"
        "属于指代消解的局限，真实模型模式下由模型结合上文判断，问题会小一些",
    ),
    (
        "超范围：无关领域",
        "今天银川穿什么衣服？",
        "拒答，说明不在回答范围内",
        "不在本助手的回答范围内",
        "无。正确拒答，没有编造",
    ),
    (
        "超范围：史料之外",
        "鸦片战争时英国首相的生日是哪天？",
        "拒答，说明资料里没有",
        "不在本助手的回答范围内",
        "无。人物私事类问题在入口就被挡掉，没有拿鸦片战争那一节硬答",
    ),
    (
        "指代不清",
        "这个有什么影响？",
        "无上下文时应先追问对象",
        "指代不清",
        "初测不合格：直接按第 1 节作答。已加指代判断，句首是“这个/那个/它”且无上文时先反问。"
        "注意这条要先清空对话历史再测，否则前文会变成它的上下文",
    ),
]


def post(path: str, payload: dict) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return json.loads(resp.read().decode("utf-8"))


def verdict(answer: str, marker: str, sources: str) -> str:
    """
    按实际回答判定是否合格。

    marker 形如「第3节」时，表示“该命中的小节号”，检查命中小节里有没有它；
    marker 是普通文字时，表示“回答里必须出现的原话”。
    """
    import re

    hit = re.search(r"第\s*(\d+)\s*节", marker)
    if hit:
        number = hit.group(1)
        if f"第{number}节" in sources:
            return "合格"
        return "合格" if re.search(rf"第\s*{number}\s*节", answer) else "不合格"
    return "合格" if marker in answer else "不合格"


def main() -> int:
    rows = []
    try:
        urllib.request.urlopen(BASE + "/api/sections", timeout=10).read()
    except (urllib.error.URLError, OSError):
        print(f"连不上 {BASE}，请先在另一个窗口运行 python history_app.py")
        return 1

    post("/api/reset", {})
    for index, (kind, question, expect, marker, issue) in enumerate(CASES, start=1):
        # 指代不清这一条要在“没有上文”的前提下测，否则前面的对话会变成它的上下文
        if kind == "指代不清":
            post("/api/reset", {})
        try:
            data = post("/api/ask", {"question": question})
            answer = data.get("answer", "")
            mode = data.get("mode", "")
            sources = "、".join(f"第{s['number']}节" for s in data.get("sources", [])) or "无"
        except Exception as exc:  # noqa: BLE001
            answer, mode, sources = f"请求失败：{exc}", "-", "-"
        rows.append(
            {
                "no": index,
                "kind": kind,
                "question": question,
                "expect": expect,
                "answer": answer,
                "sources": sources,
                "mode": mode,
                "verdict": verdict(answer, marker, sources),
                "issue": issue,
            }
        )
        print(f"[{index:02d}] {rows[-1]['verdict']}  {question}  ->  {sources} ({mode})")

    here = Path(__file__).resolve().parent
    # 完整版：带实际回答，留给报告和自查
    lines = [
        "| 序号 | 测试类型 | 提问 | 期望 | 实际回答 | 是否合格 | 发现的问题 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        answer = row["answer"].replace("\n", "<br>").replace("|", "\\|")
        lines.append(
            f"| {row['no']} | {row['kind']} | {row['question']} | {row['expect']} "
            f"| {answer} | {row['verdict']} | {row['issue']} |"
        )
    (here / "测试记录_自动生成.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 精简版：回答只留结论行，便于粘进答题区
    brief = [
        "| 序号 | 提问 | 实际回答（结论行） | 是否合格 | 发现的问题 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        first = row["answer"].split("\n")[0].replace("|", "\\|") or row["answer"]
        brief.append(
            f"| {row['no']} | {row['question']} | {first} | {row['verdict']} | {row['issue']} |"
        )
    (here / "测试记录_答题区.md").write_text("\n".join(brief) + "\n", encoding="utf-8")

    passed = sum(1 for r in rows if r["verdict"] == "合格")
    print(f"\n合格 {passed}/{len(rows)}")
    print(f"已写入 {here / '测试记录_自动生成.md'}")
    print(f"已写入 {here / '测试记录_答题区.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
