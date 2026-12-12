"""近现代史期末复习助手 · 后端

运行：python history_app.py
依赖：requests python-dotenv openai（都可选，缺了也能跑）
密钥：同目录 .env 里的 ZHIPU_KEY；没配也能跑“离线演示模式”

接口一览
  GET  /                 页面
  GET  /api/health        模型连通性自检（点“测试连接”时调）
  GET  /api/sections      12 节资料
  GET  /api/timeline      时间轴
  GET  /api/flashcards    抽认卡
  POST /api/quiz          自测题
  POST /api/ask           一次性返回（老接口，测试脚本在用）
  POST /api/stream        流式返回（SSE，页面打字机效果走这个）
  POST /api/reset         清空对话记忆
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:  # 没有 dotenv 也能跑，直接读环境变量
    def load_dotenv(*_args, **_kwargs):
        return False

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "资料.txt"
PAGE_FILE = BASE_DIR / "page.html"
PORT = int(os.getenv("PORT", "8000"))
HOST = os.getenv("HOST", "127.0.0.1")
MAX_TURNS = 3
MAX_REF_CHARS = 3500
MIN_SCORE = 3.0
FOLLOW_UP_BONUS = 3.0

load_dotenv(BASE_DIR / ".env")

ZHIPU_BASE = os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
# 模型名以你账号控制台为准；第一个能用的会被自动选中
MODEL_CANDIDATES = [
    m.strip()
    for m in os.getenv(
        "ZHIPU_MODELS",
        "glm-4-flash,glm-4.5-flash,glm-4-air,glm-4-plus,glm-4.6,glm-4",
    ).split(",")
    if m.strip()
]
ACTIVE_MODEL = {"name": MODEL_CANDIDATES[0] if MODEL_CANDIDATES else "glm-4-flash", "checked": False}

# ---------------------------------------------------------------- 知识库

SECTION_RE = re.compile(r"^【第\s*(\d+)\s*节\s*(.+?)】\s*$")
TOKEN_RE = re.compile(r"[\u4e00-\u9fa5]{2,}|[A-Za-z]{2,}|\d{2,4}")

STOP_BIGRAMS = {
    "什么", "么时", "时候", "多少", "哪些", "哪个", "哪里", "怎么", "如何", "为什",
    "请问", "一下", "告诉", "的", "了", "是", "在", "和", "与", "就", "都", "也",
    "很", "还", "要", "会", "能", "这", "那", "有", "没有", "一个", "这个", "那个",
    "可以", "说说", "介绍", "解释", "内容", "知识", "资料", "复习", "考点", "重点",
    "发生", "最后", "为什么", "么会", "会怎", "怎样", "么样", "是不", "不是",
}


class Section:
    def __init__(self, number: int, title: str, body: str):
        self.number = number
        self.title = title
        self.body = body
        self.full = f"【第 {number} 节 {title}】\n{body}"
        self.summary = self._field("摘要")
        self.keywords = [k.strip() for k in re.split(r"[,，、]", self._field("关键词")) if k.strip()]
        self.text = self._plain_text()
        self.facts = [line.lstrip("-* ").strip() for line in self.text.splitlines() if line.strip()]
        years = [int(y) for y in re.findall(r"(1[89]\d{2}|20[0-2]\d)", self.text)]
        self.start_year = min(years) if years else None
        self.end_year = max(years) if years else None

    def _field(self, name: str) -> str:
        match = re.search(rf"^#\s*{name}\s*[：:]\s*(.+)$", self.body, re.M)
        return match.group(1).strip() if match else ""

    def _plain_text(self) -> str:
        lines = []
        for line in self.body.splitlines():
            if line.startswith("#"):
                continue
            line = line.lstrip("-* ").strip()
            if line:
                lines.append(line)
        return "\n".join(lines)

    def label(self) -> str:
        return f"第 {self.number} 节 {self.title}"

    def era(self) -> str:
        if self.start_year is None:
            return "—"
        if self.start_year == self.end_year:
            return f"{self.start_year} 年"
        return f"{self.start_year}—{self.end_year} 年"


def load_sections(path: Path = DATA_FILE) -> list[Section]:
    if not path.exists():
        raise SystemExit(f"找不到知识库文件：{path}")
    sections: list[Section] = []
    current: tuple[int, str] | None = None
    buffer: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        match = SECTION_RE.match(raw.strip())
        if match:
            if current:
                sections.append(Section(current[0], current[1], "\n".join(buffer).strip()))
            current = (int(match.group(1)), match.group(2).strip())
            buffer = []
        elif current:
            buffer.append(raw)
    if current:
        sections.append(Section(current[0], current[1], "\n".join(buffer).strip()))
    if not sections:
        raise SystemExit(f"知识库 {path} 里没有识别到【第 X 节 标题】格式的小节")
    return sections


SECTIONS = load_sections()


def tokenize(text: str) -> list[str]:
    """
    不用分词库的轻量切词：中文连续段切成重叠二字词，数字和英文按原样保留。

    只取整句会漏掉“香港什么时候回归”这类问法（整句匹配不上资料里任何一个词），
    切成二字词之后，“香港”“回归”才可能命中第 12 节。
    """
    tokens: list[str] = []
    for chunk in TOKEN_RE.findall(text):
        if chunk.isdigit() or re.fullmatch(r"[A-Za-z]+", chunk):
            tokens.append(chunk.lower())
            continue
        if len(chunk) <= 4:
            tokens.append(chunk)
        for i in range(len(chunk) - 1):
            bigram = chunk[i : i + 2]
            if bigram not in STOP_BIGRAMS:
                tokens.append(bigram)
    seen = set()
    unique = []
    for token in tokens:
        if token not in seen and len(token) >= 2:
            seen.add(token)
            unique.append(token)
    return unique


def _idf(token: str) -> float:
    df = sum(1 for s in SECTIONS if token in s.text or token in s.title or token in s.keywords)
    if df == 0:
        return 0.0
    return 1.0 + math.log(len(SECTIONS) / df)


def score_section(section: Section, tokens: list[str], question: str) -> float:
    score = 0.0
    haystack = section.text + " " + section.summary
    title_kw = section.title + " " + " ".join(section.keywords)
    for token in tokens:
        weight = _idf(token)
        if token in section.keywords:
            score += 4.0 * weight
        elif token in title_kw:
            score += 3.0 * weight
        elif token in haystack:
            score += 2.0 * weight
    for gram in set(_bigrams(question)):
        if gram in section.keywords or gram in section.title:
            score += 1.5
        elif gram in haystack:
            score += 0.5
    return score


def _bigrams(text: str) -> list[str]:
    han = "".join(re.findall(r"[\u4e00-\u9fa5]", text))
    return [han[i : i + 2] for i in range(len(han) - 1)]


FOLLOW_UP_RE = re.compile(
    r"^(那|那么|这个|那个|它|上述|刚才|上面)|为什么失败|有什么影响|怎么影响|结果呢|后来呢|赔了多少|多少钱"
)


def is_follow_up(question: str) -> bool:
    return bool(FOLLOW_UP_RE.search(question)) and len(question) <= 30


def retrieve(question: str, top_k: int = 3) -> list[tuple[float, Section]]:
    tokens = tokenize(question)
    if not tokens:
        return []
    ranked = [(score_section(s, tokens, question), s) for s in SECTIONS]
    ranked.sort(key=lambda item: (-item[0], item[1].number))
    if not ranked or ranked[0][0] < MIN_SCORE:
        return []
    top = ranked[0][0]
    return [(score, s) for score, s in ranked if score >= max(MIN_SCORE, top * 0.45)][:top_k]


def retrieve_with_context(question: str, history: list[dict]) -> list[tuple[float, Section]]:
    hits = retrieve(question)
    if hits and hits[0][0] >= MIN_SCORE * FOLLOW_UP_BONUS:
        return hits
    if not is_follow_up(question):
        return hits
    by_number = {section.number: section for section in SECTIONS}
    for turn in reversed(history):
        resolved = turn.get("sections") or []
        picked = [(MIN_SCORE, by_number[n]) for n in resolved if n in by_number]
        if picked:
            return picked
        if turn.get("role") == "user":
            previous = retrieve(turn.get("content", ""))
            if previous:
                return previous
    return hits


OUT_OF_SCOPE_RE = re.compile(
    r"天气|穿什么|穿衣服|气温|下雨|奶茶|咖啡|写代码|编程|Python|Java|股票|基金|"
    r"彩票|游戏|电影|电视剧|明星|八卦|旅游|菜谱|做菜|减肥|美容|恋爱|星座|翻译|作文|"
    r"数学题|物理题|高数|英语单词|手机|电脑配置|装修",
    re.I,
)
DETAIL_RE = re.compile(r"生日|出生|身高|体重|工资|收入|家庭住址|电话号码|微信|长什么样|几点起床")


def is_out_of_scope(question: str) -> bool:
    return bool(OUT_OF_SCOPE_RE.search(question) or DETAIL_RE.search(question))


def _named_entities(question: str) -> list[str]:
    names: list[str] = []
    names += re.findall(r"《([^》]{2,20})》", question)
    names += re.findall(r"“([^”]{2,20})”", question)
    return list(dict.fromkeys(name.strip() for name in names if len(name.strip()) >= 2))


def stated_in_sources(question: str, hits: list[tuple[float, Section]]) -> bool:
    pool = "\n".join(section.text + section.title + " ".join(section.keywords) for _s, section in hits)
    return all(name in pool for name in _named_entities(question))


AMBIGUOUS_RE = re.compile(r"^(这个|那个|它|上述|这|这些|那些|该)|它有什么影响|这个怎么样")


def is_ambiguous(question: str, history: list[dict]) -> bool:
    if not AMBIGUOUS_RE.search(question):
        return False
    if _named_entities(question):
        return False
    has_context = any(turn.get("role") == "user" for turn in history)
    return not has_context


def build_reference(hits: list[tuple[float, Section]]) -> str:
    blocks: list[str] = []
    used = 0
    for _score, section in hits:
        block = section.full.strip()
        if used + len(block) > MAX_REF_CHARS and blocks:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)


SYSTEM_PROMPT = """你是《中国近现代史纲要》的期末复习助手，服务对象是我校本科生。
你只能依据下面“资料”里出现过的内容作答，不得使用资料以外的历史知识，不得推测、不得补全、不得编造年份、人物、条约条款或数字。

回答使用固定四行格式，不要多写，也不要加开场白：
结论：一句话说清是什么（不超过 40 字）
要点：2 到 4 个关键事实，用分号隔开（不超过 80 字）
原文：从资料里原样摘一句，禁止改写
出处：【第 X 节 标题】

规则：
1. “出处”里的节号与标题必须从资料里原样抄，资料里有几个相关小节就写几个，用顿号隔开。
2. “原文”必须是资料里的原句，一个字都不能改。
3. 资料里没有相关内容时，只回答这一行：资料里没有这部分内容，建议查看教材对应章节。
4. 如果提问不是近代史复习问题（例如问天气、写代码、聊娱乐），只回答这一行：这个问题不在本助手的回答范围内。
5. 对方若说“继续”“展开”“再详细点”，在四行格式内补充资料中的其它事实，不要编造。
6. 不要输出 Markdown 表格、不要输出代码块、不要在末尾加免责声明或客套话。

资料：
{reference}
"""


# ---------------------------------------------------------------- 离线作答
# 没配密钥、或模型临时不可用时，用本地检索结果拼出同样格式的回答。

def _all_sentences(section: Section) -> list[str]:
    return [s.strip().rstrip("。") for s in re.split(r"[。；\n]", section.text) if len(s.strip()) > 6]


def _best_sentence(section: Section, tokens: list[str]) -> str:
    sentences = _all_sentences(section)
    if not sentences:
        return section.summary
    best, best_hit = sentences[0], -1
    for sentence in sentences:
        hit = sum(1 for token in tokens if token in sentence)
        if hit > best_hit:
            best, best_hit = sentence, hit
    return best


def _ranked_points(section: Section, tokens: list[str], limit: int = 3) -> list[str]:
    lines = [line.lstrip("-* ").strip().rstrip("。") for line in section.text.splitlines() if line.strip()]
    if not lines:
        return [section.summary]
    scored = []
    for index, line in enumerate(lines):
        hit = sum(1 for token in tokens if token in line)
        scored.append((-hit, index, line))
    scored.sort()
    return [line for _hit, _index, line in scored[:limit]]


COMPARE_RE = re.compile(r"区别|比较|对比|不同|异同|哪个更")


def offline_answer(question: str, hits: list[tuple[float, Section]]) -> str:
    if not hits:
        return "资料里没有这部分内容，建议查看教材对应章节。"
    tokens = tokenize(question)
    best = hits[0][1]
    points = _ranked_points(best, tokens)
    quote = _best_sentence(best, tokens)
    conclusion = best.summary

    if points:
        top = points[0]
        hit = sum(1 for token in tokens if token in top)
        if tokens and hit >= max(1, min(2, len(tokens) // 2)):
            conclusion = top if len(top) <= 90 else top[:88] + "…"
            points = [p for p in points if p != top]

    if quote == conclusion:
        candidates = [s for s in _all_sentences(best) if s != conclusion and any(t in s for t in tokens)]
        if candidates:
            candidates.sort(key=lambda s: -sum(1 for t in tokens if t in s))
            quote = candidates[0]

    if COMPARE_RE.search(question) and len(hits) >= 2 and hits[1][0] >= hits[0][0] * 0.8:
        other = hits[1][1]
        other_points = _ranked_points(other, tokens, limit=2)
        return (
            f"结论：{best.summary}\n"
            f"要点：{'；'.join(points[:2] or [best.summary])}｜{other.summary}\n"
            f"原文：{quote}（另见：{other_points[0] if other_points else other.summary}）\n"
            f"出处：【{best.label()}】、【{other.label()}】"
        )

    return (
        f"结论：{conclusion}\n"
        f"要点：{'；'.join(points) if points else best.summary}\n"
        f"原文：{quote}\n"
        f"出处：【{best.label()}】"
    )


USER_SAFE_ERRORS = {
    "AuthenticationError": "密钥无效或已过期",
    "PermissionDeniedError": "账号没有该模型的权限",
    "RateLimitError": "请求太频繁，或被限流",
    "APITimeoutError": "接口响应超时",
    "APIConnectionError": "连不上智谱服务器",
    "BadRequestError": "请求参数被拒绝，检查模型名",
    "PermissionError": "密钥无效或没有该模型的权限",
    "RuntimeError": "接口暂时不可用",
    "TimeoutError": "接口响应超时",
    "URLError": "连不上智谱服务器，检查网络",
}


# ---------------------------------------------------------------- 模型调用

def _messages(question: str, history: list[dict], reference: str) -> list[dict]:
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(reference=reference)}]
    messages.extend(history[-MAX_TURNS * 2 :])
    messages.append({"role": "user", "content": question})
    return messages


def _http_error(exc: urllib.error.HTTPError) -> str:
    detail = exc.read().decode("utf-8", "ignore")[:300]
    mapping = {401: "密钥无效或已过期", 403: "没有该模型的权限", 429: "请求太频繁，或被限流"}
    if exc.code in mapping:
        raise PermissionError(mapping[exc.code]) from exc
    if exc.code == 404:
        raise FileNotFoundError("模型名不存在，检查 .env 里的 ZHIPU_MODELS") from exc
    raise RuntimeError(f"接口返回 {exc.code}：{detail}") from exc


def _call_with_openai_sdk(messages: list[dict], stream: bool = False):
    from openai import OpenAI

    client = OpenAI(api_key=os.getenv("ZHIPU_KEY"), base_url=ZHIPU_BASE + "/", timeout=90)
    resp = client.chat.completions.create(
        model=ACTIVE_MODEL["name"],
        messages=messages,
        temperature=0.2,
        top_p=0.7,
        max_tokens=800,
        stream=stream,
    )
    if stream:
        def gen():
            for chunk in resp:
                delta = chunk.choices[0].delta.content if chunk.choices else None
                if delta:
                    yield delta
        return gen()
    return (resp.choices[0].message.content or "").strip()


def _call_with_http(messages: list[dict], stream: bool = False):
    payload = json.dumps(
        {
            "model": ACTIVE_MODEL["name"],
            "messages": messages,
            "temperature": 0.2,
            "top_p": 0.7,
            "max_tokens": 800,
            "stream": stream,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{ZHIPU_BASE}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {os.getenv('ZHIPU_KEY')}",
            "Accept": "text/event-stream" if stream else "application/json",
        },
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=90)
    except urllib.error.HTTPError as exc:
        _http_error(exc)

    if not stream:
        with response:
            data = json.loads(response.read().decode("utf-8"))
        return (data["choices"][0]["message"]["content"] or "").strip()

    def gen():
        with response:
            for raw in response:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk in ("", "[DONE]"):
                    if chunk == "[DONE]":
                        break
                    continue
                try:
                    obj = json.loads(chunk)
                except json.JSONDecodeError:
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    yield delta
    return gen()


def _openai_available() -> bool:
    try:
        import openai  # noqa: F401
    except ModuleNotFoundError:
        return False
    return True


def call_model(question: str, history: list[dict], reference: str) -> str:
    messages = _messages(question, history, reference)
    return _call_with_openai_sdk(messages) if _openai_available() else _call_with_http(messages)


def stream_model(question: str, history: list[dict], reference: str):
    messages = _messages(question, history, reference)
    return _call_with_openai_sdk(messages, stream=True) if _openai_available() else _call_with_http(messages, stream=True)


def health_check() -> dict:
    """点“测试连接”时调用：确认密钥在、网络通、哪个模型名能用。"""
    key = os.getenv("ZHIPU_KEY")
    if not key:
        return {
            "ok": False,
            "mode": "offline",
            "message": "还没配密钥：复制 .env.example 为 .env，填上 ZHIPU_KEY 后重启即可。现在用本地检索作答。",
            "model": None,
            "candidates": MODEL_CANDIDATES,
        }

    errors = []
    for name in MODEL_CANDIDATES:
        started = time.time()
        try:
            payload = json.dumps(
                {
                    "model": name,
                    "messages": [{"role": "user", "content": "回复一个“好”字"}],
                    "max_tokens": 8,
                    "temperature": 0,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            request = urllib.request.Request(
                f"{ZHIPU_BASE}/chat/completions",
                data=payload,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as resp:
                json.loads(resp.read().decode("utf-8"))
            ACTIVE_MODEL["name"] = name
            ACTIVE_MODEL["checked"] = True
            return {
                "ok": True,
                "mode": "model",
                "message": f"已接通智谱：{name}（{int((time.time() - started) * 1000)} ms）",
                "model": name,
                "candidates": MODEL_CANDIDATES,
                "tried": errors,
            }
        except urllib.error.HTTPError as exc:
            reason = {401: "密钥无效", 403: "无权限", 404: "模型名不存在", 429: "被限流"}.get(
                exc.code, f"HTTP {exc.code}"
            )
            errors.append(f"{name}: {reason}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {type(exc).__name__}")

    return {
        "ok": False,
        "mode": "offline",
        "message": "密钥在，但所有候选模型都没调通，先看下面的明细。",
        "model": None,
        "candidates": MODEL_CANDIDATES,
        "tried": errors,
    }


def extract_sources(answer: str, hits: list[tuple[float, Section]]) -> list[dict]:
    found: list[dict] = []
    seen: set[int] = set()
    for match in re.finditer(r"第\s*(\d+)\s*节", answer):
        number = int(match.group(1))
        if number in seen:
            continue
        for _score, section in hits:
            if section.number == number:
                found.append(_source(section))
                seen.add(number)
                break
    if not found:
        for _score, section in hits[:2]:
            if section.number not in seen:
                found.append(_source(section))
                seen.add(section.number)
    return found


def _source(section: Section) -> dict:
    return {
        "number": section.number,
        "title": section.title,
        "summary": section.summary,
        "era": section.era(),
    }


def preflight(question: str, history: list[dict]):
    """返回 (答复文本, 命中列表) 或 (None, 命中列表)；None 表示该问模型。"""
    question = (question or "").strip()
    if not question:
        return "问题不能为空，写一句要复习的内容再发送。", []
    if is_out_of_scope(question):
        return (
            "这个问题不在本助手的回答范围内。\n我只回答《中国近现代史纲要》资料里出现过的内容，可以换个近代史的问题试试。",
            [],
        )
    if is_ambiguous(question, history):
        return (
            "这个问题指代不清。“这个”指哪一件？补一句具体对象我再答，例如“《南京条约》有什么影响”。",
            [],
        )
    hits = retrieve_with_context(question, history)
    if not hits:
        return "资料里没有这部分内容，建议查看教材对应章节。", []
    if not stated_in_sources(question, hits):
        return "资料里没有这部分内容，建议查看教材对应章节。", []
    return None, hits


def answer_question(question: str, history: list[dict]) -> dict:
    question = (question or "").strip()
    early, hits = preflight(question, history)
    if early is not None:
        return {"answer": early, "sources": [], "mode": "local"}

    reference = build_reference(hits)
    if os.getenv("ZHIPU_KEY"):
        try:
            answer = call_model(question, history, reference)
            mode = "model"
        except Exception as exc:  # noqa: BLE001
            detail = USER_SAFE_ERRORS.get(type(exc).__name__, "连接不稳定")
            answer = offline_answer(question, hits) + f"\n（大模型暂时没用上：{detail}，先按资料原文回答）"
            mode = "fallback"
    else:
        answer = offline_answer(question, hits)
        mode = "local"
    return {"answer": answer, "sources": extract_sources(answer, hits), "mode": mode}


def stream_answer(question: str, history: list[dict]):
    """生成器：先 yield 事件字典，再 yield 文本片段。"""
    question = (question or "").strip()
    early, hits = preflight(question, history)
    if early is not None:
        yield {"type": "start", "mode": "local", "sources": []}
        yield {"type": "delta", "text": early}
        yield {"type": "done", "answer": early}
        return

    reference = build_reference(hits)
    mode = "local"
    collected: list[str] = []

    if os.getenv("ZHIPU_KEY"):
        # 先拿到模型的第一段字再发 start：否则接口一挂，页面会先亮“模型模式”再改口
        iterator = None
        try:
            iterator = stream_model(question, history, reference)
            first = next(iterator, None)
            if not first:
                raise RuntimeError("模型没有返回内容")
            mode = "model"
            yield {"type": "start", "mode": mode, "sources": [_source(sec) for _sc, sec in hits[:2]]}
            collected.append(first)
            yield {"type": "delta", "text": first}
            for delta in iterator:
                collected.append(delta)
                yield {"type": "delta", "text": delta}
            answer = "".join(collected).strip()
            if not answer:
                raise RuntimeError("模型没有返回内容")
            yield {"type": "done", "answer": answer, "sources": extract_sources(answer, hits)}
            return
        except Exception as exc:  # noqa: BLE001
            if iterator is not None:
                closer = getattr(iterator, "close", None)
                if closer:
                    try:
                        closer()
                    except Exception:  # noqa: BLE001
                        pass
            detail = USER_SAFE_ERRORS.get(type(exc).__name__, "连接不稳定")
            prefix = f"（大模型暂时没用上：{detail}，先按资料原文回答）\n"
            yield {"type": "start", "mode": "fallback", "sources": [_source(sec) for _sc, sec in hits[:2]]}
            yield {"type": "delta", "text": prefix}
            fallback = offline_answer(question, hits)
            for piece in _chunks(fallback):
                yield {"type": "delta", "text": piece}
            yield {"type": "done", "answer": prefix + fallback, "sources": extract_sources(fallback, hits)}
            return

    answer = offline_answer(question, hits)
    yield {"type": "start", "mode": "local", "sources": [_source(sec) for _sc, sec in hits[:2]]}
    for piece in _chunks(answer):
        yield {"type": "delta", "text": piece}
        time.sleep(0.012)
    yield {"type": "done", "answer": answer, "sources": extract_sources(answer, hits)}


def _chunks(text: str, size: int = 6):
    for i in range(0, len(text), size):
        yield text[i : i + size]


# ---------------------------------------------------------------- 自测与抽认卡

def build_timeline() -> list[dict]:
    return [
        {
            "number": s.number,
            "title": s.title,
            "era": s.era(),
            "start": s.start_year,
            "end": s.end_year,
            "summary": s.summary,
            "facts": len(s.facts),
        }
        for s in SECTIONS
    ]


def build_flashcards() -> list[dict]:
    cards = []
    for s in SECTIONS:
        cards.append(
            {
                "number": s.number,
                "title": s.title,
                "era": s.era(),
                "front": s.summary,
                "back": s.facts[:2],
                "keywords": s.keywords[:4],
            }
        )
    return cards


QUIZ_TPL = [
    "以下哪一条与「{title}」直接相关？",
    "「{fact}」这一条，出自下面哪一节？",
]


def build_quiz(count: int = 5) -> list[dict]:
    """用资料本身出题：正确答案来自命中节，干扰项来自别节的真实条目。"""
    import random

    rng = random.Random(int(time.time() // 60))  # 每分钟换一批，不重复到离谱
    picks = rng.sample(SECTIONS, min(count, len(SECTIONS)))
    quiz = []
    for section in picks:
        fact = rng.choice(section.facts) if section.facts else section.summary
        others = [s for s in SECTIONS if s.number != section.number]
        wrong = rng.sample(others, 3)
        options = [{"number": section.number, "title": section.title}] + [
            {"number": s.number, "title": s.title} for s in wrong
        ]
        rng.shuffle(options)
        quiz.append(
            {
                "question": f"「{fact}」出自下面哪一节？",
                "options": options,
                "answer": section.number,
                "explain": f"原文：{fact}\n出自【{section.label()}】",
            }
        )
    return quiz


def build_summary_stats() -> dict:
    facts = sum(len(s.facts) for s in SECTIONS)
    years = [y for s in SECTIONS if s.start_year for y in (s.start_year, s.end_year)]
    return {
        "sections": len(SECTIONS),
        "facts": facts,
        "span": f"{min(years)}—{max(years)}" if years else "—",
        "model": ACTIVE_MODEL["name"],
        "keyConfigured": bool(os.getenv("ZHIPU_KEY")),
    }


# ---------------------------------------------------------------- HTTP

SESSIONS_LOCK = threading.Lock()
SESSIONS: dict[str, list[dict]] = {}


def get_history(client_ip: str) -> list[dict]:
    with SESSIONS_LOCK:
        return SESSIONS.setdefault(client_ip, [])


def push_history(client_ip: str, question: str, answer: str, sections: list[int]) -> list[dict]:
    with SESSIONS_LOCK:
        history = SESSIONS.setdefault(client_ip, [])
        history.append({"role": "user", "content": question, "sections": sections})
        history.append({"role": "assistant", "content": answer})
        del history[: max(0, len(history) - MAX_TURNS * 2)]
        return history


def load_page() -> str:
    if not PAGE_FILE.exists():
        raise SystemExit(f"找不到页面文件：{PAGE_FILE}")
    return PAGE_FILE.read_text(encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "HistoryTutor/2.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # 少刷屏
        if os.getenv("VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/", "/index.html"):
            self._html(load_page())
        elif self.path == "/api/sections":
            self._json(
                {
                    "sections": [
                        {**_source(s), "keywords": s.keywords, "facts": s.facts}
                        for s in SECTIONS
                    ],
                    "stats": build_summary_stats(),
                }
            )
        elif self.path == "/api/timeline":
            self._json({"timeline": build_timeline(), "stats": build_summary_stats()})
        elif self.path == "/api/flashcards":
            self._json({"cards": build_flashcards()})
        elif self.path == "/api/health":
            self._json(health_check())
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            self._json({"error": "请求体不是合法 JSON"}, 400)
            return

        ip = self.client_address[0]

        if self.path == "/api/stream":
            self._stream(body, ip)
        elif self.path == "/api/ask":
            question = str(body.get("question", ""))[:500]
            history = get_history(ip)
            result = answer_question(question, history)
            if result["answer"] and not result["answer"].startswith(
                ("问题不能为空", "资料里没有", "这个问题不在", "这个问题指代不清")
            ):
                push_history(ip, question, result["answer"], [s["number"] for s in result["sources"]])
            result["turns"] = len(get_history(ip)) // 2
            self._json(result)
        elif self.path == "/api/reset":
            with SESSIONS_LOCK:
                SESSIONS[ip] = []
            self._json({"ok": True})
        elif self.path == "/api/quiz":
            self._json({"quiz": build_quiz(int(body.get("count", 5)))})
        else:
            self._json({"error": "not found"}, 404)

    def _stream(self, body: dict, ip: str) -> None:
        question = str(body.get("question", ""))[:500]
        history = list(get_history(ip))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        final = ""
        sections: list[int] = []
        try:
            for event in stream_answer(question, history):
                self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8"))
                self.wfile.flush()
                if event["type"] == "done":
                    final = event.get("answer", "")
                    sections = [s["number"] for s in event.get("sources", [])]
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            self.wfile.write(
                f"data: {json.dumps({'type': 'error', 'message': type(exc).__name__}, ensure_ascii=False)}\n\n".encode(
                    "utf-8"
                )
            )
            return

        if final and not final.startswith(("问题不能为空", "资料里没有", "这个问题不在", "这个问题指代不清")):
            push_history(ip, question, final, sections)
        try:
            self.wfile.write(f"data: {json.dumps({'type': 'turns', 'turns': len(get_history(ip)) // 2})}\n\n".encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True


def pick_port(preferred: int) -> int:
    for candidate in (preferred, preferred + 1, preferred + 2):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((HOST, candidate))
                return candidate
            except OSError:
                continue
    raise SystemExit(f"端口 {preferred} 到 {preferred + 2} 都被占用，请关掉旧窗口再试")


def main() -> None:
    key = os.getenv("ZHIPU_KEY")
    if not key:
        print("[提示] 没读到 ZHIPU_KEY，现在是离线演示模式：回答由本地检索拼装，格式与真实模式一致。")
        print("[提示] 想接真模型：把 .env.example 复制成 .env，填上 ZHIPU_KEY=你的密钥，再重启本程序。")
    else:
        print(f"[提示] 已读取 ZHIPU_KEY，优先使用模型：{ACTIVE_MODEL['name']}（页面右上角可点“测试连接”确认）")
    port = pick_port(PORT)
    url = f"http://{HOST}:{port}"
    server = ThreadingHTTPServer((HOST, port), Handler)
    print(f"服务已启动：{url}")
    print("提示：这个窗口不要关，关掉就等于关掉网站。按 Ctrl + C 停止。")
    if os.getenv("NO_BROWSER") != "1":
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
