import math
from datetime import date

import pytest

from app import pricing

D = date(2026, 11, 27)


def test_sonnet_cost_matches_real_request():
    # 一次真實請求的用量：in=2、5 分鐘快取寫入 33298、out=122 → $0.0845
    u = {"input_tokens": 2, "cache_creation_input_tokens": 33298, "cache_read_input_tokens": 0,
         "cache_creation": {"ephemeral_5m_input_tokens": 33298, "ephemeral_1h_input_tokens": 0}, "output_tokens": 122}
    assert pricing.cost_micro("claude-sonnet-5-5", u, D) == 2 * 2 + 33298 * 2.5 + 122 * 10  # 84469


def test_one_hour_cache_write_uses_higher_rate():
    u = {"input_tokens": 0, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 1000},
         "output_tokens": 0}
    assert pricing.cost_micro("claude-opus-5-5", u, D) == 1000 * 8


def test_haiku_long_prompt_tier():
    short = {"input_tokens": 100_000, "output_tokens": 1000}
    long = {"input_tokens": 100_001, "output_tokens": 1000}
    # 費用一律無條件進位到整數微美元（寧可多算不少算）
    assert pricing.cost_micro("claude-haiku-5-5", short, D) == math.ceil(100_000 * 0.10 + 1000 * 0.50)
    assert pricing.cost_micro("claude-haiku-5-5", long, D) == math.ceil(100_001 * 0.50 + 1000 * 2.50)


def test_haiku_tier_counts_cache_reads():
    u = {"input_tokens": 10, "cache_read_input_tokens": 100_000, "output_tokens": 0}
    assert pricing.cost_micro("claude-haiku-5-5", u, D) == pytest.approx(10 * 0.50 + 100_000 * 0.05, abs=1)


def test_web_search_and_container():
    u = {"input_tokens": 0, "output_tokens": 0, "server_tool_use": {"web_search_requests": 3}}
    assert pricing.cost_micro("claude-sonnet-5-5", u, D) == 30_000
    # 10 秒那次按最低 300 秒計：(300+400)/3600*0.05 美元
    assert pricing.cost_micro("claude-sonnet-5-5", {"output_tokens": 0}, D, container_runs=[10, 400]) == 9723


def test_unknown_model_raises():
    with pytest.raises(KeyError):
        pricing.cost_micro("gpt-5", {"output_tokens": 1}, D)


def test_input_upper_bound_is_at_least_bytes():
    body = {"system": "你好" * 100, "messages": [{"role": "user", "content": "abc" * 1000}]}
    assert pricing.input_tokens_upper(body) > len("你好".encode()) * 100 + 3000


def test_affordable_output_consistent_with_max_cost():
    extras = pricing.tool_extras_micro({"tools": [{"type": "web_search_20260209", "max_uses": 5}]}, D)
    cap = pricing.affordable_output("claude-sonnet-5-5", 5000, extras, 1_000_000, D)
    assert pricing.max_cost_micro("claude-sonnet-5-5", 5000, cap, extras, D) <= 1_000_000
    assert pricing.max_cost_micro("claude-sonnet-5-5", 5000, cap + 1, extras, D) > 1_000_000


def test_file_id_forces_exact_count():
    body = {"messages": [{"role": "user", "content": [{"type": "document", "source": {"type": "file", "file_id": "f1"}}]}]}
    assert pricing.needs_exact_count(body)
    assert not pricing.needs_exact_count({"messages": [{"role": "user", "content": "hi"}]})
    # container_upload 與沙箱產出檔案的引用不是輸入 token，不必精確計算
    up = {"messages": [{"role": "user", "content": [{"type": "container_upload", "file_id": "f1"}]},
                       {"role": "assistant", "content": [{"type": "bash_code_execution_tool_result", "content": {
                           "content": [{"type": "bash_code_execution_output", "file_id": "f2"}]}}]}]}
    assert not pricing.needs_exact_count(up)


def test_file_image_uses_fixed_upper_not_count_tokens():
    """count_tokens 不接受檔案來源；圖片每張在第一段加固定上限，不走第二段。"""
    img = {"type": "image", "source": {"type": "file", "file_id": "f1"}}
    plain = {"messages": [{"role": "user", "content": [{"type": "text", "text": "看圖"}]}]}
    one = {"messages": [{"role": "user", "content": [img, {"type": "text", "text": "看圖"}]}]}
    two = {"messages": [{"role": "user", "content": [img]}, {"role": "assistant", "content": "好"},
                        {"role": "user", "content": [img, {"type": "text", "text": "看圖"}]}]}
    assert not pricing.needs_exact_count(one)
    base = pricing.input_tokens_upper(plain)
    assert pricing.input_tokens_upper(one) >= base + pricing.IMAGE_FILE_TOKENS_UPPER
    assert pricing.input_tokens_upper(two) >= base + 2 * pricing.IMAGE_FILE_TOKENS_UPPER   # 舊回合的圖也算
