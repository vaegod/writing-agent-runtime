const PHASES = [
  ["planning", "创作规划"],
  ["drafting", "分段写作"],
  ["revision", "审查与修订"],
  ["export", "确认导出"],
];
const STAGE_FOR_PHASE = {topic: "planning", package: "planning", setting: "planning", outline: "planning", draft: "drafting", review: "revision", submission: "export"};

const $ = (selector) => document.querySelector(selector);
const state = {
  runId: new URLSearchParams(window.location.search).get("run_id") || localStorage.getItem("story_forge_run_id"),
  run: null,
  artifacts: {},
  memoryHits: [],
  pollTimer: null,
  selectedArtifact: null,
  chatBusy: false,
  memoryBusy: false,
  storyBusy: false,
  offline: false,
};

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[char]));
}

function escapeText(value) {
  return escapeHtml(value).replace(/\n/g, "<br />");
}

function notify(message) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.add("show");
  window.clearTimeout(notify.timer);
  notify.timer = window.setTimeout(() => toast.classList.remove("show"), 2800);
}

async function request(url, options = {}) {
  const response = await fetch(url, { headers: { "Content-Type": "application/json", ...(options.headers || {}) }, ...options });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.detail || payload.error || `请求失败（${response.status}）`);
  return payload;
}

async function loadHealth() {
  try {
    const health = await request("/api/health");
    $("#runtimeBadge").classList.add("online");
    state.offline = !!health.offline;
    $("#runtimeBadge span").textContent = state.offline ? "离线工作台" : "系统在线";
    $("#providerValue").textContent = health.provider || "—";
    $("#modelValue").textContent = health.model || "—";
    $("#skillValue").textContent = health.skills ?? "—";
    $("#toolValue").textContent = health.tools?.length ?? "—";
    $("#thinkingValue").textContent = health.thinking_enabled
      ? (health.thinking_policy === "adaptive" ? "ADAPTIVE" : "ON")
      : "OFF";
    $("#memoryValue").textContent = health.memory?.enabled ? String(health.memory.mode || "hybrid").toUpperCase() : "—";
    if (state.run) {
      renderControls(state.run);
      $("#extractEventsButton").disabled = state.offline || state.storyBusy || ["running", "cancelling", "completed", "cancelled"].includes(state.run.status);
      document.querySelectorAll("[data-extract-source]").forEach(button => { if (state.offline) button.disabled = true; });
    }
  } catch (error) {
    $("#runtimeBadge").classList.add("offline");
    $("#runtimeBadge span").textContent = "后端未连接";
    $("#formStatus").textContent = error.message;
  }
}

function phaseIndex(phase) { return Math.max(0, PHASES.findIndex(([key]) => key === (STAGE_FOR_PHASE[phase] || phase))); }

function renderTimeline(run) {
  const current = phaseIndex(run.phase);
  $("#timeline").innerHTML = PHASES.map(([key, label], index) => {
    const klass = index < current || run.status === "completed" ? "done" : index === current ? "active" : "";
    return `<div class="timeline-step ${klass}">${label}</div>`;
  }).join("");
}

function renderRun(run) {
  const previousPhase = state.run?.phase;
  state.run = run;
  if (previousPhase && previousPhase !== run.phase) {
    state.memoryHits = [];
    renderMemoryResults([]);
  }
  $("#emptyState").classList.add("hidden");
  $("#runView").classList.remove("hidden");
  $("#runIdLabel").textContent = run.run_id;
  $("#runTitle").textContent = run.input?.package?.clean_title || run.input?.title_hint || "未命名故事";
  $("#stageName").textContent = PHASES[phaseIndex(run.phase)]?.[1] || run.phase;
  const pill = $("#statusPill");
  pill.textContent = run.status.replaceAll("_", " ").toUpperCase();
  pill.className = `status-pill ${run.status}`;
  renderTimeline(run);
  const budget = run.model?.budget || {};
  $("#budgetSummary").textContent = `模型尝试 ${budget.attempts || 0} / ${budget.max_calls || 80} · 预算扣减 ${(budget.charged_tokens || 0).toLocaleString()} / ${(budget.max_tokens || 2000000).toLocaleString()} · 未知用量 ${budget.unknown_usage_attempts || 0} 次`;
  if (document.activeElement !== $("#budgetCalls")) $("#budgetCalls").value = budget.max_calls || 80;
  if (document.activeElement !== $("#budgetTokens")) $("#budgetTokens").value = budget.max_tokens || 2000000;
  renderWorkingMemory(run);
  renderStoryLedger(run);
  renderEventLedger(run);
  $("#fixtureNote").classList.toggle("hidden", !run.input?.demo_fixture);
  $("#eventImpactEnabled").checked = !!run.input?.event_impact_enabled;
  renderApproval(run);
  $("#manualReviewCard").classList.toggle("hidden", !(run.phase === "review" && ["created", "blocked"].includes(run.status) && (run.input?.review?.passed === false || ["revise", "manual_review"].includes(run.input?.review?.evidence_audit?.decision))));
  renderLogs(run);
  renderChat(run);
  renderControls(run);
}

function renderWorkingMemory(run) {
  const memory = run.working_memory || {};
  $("#workingTurnCount").textContent = `${memory.turn_count || 0} TURNS`;
  $("#workingSummary").textContent = memory.summary || run.input?.premise || "故事工作记忆会随着对话更新。";
  const facts = [
    ...(Array.isArray(memory.confirmed_facts) ? memory.confirmed_facts.slice(-3) : []),
    ...(Array.isArray(memory.user_preferences) ? memory.user_preferences.slice(-2) : []),
  ];
  $("#workingFacts").innerHTML = facts.length
    ? facts.map((fact) => `<span>${escapeHtml(fact)}</span>`).join("")
    : '<span class="muted">还没有新的确认事项</span>';
  const fallbackNext = run.status === "completed"
    ? "故事已完成，可继续审查或讨论"
    : run.status === "waiting_approval"
      ? "等待人工确认"
      : "继续当前阶段";
  const storedNext = memory.next_action && !(run.status === "completed" && memory.next_action === "继续当前阶段")
    ? memory.next_action
    : fallbackNext;
  $("#workingNextAction").textContent = `下一步：${storedNext}`;
}

function sourceLabel(hit) {
  return hit.source_type === "current_story" ? "当前故事" : hit.source_type === "pending_proposal" ? "待采纳方案" : "参考素材";
}

function renderStoryLedger(run) {
  const sources = Object.entries(run.story_state?.sources || {});
  const missing = sources.filter(([, entry]) => entry.extraction === "not_extracted").length;
  const rejected = sources.reduce((total, [, entry]) => total + (entry.rejected?.length || 0), 0);
  $("#storyLedgerStatus").textContent = `版本 ${run.story_state?.version || 0} · ${missing} 个来源待提取 · ${rejected} 条无效提取`;
  const rows = sources.filter(([, entry]) => entry.trust !== "pending")
    .sort((a, b) => (a[1].section || 0) - (b[1].section || 0))
    .flatMap(([source, entry]) => (entry.facts || []).map((fact) => ({source, entry, fact})));
  const current = new Map();
  for (const row of rows) current.set(`${row.fact.kind}:${row.fact.name}:${row.fact.attribute}`, row);
  const labels = {identity: "身份", alive: "生死", location: "位置", knowledge: "已知信息", relationship: "关系", owner: "所有者", holder: "当前持有者", status: "状态", detail: "细节", time: "时间", event: "事件"};
  $("#storyLedgerFacts").innerHTML = current.size ? [...current.values()].map(({source, entry, fact}) =>
    `<article class="memory-hit"><b>${escapeHtml(fact.name)} · ${escapeHtml(labels[fact.attribute] || fact.attribute)}：${escapeHtml(fact.value)}</b><small>${entry.trust === "author_confirmed" ? "来自已确认来源" : "来自当前草稿"} · ${escapeHtml(source)}</small><p>原文：${escapeText(fact.evidence)}</p></article>`
  ).join("") : '<p class="muted">尚无可用的结构化事实。正文和设定仍保留，可通过接口提取已有章节。</p>';
  const missingSources = sources.filter(([, entry]) => entry.extraction === "not_extracted");
  $("#storyLedgerFacts").innerHTML += missingSources.map(([source]) =>
    `<button class="text-button" data-extract-source="${escapeHtml(source)}" ${state.offline || state.storyBusy || ["running", "cancelling", "cancelled"].includes(run.status) ? "disabled" : ""}>提取 ${escapeHtml(source === "setting" ? "设定" : "第" + source.split(":")[1] + "节")}事实（调用模型）</button>`
  ).join("");
  $("#storyLedgerFacts").querySelectorAll("[data-extract-source]").forEach(button => button.addEventListener("click", async () => {
    state.storyBusy = true;
    renderRun(state.run);
    try {
      await request(`/api/runs/${encodeURIComponent(state.runId)}/story-state/extract`, {method: "POST", body: JSON.stringify({source: button.dataset.extractSource})});
      await refresh();
      notify("已提取，原文依据可在事实面板查看");
    } catch (error) { notify(error.message); }
    finally { state.storyBusy = false; if (state.run) renderRun(state.run); }
  }));

}

function renderControls(run) {
  $("#offlineCheckButton").disabled = !run.artifacts?.body || ["running", "cancelling"].includes(run.status);
  const chatDisabled = ["running", "cancelling", "cancelled"].includes(run.status) || state.chatBusy || state.storyBusy;
  $("#chatInput").disabled = chatDisabled;
  $("#chatSendButton").disabled = chatDisabled;
  $("#chatSendButton").style.opacity = chatDisabled ? ".45" : "1";
  $("#rebuildMemoryButton").disabled = state.offline || ["running", "cancelling", "completed", "cancelled"].includes(run.status) || state.memoryBusy;
  $("#stageHint").textContent = state.offline ? "离线模式：可查看产物、词法检索和离线检查；生成与事实提取已暂停。" : run.status === "cancelling" ? "取消请求已记录，等待当前请求返回；返回结果不会写入正文。" : run.status === "running"
    ? `正在完成${run.substep_label || "当前任务"}，产物会逐步保存。`
    : run.status === "waiting_approval"
      ? "在聊天区说“确认大纲并继续”或“确认终稿”即可完成审批；若正在询问运行脚本，可直接回复“立即执行”。"
      : run.status === "blocked"
        ? "当前阶段被阻断；在聊天区说明修复意见并发送“重试”。"
        : run.status === "completed"
          ? "投稿包已生成；可以继续和 Qwen 讨论，但不会自动覆盖已完成的产物。"
          : run.stage === "planning" ? "发送“继续”完成创作规划；大纲确认后开始写作。" : run.stage === "revision" ? "发送“继续”执行审查、必要的局部修订和复检。" : "发送“继续”写下一节，或先讨论并修改。";
}

function renderApproval(run) {
  const card = $("#approvalCard");
  if (run.status !== "waiting_approval") {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  const checkpoint = [...(run.checkpoints || [])].reverse().find((item) => item.status === "pending");
  const outline = checkpoint?.name === "outline";
  $("#approvalTitle").textContent = outline ? "大纲等你拍板" : "终稿可以交付了吗？";
  $("#approvalHint").textContent = outline ? "确认主线和节奏后，Agent 才会开始逐节写正文。" : "确认检查报告和稿件后，Agent 才会生成投稿包。";
  card.dataset.checkpoint = checkpoint?.name || "outline";
}

function renderLogs(run) {
  const results = run.tool_results || [];
  $("#toolCount").textContent = `${results.length} CHECKS`;
  $("#logList").innerHTML = results.length ? results.slice().reverse().map((item) => {
    const detail = String(item.stderr || item.stdout || "").replace(/\s+/g, " ").trim().slice(0, 180);
    return `<div class="log-item ${item.ok ? "ok" : "fail"}"><strong>${item.ok ? "✓" : "!"} ${escapeHtml(item.name)}</strong><small>${item.skipped ? "skipped" : `exit ${item.exit_code ?? "—"}`} ${detail ? `· ${escapeHtml(detail)}` : ""}</small></div>`;
  }).join("") : '<p class="muted">工具检查结果会显示在这里。</p>';
}

function renderChat(run) {
  const currentStage = run.stage || STAGE_FOR_PHASE[run.phase];
  const seen = new Set();
  const messages = Object.entries(run.conversations || {}).filter(([phase]) => STAGE_FOR_PHASE[phase] === currentStage)
    .flatMap(([, messages]) => messages).filter(message => { if (seen.has(message.id)) return false; seen.add(message.id); return true; })
    .sort((a, b) => (a.created_at || "").localeCompare(b.created_at || ""));
  const container = $("#chatMessages");
  $("#chatPhaseLabel").textContent = `${PHASES[phaseIndex(run.phase)]?.[1] || run.phase} · ${messages.length} 条消息`;
  if (!messages.length) {
    container.innerHTML = '<div class="chat-empty"><span>✦</span><p>从这里开始和 Agent 讨论当前阶段。</p><small>可以要求它解释、重写、比较方案；只有点击“采用结果”才会写入产物。</small></div>';
    return;
  }
  container.innerHTML = messages.map((message) => {
    const assistant = message.role === "assistant";
    const hits = assistant && Array.isArray(message.memory_hits) ? message.memory_hits : [];
    const stale = message.phase !== run.phase;
    const proposal = assistant && message.proposal ? `<button class="chat-apply ${message.applied_at ? "applied" : ""}" data-apply-message="${escapeHtml(message.id)}" ${message.applied_at || stale ? "disabled" : ""}>${message.applied_at ? "已采用" : stale ? "历史方案" : "采用结果"}</button>` : "";
    const proposalData = assistant && message.proposal && typeof message.proposal.data === "object" ? message.proposal.data : {};
    const proposalText = assistant && message.proposal ? String(
      message.proposal.content && !["setting", "设定", "outline", "大纲", "title_lead"].includes(String(message.proposal.content).trim().toLowerCase())
        ? message.proposal.content
        : proposalData.setting_markdown || proposalData.setting_mark || proposalData.outline_markdown || proposalData.title_lead || message.proposal.content || "",
    ) : "";
    const previewLimit = 30_000;
    const proposalPreview = proposalText ? `<details class="chat-proposal-preview"><summary>查看待采用方案</summary><pre>${escapeText(proposalText.slice(0, previewLimit))}</pre>${proposalText.length > previewLimit ? '<small>预览已截断，采用后可在产物预览中查看完整内容。</small>' : ""}</details>` : "";
    const autoRepair = assistant && message.auto_repair ? `<p class="chat-auto-repair">已自动更换重名角色：${escapeHtml((message.auto_repair.character_names || []).join("、"))}</p>` : "";
    const sourceHtml = hits.length ? `<details class="chat-sources"><summary>检索到 ${hits.length} 条检索材料 · ${escapeHtml(message.memory_mode || "hybrid")}</summary>${hits.map((hit) => `<div><b>${escapeHtml(hit.title)}</b><small>${escapeHtml(hit.path)} · ${sourceLabel(hit)}</small><p>${escapeText(hit.snippet)}</p></div>`).join("")}</details>` : "";
    const warning = message.proposal_error ? `<p class="chat-warning">未提供可直接采用的结构化结果：${escapeHtml(message.proposal_error)}</p>` : "";
    return `<article class="chat-message ${assistant ? "assistant" : "user"}"><div class="chat-avatar">${assistant ? "SF" : "你"}</div><div class="chat-bubble"><div class="chat-meta"><span>${assistant ? "STORY FORGE" : "YOU"}</span><time>${escapeHtml(message.created_at || "")}</time></div><div class="chat-content">${escapeText(message.content)}</div><div class="chat-message-actions">${proposal}${warning}</div>${autoRepair}${proposalPreview}${sourceHtml}</div></article>`;
  }).join("");
  container.scrollTop = container.scrollHeight;
  container.querySelectorAll("[data-apply-message]").forEach((button) => button.addEventListener("click", () => applyChat(button.dataset.applyMessage)));
  const latestHits = [...messages].reverse().find((item) => item.role === "assistant" && item.memory_hits?.length)?.memory_hits || [];
  if (!state.memoryHits.length && latestHits.length) renderMemoryResults(latestHits, "对话自动检索");
}

function renderMemoryResults(hits, label = "本地记忆") {
  state.memoryHits = hits || [];
  $("#memoryCount").textContent = `${state.memoryHits.length} HITS`;
  $("#memoryResults").innerHTML = state.memoryHits.length ? state.memoryHits.map((hit) => `<article class="memory-hit"><div><b>${escapeHtml(hit.title)}</b><small>${escapeHtml(hit.path)} · ${sourceLabel(hit)}</small></div><p>${escapeText(hit.snippet)}</p><span>${escapeHtml(label)}</span></article>`).join("") : '<p class="muted">没有找到相近的历史材料。</p>';
}

async function loadArtifacts() {
  if (!state.runId) return;
  const data = await request(`/api/runs/${encodeURIComponent(state.runId)}/artifacts`);
  state.artifacts = data.artifacts || {};
  const entries = Object.entries(state.artifacts);
  $("#artifactCount").textContent = `${entries.length} FILES`;
  $("#artifactList").innerHTML = entries.length ? entries.map(([key, path]) => `<button class="artifact-item ${state.selectedArtifact === key ? "selected" : ""}" data-artifact="${escapeHtml(key)}"><span>${escapeHtml(key)} · ${escapeHtml(path)}</span><b>↗</b></button>`).join("") : '<p class="muted">暂无产物。</p>';
  document.querySelectorAll("[data-artifact]").forEach((button) => button.addEventListener("click", () => previewArtifact(button.dataset.artifact)));
}

async function previewArtifact(key) {
  try {
    const data = await request(`/api/runs/${encodeURIComponent(state.runId)}/artifacts/${encodeURIComponent(key)}`);
    state.selectedArtifact = key;
    $("#previewLabel").textContent = `${key} · ${data.path}`;
    let content = data.content;
    if (key === "offline_check") {
      const report = JSON.parse(content);
      content = `离线检查：${report.passed ? "机械检查通过" : "存在未通过项"}\n字符数：${report.chars}；章节：${report.section_count}；模型调用：0\n语义和文学质量未评估。\n\n` + report.checks.map(check => `${check.passed ? "通过" : "未通过"} · ${check.name}：${check.detail}`).join("\n");
    }
    if (key === "revision_audit") {
      const audit = JSON.parse(content);
      content = `实际修改章节：${audit.changed_sections.join("、") || "无"}\n范围外修改：${audit.unexpected_changes.join("、") || "无"}\n语义遗漏仍需人工核验。\n\n` + audit.sections.map(row => {
        const check = row.check || {};
        return `第 ${row.section_number} 节：${row.changed ? "已修改" : "正文保留"}；${check.status === "checked" ? "已逐章检查" : check.status === "assessed_affected" ? "影响分析标记" : "未逐章独立检查"}\n${check.reason || ""}\n原文依据：${check.evidence || "无"}`;
      }).join("\n\n");
    }
    $("#previewContent").textContent = content;
    await loadArtifacts();
  } catch (error) {
    notify(error.message);
  }
}

async function refresh() {
  if (!state.runId) return;
  try {
    const run = await request(`/api/runs/${encodeURIComponent(state.runId)}`);
    renderRun(run);
    await loadArtifacts();
    if (run.status === "running") schedulePoll(); else stopPoll();
  } catch (error) {
    notify(error.message);
    stopPoll();
  }
}

function schedulePoll() { stopPoll(); state.pollTimer = window.setTimeout(refresh, 2200); }
function stopPoll() { if (state.pollTimer) window.clearTimeout(state.pollTimer); state.pollTimer = null; }

async function createRun(event) {
  event.preventDefault();
  const status = $("#formStatus");
  status.textContent = "正在创建状态空间…";
  try {
    const plan = {};
    const outline = $("#initialOutline").value.trim();
    const setting = $("#initialSetting").value.trim();
    const lead = $("#initialLead").value.trim();
    if (outline) { plan.outline_markdown = outline; plan.section_count = Number($("#sectionCount").value); }
    if (setting) {
      plan.setting_markdown = setting;
      plan.character_names = $("#initialNames").value.split(/[，,、\s]+/).filter(Boolean);
    }
    if (lead) {
      if (!$("#titleHint").value.trim()) throw new Error("已有导语需要同时填写已定标题");
      plan.clean_title = $("#titleHint").value.trim(); plan.lead = lead;
    }
    const run = await request("/api/runs", { method: "POST", body: JSON.stringify({ workflow_mode: "advanced", premise: $("#premise").value, title_hint: $("#titleHint").value || null, genre_hint: $("#genreHint").value || null, explore_topics: $("#exploreTopics").checked, target_chars: Number($("#targetChars").value), initial_plan: Object.keys(plan).length ? plan : null }) });
    state.runId = run.run_id;
    state.memoryHits = [];
    localStorage.setItem("story_forge_run_id", run.run_id);
    status.textContent = `RUN ${run.run_id} 已创建`;
    notify("新故事工作台已建立");
    renderRun(run);
    await loadArtifacts();
  } catch (error) {
    status.textContent = error.message;
  }
}

async function sendChat(event) {
  event?.preventDefault();
  if (!state.runId || state.chatBusy) return;
  const input = $("#chatInput");
  const message = input.value.trim();
  if (!message) return notify("先输入一条消息");
  state.chatBusy = true;
  renderControls(state.run);
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/chat`, { method: "POST", body: JSON.stringify({ message }) });
    input.value = "";
    notify("已收到 Agent 回复");
    await refresh();
  } catch (error) {
    notify(error.message);
  } finally {
    state.chatBusy = false;
    if (state.run) renderControls(state.run);
  }
}

async function applyChat(messageId) {
  if (!state.runId) return;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/chat/${encodeURIComponent(messageId)}/apply`, { method: "POST", body: JSON.stringify({expected_revision: state.run?.revision}) });
    notify("已采用，产物已更新；你可以继续聊天或推进阶段");
    await refresh();
  } catch (error) {
    const detail = error.message.includes("check_character_names") ? `${error.message}；请让 Agent 更换重名角色名后再采用` : error.message;
    notify(detail);
  }
}

async function searchMemory(event) {
  event?.preventDefault();
  if (!state.runId || state.memoryBusy) return;
  const query = $("#memoryQuery").value.trim();
  if (!query) return notify("输入想检索的关键词");
  state.memoryBusy = true;
  $("#memorySearchButton").disabled = true;
  try {
    const data = await request(`/api/runs/${encodeURIComponent(state.runId)}/memory/search?query=${encodeURIComponent(query)}&limit=6`);
    renderMemoryResults(data.hits || [], `检索：${query}`);
  } catch (error) {
    notify(error.message);
  } finally {
    state.memoryBusy = false;
    $("#memorySearchButton").disabled = false;
  }
}

async function rebuildMemory() {
  if (!state.runId || state.memoryBusy) return;
  state.memoryBusy = true;
  $("#rebuildMemoryButton").disabled = true;
  try {
    const result = await request(`/api/runs/${encodeURIComponent(state.runId)}/memory/rebuild`, { method: "POST", body: JSON.stringify({ force: false }) });
    notify(`索引已更新：新增 ${result.added || 0} 个分块`);
    $("#memoryCount").textContent = `${result.indexed_chunks || 0} CHUNKS`;
  } catch (error) {
    notify(error.message);
  } finally {
    state.memoryBusy = false;
    if (state.run) renderControls(state.run);
  }
}

async function advance() {
  if (!state.runId) return;
  const latestUser = [...(state.run?.conversations?.[state.run?.phase] || [])].reverse().find((item) => item.role === "user")?.content;
  const feedback = state.run?.status === "blocked" ? (latestUser || "重试当前阶段") : null;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/advance`, { method: "POST", body: JSON.stringify({ feedback, prompt: null }) });
    notify("阶段已启动");
    await refresh();
  } catch (error) {
    notify(error.message);
  }
}

async function approval(decision) {
  if (!state.runId) return;
  const checkpoint = $("#approvalCard").dataset.checkpoint || "outline";
  const feedback = $("#approvalFeedback").value || null;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/approval`, { method: "POST", body: JSON.stringify({ checkpoint, decision, feedback }) });
    $("#approvalFeedback").value = "";
    notify(decision === "approve" ? "已确认，继续推进" : "已记录修改意见");
    await refresh();
  } catch (error) {
    notify(error.message);
  }
}

async function cancelRun() {
  if (!state.runId || !window.confirm("确定取消当前运行吗？已有产物会保留。")) return;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/cancel`, { method: "POST" });
    await refresh();
    notify("运行已取消，产物已保留");
  } catch (error) {
    notify(error.message);
  }
}

async function copyPreview() {
  const content = $("#previewContent").textContent;
  if (!content || content.startsWith("点击左侧")) return;
  await navigator.clipboard?.writeText(content);
  notify("产物文本已复制");
}

$("#createForm").addEventListener("submit", createRun);
$("#chatForm").addEventListener("submit", sendChat);
$("#chatInput").addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") sendChat(event);
});
$("#memoryForm").addEventListener("submit", searchMemory);
$("#rebuildMemoryButton").addEventListener("click", rebuildMemory);
$("#approveButton").addEventListener("click", () => approval("approve"));
$("#reviseButton").addEventListener("click", () => approval("revise"));
$("#refreshButton").addEventListener("click", refresh);
$("#cancelButton").addEventListener("click", cancelRun);
$("#copyButton").addEventListener("click", copyPreview);
loadHealth();
if (state.runId) refresh();

 document.querySelectorAll("[data-edit-prefix]").forEach(button => button.addEventListener("click", () => {
   $("#chatInput").value = button.dataset.editPrefix;
   $("#chatInput").focus();
 }));

$("#budgetForm").addEventListener("submit", async event => {
  event.preventDefault();
  if (!state.runId) return;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/budget`, {method: "PUT", body: JSON.stringify({max_calls: Number($("#budgetCalls").value), max_tokens: Number($("#budgetTokens").value)})});
    await refresh(); notify("预算已保存，已用额度保留");
  } catch (error) { notify(error.message); }
});

$("#offlineCheckButton").addEventListener("click", async () => {
  if (!state.runId) return;
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/offline-check`, {method: "POST"});
    await refresh(); await previewArtifact("offline_check"); notify("离线检查完成，未调用模型");
  } catch (error) { notify(error.message); }
});

async function manualReviewDecision(decision) {
  const reason = $("#manualReviewReason").value.trim();
  if (!reason) return notify("请先填写复核依据或修改意见");
  try {
    await request(`/api/runs/${encodeURIComponent(state.runId)}/review-decision`, {method: "POST", body: JSON.stringify({decision, reason, expected_revision: state.run?.revision})});
    await refresh(); notify("已记录你的复核决定，模型原意见保留");
  } catch (error) { notify(error.message); }
}
$("#manualAcceptButton").addEventListener("click", () => manualReviewDecision("accept"));
$("#manualReviseButton").addEventListener("click", () => manualReviewDecision("revise"));


function renderEventLedger(run) {
  const events = Object.values(run.story_state?.event_ledger?.events || {}).filter(e => !["stale", "rejected"].includes(e.status));
  const sources = Object.keys(run.story_state?.sources || {});
  const busy = state.storyBusy || ["running", "cancelling", "completed", "cancelled"].includes(run.status);
  const attrLabels = {holder:"当前持有者",owner:"所有者",location:"位置",identity:"身份",knowledge:"已知主题",alive:"生死",relationship:"关系"};
  const sourceLabel = s => s === "setting" ? "当前设定" : "第" + s.split(":")[1] + "节";
  const draftLabel = e => `${sourceLabel(e.source)} · ${e.name} ${attrLabels[e.attribute] || e.attribute} · ${e.id.slice(0, 6)}`;
  $("#eventPendingCount").textContent = `${events.filter(e => e.status === "candidate").length} 条候选事件；只选择本次判断需要的关键事实。`;
  $("#eventSourceChoices").innerHTML = sources.map(source => `<label class="event-choice"><input type="checkbox" data-event-source="${escapeHtml(source)}" checked />${escapeHtml(source)}</label>`).join("");
  $("#extractEventsButton").disabled = busy || state.offline || !sources.length;
  $("#confirmEventsButton").disabled = busy;
  $("#eventCards").innerHTML = events.map(e => `<article class="event-card ${e.status}">
    <header><label><input type="checkbox" data-confirm-event="${escapeHtml(e.id)}" />${escapeHtml(e.name)} · ${escapeHtml(attrLabels[e.attribute] || e.attribute)}</label><small>${e.status === "confirmed" ? (["test_fixture", "demo_ui"].includes(e.confirmed_by) ? "测试预置确认" : "已确认") : "待确认"} · ${escapeHtml(sourceLabel(e.source))}</small></header>
    <p class="event-transition">${e.operation === "transition" ? escapeHtml(e.before ?? "未知前态") + " → " + escapeHtml(e.after) : e.operation === "availability" ? "不得提前获知：" + escapeHtml(e.after) : "状态陈述：" + escapeHtml(e.after)}</p>
    <blockquote>${escapeText(e.evidence)}</blockquote><button type="button" class="text-button" data-event-quote="${escapeHtml(e.id)}">定位原文</button>
    <details><summary>纠正关键字段</summary><label>实体名<input data-event-name="${escapeHtml(e.id)}" value="${escapeHtml(e.name)}" /></label><label>前态<input data-event-before="${escapeHtml(e.id)}" value="${escapeHtml(e.before ?? "")}" /></label><label>后态<input data-event-after="${escapeHtml(e.id)}" value="${escapeHtml(e.after)}" /></label><label>实际发生时间锚点（未知留空；0 为故事开始前）<input type="number" min="0" max="1000" data-event-time="${escapeHtml(e.id)}" value="${e.time_section ?? ""}" /></label></details>
    <label class="event-choice"><input type="checkbox" data-reject-event="${escapeHtml(e.id)}" />拒绝这条提取</label></article>`).join("") || '<p class="muted">事件账本尚未建立。旧事实仍保留，不自动推断事件时间。</p>';
  const keys = [...new Set(events.filter(e => e.source === "setting").map(e => `${e.kind}:${e.name}:${e.attribute}`))];
  $("#eventCoverageChoices").innerHTML = sources.filter(s => s.startsWith("section:")).map(source => `<label class="event-choice"><input type="checkbox" data-event-coverage="${escapeHtml(source)}" />已核对 ${escapeHtml(source)} 中这些属性的相关引用：${escapeHtml(keys.join("、") || "尚无设定事件")}</label>`).join("");
  const edges = (run.story_state?.event_ledger?.relations || []).filter(r => r.status !== "stale");
  $("#eventRelationChoices").innerHTML = edges.map((r, index) => `<label class="event-choice"><input type="checkbox" data-confirm-relation="${index}" />${escapeHtml(r.left.slice(0, 6))} ${escapeHtml(r.relation)} ${escapeHtml(r.right.slice(0, 6))} · ${escapeHtml(r.status)}</label>`).join("");
  const options = '<option value="">不新增关系</option>' + events.map(e => `<option value="${escapeHtml(e.id)}">${escapeHtml(draftLabel(e))}</option>`).join("");
  $("#eventRelationLeft").innerHTML = options; $("#eventRelationRight").innerHTML = options;
  $("#eventCards").querySelectorAll("[data-event-quote]").forEach(button => button.addEventListener("click", async () => {
    const e = events.find(x => x.id === button.dataset.eventQuote);
    const key = e.source === "setting" ? "setting" : "body";
    try {
      const artifact = await request(`/api/runs/${encodeURIComponent(state.runId)}/artifacts/${key}`);
      let sourceText = artifact.content.trim();
      if (e.source !== "setting") {
        const markers = [...artifact.content.matchAll(/^(\d+)[ \t]*$/gm)];
        const index = markers.findIndex(m => Number(m[1]) === Number(e.source.split(":")[1]));
        if (index < 0) throw new Error("当前章节已变化，请刷新事件");
        sourceText = artifact.content.slice(markers[index].index + markers[index][0].length, index + 1 < markers.length ? markers[index + 1].index : artifact.content.length).trim();
      }
      const bytes = new TextEncoder().encode(sourceText);
      const digest = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map(b => b.toString(16).padStart(2, "0")).join("");
      if (digest !== e.source_hash) throw new Error("原文版本已变化，请重新核对事件");
      const chars = Array.from(sourceText);
      $("#previewLabel").textContent = `${sourceLabel(e.source)} · 原句位置 ${e.start}-${e.end}`;
      $("#previewContent").innerHTML = escapeHtml(chars.slice(0,e.start).join("")) + "<mark>" + escapeHtml(chars.slice(e.start,e.end).join("")) + "</mark>" + escapeHtml(chars.slice(e.end).join(""));
      $("#previewContent").scrollIntoView({behavior: "smooth", block: "center"});
    } catch (error) { notify(error.message); }
  }));
  $("#manualEventSource").innerHTML = sources.map(source => `<option value="${escapeHtml(source)}">${escapeHtml(source === "setting" ? "当前设定" : "第" + source.split(":")[1] + "节")}</option>`).join("");
  const errors = [...(run.story_state?.event_ledger?.rejected || []), ...(run.story_state?.event_ledger?.batch_gaps || []), ...(run.story_state?.event_ledger?.relation_errors || [])];
  if (errors.length) $("#eventCards").innerHTML += `<details><summary>${errors.length} 条提取或关系需要纠正</summary><pre>${escapeHtml(JSON.stringify(errors, null, 2))}</pre></details>`;
  state.eventRows = events; state.eventEdges = edges; state.eventKeys = keys;
}

async function eventAction(action) {
  if (!state.runId || state.storyBusy) return;
  state.storyBusy = true;
  try { await action(); await refresh(); }
  catch (error) { notify(error.message); }
  finally { state.storyBusy = false; if (state.run) renderRun(state.run); }
}

$("#extractEventsButton").addEventListener("click", () => eventAction(async () => {
  const sources = [...document.querySelectorAll("[data-event-source]:checked")].map(n => n.dataset.eventSource);
  await request(`/api/runs/${encodeURIComponent(state.runId)}/story-state/extract`, {method: "POST", body: JSON.stringify({sources, expected_revision: state.run.revision})});
  notify("已提取候选事件，尚未确认其含义和时间顺序");
}));

$("#confirmEventsButton").addEventListener("click", () => eventAction(async () => {
  const event_ids = [...document.querySelectorAll("[data-confirm-event]:checked")].map(n => n.dataset.confirmEvent);
  const reject_ids = [...document.querySelectorAll("[data-reject-event]:checked")].map(n => n.dataset.rejectEvent);
  const updates = event_ids.map(id => {
    const e = state.eventRows.find(e => e.id === id);
    const before = document.querySelector(`[data-event-before="${id}"]`).value;
    const after = document.querySelector(`[data-event-after="${id}"]`).value;
    const time = document.querySelector(`[data-event-time="${id}"]`).value;
    return {id, name: document.querySelector(`[data-event-name="${id}"]`).value, before: before === "" ? null : e.attribute === "alive" ? JSON.parse(before) : before,
      after: e.attribute === "alive" ? JSON.parse(after) : after, time_section: time === "" ? null : Number(time)};
  });
  const relations = [...document.querySelectorAll("[data-confirm-relation]:checked")].map(n => {
    const r = state.eventEdges[Number(n.dataset.confirmRelation)]; return {left: r.left, right: r.right, relation: r.relation};
  });
  if ($("#eventRelationLeft").value || $("#eventRelationRight").value) relations.push({left: $("#eventRelationLeft").value, right: $("#eventRelationRight").value, relation: $("#eventRelationType").value});
  const coverage = [...document.querySelectorAll("[data-event-coverage]:checked")].map(n => ({source: n.dataset.eventCoverage, keys: state.eventKeys}));
  await request(`/api/runs/${encodeURIComponent(state.runId)}/story-state/confirm`, {method: "POST", body: JSON.stringify({event_ids, reject_ids, updates, relations, coverage, expected_revision: state.run.revision})});
  notify("已保存关键事件确认，终稿仍需单独确认");
}));

function renderImpact(report) {
  state.changeImpact = report;
  $("#impactResults").innerHTML = `<p class="impact-verdict">${report.change_completed ? "这次修改已提交；下方针对当前稿重算，新事件仍需核对。历史范围和差异见修改审计。" : report.ready ? "依据已核对，可限定修改范围" : "需要复核，不能自动扩大修改"}</p>` + report.sections.map(row => `<article class="impact-row ${row.impact}"><header><b>第 ${row.section_number} 节</b><span>${({affected: "受影响", unaffected: "未受影响", unknown: "无法确定"})[row.impact]} · ${row.editable ? "可修改" : "作者保护"}</span></header>${row.evidence.map(e => `<blockquote>${escapeText(e.quote)}</blockquote>`).join("")}<small>${escapeHtml(row.information_gaps.join("；"))}</small></article>`).join("");
}
$("#inspectImpactButton").addEventListener("click", async () => {
  if (!state.runId) return;
  try { renderImpact(await request(`/api/runs/${encodeURIComponent(state.runId)}/change-impact`)); }
  catch (error) { notify(error.message); }
});
$("#impactScopeForm").addEventListener("submit", event => {
  event.preventDefault();
  eventAction(async () => {
    const global_scope = $("#impactScope").value === "global";
    const report = await request(`/api/runs/${encodeURIComponent(state.runId)}/change-impact`, {method: "POST", body: JSON.stringify({global_scope, from_section: global_scope ? null : Number($("#impactFromSection").value), enabled: $("#eventImpactEnabled").checked, expected_revision: state.run.revision})});
    renderImpact(report); notify(report.ready ? "影响报告已更新" : "仍有未确认依据，请核对事件或保护范围");
  });
});

$("#addManualEventButton").addEventListener("click", () => eventAction(async () => {
  const time = $("#manualEventTime").value, start = $("#manualEventStart").value;
  const row = {kind: $("#manualEventKind").value, name: $("#manualEventName").value,
    attribute: $("#manualEventAttribute").value, operation: $("#manualEventOperation").value,
    before: $("#manualEventBefore").value || null, after: $("#manualEventAfter").value,
    time_section: time === "" ? null : Number(time), evidence: $("#manualEventEvidence").value};
  if (start !== "") row.start = Number(start);
  await request(`/api/runs/${encodeURIComponent(state.runId)}/story-state/confirm`, {method: "POST", body: JSON.stringify({
    add_events: [{source: $("#manualEventSource").value, event: row}], expected_revision: state.run.revision})});
  notify("已保存你确认的事件，相关覆盖范围仍需核对");
}));
