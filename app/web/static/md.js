"use strict";
// 精簡 Markdown 排版（放在專案內，不從外部 CDN 載入）。
// 安全原則：先把整段文字做 HTML 跳脫，再加標籤；連結只接受 http(s)，所以模型輸出的 HTML 不會被執行。
(function () {
  const esc = (s) => s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const A = (href, text) => `<a href="${href}" target="_blank" rel="noopener noreferrer">${text}</a>`;
  // 裸網址（AI 照「附上來源」寫的網址常是裸網址）。只認 ASCII 網址字元，所以緊接中文會斷開；
  // 文字已先跳脫，結尾的標點與 &quot; &#39; &gt; 不算網址；右括號只在網址內沒有左括號時才切掉。
  function bare(u) {
    let tail = "";
    const cut = u.search(/&(lt|gt|quot|#39);/);          // 跳脫過的 < > " ' 不會出現在網址裡，從那裡切開
    if (cut >= 0) { tail = u.slice(cut); u = u.slice(0, cut); }
    for (;;) {
      const m = u.match(/(&quot;|&#39;|&gt;|&lt;|[.,;:!?\]*])$/) || (/\)$/.test(u) && !u.includes("(") ? [")"] : null);
      if (!m) break;
      tail = m[0] + tail; u = u.slice(0, -m[0].length);
    }
    return (/^https?:\/\/[^/]/.test(u) ? A(u, u) : u) + tail;
  }
  function inline(s) {
    const codes = [], links = [];
    s = s.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, t, u) => { links.push([u, t]); return `\u0001${links.length - 1}\u0001`; });
    s = s.replace(/https?:\/\/[A-Za-z0-9\-._~:/?#[\]@!$&'()*+,;=%]+/g, bare);
    const emph = (x) => x.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/(^|[^*])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>");
    s = emph(s).replace(/\u0001(\d+)\u0001/g, (_, i) => A(links[+i][0], emph(links[+i][1])));
    return s.replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[+i]}</code>`);
  }
  function table(lines) {
    const rows = lines.filter((l, i) => !(i === 1 && /^\s*\|?\s*:?-+/.test(l)))
      .map((l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => inline(c.trim())));
    const [head, ...body] = rows;
    return "<table><thead><tr>" + head.map((c) => `<th>${c}</th>`).join("") + "</tr></thead><tbody>"
      + body.map((r) => "<tr>" + r.map((c) => `<td>${c}</td>`).join("") + "</tr>").join("") + "</tbody></table>";
  }
  window.renderMarkdown = function (src) {
    const lines = esc(src || "").split("\n");
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const l = lines[i];
      if (/^```/.test(l)) {
        const buf = []; i++;
        while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
        i++; out.push(`<pre><code>${buf.join("\n")}</code></pre>`); continue;
      }
      const h = l.match(/^(#{1,4})\s+(.*)/);
      if (h) { out.push(`<h${h[1].length + 2}>${inline(h[2])}</h${h[1].length + 2}>`); i++; continue; }
      if (/^\s*\|.*\|\s*$/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-+/.test(lines[i + 1])) {
        const buf = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) buf.push(lines[i++]);
        out.push(table(buf)); continue;
      }
      if (/^\s*([-*]|\d+\.)\s+/.test(l)) {
        const ordered = /^\s*\d+\./.test(l); const buf = [];
        const start = ordered ? parseInt(l.trim(), 10) : 1;
        const isItem = (s) => ordered ? /^\s*\d+\.\s+/.test(s) : /^\s*[-*]\s+/.test(s);
        for (;;) {
          if (i < lines.length && isItem(lines[i])) { buf.push(lines[i++].replace(/^\s*([-*]|\d+\.)\s+/, "")); continue; }
          // 項目之間空一行仍算同一個清單（模型常這樣寫，不處理的話每一點都會顯示成 1.）
          let j = i; while (j < lines.length && !lines[j].trim()) j++;
          if (j > i && j < lines.length && isItem(lines[j])) { i = j; continue; }
          break;
        }
        const tag = ordered ? "ol" : "ul";
        out.push(`<${tag}${ordered && start > 1 ? ` start="${start}"` : ""}>` + buf.map((x) => `<li>${inline(x)}</li>`).join("") + `</${tag}>`); continue;
      }
      if (!l.trim()) { i++; continue; }
      const buf = [];
      while (i < lines.length && lines[i].trim() && !/^(```|#{1,4}\s|\s*([-*]|\d+\.)\s+|\s*\|)/.test(lines[i])) buf.push(inline(lines[i++]));
      if (buf.length) out.push(`<p>${buf.join("<br>")}</p>`); else out.push(`<p>${inline(lines[i++])}</p>`);
    }
    return out.join("");
  };
})();
