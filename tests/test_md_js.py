"""md.js 的裸網址轉連結。用 node 執行前端檔案；沒有 node 就跳過。"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

MD = Path(__file__).resolve().parents[1] / "app" / "web" / "static" / "md.js"
CASES = {
    "plain": "來源：https://a.example/x?p=1&q=2。",
    "paren": "（https://a.example/x）",
    "ascii_paren": "(see https://a.example/x)",
    "wiki_paren": "https://en.example/wiki/A_(b)",
    "quoted": '"https://a.example/x"',
    "md_link": "[官網](https://a.example/x)",
    "bold_link_text": "[**官網**](https://a.example/x)",
    "bold_url": "**https://a.example/x**",
    "code": "`https://a.example/x`",
    "js_scheme": "javascript:alert(1)",
    "html": "<script>alert(1)</script> https://a.example/<b>",
    "bare_scheme": "https:// 不是網址",
}

JS = """
global.window = global;
require(process.argv[1]);
const cases = JSON.parse(process.argv[2]);
const out = {};
for (const [k, v] of Object.entries(cases)) out[k] = window.renderMarkdown(v);
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def html():
    node = shutil.which("node")
    if not node:
        pytest.skip("沒有 node")
    r = subprocess.run([node, "-e", JS, str(MD), json.dumps(CASES)], capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    return json.loads(r.stdout.decode("utf-8"))


A = '<a href="{0}" target="_blank" rel="noopener noreferrer">{1}</a>'


def test_bare_url_linked_without_trailing_punct(html):
    assert html["plain"] == "<p>來源：" + A.format("https://a.example/x?p=1&amp;q=2", "https://a.example/x?p=1&amp;q=2") + "。</p>"
    assert html["paren"] == "<p>（" + A.format("https://a.example/x", "https://a.example/x") + "）</p>"
    assert html["ascii_paren"] == "<p>(see " + A.format("https://a.example/x", "https://a.example/x") + ")</p>"
    assert A.format("https://en.example/wiki/A_(b)", "https://en.example/wiki/A_(b)") in html["wiki_paren"]
    assert html["quoted"] == "<p>&quot;" + A.format("https://a.example/x", "https://a.example/x") + "&quot;</p>"


def test_existing_markdown_unchanged(html):
    assert html["md_link"] == "<p>" + A.format("https://a.example/x", "官網") + "</p>"
    assert html["bold_link_text"] == "<p>" + A.format("https://a.example/x", "<b>官網</b>") + "</p>"
    assert html["bold_url"] == "<p><b>" + A.format("https://a.example/x", "https://a.example/x") + "</b></p>"
    assert html["code"] == "<p><code>https://a.example/x</code></p>"


def test_no_unsafe_output(html):
    assert "<a" not in html["js_scheme"] and "<a" not in html["bare_scheme"]
    assert "<script>" not in html["html"] and "&lt;script&gt;" in html["html"]
    assert A.format("https://a.example/", "https://a.example/") + "&lt;b&gt;" in html["html"]
