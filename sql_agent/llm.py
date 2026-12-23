"""Replaceable model adapter with an offline, rule-based demo implementation.

A real model only has to implement `generate(question, schema, error)` and `explain(...)`;
whatever it returns still goes through SQLSafetyValidator before execution.
"""

from __future__ import annotations

import re
from typing import Any, Protocol

from .safety import FORBIDDEN_FUNCTIONS, FORBIDDEN_KEYWORDS, contains_credential, require_timeout

REGIONS = ("华北", "华东", "华南")


class SQLGenerator(Protocol):
    """Both methods are called by the graph. Implementations can be independent of the demo."""

    def generate(self, question: str, schema: str, error: str | None = None) -> str: ...

    def explain(self, question: str, columns: list[str], rows: list[dict[str, Any]]) -> str: ...


class DemoSQLGenerator:
    """Deterministic SQL for the demo dataset, so the project runs and tests without an API key."""

    def generate(self, question: str, schema: str, error: str | None = None) -> str:
        # Only fixed values from REGIONS can enter SQL, never arbitrary question text.
        regions = [f"'{name}'" for name in REGIONS if name in question]
        where = f" WHERE region IN ({', '.join(regions)})" if regions else ""
        by_region = re.search(r"(?:各|按|每个)(?:地区|区域)|(?:地区|区域)(?:对比|排名)", question)
        compare_regions = len(regions) > 1 and re.search(r"对比|比较|分别|排名", question)
        count_orders = re.search(r"订单数|单数|几笔|多少笔", question)
        quantity_only = re.search(r"销量|件数", question) and not re.search(r"销售额|金额", question)

        if re.search(r"类别|品类|分类", question):
            return (
                "SELECT p.category, SUM(s.quantity) AS total_quantity, ROUND(SUM(s.amount), 2) AS total_amount "
                f"FROM sales s JOIN products p ON p.product = s.product{where} "
                "GROUP BY p.category ORDER BY total_amount DESC"
            )
        if re.search(r"单价|价格", question):
            return "SELECT product, category, unit_price FROM products ORDER BY unit_price DESC"
        if by_region or compare_regions:
            expression, alias = "ROUND(SUM(amount), 2)", "total_amount"
            if count_orders:
                expression, alias = "COUNT(*)", "order_count"
            elif "平均" in question:
                expression, alias = "ROUND(AVG(amount), 2)", "avg_amount"
            elif quantity_only:
                expression, alias = "SUM(quantity)", "total_quantity"
            return (
                f"SELECT region, {expression} AS {alias} FROM sales{where} "
                f"GROUP BY region ORDER BY {alias} DESC, region"
            )
        if re.search(r"平均", question):
            return f"SELECT ROUND(AVG(amount), 2) AS avg_amount FROM sales{where}"
        if "产品" in question:
            return self._product_query(question, where)
        if re.search(r"月份|月度|趋势|每月", question):
            return (
                f"SELECT SUBSTR(order_date, 1, 7) AS month, ROUND(SUM(amount), 2) AS total_amount "
                f"FROM sales{where} GROUP BY SUBSTR(order_date, 1, 7) ORDER BY month"
            )
        if count_orders and not re.search(r"销售额|金额|明细|列出", question):
            return f"SELECT COUNT(*) AS order_count FROM sales{where}"
        if quantity_only:
            return f"SELECT SUM(quantity) AS total_quantity FROM sales{where}"
        explicit_detail = re.search(r"明细|列出", question)
        total = re.search(r"多少|一共|总共|合计|总额", question)
        if explicit_detail or ("订单" in question and not total):
            return f"SELECT order_date, region, product, quantity, amount FROM sales{where} ORDER BY order_date DESC"
        return f"SELECT COUNT(*) AS order_count, ROUND(SUM(amount), 2) AS total_amount FROM sales{where}"

    @staticmethod
    def _product_query(question: str, where: str) -> str:
        if not re.search(r"最高|最多|第一|top", question, flags=re.I):
            return (
                f"SELECT product, SUM(quantity) AS total_quantity, ROUND(SUM(amount), 2) AS total_amount "
                f"FROM sales{where} GROUP BY product ORDER BY total_amount DESC"
            )
        if re.search(r"销量|数量|件数", question):
            return (
                f"SELECT product, SUM(quantity) AS total_quantity FROM sales{where} "
                "GROUP BY product ORDER BY total_quantity DESC, product LIMIT 1"
            )
        return (
            f"SELECT product, ROUND(SUM(amount), 2) AS total_amount FROM sales{where} "
            "GROUP BY product ORDER BY total_amount DESC LIMIT 1"
        )

    def explain(self, question: str, columns: list[str], rows: list[dict]) -> str:
        if not rows:
            return "查询执行成功，但没有返回符合条件的数据。"
        if len(rows) == 1:
            values = "，".join(f"{key}={value}" for key, value in rows[0].items())
            return f"根据当前数据，{values}。"
        return f"查询返回 {len(rows)} 行结果，可结合图表比较主要差异。"


class OllamaSQLGenerator(DemoSQLGenerator):
    """SQL generation with a local model served by Ollama (http://localhost:11434).

    Uses only the standard library. Every call's token counts and latency are kept in
    `self.calls` so evaluations can report cost alongside accuracy.
    """

    MAX_RESPONSE_BYTES = 1024 * 1024
    SYSTEM_PROMPT = (
        "You are an expert data analyst who writes SQLite queries.\n"
        "Rules:\n"
        "- Answer with exactly one SQLite SELECT (or WITH ... SELECT) statement inside a ```sql code block.\n"
        "- Use only tables and columns that appear in the schema; copy quoted names exactly, quotes included.\n"
        "- Select only the columns the question asks for, in the order it asks for them.\n"
        "- Do not include SQL comments or use printf, format or regexp. Return raw values.\n"
        "- Never modify data."
    )

    def __init__(
        self,
        model: str = "qwen3.5:4b",
        host: str = "http://localhost:11434",
        temperature: float = 0.0,
        num_ctx: int = 16384,
        timeout_seconds: float = 180.0,
    ) -> None:
        require_timeout(timeout_seconds)
        self.model = model
        self.host = host.rstrip("/")
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.timeout_seconds = timeout_seconds
        self.calls: list[dict] = []

    def generate(self, question: str, schema: str, error: str | None = None) -> str:
        prompt = f"Database schema:\n{schema}\n\nQuestion: {question}"
        if error:
            prompt += (
                f"\n\nYour previous query did not work.\n{error}\n"
                "Fix the problem and answer with the corrected query."
            )
        content = self._chat(prompt)
        return extract_sql(content)

    def _chat(self, prompt: str) -> str:
        import json
        import time
        import urllib.request

        body = json.dumps({
            "model": self.model,
            "stream": False,
            "think": False,
            "options": {"temperature": self.temperature, "num_ctx": self.num_ctx},
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{self.host}/api/chat", data=body, headers={"Content-Type": "application/json"}
        )
        started = time.perf_counter()
        with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
            raw = response.read(self.MAX_RESPONSE_BYTES + 1)
        if len(raw) > self.MAX_RESPONSE_BYTES:
            raise ValueError("模型响应过大")
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("error") or payload.get("done") is False:
            raise ValueError("模型未返回完整结果")
        message = payload.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip() or payload.get("done_reason") == "length":
            raise ValueError("模型返回的 SQL 为空或已截断")
        prompt_tokens, completion_tokens = payload.get("prompt_eval_count", 0), payload.get("eval_count", 0)
        if any(type(n) is not int or n < 0 for n in (prompt_tokens, completion_tokens)):
            raise ValueError("模型返回的 token 计数无效")
        self.calls.append({
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        })
        return content


_SQL_WORDS = FORBIDDEN_KEYWORDS | {
    "SELECT", "WITH", "REPLACE", "UNION", "VALUES", "EXPLAIN",
    "BEGIN", "TRANSACTION", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE", "END",
}
_SQL_WORDS |= {name.upper() for name in FORBIDDEN_FUNCTIONS}


def extract_sql(text: str) -> str:
    """Accept one fenced statement only when surrounding prose contains no SQL."""
    text = text.strip()
    fence = "```"
    if fence not in text:
        return text
    if text.count(fence) != 2:
        return ""
    before, block, after = text.split(fence)
    context = before + "\n" + after
    # Inspect even the contents of a closed think tag. Never discard another command.
    if contains_credential(context) or any(token in context for token in (";", "--", "/*", "*/")):
        return ""
    if _SQL_WORDS.intersection(re.findall(r"[A-Z_]+", context.upper())):
        return ""
    if re.search(r"</?think\b", context, re.I):
        if not re.fullmatch(r"\s*<think>[^<>]*</think>\s*", before, re.I) or "<" in after:
            return ""
    return re.sub(r"^(?:sqlite|sql)\s+", "", block, count=1, flags=re.I).strip()
