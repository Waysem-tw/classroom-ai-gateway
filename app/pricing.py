"""單價表與費用計算（純函式，不碰資料庫）。

單位換算的巧合：每百萬 token 的美元單價，剛好等於「每 token 的微美元」，所以 cost_micro = token 數 × 單價。
"""
from __future__ import annotations

import json
import math
import tomllib
from datetime import date
from functools import lru_cache
from pathlib import Path

PRICES_FILE = Path(__file__).resolve().parent / "prices.toml"
# 字元估算的安全餘量：訊息框架、工具定義格式化會多出 token
_OVERHEAD_RATIO = 1.10
_OVERHEAD_TOKENS = 500


@lru_cache(maxsize=1)
def _table() -> dict:
    return tomllib.loads(PRICES_FILE.read_text(encoding="utf-8"))


def _pick(entries: list[dict], at: date) -> dict | None:
    valid = [e for e in entries if date.fromisoformat(e["effective"]) <= at]
    return max(valid, key=lambda e: e["effective"]) if valid else None


def model_rates(model: str, at: date, prompt_tokens: int = 0) -> dict:
    """回傳該模型在 at 當天生效的單價；Haiku 提示超過門檻時換長提示級距。找不到就丟錯（寧可擋下不亂計）。"""
    model = model or ""
    families: dict[str, list[dict]] = {}
    for e in _table()["model"]:
        families.setdefault(e["match"], []).append(e)
    for match, entries in families.items():
        if match in model:
            e = _pick(entries, at)
            if e is None:
                break
            r = {k: e[k] for k in ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")}
            thr = e.get("long_prompt_threshold")
            if thr and prompt_tokens > thr:
                r = {k: e["long_" + k] for k in r}
            return r
    raise KeyError(f"no price for model {model!r} at {at}")


def tool_rates(at: date) -> dict:
    t = _table()["tools"]
    if date.fromisoformat(t["effective"]) > at:
        raise KeyError("no tool prices effective")
    return t


def charge_container(at: date) -> bool:
    return bool(tool_rates(at).get("charge_container", True))


def container_cost_micro(runs_seconds: list[float], at: date) -> float:
    t = tool_rates(at)
    billable = sum(max(s, t["container_min_seconds"]) for s in runs_seconds)
    return billable / 3600 * t["container_per_hour"] * 1e6


def cost_micro(model: str, usage: dict, at: date, container_runs: list[float] | None = None,
               web_searches: int | None = None) -> int:
    """依 Anthropic 回傳的 usage 計算實際費用。usage 為原始物件。"""
    inp = usage.get("input_tokens", 0) or 0
    rd = usage.get("cache_read_input_tokens", 0) or 0
    cc = usage.get("cache_creation") or {}
    if cc:
        w5 = cc.get("ephemeral_5m_input_tokens", 0) or 0
        w1 = cc.get("ephemeral_1h_input_tokens", 0) or 0
    else:
        w5, w1 = usage.get("cache_creation_input_tokens", 0) or 0, 0
    out = usage.get("output_tokens", 0) or 0
    r = model_rates(model, at, prompt_tokens=inp + rd + w5 + w1)
    total = inp * r["input"] + w5 * r["cache_write_5m"] + w1 * r["cache_write_1h"] + rd * r["cache_read"] + out * r["output"]
    if web_searches is None:
        web_searches = ((usage.get("server_tool_use") or {}).get("web_search_requests") or 0)
    total += web_searches * tool_rates(at)["web_search_per_use"] * 1e6
    if container_runs:
        total += container_cost_micro(container_runs, at)
    return math.ceil(total)


# 以 Files API 檔案為來源的圖片：位元組數只有 file_id 那串字，必須另加上限。count_tokens 不接受檔案來源
# （API 會回 400「File sources are not supported in the token counting endpoint」），
# 所以圖片改用固定上限：Claude 看圖最多約 4,784 token（高解析模型長邊 2576 像素），取 5,000。
IMAGE_FILE_TOKENS_UPPER = 5000


def _is_file_image(x: dict) -> bool:
    src = x.get("source")
    return x.get("type") == "image" and isinstance(src, dict) and src.get("type") == "file"


def _count_file_images(x) -> int:
    if isinstance(x, dict):
        return 1 if _is_file_image(x) else sum(_count_file_images(v) for v in x.values())
    if isinstance(x, list):
        return sum(_count_file_images(v) for v in x)
    return 0


def input_tokens_upper(body: dict) -> int:
    """第一段估算：輸入 token 的保守上限。每個 token 至少佔 1 個 UTF-8 位元組，所以位元組數就是上限，再加框架餘量；
    以檔案為來源的圖片每張另加 IMAGE_FILE_TOKENS_UPPER。"""
    parts = {k: body.get(k) for k in ("system", "messages", "tools", "tool_choice") if body.get(k) is not None}
    n = len(json.dumps(parts, ensure_ascii=False).encode("utf-8"))
    images = _count_file_images(body.get("messages") or [])
    return math.ceil(n * _OVERHEAD_RATIO) + _OVERHEAD_TOKENS + images * IMAGE_FILE_TOKENS_UPPER


def needs_exact_count(body: dict) -> bool:
    """有「以 Files API 檔案為來源」的文件區塊時，位元組數反映不了真正的輸入量，必須走第二段 count_tokens。
    container_upload 與沙箱產出的檔案引用不算：那些檔案放在容器裡，不是輸入 token。
    圖片不算：已在第一段用固定上限計入，而且 count_tokens 不接受檔案來源。"""
    def walk(x) -> bool:
        if isinstance(x, dict):
            if _is_file_image(x):
                return False
            src = x.get("source")
            if isinstance(src, dict) and src.get("type") == "file":
                return True
            return any(walk(v) for v in x.values())
        if isinstance(x, list):
            return any(walk(v) for v in x)
        return False
    return walk(body.get("messages") or [])


def tool_extras_micro(body: dict, at: date) -> float:
    """伺服器端工具的預扣上限：搜尋 max_uses × 單價；程式執行 假設執行次數 × 最低計費時間。"""
    t = tool_rates(at)
    extra = 0.0
    for tool in body.get("tools") or []:
        ttype = str(tool.get("type", ""))
        if ttype.startswith("web_search"):
            extra += int(tool.get("max_uses") or 10) * t["web_search_per_use"] * 1e6
        elif ttype.startswith("code_execution") and charge_container(at):
            extra += container_cost_micro([t["container_min_seconds"]] * t["code_exec_reserve_executions"], at)
    return extra


def max_cost_micro(model: str, input_tokens: int, max_tokens: int, extras_micro: float, at: date) -> int:
    """預扣金額：輸入全部按最貴的輸入單價（1 小時快取寫入）計，輸出按 max_tokens 計。"""
    r = model_rates(model, at, prompt_tokens=input_tokens)
    return math.ceil(input_tokens * r["cache_write_1h"] + max_tokens * r["output"] + extras_micro)


def affordable_output(model: str, input_tokens: int, extras_micro: float, remaining_micro: int, at: date) -> int:
    """剩餘額度扣掉輸入與工具上限之後，付得起多少輸出 token。"""
    r = model_rates(model, at, prompt_tokens=input_tokens)
    left = remaining_micro - input_tokens * r["cache_write_1h"] - extras_micro
    return max(0, math.floor(left / r["output"]))
