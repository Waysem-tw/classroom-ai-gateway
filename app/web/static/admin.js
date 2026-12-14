"use strict";
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const twd = (n) => (n > 0 && n < 0.005) ? "< NT$ 0.01"   // 有花錢但不到 1 分，不要顯示成 0.00 讓老師誤會
  : "NT$ " + (n ?? 0).toLocaleString("zh-TW", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const KIND = { chat: "聊天課" };
const STATUS = { open: "開放中", paused: "暫停", ended: "已結束" };
const DAYS = ["一", "二", "三", "四", "五", "六", "日"];
let currentPool = null, liveTimer = null, currentAudit = false;

async function api(method, url, body) {
  const r = await fetch(url, { method, headers: body ? { "content-type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && url !== "/admin/api/login") { showLogin(); throw new Error(data.error || "請先登入"); }
  if (!r.ok) {
    const d = data.error ?? data.detail;
    throw new Error(typeof d === "string" ? d : (Array.isArray(d) ? "欄位格式不正確：" + d.map((x) => x.loc?.slice(-1)[0]).join("、") : "操作失敗"));
  }
  return data;
}
function msg(el, text, ok) { el.textContent = text; el.className = "msg " + (ok ? "ok" : "err"); }

function showLogin() { $("login").classList.remove("hidden"); $("app").classList.add("hidden"); stopLive(); }
async function boot() {
  try {
    const me = await api("GET", "/admin/api/me");
    $("login").classList.add("hidden"); $("app").classList.remove("hidden");
    $("me-name").textContent = me.username;
    $("key-status").textContent = me.has_key ? `已設定（${me.key_verified_at?.slice(0, 16).replace("T", " ")} 驗證）` : "尚未設定";
    $("key-del").classList.toggle("hidden", !me.has_key);
    $("key-del").dataset.left = me.anthropic_files_left || 0;
    $("rate-in").value = me.usd_twd_rate;
    await loadPools();
  } catch (e) { /* showLogin 已處理 */ }
}

$("lg-btn").onclick = async () => {
  try { await api("POST", "/admin/api/login", { username: $("lg-user").value, password: $("lg-pass").value }); $("lg-pass").value = ""; boot(); }
  catch (e) { msg($("lg-msg"), e.message); }
};
$("lg-pass").onkeydown = (e) => { if (e.key === "Enter") $("lg-btn").click(); };
$("logout").onclick = async () => { await api("POST", "/admin/api/logout"); showLogin(); };

$("key-btn").onclick = async () => {
  const btn = $("key-btn"); btn.disabled = true; msg($("key-msg"), "向 Anthropic 驗證中…", true);
  try { await api("PUT", "/admin/api/key", { key: $("key-in").value }); $("key-in").value = ""; msg($("key-msg"), "驗證成功，已加密儲存。", true); boot(); }
  catch (e) { msg($("key-msg"), e.message); }
  finally { btn.disabled = false; }
};
$("key-del").onclick = async () => {
  const left = +$("key-del").dataset.left;
  let text = "刪除後，系統裡的 key 會清掉，學生暫時無法使用（之後可再貼上新的 key）。";
  if (left > 0) text += `\n\n注意：還有 ${left} 個學生檔案存在你的 Anthropic 帳號裡。刪除 key 後，系統到期時無法替你刪除這些檔案（系統這邊的內容仍會照常刪除）。`;
  text += "\n\n建議同時到 Anthropic Console 把這把 key 停用。確定要刪除嗎？";
  if (!confirm(text)) return;
  try { await api("DELETE", "/admin/api/key"); msg($("key-msg"), "key 已從系統刪除。", true); boot(); }
  catch (e) { msg($("key-msg"), e.message); }
};
$("pw-btn").onclick = async () => {
  const oldPw = $("pw-old").value, newPw = $("pw-new").value;
  if (newPw.length < 8) return msg($("pw-msg"), "新密碼至少 8 個字。");
  if (newPw !== $("pw-new2").value) return msg($("pw-msg"), "兩次輸入的新密碼不一樣。");
  const btn = $("pw-btn"); btn.disabled = true;
  try {
    await api("PUT", "/admin/api/account/password", { old_password: oldPw, new_password: newPw });
    ["pw-old", "pw-new", "pw-new2"].forEach((id) => { $(id).value = ""; });
    msg($("pw-msg"), "密碼已更改。其他裝置上的登入已被登出。", true);
  } catch (e) { msg($("pw-msg"), e.message); }
  finally { btn.disabled = false; }
};
$("rate-btn").onclick = async () => {
  try { await api("PUT", "/admin/api/rate", { usd_twd_rate: parseFloat($("rate-in").value) }); msg($("key-msg"), "匯率已更新。", true); loadPools(); }
  catch (e) { msg($("key-msg"), e.message); }
};

let endedOpen = false;   // 「已結束的課」收合狀態，重新整理清單時保留
async function loadPools() {
  const pools = await api("GET", "/admin/api/pools");
  const item = (p) => `
    <div class="pool-item">
      <div><span class="link" data-id="${p.id}">${esc(p.name)}</span>
        <span class="tag ${p.status}">${STATUS[p.status]}</span>
        <span class="muted">${KIND[p.client_kind]}｜每人 ${twd(p.per_seat_twd)}｜總預算 ${twd(p.budget_twd)}</span></div>
      <span class="muted">/c/${esc(p.slug)}</span>
    </div>`;
  const active = pools.filter((p) => p.status !== "ended");
  const ended = pools.filter((p) => p.status === "ended");
  let html = active.length ? active.map(item).join("")
    : `<p class="muted">${ended.length ? "目前沒有進行中的課。" : "還沒有點數池。"}按「建立新池」開始。</p>`;
  if (ended.length) {
    // 開過的課預設收合，清單只留進行中與暫停的課
    html += `<details class="ended-pools"${endedOpen ? " open" : ""}><summary>已結束的課（${ended.length}）</summary>`
      + ended.map(item).join("") + "</details>";
  }
  $("pools").innerHTML = html;
  const det = document.querySelector("#pools .ended-pools");
  if (det) det.ontoggle = () => { endedOpen = det.open; };
  document.querySelectorAll("#pools .link").forEach((el) => (el.onclick = () => openPool(+el.dataset.id)));
}

// ------------------------------------------------------------ 建立新池
function hourRow(h = { days: [0, 1, 2, 3, 4], start: "08:00", end: "17:00" }) {
  const div = document.createElement("div");
  div.className = "row hour-row"; div.style.marginTop = "6px";
  div.innerHTML = DAYS.map((d, i) => `<label class="inline"><input type="checkbox" value="${i}" ${h.days.includes(i) ? "checked" : ""}>週${d}</label>`).join("")
    + `<input type="time" class="h-start" value="${h.start}"> 到 <input type="time" class="h-end" value="${h.end}"> <button type="button">刪除</button>`;
  div.querySelector("button").onclick = () => div.remove();
  return div;
}
$("c-add-hour").onclick = () => $("c-hours").appendChild(hourRow());
$("c-kind").onchange = () => $("c-chat-opts").classList.toggle("hidden", $("c-kind").value !== "chat");
$("new-pool-btn").onclick = () => { $("create-card").classList.remove("hidden"); $("detail-card").classList.add("hidden"); stopLive(); };
$("c-cancel").onclick = () => $("create-card").classList.add("hidden");
$("c-submit").onclick = async () => {
  const hours = [...document.querySelectorAll(".hour-row")].map((r) => ({
    days: [...r.querySelectorAll("input[type=checkbox]:checked")].map((c) => +c.value),
    start: r.querySelector(".h-start").value, end: r.querySelector(".h-end").value,
  }));
  const allowed = [...document.querySelectorAll(".c-model:checked")].map((c) => c.value);
  const body = {
    name: $("c-name").value.trim(), client_kind: $("c-kind").value,
    budget_twd: +$("c-budget").value, per_seat_twd: +$("c-seat").value,
    allowed_models: allowed, fallback_model: $("c-fallback").value, effort: $("c-effort").value || null,
    output_cap: +$("c-cap").value, hours, code_exec: $("c-code").checked, web_search: $("c-web").checked,
    audit: $("c-audit").checked, retention_days: +$("c-ret").value, max_students: +$("c-max").value,
  };
  if (!allowed.includes(body.fallback_model)) return msg($("c-msg"), "「改用」的模型必須是勾選的可用模型之一。");
  try { const p = await api("POST", "/admin/api/pools", body); $("create-card").classList.add("hidden"); await loadPools(); openPool(p.id); }
  catch (e) { msg($("c-msg"), e.message); }
};

// ------------------------------------------------------------ 池詳情與即時用量
function stopLive() { if (liveTimer) clearInterval(liveTimer); liveTimer = null; }
async function openPool(id) {
  currentPool = id; $("create-card").classList.add("hidden"); $("detail-card").classList.remove("hidden");
  $("d-msg").textContent = "";
  await refreshLive(true);
  stopLive(); liveTimer = setInterval(refreshLive, 5000);
}
$("d-back").onclick = () => { $("detail-card").classList.add("hidden"); stopLive(); loadPools(); };
$("d-copy").onclick = () => navigator.clipboard.writeText($("d-link").textContent);

async function refreshLive(fillInputs) {
  if (!currentPool) return;
  const d = await api("GET", `/admin/api/pools/${currentPool}/live`);
  const p = d.pool;
  $("d-title").innerHTML = `${esc(p.name)} <span class="tag ${p.status}">${STATUS[p.status]}</span> <span class="muted">${KIND[p.client_kind]}</span>`;
  $("d-link").textContent = `${location.origin}/c/${p.slug}`;
  $("d-pause").textContent = p.status === "paused" ? "恢復使用" : "暫停全班";
  $("d-pause").disabled = $("d-end").disabled = p.status === "ended";
  if (fillInputs) { $("d-seat").value = p.per_seat_twd.toFixed(2); $("d-budget").value = p.budget_twd.toFixed(2); $("d-name").value = p.name; }
  $("d-rename").disabled = p.status === "ended";
  // 保存期限提醒與匯出連結
  const ex = $("d-expiry");
  if (p.purged_at) {
    ex.textContent = `學生內容已依保存期限於 ${p.purged_at.slice(0, 16).replace("T", " ")} 刪除，用量紀錄仍保留。`
      + (p.orphan_files > 0 ? `其中 ${p.orphan_files} 個檔案因 key 已刪除或失效，仍留在你的 Anthropic 帳號裡，系統無法代刪。` : "");
    ex.classList.remove("hidden");
  }
  else if (p.content_expires_at) {
    const d = Math.max(0, p.content_days_left);
    ex.innerHTML = `學生內容（稽核紀錄、對話、檔案）將於 <b>${esc(p.content_expires_at.replace("T", " "))}</b> 自動刪除（剩 ${d.toFixed(1)} 天）。`
      + (d <= 3 ? " <b>即將到期，需要保留請先匯出。</b>" : "");
    ex.classList.remove("hidden");
  } else ex.classList.add("hidden");
  const base = `/admin/api/pools/${p.id}/export/`;
  $("d-exp-usage").href = base + "usage.csv";
  $("d-exp-audit").href = base + "audit.csv"; $("d-exp-audit").classList.toggle("hidden", !p.audit);
  $("d-exp-files").href = base + "files.zip"; $("d-exp-files").classList.toggle("hidden", !p.audit || p.client_kind !== "chat");
  currentAudit = p.audit;
  $("d-spent").textContent = twd(d.totals.spent_twd);
  $("d-res").textContent = twd(d.totals.reserved_twd);
  $("d-left").textContent = twd(d.totals.remaining_twd);
  $("d-claimed").textContent = `${d.seats.length} / ${p.max_students}`;
  $("d-pass").textContent = p.class_password || "（舊池，看不到原文，請按「換一組」）";
  $("d-pass-new").disabled = $("d-pass-set").disabled = p.status === "ended";
  $("d-updated").textContent = "最後更新 " + new Date().toLocaleTimeString("zh-TW");
  $("d-seats").innerHTML = d.seats.map((s) => `
    <tr><td>${esc(s.student_id)}</td>
      <td>${s.paused ? '<span class="tag paused">暫停</span>' : s.claimed ? `<span class="tag open">已領取</span> <span class="muted">${s.devices} 台裝置</span>` : '<span class="muted">已重置，待重新領取</span>'}</td>
      <td class="num">${twd(s.limit_twd)}${Math.abs(s.adjust_twd) >= 0.005 ? `<br><span class="muted">${s.adjust_twd > 0 ? "+" : "−"}${twd(Math.abs(s.adjust_twd)).replace("NT$ ", "")}</span>` : ""}</td>
      <td class="num">${twd(s.spent_twd)}</td><td class="num">${twd(s.remaining_twd)}</td>
      <td class="num">${s.requests}</td><td class="num">${s.denied}</td><td class="num">${s.errors}</td>
      <td>${s.last_ts ? s.last_ts.slice(11, 19) : ""}</td>
      <td><button data-seat="${s.seat_no}" data-act="${s.paused ? "resume" : "pause"}">${s.paused ? "恢復" : "暫停"}</button>
          ${s.claimed ? `<button data-seat="${s.seat_no}" data-act="reset">重置</button>` : ""}
          <button data-seat="${s.seat_no}" data-act="adjust">調額度</button>
          <button class="danger" data-seat="${s.seat_no}" data-act="delete">刪除</button>
          ${currentAudit && s.requests ? `<button data-seat="${s.seat_no}" data-act="audit">查看紀錄</button>` : ""}</td></tr>`).join("");
  document.querySelectorAll("#d-seats button").forEach((b) => (b.onclick = () =>
    seatAction(+b.dataset.seat, b.dataset.act, b.closest("tr").firstElementChild.textContent)));
}
async function seatAction(seat, act, sid) {
  try {
    if (act === "audit") return showAudit(seat, sid);
    if (act === "adjust") {
      const v = prompt(`學號 ${sid}：在全班每人額度之外多給或少給多少台幣？\n例：輸入 10 表示多給 10 元，輸入 -5 表示少給 5 元。`);
      if (v === null || v.trim() === "") return;
      const n = parseFloat(v);
      if (!isFinite(n) || n === 0) return msg($("d-msg"), "請輸入不是 0 的數字，例如 10 或 -5。");
      await api("PATCH", `/admin/api/pools/${currentPool}/seats/${seat}`, { adjust_twd: n });
      msg($("d-msg"), `學號 ${sid} 的額度已${n > 0 ? "增加" : "減少"} ${Math.abs(n)} 元。`, true);
      return refreshLive();
    }
    if (act === "reset") {
      if (!confirm(`重置學號 ${sid}？會清掉個人密碼，所有裝置的登入立即失效；學生再用班級密碼重新領取即可（額度與對話紀錄保留）。適用於忘記個人密碼或被冒領。`)) return;
      await api("POST", `/admin/api/pools/${currentPool}/seats/${seat}/reset`);
    } else if (act === "delete") {
      if (!confirm(`刪除學號 ${sid}？適用於學號打錯。憑證立即失效、空出一個名額；已用掉的費用仍記在報告裡。`)) return;
      await api("DELETE", `/admin/api/pools/${currentPool}/seats/${seat}`);
    } else await api("PATCH", `/admin/api/pools/${currentPool}/seats/${seat}`, { paused: act === "pause" });
    refreshLive();
  } catch (e) { msg($("d-msg"), e.message); }
}
$("d-pause").onclick = async () => {
  const paused = $("d-pause").textContent === "暫停全班";
  try { await api("PATCH", `/admin/api/pools/${currentPool}`, { status: paused ? "paused" : "open" }); refreshLive(); }
  catch (e) { msg($("d-msg"), e.message); }
};
$("d-end").onclick = async () => {
  if (!confirm("結束本池？結束後學生不能再使用，也不能重新開放。保存期限從現在起算。")) return;
  try { await api("PATCH", `/admin/api/pools/${currentPool}`, { status: "ended" }); refreshLive(); }
  catch (e) { msg($("d-msg"), e.message); }
};
$("d-rename").onclick = async () => {
  const name = $("d-name").value.trim();
  if (!name) return msg($("d-msg"), "課程名稱不能空白。");
  try { await api("PATCH", `/admin/api/pools/${currentPool}`, { name }); msg($("d-msg"), "課程名稱已更新。", true); refreshLive(true); loadPools(); }
  catch (e) { msg($("d-msg"), e.message); }
};
$("d-save").onclick = async () => {
  try { await api("PATCH", `/admin/api/pools/${currentPool}`, { per_seat_twd: +$("d-seat").value, budget_twd: +$("d-budget").value }); msg($("d-msg"), "額度已更新。", true); refreshLive(true); }
  catch (e) { msg($("d-msg"), e.message); }
};

// ------------------------------------------------------------ 課後報告與稽核檢視
$("d-report-btn").onclick = async () => {
  const box = $("d-report");
  if (!box.classList.contains("hidden")) { box.classList.add("hidden"); return; }
  try {
    const r = await api("GET", `/admin/api/pools/${currentPool}/report`);
    const t = r.totals;
    box.innerHTML = `<div class="stats"><div>使用人數<b>${t.active_seats}</b></div><div>請求數<b>${t.requests}</b></div>
      <div>總費用<b>${twd(t.cost_twd)}</b></div><div>容器時間（估算、未扣款）<b>${t.container_hours.toFixed(2)} 小時</b></div>
      <div>帳目核對<b>${t.consistent ? "一致" : "不一致，請回報"}</b></div></div>
      <table><thead><tr><th>模型</th><th class="num">成功請求</th><th class="num">費用</th></tr></thead><tbody>
      ${r.models.map((m) => `<tr><td>${esc(m.model)}</td><td class="num">${m.requests}</td><td class="num">${twd(m.cost_twd)}</td></tr>`).join("")}
      </tbody></table>`;
    box.classList.remove("hidden");
  } catch (e) { msg($("d-msg"), e.message); }
};
$("d-pass-new").onclick = async () => {
  if (!confirm("換一組新的班級密碼？已經領取的學生不受影響，還沒領取的要用新密碼。")) return;
  try { await api("POST", `/admin/api/pools/${currentPool}/password`, {}); refreshLive(); }
  catch (e) { msg($("d-msg"), e.message); }
};
$("d-pass-set").onclick = async () => {
  const v = prompt("輸入新的班級密碼（3～20 個字，英文會轉成大寫）：");
  if (!v) return;
  try { await api("POST", `/admin/api/pools/${currentPool}/password`, { class_password: v }); refreshLive(); }
  catch (e) { msg($("d-msg"), e.message); }
};
async function showAudit(seat, sid) {
  try {
    const a = await api("GET", `/admin/api/pools/${currentPool}/seats/${seat}/audit`);
    $("a-title").textContent = `學號 ${sid} 的紀錄`;
    const block = (who, text, ts) => `<div style="margin:8px 0"><div class="muted">${who}　${esc((ts || "").slice(11, 19))}</div>
      <div style="white-space:pre-wrap;border:1px solid var(--line);border-radius:6px;padding:8px">${esc(text || "（沒有文字，可能只有檔案或程式執行）")}</div></div>`;
    $("a-body").innerHTML = a.kind === "chat"
      ? (a.conversations.length ? a.conversations.map((c) => `<h2>${esc(c.title || "（未命名對話）")}</h2>`
          + c.messages.map((m) => block(m.role === "user" ? "學生" : "AI", m.text, m.ts)).join("")).join("") : '<p class="muted">沒有對話紀錄。</p>')
      : (a.inputs.length ? a.inputs.map((x) => block("學生輸入", x.text, x.ts)).join("") : '<p class="muted">沒有輸入紀錄。</p>');
    $("audit-card").classList.remove("hidden");
    $("audit-card").scrollIntoView({ behavior: "smooth" });
  } catch (e) { msg($("d-msg"), e.message); }
}
$("a-close").onclick = () => $("audit-card").classList.add("hidden");

boot();
