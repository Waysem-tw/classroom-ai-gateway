"use strict";
const $ = (id) => document.getElementById(id);
const slug = location.pathname.split("/").filter(Boolean)[1];
let info = null, sid = "";
const show = (id) => ["step1", "step-new", "step-back"].forEach((s) => $(s).classList.toggle("hidden", s !== id));
const err = (t) => { $("msg").textContent = t || ""; };

async function post(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.error === "string" ? d.error : "請確認輸入的內容。");
  return d;
}

fetch(`/c/${slug}/info`).then(async (r) => {
  const d = await r.json();
  if (!r.ok) { err(d.error || "找不到這個課程連結"); $("next").disabled = true; return; }
  info = d;
  $("title").textContent = d.name;
  $("kind-line").textContent = "網頁聊天課（手機或電腦都可以）";
  $("audit-box").classList.toggle("hidden", !d.audit);
  if (d.status === "ended") { err("本堂課已結束。"); }
});

$("next").onclick = async () => {
  err("");
  try {
    const d = await post(`/c/${slug}/lookup`, { student_id: $("sid").value });
    sid = d.student_id;
    if (d.registered) { $("sid-back").textContent = sid; show("step-back"); $("pin").focus(); }
    else { $("sid-new").textContent = sid; show("step-new"); $("pw").focus(); }
  } catch (e) { err(e.message); }
};
$("sid").onkeydown = (e) => { if (e.key === "Enter") $("next").click(); };
document.querySelectorAll("[data-back]").forEach((a) => (a.onclick = () => { err(""); show("step1"); $("sid").focus(); }));

function done(d) {
  location.href = d.redirect;
}
$("go-new").onclick = async () => {
  err("");
  if (!/^\d{4,6}$/.test($("pin1").value)) return err("個人密碼要是 4～6 位數字。");
  if ($("pin1").value !== $("pin2").value) return err("兩次輸入的個人密碼不一樣。");
  if (info?.audit && !$("ack").checked) return err("請先勾選「我知道了」。");
  try { done(await post(`/c/${slug}/claim`, { class_password: $("pw").value, student_id: sid, pin: $("pin1").value, audit_ack: $("ack").checked })); }
  catch (e) { err(e.message); }
};
$("go-back").onclick = async () => {
  err("");
  try { done(await post(`/c/${slug}/login`, { student_id: sid, pin: $("pin").value })); }
  catch (e) { err(e.message); }
};
$("pin").onkeydown = (e) => { if (e.key === "Enter") $("go-back").click(); };
