"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const twd = (n) => (n > 0 && n < 0.005) ? "< NT$ 0.01" : "NT$ " + (n ?? 0).toFixed(2);
let me = null, convId = null, pending = [], busy = false;

async function api(method, url, body) {
  const r = await fetch(url, { method, headers: body ? { "content-type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.error === "string" ? d.error : "操作失敗");
  return d;
}
function showErr(t) { $("err").textContent = t || ""; }

async function boot() {
  try { me = await api("GET", "/chat/api/me"); }
  catch (e) { document.body.innerHTML = `<main><div class="card">${esc(e.message)}</div></main>`; return; }
  $("pool-name").textContent = me.pool_name;
  $("seat").textContent = `學號 ${me.student_id}`;
  $("remaining").textContent = twd(me.remaining_twd);
  if (me.audit) $("audit-tag").innerHTML = '<span class="tag paused">老師看得到你的輸入</span>';
  if (!me.code_exec) { $("attach-label").classList.add("hidden"); $("camera-label").classList.add("hidden"); }
  const NAMES = { "claude-haiku-5-5": "Haiku 5.5（快、省）", "claude-sonnet-5-5": "Sonnet 5.5", "claude-opus-5-5": "Opus 5.5（強、貴）" };
  $("model").innerHTML = me.models.map((m) => `<option value="${m}" ${m === me.default_model ? "selected" : ""}>${NAMES[m] || m}</option>`).join("");
  await loadConvs();
}

async function loadConvs() {
  const list = await api("GET", "/chat/api/conversations");
  $("convs").innerHTML = list.map((c) => `<div class="conv ${c.id === convId ? "active" : ""}" data-id="${c.id}">${esc(c.title || "（新對話）")}</div>`).join("");
  document.querySelectorAll(".conv").forEach((el) => (el.onclick = () => { closeMenu(); openConv(+el.dataset.id); }));
}
// 手機版抽屜
const closeMenu = () => document.querySelector("aside").classList.remove("open");
$("menu-btn").onclick = (e) => { e.stopPropagation(); document.querySelector("aside").classList.toggle("open"); };
$("msgs").addEventListener("click", closeMenu);

function addRow(role) {
  if (!$("msgs").querySelector(".msg-row")) $("msgs").innerHTML = "";
  const row = document.createElement("div");
  row.className = "msg-row " + role;
  row.innerHTML = `<div class="who">${role === "user" ? "你" : "AI 助教"}</div><div class="bubble"></div>`;
  $("msgs").appendChild(row);
  return row.querySelector(".bubble");
}
function fileLink(f) { return `<a class="filelink" href="/chat/api/files/${f.id}">⬇ ${esc(f.filename || f.name)}</a>`; }
// 網頁搜尋來源清單：預設收合；網址只收 http(s)，標題與網址都跳脫
function sourcesHtml(items) {
  const ok = items.filter((s) => /^https?:\/\//.test(s.url || ""));
  if (!ok.length) return "";
  const li = ok.map((s) => {
    let host = ""; try { host = new URL(s.url).hostname.replace(/^www\./, ""); } catch { /* 顯示網址本身 */ }
    return `<li><a href="${esc(s.url)}" target="_blank" rel="noopener noreferrer">${esc(s.title || s.url)}</a>`
      + (host ? ` <span class="host">${esc(host)}</span>` : "") + "</li>";
  }).join("");
  return `<details class="sources"><summary>🔎 搜尋到的網頁（${ok.length}）</summary>`
    + `<p class="muted">它搜尋到的網頁，不代表每一頁都有用到。</p><ol>${li}</ol></details>`;
}

async function openConv(id) {
  convId = id;
  const v = await api("GET", `/chat/api/conversations/${id}`);
  $("msgs").innerHTML = "";
  for (const m of v.messages) {
    const b = addRow(m.role);
    let html = "";
    for (const p of m.parts) {
      if (p.t === "text") html += m.role === "user" ? `<p>${esc(p.text).replace(/\n/g, "<br>")}</p>` : renderMarkdown(p.text);
      else if (p.t === "attach") html += `<span class="chip">📎 ${esc(p.name)}</span>`;
      else if (p.t === "tool") html += `<div class="status">⚙ 執行了程式</div>`;
      else if (p.t === "search") html += `<div class="status">🔎 上網搜尋了 ${Number(p.n) || 0} 次</div>`;
      else if (p.t === "sources") html += sourcesHtml(p.items || []);
      else if (p.t === "file") html += fileLink(p);
    }
    b.innerHTML = html;
  }
  $("msgs").scrollTop = $("msgs").scrollHeight;
  loadConvs();
}

$("new-conv").onclick = async () => {
  closeMenu();
  const r = await api("POST", "/chat/api/conversations", { model: $("model").value });
  pending = []; renderChips();
  await openConv(r.id);
  $("msgs").innerHTML = '<p class="muted" style="text-align:center;margin-top:20vh">新對話已建立，輸入訊息開始。</p>';
  $("input").focus();
};

// ------------------------------------------------------------ 上傳
function renderChips() { $("chips").innerHTML = pending.map((f) => `<span class="chip">📎 ${esc(f.filename)}</span>`).join(""); }
// 圖片在瀏覽器先縮到長邊 1568 像素、轉 JPEG 再上傳（手機原圖常 2～6 MB，全班同時傳會慢；
// Claude 本來也會把大圖縮小再看）。本來就不大於 1568 的、GIF（可能是動畫）、瀏覽器解不開的格式都原檔上傳
const MAX_SIDE = 1568;
async function shrinkImage(f) {
  if (!/^image\/(jpeg|png|webp|heic|heif)$/i.test(f.type)) return f;
  let bmp;
  try { bmp = await createImageBitmap(f); } catch { return f; }
  const scale = MAX_SIDE / Math.max(bmp.width, bmp.height);
  if (scale >= 1) { bmp.close?.(); return f; }
  const c = document.createElement("canvas");
  c.width = Math.round(bmp.width * scale); c.height = Math.round(bmp.height * scale);
  const g = c.getContext("2d");
  g.fillStyle = "#fff"; g.fillRect(0, 0, c.width, c.height);   // 透明 PNG 轉 JPEG 時底色用白，不變黑
  g.drawImage(bmp, 0, 0, c.width, c.height); bmp.close?.();
  const blob = await new Promise((res) => c.toBlob(res, "image/jpeg", 0.88));
  if (!blob) return f;
  const base = (f.name || "photo").replace(/\.[^.]+$/, "") || "photo";
  return new File([blob], base + ".jpg", { type: "image/jpeg" });
}
async function uploadPicked(input) {
  let f = input.files[0]; input.value = "";
  if (!f) return;
  showErr("上傳中…");
  f = await shrinkImage(f);
  if (f.size > me.upload_limit_mb * 1048576) return showErr(`檔案太大，上限是 ${me.upload_limit_mb} MB。`);
  const fd = new FormData(); fd.append("file", f); if (convId) fd.append("conv_id", convId);
  const r = await fetch("/chat/api/files", { method: "POST", body: fd });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) return showErr(d.error || "上傳失敗");
  pending.push(d); renderChips(); showErr("");
}
$("file").onchange = () => uploadPicked($("file"));
$("camera").onchange = () => uploadPicked($("camera"));

// ------------------------------------------------------------ 送出與串流
$("input").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("send").click(); } };
$("send").onclick = async () => {
  if (busy) return;
  const text = $("input").value;
  if (!text.trim() && !pending.length) return;
  showErr("");
  if (!convId) { const r = await api("POST", "/chat/api/conversations", { model: $("model").value }); convId = r.id; }
  const ub = addRow("user");
  ub.innerHTML = `<p>${esc(text).replace(/\n/g, "<br>")}</p>` + pending.map((f) => `<span class="chip">📎 ${esc(f.filename)}</span>`).join("");
  const ids = pending.map((f) => f.id); pending = []; renderChips(); $("input").value = "";
  const ab = addRow("assistant");
  ab.innerHTML = '<div class="status">思考中…</div>';
  busy = true; $("send").disabled = true;
  try { await stream(convId, text, ids, ab); }
  catch (e) { showErr("連線中斷：" + e.message); }
  finally { busy = false; $("send").disabled = false; }
};

async function stream(id, text, fileIds, bubble) {
  const r = await fetch(`/chat/api/conversations/${id}/send`, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ text, file_ids: fileIds }) });
  if (!r.ok) { const d = await r.json().catch(() => ({})); bubble.innerHTML = `<div class="msg err">${esc(d.error || "送出失敗")}</div>`; return; }
  const reader = r.body.getReader(); const dec = new TextDecoder();
  let buf = "", textEl = null, textSrc = "", started = false, raf = 0, searched = false;
  const srcs = [], srcSeen = new Set();
  const ensureStart = () => { if (!started) { bubble.innerHTML = ""; started = true; } };
  const flush = () => { raf = 0; if (textEl) textEl.innerHTML = renderMarkdown(textSrc); $("msgs").scrollTop = $("msgs").scrollHeight; };
  const status = (t) => { ensureStart(); const d = document.createElement("div"); d.className = "status"; d.textContent = t; bubble.appendChild(d); };
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let k;
    while ((k = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, k); buf = buf.slice(k + 2);
      const ev = (raw.match(/^event: (.*)$/m) || [])[1];
      const dataLine = (raw.match(/^data: (.*)$/m) || [])[1];
      if (!dataLine) continue;
      let d; try { d = JSON.parse(dataLine); } catch { continue; }
      if (ev === "gw_error") { ensureStart(); bubble.insertAdjacentHTML("beforeend", `<div class="msg err">${esc(d.message)}</div>`); continue; }
      if (ev === "gw_done") {
        if (d.files?.length) { ensureStart(); bubble.insertAdjacentHTML("beforeend", "<div>" + d.files.map(fileLink).join("") + "</div>"); }
        $("remaining").textContent = twd(d.remaining_twd); loadConvs(); continue;
      }
      if (d.type === "content_block_start") {
        const b = d.content_block || {};
        if (b.type === "text") { ensureStart(); textEl = document.createElement("div"); bubble.appendChild(textEl); textSrc = b.text || ""; }
        else if (b.type === "server_tool_use" && b.name === "web_search") { if (!searched) status("🔎 正在上網搜尋…"); searched = true; }
        else if (b.type === "web_search_tool_result" && Array.isArray(b.content)) {
          for (const it of b.content) if (it?.url && !srcSeen.has(it.url)) { srcSeen.add(it.url); srcs.push({ title: it.title, url: it.url }); }
        }
        // 搜尋工具會自己跑程式過濾結果，有搜尋時不顯示程式狀態
        else if (b.type === "server_tool_use" && b.name === "bash_code_execution" && !searched) status("⚙ 正在執行程式…");
        else if (b.type === "bash_code_execution_tool_result" && !searched) status("✓ 程式執行完成");
      } else if (d.type === "content_block_delta" && d.delta?.type === "text_delta" && textEl) {
        textSrc += d.delta.text; if (!raf) raf = requestAnimationFrame(flush);
      } else if (d.type === "error") {
        const busy = ["rate_limit_error", "overloaded_error"].includes(d.error?.type);
        const text = busy ? "目前使用的人比較多，請等幾秒再送一次。" : (d.error?.message || "發生錯誤");
        ensureStart(); bubble.insertAdjacentHTML("beforeend", `<div class="msg err">${esc(text)}</div>`);
      }
    }
  }
  flush();
  if (srcs.length) { ensureStart(); bubble.insertAdjacentHTML("beforeend", sourcesHtml(srcs)); }
}

boot();
