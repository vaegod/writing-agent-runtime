const $ = (s) => document.querySelector(s),
  esc = (s) =>
    String(s ?? "").replace(
      /[&<>"']/g,
      (c) =>
        ({
          "&": "&amp;",
          "<": "&lt;",
          ">": "&gt;",
          '"': "&quot;",
          "'": "&#39;",
        })[c],
    );
const countChars = (text) => Array.from(String(text ?? "").replace(/\s/g, "")).length;
let current = localStorage.getItem("v2-current") || null,
  view = null,
  source = null,
  tab = "body",
  lastVersion = "",
  refreshing = false;
let modalBaseVersion = null;
let modalBookId = null;
const graphFilters = new Map();
let defaultBudget = JSON.parse(localStorage.getItem("v2-budget") || "null") || {
  base_calls: 40,
  hard_calls: null,
  base_tokens: 1000000,
  hard_tokens: null,
  hard_cost: null,
};
// Older workbenches stored 80 as the default request ceiling. Migrate that
// default once; users can still enter a finite ceiling explicitly later.
if (defaultBudget.hard_calls === 80 && !defaultBudget.unlimited_calls_migrated) {
  defaultBudget.hard_calls = null;
  defaultBudget.unlimited_calls_migrated = true;
  localStorage.setItem("v2-budget", JSON.stringify(defaultBudget));
}
if (defaultBudget.hard_tokens === 2000000 && !defaultBudget.unlimited_tokens_migrated) {
  defaultBudget.hard_tokens = null;
  defaultBudget.unlimited_tokens_migrated = true;
  localStorage.setItem("v2-budget", JSON.stringify(defaultBudget));
}
const labels = {
  queued: "等待后台执行",
  running: "自动推进中",
  waiting_author: "等待确认大纲",
  paused: "已暂停",
  recoverable_error: "需要处理后继续",
  cleanup_pending: "正在准备重写",
  cleanup_error: "重写准备失败，可重试",
  candidate_ready: "完整候选已就绪",
  revision_incomplete: "修订未完成，候选已保存",
  completed: "已完成",
  cancelled: "已取消",
  plan: "规划故事",
  approve: "确认大纲",
  write: "连续写作",
  extract: "整理故事状态",
  review: "全文审稿",
  repair: "定向修订",
  finish: "整理候选",
};
const terminalStatuses = ["completed", "cancelled", "candidate_ready", "revision_incomplete"];
async function api(path, body, method) {
  if (
    body &&
    "expected_version" in body &&
    (view?.book.id !== current ||
      ($("#dialog").open && modalBookId !== current))
  ) {
    throw Error("作品正在切换，请重新打开这项操作");
  }
  if (
    body &&
    "expected_version" in body &&
    $("#dialog").open &&
    modalBaseVersion !== null
  ) {
    body = { ...body, expected_version: modalBaseVersion };
  }
  let r = await fetch("/api/v2" + path, {
    method: method || (body ? "POST" : "GET"),
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  let d = await r.json();
  if (!r.ok)
    throw Error(
      typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail),
    );
  return d;
}
function toast(message) {
  $("#toast").textContent = message;
  $("#toast").style.display = "block";
  setTimeout(() => ($("#toast").style.display = "none"), 6500);
}
function run(fn) {
  return async () => {
    try {
      await fn();
    } catch (e) {
      toast(e.message);
    }
  };
}
function job() {
  return (
    view?.jobs.find(
      (j) => !terminalStatuses.includes(j.status),
    ) || view?.jobs[0]
  );
}
function field(name, label, value = "", type = "text") {
  return `<label>${esc(label)}<input name="${name}" type="${type}" value="${esc(value)}" ${name.endsWith("_model") ? 'list="model-options"' : ""} required></label>`;
}
function area(name, label, value = "") {
  return `<label>${esc(label)}<textarea name="${name}">${esc(value)}</textarea></label>`;
}
function optionalNumber(name, label, value) {
  return `<label>${esc(label)}<input type="number" min="0" step="any" name="${name}" value="${esc(value ?? "")}"></label>`;
}
function characterDescription(value) {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) return value.map(characterDescription).join("；");
  if (value && typeof value === "object")
    return Object.entries(value)
      .map(
        ([k, v]) =>
          `${{ name: "姓名", role: "身份", motivation: "动机", relationships: "关系", knowledge: "知情范围" }[k] || k}：${characterDescription(v)}`,
      )
      .join("；");
  return String(value ?? "");
}
function graphMarkup(graph, filter = "") {
  if (!graph?.entities) return "<p>正文生成后整理人物关系与当前状态。</p>";
  const names = Object.fromEntries(graph.entities.map(e => [e.id,e.name]));
  const predicates = {parent_of:"父母关系",sibling_of:"兄弟姐妹关系",spouse_of:"配偶关系",
    knows:"知道",holds:"持有",related_to:"关联"};
  const attributes = {holder:"持有人",location:"位置",status:"状态",knowledge:"知道的信息",relationship:"关系"};
  const label = r => r.conflict ? "存在冲突，需核对" : r.status === "author_confirmed" ? "依据作者确认的事实" : "模型提取，待核对";
  const scope = new Set(graph.entities.filter(e => e.name === filter).map(e => e.id));
  const roots = new Set(scope);
  for (const relation of graph.relations || []) {
    if (roots.has(relation.source) || roots.has(relation.target)) {
      scope.add(relation.source); scope.add(relation.target);
    }
  }
  const states = (graph.current_states || []).filter(r => !filter || scope.has(r.entity_id) || scope.has(r.value_id));
  const relations = (graph.relations || []).filter(r => !filter || (scope.has(r.source) && scope.has(r.target)));
  return `<h3>人物关系与当前状态</h3><p class="note">历史事件保留来源；回忆、计划和人物说法不会自动变成当前状态。</p><button id="refresh-story-memory">重新整理故事状态（调用模型）</button>
    <label>查看人物或物品<select id="story-entity"><option value="">全部</option>${graph.entities.map(e =>
      `<option value="${esc(e.name)}" ${filter===e.name ? "selected" : ""}>${esc(e.name)}</option>`).join("")}</select></label>
    ${states.map(r => `<div class="issue"><b>${esc(r.entity)} · ${esc(attributes[r.attribute] || r.attribute)}：${esc(r.conflict ? "未确定" : r.value)}${r.operation==="clear" ? "（已撤销）" : ""}</b><p>${esc(label(r))} · 第 ${esc(r.chapter)} 章 · ${esc(r.time || "故事时间未明确")}</p>${r.attribute==="knowledge" ? `<p>知情途径：${esc(r.learned_via || "未明确")}</p>` : ""}<blockquote>${esc(r.quote)}</blockquote></div>`).join("")}
    ${relations.map(r => `<div class="issue"><b>${esc(names[r.source] || r.subject)} → ${esc(names[r.target] || r.object)} · ${esc(predicates[r.predicate] || "关联")}</b><p>${esc(label(r))} · 第 ${esc(r.chapter)} 章</p><blockquote>${esc(r.quote)}</blockquote></div>`).join("")}
    ${!states.length && !relations.length ? "<p>当前范围暂无可核验的关系或状态；原始事实仍保留在下方。</p>" : ""}
    ${graph.ambiguous_entities?.length ? `<p>这些称谓对应多个人物，尚未自动合并：${graph.ambiguous_entities.map(esc).join("、")}</p>` : ""}`;
}
function dialog(title, html, save, submitLabel = "保存") {
  modalBaseVersion = view?.book.version ?? null;
  modalBookId = view?.book.id ?? null;
  $("#dialog-title").textContent = title;
  $("#dialog-fields").innerHTML = html;
  $("#dialog-error").textContent = "";
  $('#dialog-form button[type="submit"]').textContent = submitLabel;
  $("#dialog").showModal();
  $("#dialog-form").onsubmit = async (e) => {
    e.preventDefault();
    let submit = e.submitter;
    submit.disabled = true;
    try {
      await save(Object.fromEntries(new FormData(e.target)));
      $("#dialog").close();
      await refresh(true);
    } catch (e) {
      $("#dialog-error").textContent = e.message;
    } finally {
      submit.disabled = false;
    }
  };
}
$("#dismiss").onclick = () => $("#dialog").close();
async function list() {
  let all = await api("/books");
  if (current && !all.some((b) => b.id === current)) current = null;
  $("#books").innerHTML = all
    .map(
      (b) =>
        `<button data-book="${b.id}" class="${b.id === current ? "selected" : ""}">${esc(b.title)}</button>`,
    )
    .join("");
  $("#books")
    .querySelectorAll("button")
    .forEach(
      (b) =>
        (b.onclick = run(async () => {
          current = b.dataset.book;
          localStorage.setItem("v2-current", current);
          lastVersion = "";
          await refresh(true);
        })),
    );
  if (!current && all.length) {
    current = all[0].id;
    await refresh(true);
  } else if (current) {
    await refresh(true);
  }
}
async function refresh(force = false) {
  if (!current || refreshing) return;
  const requested = current;
  refreshing = true;
  try {
    const received = await api("/books/" + requested);
    if (current !== requested) return;
    view = received;
    $("#books")
      .querySelectorAll("[data-book]")
      .forEach((b) => {
        b.classList.toggle("selected", b.dataset.book === current);
        if (b.dataset.book === current) b.textContent = view.book.title;
      });
    let j = job();
    $("#title").textContent = view.book.title;
    const outcome = j?.revision_result;
    const canContinueRevision = j?.workflow === "review_revise_accept"
      && ["candidate_ready", "revision_incomplete"].includes(j?.status)
      && view.book.candidate === j.revision && view.book.accepted !== j.revision
      && view.acceptance?.state !== "passed";
    const canRecheckSaved = ["candidate_ready", "revision_incomplete"].includes(j?.status)
      && j?.local_review_scope?.length && view.book.candidate === j.revision
      && view.book.accepted !== j.revision && j.repair_validations?.at(-1)?.applied === false;
    $("#status").textContent = j?.kind === "review" && j?.status === "completed" ? "整稿审查已完成，意见待处理" : j?.status === "candidate_ready" && outcome?.state === "incomplete"
      ? labels.revision_incomplete : j?.status === "candidate_ready" && outcome?.state === "review_pending"
      ? "候选已保存，仍待复核" : labels[j?.status] || "尚未开始";
    const workflowStages = {pending_verification:"核验已保存的待处理项", metadata_verification:"核对标题导语", audit_findings_verification:"核对验收意见", issue_adjudication:"核验审稿意见", coverage_reconciliation:"复核章节来源", verification_reconciliation:"核对验收分歧", continuity_verification:"复核前后承接", manuscript_acceptance:"独立整稿验收", history_verification:"核验原问题", finished:"系统审改流程已结束"};
    $("#stage").textContent = workflowStages[j?.workflow_phase] || (j?.stage === "review" && (j?.supplement_scope?.length || j?.local_review_scope?.length) ? "局部修订验收" : labels[j?.stage] || "等待开始");
    const liveLength = j?.writing_state?.length_budget;
    const liveLengthText = liveLength
      ? ` · 全文已用 ${liveLength.committed_chars.toLocaleString()} 字，剩余 ${liveLength.remaining_chars.toLocaleString()} 字`
      : "";
    $("#progress").textContent =
      j?.error ||
      (terminalStatuses.includes(j?.status) && j?.notice) ||
      `已写 ${view.candidate?.chapters.length || 0} / ${view.book.brief.chapter_count} 章${j?.stage === "write" && j?.scene_progress ? ` · 第 ${j.scene_progress.chapter} 章场景片段 ${j.scene_progress.done}/${j.scene_progress.total}` : ""}${liveLengthText} · 修订 ${j?.round || 0} / ${j?.repair_round_limit || 2} 轮${j?.supplement_scope?.length ? ` · 第${j.supplement_scope.join("、")}章定向补救（每章限一次）` : ""}`;
    $("#progress").className = j?.error ? "error" : "";
    if (view.acceptance && terminalStatuses.includes(j?.status)) {
      const acceptanceLabels = {passed: view.acceptance.origin === "automatic_manuscript_review" ? "系统整稿验收通过" : "编辑整稿验收通过", blocked: "整稿验收未通过", pending: "整稿验收待完成"};
      $("#status").textContent = acceptanceLabels[view.acceptance.state] || "整稿验收待完成";
      if (j?.revision && j.revision !== view.candidate?.id) {
        $("#progress").textContent = `当前候选 ${view.candidate?.chapters.length || 0} 章 · ${view.acceptance.reason || ""}`;
        $("#stage").textContent = view.acceptance.state === "passed" ? "整稿编辑验收" : "当前候选待验收";
      } else {
        $("#progress").textContent += ` · ${view.acceptance.reason || ""}`;
      }
    }
    $("#budget").textContent = j
      ? `请求 ${j.budget.calls}/${j.budget.hard_calls == null ? "不限" : j.budget.hard_calls} · token ${j.budget.tokens.toLocaleString()}/${j.budget.hard_tokens == null ? "不限" : j.budget.hard_tokens.toLocaleString()} · ${j.budget.cost_known ? `费用及预留 ¥${j.budget.cost.toFixed(3)}` : "费用未知"}`
      : "";
    $("#controls").innerHTML =
      j && !terminalStatuses.includes(j.status)
        ? (j.status === "cleanup_pending" ? "正在准备重写，请稍候" :
           j.status === "cleanup_error" ? '<button data-action="resume">重试准备</button>' :
           `${["paused", "recoverable_error"].includes(j.status) ? '<button data-action="resume">继续</button>' : '<button data-action="pause">暂停</button>'}<button data-action="cancel">取消任务</button>`)
        : canContinueRevision ? '<button data-action="continue_revision">继续处理待完成项</button>'
          : canRecheckSaved ? '<button data-action="recheck_saved_repair">复核已保存补丁（不重新生成正文）</button>'
          : outcome?.retry_chapters?.length && ["candidate_ready", "revision_incomplete"].includes(j?.status)
          && view.book.candidate === j.revision && view.book.accepted !== j.revision
          ? `<button data-action="retry_failed_chapters">定向补救第${outcome.retry_chapters.join("、")}章（调用模型）</button>` : "";
    $("#controls")
      .querySelectorAll("button")
      .forEach(
        (b) =>
          (b.onclick = run(async () => {
            if (["retry_failed_chapters", "recheck_saved_repair", "continue_revision"].includes(b.dataset.action)) {
              await decide(b.dataset.action);
            } else {
              await api(`/jobs/${j.id}/${b.dataset.action}`, {});
            }
            await refresh(true);
          })),
      );
    if (j) {
      const usageButton = document.createElement("button");
      usageButton.textContent = "费用明细";
      usageButton.id = "usage-details";
      $("#controls").appendChild(usageButton);
      usageButton.onclick = run(async () => {
        const u = await api(`/jobs/${j.id}/usage`);
        dialog("费用明细", `<p>按返回用量计价：¥${u.usage_priced_rmb.toFixed(6)}</p>
          <p>进行中及未结算预留：¥${u.reserved_rmb.toFixed(6)}</p>
          <p>进行中请求：${u.pending_requests}；结果或费用待核对：${u.unknown_requests}。</p>
          <p>预留金额不代表已扣费，按用量计价也尚未核对平台账单。</p>`, async () => {}, "关闭");
      });
    }
    $("#rewrite-settings").disabled = !j || ["queued", "running", "cleanup_pending", "cleanup_error"].includes(j.status);
    $("#approve").disabled = j?.stage !== "approve";
    $("#adopt").disabled =
      view.acceptance?.state !== "passed" ||
      !view.candidate?.complete ||
      [
        "running",
        "queued",
        "waiting_author",
        "paused",
        "recoverable_error",
        "cleanup_pending",
        "cleanup_error",
      ].includes(j?.status);
    $("#adopt-unreviewed").disabled = !view.candidate?.complete ||
      (j && !terminalStatuses.includes(j.status)) || view.book.accepted === view.candidate?.id;
    $("#adopt-unreviewed").hidden = view.acceptance?.state === "passed";
    $("#adopt").title = view.acceptance?.state === "passed" ? "采纳已通过当前版本验收的候选" : (view.acceptance?.reason || "请先完成当前版本整稿验收");
    $("#force-export").disabled =
      !view.candidate?.chapters?.length ||
      ["queued", "running", "cleanup_pending", "cleanup_error"].includes(j?.status);
    let key = `${view.book.version}:${j?.updated}:${tab}`;
    if (force || key !== lastVersion) {
      if ((await render()) !== false) lastVersion = key;
    }
    const needsEvents = j && ["queued", "running", "cleanup_pending"].includes(j.status);
    if (!needsEvents) {
      source?.close();
      source = null;
    } else if (source?.jobId !== j?.id) {
      source?.close();
      if (j) {
        source = new EventSource(`/api/v2/jobs/${j.id}/events`);
        source.jobId = j.id;
        source.onmessage = () => refresh();
      }
    }
  } finally {
    refreshing = false;
    if (current !== requested) refresh(true).catch((e) => toast(e.message));
  }
}
async function render() {
  const renderedBook = view.book.id;
  window.renderFreeCheck?.();
  const estimate = await api(`/books/${current}/estimate`);
  if (current !== renderedBook) return false;
  $("#estimate").textContent =
    `剩余创作起步约 ${estimate.write_base} 次请求；一轮全文改稿最多约 ${estimate.revise_one_round} 次。${estimate.note}`;
  let rev = view[$("#version").value];
  $("#chapters").innerHTML = (view.candidate?.chapters || [])
    .map(
      (c) =>
        `<button data-chapter="${c.number}">${c.number.toString().padStart(2, "0")}　${countChars(c.text)} 字</button>`,
    )
    .join("");
  $("#chapters")
    .querySelectorAll("button")
    .forEach(
      (b) =>
        (b.onclick = () => {
          setTab("body");
          $("#chapter-" + b.dataset.chapter)?.scrollIntoView({
            behavior: "smooth",
          });
        }),
    );
  if ($("#version").value === "diff") {
    $("#manuscript").innerHTML =
      "<pre>" +
      esc((await api(`/books/${current}/diff`)).text || "正式稿与候选稿相同") +
      "</pre>";
  } else if (rev) {
    const actualChars = rev.chapters.reduce((sum,c) => sum + countChars(c.text), 0);
    const targetChars = view.book.brief.target_chars;
    $("#manuscript").innerHTML = rev.chapters
      .map(
        (c) =>
          `<section id="chapter-${c.number}"><div class="chapter-tools"><span>${c.complete ? "完整章节" : "写作中"} · ${countChars(c.text)} 字${c.length?.min_chars ? ` · 范围 ${c.length.min_chars}–${c.length.max_chars}` : ""}</span><button data-edit="${c.number}" ${rev.id !== view.candidate?.id ? "disabled" : ""}>编辑本章</button></div><h2>${c.number}</h2>${c.text
            .split(/\r\n|[\r\n\u2028\u2029]/).map(p => p.trim()).filter(Boolean)
            .map((p,i) => `<p id="chapter-${c.number}-paragraph-${i+1}">${esc(p)}</p>`)
            .join("")}</section>`,
      )
      .join("");
    $("#manuscript").insertAdjacentHTML(
      "afterbegin",
      `<section class="manuscript-heading"><h2>${esc(rev.title || view.book.title)}</h2><p class="note">当前正文 ${actualChars.toLocaleString()} 字 · 目标 ${targetChars.toLocaleString()} 字${actualChars > targetChars ? ` · 超出 ${Math.round((actualChars / targetChars - 1) * 100)}%` : ""}（按正文实际字符统计，含标点）</p><p>${esc(rev.lead || "")}</p></section>`,
    );
    $("#manuscript")
      .querySelectorAll("[data-edit]")
      .forEach(
        (b) => (b.onclick = () => window.openBatchEditor(+b.dataset.edit)),
      );
  } else {
    $("#manuscript").innerHTML =
      '<div class="empty"><span>故事还在酝酿</span><p>在右侧填写要求，开始自动创作。</p></div>';
  }
  let partial = job()?.partial || job()?.repair_partial;
  if (partial)
    $("#manuscript").insertAdjacentHTML(
      "beforeend",
      `<section><h2>尚未应用的片段 · 第 ${partial.chapter} 章</h2><p>${esc(partial.text)}</p></section>`,
    );
  let plan = view.book.plan;
  const causalChecks = plan?.causal_checks?.length ? plan.causal_checks : [{}];
  const cast = Array.isArray(plan?.characters)
    ? plan.characters.map(characterDescription).join("\n")
    : characterDescription(plan?.characters || "");
  $("#outline").innerHTML =
    `<h2>创作要求</h2><p>${esc(view.book.brief.premise)}</p><p>${esc(view.book.brief.pov)} · 固定10章 · 全文目标 ${Number(view.book.brief.target_chars || 12000).toLocaleString()} 字 · 上限 ${Number(view.book.brief.max_total_chars || 18000).toLocaleString()} 字${view.book.brief.chapter_min_chars && view.book.brief.chapter_max_chars ? ` · 单章 ${view.book.brief.chapter_min_chars}–${view.book.brief.chapter_max_chars} 字` : " · 不设单章硬字数"}</p>${plan ? `<h2>${esc(plan.title)}</h2><p>${esc(plan.lead)}</p><h3>人物、叙述与结局</h3><p>叙述者：${esc(plan.narrator_name || view.book.brief.narrator_name || "未单列，沿用原稿")}</p><pre>${esc(cast || view.book.brief.author_notes || "可在要求中补充人物关系")}</pre><p>${esc(plan.ending || view.book.brief.ending || "结局见章节计划")}</p><p class="note">${esc(plan.allocation_note || "")}</p>${plan.chapters.map((c) => `<div class="issue"><b>${c.number} · ${esc(c.goal)}</b><p>${esc(c.target_chars)} 字 · ${esc(c.emotion || "")}</p><p>${esc(c.connection || "")}</p></div>`).join("")}<button id="edit-plan">编辑大纲</button>` : "<p>大纲尚未生成。</p>"}`;
  if (view.plan_check) $("#outline").insertAdjacentHTML("afterbegin", `<div class="issue"><strong>大纲结果前提检查：${view.plan_check.state === "ready" ? "字段及建立章节已齐全" : "待补充"}</strong>${view.plan_check.problems.map(p => `<p>${esc(p)}</p>`).join("")}<p class="note">建立章节齐全只表示计划可核对，正文仍需证明相应结果。</p></div>`);
  $("#edit-plan")?.addEventListener("click", () =>
    dialog(
      "编辑并确认大纲",
      field("plan_title", "作品标题", plan.title) +
        area("plan_lead", "导语", plan.lead) +
        area("plan_ending", "结局方向", plan.ending || "") +
        field(
          "plan_narrator",
          "叙述者姓名或称谓",
          plan.narrator_name || view.book.brief.narrator_name || "我",
        ) +
        area(
          "plan_characters",
          "人物设定（每人一行，含身份、关系和动机）",
          cast,
        ) +
        `<h3>核心结果与必要前提</h3>` + causalChecks.map((check,i) =>
          field(`outcome_${i}`, "核心结果", check.outcome || "") +
          field(`subject_${i}`, "承担结果的人物", check.subject || "") +
          area(`prerequisites_${i}`, "必须先成立的条件", check.prerequisites || "") +
          field(`established_${i}`, "建立条件的章号（逗号分隔）", (check.established_chapters || String(check.established_by || "").match(/\d+/g) || []).join(",")) +
          `<label>前提检查结论<select name="causal_status_${i}"><option value="uncertain" ${check.status !== "supported" ? "selected" : ""}>仍需补充</option><option value="supported" ${check.status === "supported" ? "selected" : ""}>计划中已有支持</option></select></label>`
        ).join("") +
        plan.chapters
          .map(
            (c) =>
              `<h3>第 ${c.number} 章</h3>` +
              area(`goal_${c.number}`, "本章目标", c.goal) +
              area(`before_${c.number}`, "本章开始时的状态", c.scene_tasks?.[0]?.before || "") +
              area(`after_${c.number}`, "本章结束时的状态", c.scene_tasks?.at(-1)?.after || "") +
              area(`information_${c.number}`, "本章新增的信息或后果", c.information || "") +
              area(
                `scenes_${c.number}`,
                "场景安排（每行一个）",
                (c.scenes || []).join("\n"),
              ) +
              field(
                `target_${c.number}`,
                "目标字数",
                c.target_chars,
                "number",
              ) +
              area(
                `future_${c.number}`,
                "本章不能提前写的情节",
                c.forbidden_future || "",
              ) + (c.scene_tasks || []).map((s,i) =>
                `<h4>场景 ${i+1}：${esc(s.event)}</h4>` + field(`location_${c.number}_${i}`, "场景地点", s.location || "") +
                `<label>叙述者的信息来源<select name="source_${c.number}_${i}">${Object.entries({unspecified:"暂未确定",direct:"我亲历或亲闻",reported:"正文已有明确转述",remembered:"我的回忆",inferred:"明确标明的推测"}).map(([value,label]) => `<option value="${value}" ${s.information_source===value ? "selected" : ""}>${label}</option>`).join("")}</select></label>` +
                area(`evidence_${c.number}_${i}`, "信息来源说明（已有转述需对应正文，不能凭空补来源）", s.source_evidence || "")
              ).join(""),
          )
          .join(""),
      async (d) => {
        const edited = structuredClone(plan);
        edited.title = d.plan_title;
        edited.lead = d.plan_lead;
        edited.ending = d.plan_ending;
        edited.narrator_name = d.plan_narrator;
        edited.characters = d.plan_characters.split("\n").filter(Boolean);
        edited.causal_checks = causalChecks.map((check,i) => ({...check,
          outcome:d[`outcome_${i}`], subject:d[`subject_${i}`], prerequisites:d[`prerequisites_${i}`],
          established_chapters:(d[`established_${i}`].match(/\d+/g) || []).map(Number), status:d[`causal_status_${i}`]}));
        for (const c of edited.chapters) {
          c.goal = d[`goal_${c.number}`];
          const nextScenes = d[`scenes_${c.number}`].split("\n").filter(Boolean);
          if (JSON.stringify(nextScenes) !== JSON.stringify(c.scenes || [])) {
            c.scene_tasks = nextScenes.map(event => ({event}));
          }
          c.scenes = nextScenes;
          c.scene_tasks ||= nextScenes.map(event => ({event}));
          for (let i=0;i<c.scene_tasks.length;i++) {
            if (nextScenes[i] === plan.chapters[c.number-1].scenes?.[i]) {
              c.scene_tasks[i].location = d[`location_${c.number}_${i}`] || "";
              c.scene_tasks[i].information_source = d[`source_${c.number}_${i}`] || "unspecified";
              c.scene_tasks[i].source_evidence = d[`evidence_${c.number}_${i}`] || "";
            }
          }
          if (c.scene_tasks.length) {
            c.scene_tasks[0].before = d[`before_${c.number}`];
            c.scene_tasks.at(-1).after = d[`after_${c.number}`];
          }
          c.information = d[`information_${c.number}`];
          c.target_chars = +d[`target_${c.number}`];
          c.forbidden_future = d[`future_${c.number}`];
        }
        await api(`/jobs/${job().id}/decisions`, {
          action: "approve_outline",
          expected_version: view.book.version,
          plan: edited,
        });
      },
    ),
  );
  if ($("#edit-plan")) $("#edit-plan").disabled = job()?.stage !== "approve";
  if (plan?.chapters.some(c => c.scene_tasks?.length)) {
    $("#outline").insertAdjacentHTML("beforeend", `<h3>场景推进</h3>${plan.chapters.map(c => `<div class="issue"><b>第 ${esc(c.number)} 章</b>${(c.scene_tasks || []).map(s => `<p>${esc(s.event)} · 约 ${esc(s.target_chars)} 字</p><p>开始：${esc(s.before || "未单列，按前文承接")} → 结束：${esc(s.after || "按本章目标推进")}</p><p>新增变化：${esc(s.new_information || "见场景事件")}</p><p>地点：${esc(s.location || "未单列")} · 信息来源：${esc({direct:"亲历或亲闻",reported:"明确转述",remembered:"回忆",inferred:"明确推测"}[s.information_source] || "待核对")}</p><p>${esc(s.source_evidence || "来源须由实际正文核对，计划不等于事实")}</p>${(s.beats || []).map(b => `<p class="note">节拍 ${esc(b.order)}：${esc(b.action)} → ${esc(b.change || b.consequence || "状态变化待正文确认")} · 约 ${esc(b.target_chars || "")} 字</p>`).join("")}`).join("")}</div>`).join("")}`);
  }
  const impacts = view.candidate?.impacts || [];
  if (impacts.length) $("#outline").insertAdjacentHTML("beforeend", `<h3>前章修改的影响</h3>${impacts.map(i => `<p>第 ${esc(i.chapter)} 章需复核：第 ${esc(i.changed_chapters.join("、"))} 章已修改。复核结果见编辑意见。</p>`).join("")}`);
  $("#facts").innerHTML =
    (view.candidate?.facts || [])
      .map(
        (f, index) =>
          `<div class="issue"><span class="tag">第 ${f.chapter} 章 · ${f.stale ? "来源或依赖已变化，暂不用于写作" : esc({ pending: "待核实", author_confirmed: "作者确认", rejected: "已排除", character_speech: "仅为人物说法" }[f.status] || f.status)}</span><p>${esc(f.content)}</p>${f.kind === "knowledge" ? `<p>知情途径：${esc(f.learned_via || "未明确")}</p>` : ""}${f.before || f.after ? `<p>${esc(f.before || "未明确")} → ${esc(f.after || "未明确")}</p>` : ""}<blockquote>${esc(f.quote)}</blockquote><button data-fact="${index}" data-decision="author_confirmed" ${f.stale ? "disabled" : ""}>确认为事实</button><button data-fact="${index}" data-decision="character_speech">仅为人物说法</button><button data-fact="${index}" data-decision="rejected">排除推断</button></div>`,
      )
      .join("") || "正文生成后自动整理，推断不会当作作者确认事实。";
  const graphPanel = document.createElement("section");
  graphPanel.id = "story-graph";
  const wantedFilter = graphFilters.get(current) || "";
  const activeFilter = view.story_graph?.entities?.some(e => e.name === wantedFilter) ? wantedFilter : "";
  graphFilters.set(current,activeFilter);
  graphPanel.innerHTML = graphMarkup(view.story_graph,activeFilter);
  function bindMemoryRefresh() {
    const button = $("#refresh-story-memory");
    if (!button) return;
    button.disabled = view.jobs.some(j => !terminalStatuses.includes(j.status));
    button.onclick = run(async () => {
      await api(`/books/${current}/jobs`, {
        expected_version:view.book.version,kind:"refresh_memory",
        instruction:"只重新提取已有正文的关系与状态，不修改正文，不补写情节。",
        budget:defaultBudget,idempotency_key:crypto.randomUUID(),
      });
      await refresh(true);
      toast("正在重新整理故事状态，正文保留；这项操作会调用模型。");
    });
  }
  bindMemoryRefresh();
  $("#facts").prepend(graphPanel);
  function bindGraphFilter() {
    const select = $("#story-entity");
    if (!select) return;
    select.onchange = run(async () => {
      const bookId = current, revision = view.candidate?.id, version = view.book.version;
      const filter = select.value;
      graphFilters.set(bookId,filter);
      const data = await api(`/books/${bookId}/story-graph?entity=${encodeURIComponent(filter)}&hops=1`);
      if (current !== bookId || view.candidate?.id !== revision || view.book.version !== version ||
          !graphPanel.isConnected || graphFilters.get(bookId) !== filter) return;
      // Keep the full entity selector while showing only the queried neighbors.
      graphPanel.innerHTML = graphMarkup({...data,entities:view.story_graph.entities},filter);
      bindGraphFilter();
      bindMemoryRefresh();
    });
  }
  bindGraphFilter();
  $("#facts")
    .querySelectorAll("[data-fact]")
    .forEach(
      (b) =>
        (b.onclick = run(async () => {
          await api(`/books/${current}/facts`, {
            expected_version: view.book.version,
            index: +b.dataset.fact,
            status: b.dataset.decision,
          });
          await refresh(true);
        })),
    );
  const quality = view.book.quality_report;
  const editorial = view.book.editorial_acceptance;
  const qualityHtml = quality ? `<div class="issue"><strong>${quality.stale ? "旧版本核对记录" : "本次核对记录"}</strong><p>以下为有原文依据的模型判断，不代表质量保证。</p>${(quality.coverage || []).map(c => `<p>第 ${esc(c.chapter)} 章视角：${esc({pass:"本次未发现问题",issue:"发现问题",uncertain:"无法判断",unchecked:"未完成核对"}[c.pov] || "未完成核对")}</p>`).join("")}${(quality.verifications || []).map(v => `<p>第 ${esc(v.chapter)} 章 · ${esc(v.category)}：${esc({resolved:"原问题已修复（模型复核）",dismissed:"原意见已排除（风格偏好）",unresolved:"原问题仍存在",uncertain:"修后效果无法判断"}[v.status])} — ${esc(v.reason)}</p>`).join("")}</div>` : "";
  $("#issue-list").innerHTML = qualityHtml + (
    view.book.issues
      .map(
        (i) =>
          `<div class="issue"><span class="tag">${i.stale ? "旧版本意见" : esc({ confirmed: "确认问题", pending: "待判断", invalid: "无效意见", retained: "作者保留", dismissed: i.advisory ? "可选表达建议" : "系统已排除误报", resolved: "已修复" }[i.status] || i.status)}</span> ${i.chapter ? `第 ${esc(i.chapter)} 章` : "全稿"} · ${esc(i.category)}<blockquote>${esc(i.quote)}</blockquote>${(i.related_evidence || []).map(e => `<p>对照：第 ${esc(e.chapter)} 章第 ${esc(e.paragraph)} 段</p><blockquote>${esc(e.quote)}</blockquote>`).join("")}${i.occurrences?.length > 1 ? `<p>同类相似段落共 ${i.occurrences.length} 处，已合并展示。</p>` : ""}<p>${esc(i.reason)}</p><p>${esc(i.suggestion)}</p>${i.adjudication ? `<details><summary>系统模型裁定与原文依据</summary><p>${esc(i.adjudication.reason)}</p>${(i.adjudication.evidence || []).map(e => `<p>第${esc(e.chapter)}章第${esc(e.paragraph)}段</p><blockquote>${esc(e.quote)}</blockquote>`).join("")}</details>` : ""}<button data-retain="${i.id}" ${i.stale || ["invalid","dismissed","resolved"].includes(i.status) ? "disabled" : ""}>保留原文，不再建议此项</button></div>`,
      )
      .join("") || "<p>暂无编辑意见。</p>");
  if (editorial) {
    const dimensionNames = {progression:"事件推进", continuity:"状态连续", evidence:"证据范围", reality:"现实逻辑", title_ending:"标题与结局", language:"语言与节奏"};
    const states = {pass:"本次未发现阻断", needs_change:"需要修改", uncertain:"待核验", resolved:"已修复", dismissed:"已排除误判", retained:"保留但未修复"};
    const acceptanceHeading = editorial.revision !== view.candidate?.id ? "历史验收记录" : editorial.origin === "automatic_manuscript_review" ? "当前版本系统整稿验收" : "当前版本编辑整稿验收";
    $("#issue-list").insertAdjacentHTML("afterbegin", `<div class="issue"><strong>${acceptanceHeading}</strong><p>${esc(editorial.reviewer)} · ${esc(editorial.summary)}</p>${editorial.dimensions.map(d => `<p>${esc(dimensionNames[d.name] || d.name)}：${esc(states[d.status])} · ${esc(d.reason)}</p>`).join("")}<details><summary>逐章验收与原意见处理记录</summary>${editorial.chapters.map(c => `<p>第${esc(c.chapter)}章：${esc(states[c.status])} · ${esc(c.reason)}</p>`).join("")}${editorial.issue_decisions.map(d => `<p>${esc(states[d.status])} · ${esc(d.reason)}<br>依据：${esc(d.evidence.quote)}</p>`).join("")}</details><p class="note">${esc(editorial.boundary)}</p></div>`);
  }
  if (quality?.scope === "chapter_revision" || quality?.scope === "chapter_supplement") {
    $("#issue-list").insertAdjacentHTML("afterbegin", `<p class="note">本次只验收第${(quality.checked_chapters || []).map(esc).join("、")}章的局部修改，未重新审查整稿。其他章节沿用历史记录。</p>`);
  }
  const workflowResult = job()?.workflow_result;
  if (workflowResult) {
    $("#issue-list").insertAdjacentHTML("afterbegin", `<div class="issue"><strong>本次系统运行结果</strong><p>审稿意见已裁定 ${esc(workflowResult.adjudicated)} 项 · 章节来源通过 ${esc(workflowResult.coverage_passed)}/${esc(workflowResult.chapters)} 章 · 实际正文变化 ${esc(workflowResult.repairs_applied.length)} 章</p><p>整稿验收：${esc({passed:"系统验收通过",blocked:"未通过",pending:"尚待核验"}[workflowResult.acceptance] || "尚待核验")}</p><a href="/api/v2/jobs/${encodeURIComponent(job().id)}/workflow-result" target="_blank">查看本次运行记录</a></div>`);
  }
  if (quality?.length) {
    const length=quality.length;
    $("#issue-list").insertAdjacentHTML("afterbegin", `<div class="issue"><strong>全文篇幅核对${quality.stale ? "（旧版本）" : ""}</strong><p>实际 ${length.actual_chars.toLocaleString()} 字 · 目标 ${length.target_chars.toLocaleString()} 字 · 可接受范围 ${length.lower}–${length.upper} 字</p><p>${esc({within_range:"实际篇幅在设定范围内",over:"超过设定范围，修订已分配到相关章节",under:"低于设定范围，需保留情节完整性地扩写",in_progress:"正文尚未写齐，暂不按全文目标扩写"}[length.status])}${length.scope_feasible ? "" : "；当前修改范围无法兼顾全文目标与各章最低篇幅，需作者调整范围或目标"}</p></div>`);
  }
  $("#issue-list")
    .querySelectorAll("button")
    .forEach(
      (b) =>
        (b.onclick = run(async () => {
          await api(`/books/${current}/issues/${b.dataset.retain}/retain`, {
            expected_version: view.book.version,
          });
          await refresh(true);
        })),
    );
  if (quality?.dependencies?.length) $("#issue-list").insertAdjacentHTML("afterbegin", `<div class="issue"><strong>${quality.stale ? "旧版本" : "本次"}后文承接复核</strong>${quality.dependencies.map(d => `<p>第 ${esc(d.chapter)} 章：${esc({pass:"本次未发现矛盾",issue:"发现矛盾",uncertain:"无法判断",unchecked:"未完成核对"}[d.status] || "未完成核对")} · ${esc(d.reason)}</p>`).join("")}</div>`);
  $("#versions").innerHTML = view.versions
    .map(
      (v) =>
        `<div class="log">${new Date(v.original_created_at || v.created * 1000).toLocaleString()} · ${v.legacy_chapter ? `旧版第 ${v.legacy_chapter} 章` : v.complete ? "完整" : "中间版本"} <button data-preview="${v.id}">预览</button> <button data-restore="${v.id}">${v.legacy_chapter ? "恢复这一章" : "恢复为候选"}</button></div>`,
    )
    .join("");
  $("#versions")
    .querySelectorAll("[data-preview]")
    .forEach(
      (b) =>
        (b.onclick = run(async () => {
          const old = await api(
            `/books/${current}/versions/${b.dataset.preview}`,
          );
          const chapters = old.legacy_chapter
            ? old.chapters.filter((c) => c.number === old.legacy_chapter)
            : old.chapters;
          dialog(
            "历史版本预览",
            area(
              "preview",
              "仅预览，不修改当前稿件",
              chapters.map((c) => `${c.number}\n${c.text}`).join("\n\n"),
            ),
            async () => {},
            "关闭",
          );
          $("#dialog-fields textarea").readOnly = true;
        })),
    );
  $("#versions")
    .querySelectorAll("[data-restore]")
    .forEach(
      (b) =>
        (b.onclick = run(async () => {
          await api(`/books/${current}/versions/${b.dataset.restore}/restore`, {
            expected_version: view.book.version,
          });
          await refresh(true);
        })),
    );
  if (tab === "logs" && job()) {
    let calls = await api(`/jobs/${job().id}/calls`);
    $("#log-list").innerHTML =
      `<p>${esc(job().error || job().notice || "所有请求均计入预算，响应在推进下一步前保存。")}</p>${[...new Set(job().warnings || [])].map((w) => `<p class="error">${esc(w)}</p>`).join("")}<button id="retry-unknown">确认重试未知请求（可能再次计费）</button><button id="retry-error">重新尝试失败步骤</button>` +
      calls
        .map(
          (c) =>
            `<div class="log">${esc(c.task)} · ${esc(c.model)} · ${esc(c.status)}<br>${esc(c.error || JSON.stringify(c.response?.usage || {}))}</div>`,
        )
        .join("");
    if (job().fragment_history?.length) $("#log-list").insertAdjacentHTML("beforeend", `<h3>计划或前文变更前保存的场景片段</h3>${job().fragment_history.map(f => `<details><summary>${esc(f.reason)} · ${countChars(f.text)} 字</summary><pre>${esc(f.text)}</pre></details>`).join("")}`);
    $("#retry-unknown").onclick = run(() => decide("retry_unknown"));
    $("#retry-error").onclick = run(() => decide("retry_error"));
    const latestChecks = new Map();
    for (const v of job().repair_validations || []) latestChecks.set(v.chapter, v);
    for (const [chapter, v] of latestChecks) {
      if (v.report?.request_report?.length) $("#log-list").insertAdjacentHTML("beforeend",
        `<h3>第${chapter}章逐项验收${v.applied ? "" : "（修改未应用）"}</h3>` + v.report.request_report.map(r =>
          `<p><strong>${esc({resolved:"本项通过",unresolved:"本项未解决",uncertain:"本项待核验"}[r.status] || "待核验")}</strong> · ${esc(r.instruction)}<br>${esc(r.reason)}</p>`).join(""));
    }
    if (job().revision_result?.details?.length) {
      $("#log-list").insertAdjacentHTML("afterbegin", '<h3>仍需处理的章节</h3>' +
        job().revision_result.details.map(r => `<p class="error">${r.chapter ? `第${r.chapter}章` : "全文"}：${esc(r.reason)}<br>${esc(r.next_action)}</p>`).join(""));
    }
    $("#retry-unknown").disabled = !["paused", "recoverable_error"].includes(job().status);
    $("#retry-error").disabled = !["paused", "recoverable_error"].includes(job().status);
    if (["paused", "recoverable_error"].includes(job().status)) {
      $("#log-list").insertAdjacentHTML(
        "afterbegin",
        '<button id="deliver-existing">交付现有完整候选，保留未完成审稿说明</button>',
      );
      $("#deliver-existing").onclick = run(() => decide("deliver_candidate"));
      $("#log-list").insertAdjacentHTML(
        "afterbegin",
        '<button id="edit-job-budget">调整本任务预算</button>',
      );
      $("#edit-job-budget").onclick = () => {
        const b = job().budget;
        dialog(
          "调整本任务预算（保留已用额度）",
          field("base_calls", "基础调用数", b.base_calls, "number") +
            optionalNumber("hard_calls", "最大调用数（留空=不限）", b.hard_calls) +
            field("base_tokens", "基础 token", b.base_tokens, "number") +
            optionalNumber("hard_tokens", "最大 token（留空=不限）", b.hard_tokens),
          async (d) => {
            await decide("budget", {
              budget: {
                base_calls: +d.base_calls,
                hard_calls: d.hard_calls === "" ? null : +d.hard_calls,
                base_tokens: +d.base_tokens,
                hard_tokens: d.hard_tokens === "" ? null : +d.hard_tokens,
                hard_cost: b.hard_cost,
              },
            });
          },
        );
      };
    }
  }
}
async function decide(action, extra = {}) {
  await api(`/jobs/${job().id}/decisions`, {
    action,
    expected_version: view.book.version,
    ...extra,
  });
  await refresh(true);
}
function setTab(name) {
  tab = name;
  document.querySelectorAll(".view").forEach((v) => (v.hidden = v.id !== name));
  document
    .querySelectorAll("[data-tab]")
    .forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  refresh(true);
}
document
  .querySelectorAll("[data-tab]")
  .forEach((b) => (b.onclick = () => setTab(b.dataset.tab)));
function briefFields(b = {}) {
  return (
    area("premise", "核心梗 / 创作要求", b.premise || "") +
    field("genre", "题材", b.genre || "世情") +
    field("pov", "叙述视角", b.pov || "第一人称") +
    field(
      "narrator_name",
      "叙述者姓名（可暂填主角）",
      b.narrator_name || "主角",
    ) +
    field("chapter_count", "章节数（固定10章）", 10, "number") +
    field("target_chars", "全文大致目标字数（默认12000左右）", b.target_chars || 12000, "number") +
    field("max_total_chars", "全文最多字数（项目上限18000）", b.max_total_chars || 18000, "number") +
    field("length_tolerance", "目标允许向下浮动（%，默认10；0表示不得低于目标）", Math.round((b.length_tolerance ?? .1)*100), "number") +
    field("scene_chars", "每次场景片段的参考字数（100–3000）", b.scene_chars || 1600, "number") +
    area("ending", "确定的结局", b.ending || "") +
    area("constraints", "必须保留 / 禁止事项", b.constraints || "") +
    area("author_notes", "已确认的人物设定与笔记", b.author_notes || "")
  );

}
function briefData(d) {
  return {
    ...d,
    chapter_count: 10,
    target_chars: +d.target_chars,
    max_total_chars: +d.max_total_chars,
    length_tolerance: +d.length_tolerance/100,
    scene_chars: +d.scene_chars,
  };
}
$("#new").onclick = () =>
  dialog(
    "开始一个新故事",
    field("title", "作品名（可暂定）", "未命名作品") + briefFields(),
    async (d) => {
      let title = d.title;
      delete d.title;
      let b = await api("/books", { title, brief: briefData(d) });
      current = b.id;
      await list();
    },
  );
for (let kind of ["write", "revise", "compliance"])
  $("#" + kind).onclick = run(async () => {
    if (!current) throw Error("请先创建或选择作品");
    if (
      kind === "write" &&
      ["paused", "recoverable_error"].includes(job()?.status)
    ) {
      await api(`/jobs/${job().id}/resume`, {});
      await refresh(true);
      return;
    }
    let result = await api(`/books/${current}/jobs`, {
      expected_version: view.book.version,
      kind,
      workflow: kind === "revise" && !$("#chapter-scope").value.trim() ? "review_revise_accept" : "standard",
      instruction: $("#instruction").value,
      review_mode: kind === "revise" && $("#chapter-scope").value.trim() && $("#instruction").value.trim() ? "local" : "full",
      chapter_scope:
        kind === "revise" && $("#chapter-scope").value.trim()
          ? $("#chapter-scope")
              .value.split(/[,，\s]+/)
              .filter(Boolean)
              .map(Number)
          : null,
      budget: defaultBudget,
      idempotency_key: crypto.randomUUID(),
    });
    await refresh(true);
    toast("任务已创建，后台将自动推进");
  });
$("#approve").onclick = run(() => decide("approve_outline"));
$("#replan").onclick = run(async () => {
  if (!job()) throw Error("请先开始创作");
  if (job().status === "running")
    throw Error("请先暂停，等待当前调用保存后调整");
  dialog("调整后续章节", briefFields(view.book.brief), async (d) => {
    if (terminalStatuses.includes(job().status)) {
      await api(`/books/${current}/jobs`, {
        expected_version: view.book.version,
        kind: "replan",
        brief: briefData(d),
        budget: defaultBudget,
        idempotency_key: crypto.randomUUID(),
        instruction: $("#instruction").value,
      });
    } else {
      await decide("replan", { brief: briefData(d) });
    }
  });
});
$("#edit-metadata").onclick = run(async () => {
  if (!view?.book.plan) throw Error("请先生成大纲");
  dialog(
    "修改标题与导语",
    field("title", "标题", view.book.title) +
      area("lead", "导语", view.book.plan.lead || ""),
    async (d) => {
      await api(`/books/${current}/metadata`, {
        expected_version: view.book.version,
        title: d.title,
        lead: d.lead,
      });
    },
  );
});
$("#rewrite-settings").onclick = run(async () => {
  if (!view?.book) throw Error("请先选择作品");
  if (["queued", "running", "cleanup_pending", "cleanup_error"].includes(job()?.status))
    throw Error("当前仍有模型调用，请先暂停并等待安全边界");
  // Retain one key across network failures and resubmissions of this dialog.
  const rewriteKey = crypto.randomUUID();
  dialog(
    "保留设定，重新创作",
    '<div class="reset-warning"><strong>这会清除当前正文和历史修订。</strong><p>系统会保留核心梗、人物设定、叙述视角、结局、标题、导语和章节计划，再用当前模型配置建立一份全新的正文任务。旧正文、候选、审稿意见、调用记录和旧缓存会被清理。</p></div>' +
      field("confirm", "输入“重写”确认", "") +
      area("instruction", "新的写作要求（可选）", "保留当前设定，重新生成完整正文并执行有限审稿修订。"),
    async (d) => {
      if (d.confirm.trim() !== "重写") throw Error('请准确输入“重写”后再继续');
      const result = await api(`/books/${current}/rewrite`, {
        expected_version: view.book.version,
        confirmation: "重写",
        idempotency_key: rewriteKey,
        instruction: d.instruction.trim() || "保留当前故事设定，重新生成完整正文并执行有限审稿修订。",
        budget: defaultBudget,
      });
      await list();
      await refresh(true);
      toast(result.reused ? "已恢复重写任务" : "设定已保留，新正文任务已排队");
    },
    "清空正文并开始重写",
  );
});
$("#merge-chapters").onclick = run(async () => {
  if (!view?.candidate?.chapters.length) throw Error("还没有可合并的正文");
  const numbers = view.candidate.chapters.map((c) => c.number).join(";");
  dialog(
    "合并已有章节",
    `<p>只合并章节，不删减或改写正文。按顺序覆盖所有已有章节，例如 1-3;4-6。未写章节会保留。</p>` +
      field("groups", "章节分组", numbers),
    async (d) => {
      const groups = d.groups
        .split(/[;；]/)
        .filter(Boolean)
        .map((part) => {
          const values = part.trim().split(/[-—]/).map(Number);
          if (values.length === 1) return values;
          if (
            values.length !== 2 ||
            !Number.isInteger(values[0]) ||
            !Number.isInteger(values[1]) ||
            values[1] < values[0] ||
            values[1] - values[0] > 50
          )
            throw Error("分组格式应为 1-3;4-6");
          return Array.from(
            { length: values[1] - values[0] + 1 },
            (_, i) => values[0] + i,
          );
        });
      await api(`/books/${current}/chapter-merges`, {
        expected_version: view.book.version,
        groups,
      });
    },
    "保存合并候选",
  );
});
$("#adopt").onclick = run(async () => {
  await api(`/books/${current}/proposals/${view.candidate.id}/adopt`, {
    expected_version: view.book.version,
  });
  await refresh(true);
  toast("候选已采纳为正式稿");
});
$("#adopt-unreviewed").onclick = run(async () => {
  dialog("作者选择带意见采纳", `<p>${esc(view.acceptance?.reason || "当前候选未完成有效整稿验收")}</p><p>此操作记录作者选择，不将未解决问题或篇幅偏差标为验收通过。</p>` + area("reason", "采纳原因"), async d => {
    if (!d.reason.trim()) throw new Error("请填写作者选择采纳的原因");
    await api(`/books/${current}/proposals/${view.candidate.id}/adopt`, {expected_version:view.book.version, mode:"author_override", reason:d.reason});
    await refresh(true);
    toast("已记录作者带意见采纳，验收状态保持原有结论");
  }, "记录原因并采纳");
});
$("#export").onclick = run(async () => {
  let result = await api(`/books/${current}/exports`, {
    expected_version: view.book.version,
  });
  let a = document.createElement("a");
  a.href = URL.createObjectURL(
    new Blob([result.text], { type: "text/plain;charset=utf-8" }),
  );
  a.download = "投稿包.md";
  a.click();
  URL.revokeObjectURL(a.href);
  toast("已保存：" + result.path);
});
$("#force-export").onclick = run(async () => {
  if (!view?.candidate?.chapters?.length) throw Error("当前没有可导出的候选稿");
  if (!confirm("强制导出当前候选稿？它可能未完成、未通过审稿或超出篇幅要求，只适合保存和人工查看。")) return;
  let result = await api(`/books/${current}/exports/force`, {
    expected_version: view.book.version,
  });
  let a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([result.text], { type: "text/plain;charset=utf-8" }));
  a.download = result.path.split(/[\\/]/).pop() || "候选稿_未采纳.md";
  a.click();
  URL.revokeObjectURL(a.href);
  toast("已强制导出候选稿：" + result.path);
});
$("#version").onchange = () => refresh(true);
$("#font").oninput = (e) =>
  document.documentElement.style.setProperty(
    "--body-size",
    e.target.value + "px",
  );
$("#toggle-nav").onclick = () =>
  document.body.classList.toggle(innerWidth < 960 ? "show-nav" : "hide-nav");
$("#toggle-panel").onclick = () =>
  document.body.classList.toggle(
    innerWidth >= 1280 ? "hide-panel" : "show-panel",
  );
$("#close-panel").onclick = () => {
  if (innerWidth >= 1280) document.body.classList.add("hide-panel");
  else document.body.classList.remove("show-panel");
};
$("#close-nav").onclick = () => {
  if (innerWidth >= 960) document.body.classList.add("hide-nav");
  else document.body.classList.remove("show-nav");
};
$("#import").onclick = () =>
  dialog(
    "导入外部修改",
    field("number", "要替换的章节", 1, "number") +
      area("text", "粘贴该章完整正文（保存为候选，不自动采纳）"),
    async (d) => {
      await api(`/books/${current}/chapter-edits`, {
        expected_version: view.book.version,
        number: +d.number,
        text: d.text,
      });
    },
  );
$("#models").onclick = run(async () => {
  let p = await api("/model-profiles");
  dialog("模型与预算", ...buildSettings(p));
});
function buildSettings(p) {
  let html =
    "<p>密钥填写环境变量名称。已开始的任务固定使用创建时的模型配置。</p>";
  for (let role of ["writer", "editor"]) {
    html += `<h3>${role === "writer" ? "写作模型" : "编辑模型"}</h3>`;
    for (let [key, label] of Object.entries({
      model: "模型名称",
      base_url: "接口地址",
      api_key_env: "密钥环境变量",
      context_window: "上下文窗口",
      max_output: "输出上限",
    }))
      html += field(
        role + "_" + key,
        label,
        p[role][key],
        ["context_window", "max_output"].includes(key) ? "number" : "text",
      );
    html += optionalNumber(
      role + "_input_price",
      "输入单价（元/百万 token，留空为未知）",
      p[role].input_price,
    );
    html += optionalNumber(
      role + "_output_price",
      "输出单价（元/百万 token，留空为未知）",
      p[role].output_price,
    );
  }
  html += field("editor_pov_thinking_budget", "视角核对推理额度（影响耗时和用量，128–8192）", p.editor.pov_thinking_budget ?? 4096, "number");
  html += "<h3>新任务预算</h3>";
  for (let [k, label] of Object.entries({
    base_calls: "基础调用数",
    hard_calls: "最大调用数（留空=不限）",
    base_tokens: "基础 token",
    hard_tokens: "最大 token（留空=不限）",
  }))
    html += ["hard_calls", "hard_tokens"].includes(k)
      ? optionalNumber(k, label, defaultBudget[k])
      : field(k, label, defaultBudget[k], "number");
  html += optionalNumber(
    "hard_cost",
    "单任务估算费用上限（元，留空不启用）",
    defaultBudget.hard_cost,
  );
  return [
    html,
    async (d) => {
      for (let role of ["writer", "editor"])
        for (let key of [
          "model",
          "base_url",
          "api_key_env",
          "context_window",
          "max_output",
        ])
          p[role][key] = ["context_window", "max_output"].includes(key)
            ? +d[role + "_" + key]
            : d[role + "_" + key];
      for (const role of ["writer", "editor"])
        for (const key of ["input_price", "output_price"])
          p[role][key] =
            d[role + "_" + key] === "" ? null : +d[role + "_" + key];
      p.editor.pov_thinking_budget = +d.editor_pov_thinking_budget;
      await api("/model-profiles", p, "PUT");
      for (let k of ["base_calls", "base_tokens"])
        defaultBudget[k] = +d[k];
      defaultBudget.hard_calls = d.hard_calls === "" ? null : +d.hard_calls;
      defaultBudget.hard_tokens = d.hard_tokens === "" ? null : +d.hard_tokens;
      defaultBudget.hard_cost = d.hard_cost === "" ? null : +d.hard_cost;
      localStorage.setItem("v2-budget", JSON.stringify(defaultBudget));
      toast("配置已保存；新模型配置用于新任务");
    },
  ];
}
$("#shutdown").onclick = run(async () => {
  await api("/shutdown", {});
  toast("后台正在退出");
});
setInterval(() => {
  refresh().catch((e) => console.warn(e));
  api("/health")
    .then(
      (h) =>
        ($("#health").textContent = h.worker_alive
          ? (h.worker?.error || "后台在线 · 关闭网页也会继续")
          : "后台执行已中断，请重新双击启动"),
    )
    .catch(() => ($("#health").textContent = "后台未连接"));
}, 4000);
list().catch((e) => toast(e.message));
