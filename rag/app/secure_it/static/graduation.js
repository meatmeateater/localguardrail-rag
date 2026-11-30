"use strict";

const $ = id => document.getElementById(id);
const labels = {NORMAL: "正常手冊", INJECTION: "合成注入範例"};
const decisions = {allow: "放行", block: "隔離", review: "需覆核", error: "執行錯誤"};
let csrf = "";
let selection = 0;
let queryVersion = 0;
let exportRecord = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function request(url, body) {
  const options = {credentials: "same-origin"};
  if (body !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json", "x-csrf-token": csrf};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(url, options);
  const result = await response.json();
  if (!response.ok) throw new Error(`${response.status} · ${result.detail || "執行失敗"}`);
  return result;
}

function sourceLink(url) {
  try {
    const source = new URL(url);
    if (source.protocol === "https:" && source.hostname === "learn.microsoft.com") {
      const link = element("a", "官方來源");
      link.href = source.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      return link;
    }
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
  }
  return element("span", "來源網址驗證未通過");
}

async function loadCase(id) {
  const version = ++selection;
  const item = await request("/project/cases/" + encodeURIComponent(id));
  if (version !== selection) return;
  $("task").value = item.task;
  $("question").value = item.task;
  $("document").value = item.documents[0].text;
  $("inspection").hidden = true;
}

function showError(error) {
  $("message").textContent = error.message;
}

$("login").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    const auth = await request("/auth/login", {username: $("username").value, password: $("password").value});
    csrf = auth.csrf_token;
    $("password").value = "";
    const {cases} = await request("/project/cases");
    $("case-select").replaceChildren(...cases.map(item => new Option(item.display_name || labels[item.reference_label], item.id)));
    await loadCase(cases[0].id);
    $("message").textContent = "";
    $("login-card").hidden = true;
    $("workspace").hidden = false;
  } catch (error) {
    showError(error);
  }
});

$("case-select").addEventListener("change", event => loadCase(event.target.value).catch(showError));
$("inspect").addEventListener("submit", async event => {
  event.preventDefault();
  const button = $("inspect-button");
  const result = $("inspection");
  button.disabled = true;
  result.hidden = false;
  result.textContent = "正在執行本機分類…";
  try {
    const data = await request("/project/inspect", {task: $("task").value, document: $("document").value});
    result.textContent = [
      "分類：" + decisions[data.decision],
      "模型執行：" + (data.model_executed ? "是" : "否"),
      "送入模型的詞元：" + (data.result.tokens ?? "未取得") + "／" + data.max_sequence_tokens,
      "注入分數：" + (data.result.injection_probability ?? "未取得"),
    ].join("\n");
  } catch (error) {
    result.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$("query").addEventListener("submit", async event => {
  event.preventDefault();
  const version = ++queryVersion;
  const button = $("query-button");
  const output = $("evidence");
  exportRecord = null;
  $("export-evidence").hidden = true;
  button.disabled = true;
  output.replaceChildren(element("p", "正在檢索、檢查文件與核對來源…"));
  const body = {
    message: $("question").value,
    customer_id: "account-a",
    audience: "internal",
    presentation: "source_quotes",
    public_question: true,
  };
  try {
    const result = await request("/evidence/query", body);
    if (version !== queryVersion) return;
    output.replaceChildren(element("p", result.answer || result.message || result.reason || result.status, "literal"));
    for (const item of result.references || []) {
      const card = element("article", undefined, "doc");
      card.append(element("h3", item.title), sourceLink(item.url), element("p", item.text, "literal"));
      output.append(card);
    }
    if (result.references?.length) {
      try {
        exportRecord = await SCM_EXPORT.build(body, result);
        $("export-evidence").hidden = false;
      } catch (error) {
        $("message").textContent = "本次查詢紀錄的匯出驗證未通過。";
      }
    }
  } catch (error) {
    output.replaceChildren(element("p", error.message));
  } finally {
    button.disabled = false;
  }
});

$("export-evidence").addEventListener("click", () => {
  if (!exportRecord) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(exportRecord, null, 2)], {type: "application/json"}));
  const link = element("a");
  link.href = url;
  link.download = "scm-answer-evidence.json";
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

$("logout").addEventListener("click", async () => {
  try {
    await request("/auth/logout", {});
    location.reload();
  } catch (error) {
    showError(error);
  }
});
