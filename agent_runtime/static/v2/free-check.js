// Author-only local checking and previewed edits. No job/model endpoints.
const offlineReports = new Map();
let batchDraft = null;
const batchBusy = () => (view?.jobs || []).some(j => ["queued","running","cleanup_pending","cleanup_error"].includes(j.status));
const reportCurrent = report => report && report.book_id === current && report.book_version === view?.book.version && report.revision === view?.candidate?.id;

window.renderFreeCheck = function () {
  const available = Boolean(view?.candidate?.chapters?.length);
  ["#free-check","#free-check-again"].forEach(id => $(id).disabled = !available);
  $("#batch-edit").disabled = !available || batchBusy();
  const report = offlineReports.get(current);
  const box = $("#offline-result");
  if (!report) box.innerHTML = "<p>尚未检查当前候选。旧版本模型审稿不作为本次检查结果。</p>";
  else if (!reportCurrent(report)) box.innerHTML = '<p class="error">稿件或要求已变化，这份免费报告已过期。请重新检查当前候选。</p>';
  else {
    const names = {confirmed:"程序确认",review:"待作者判断",protected:"保留提示"};
    box.innerHTML = `<p class="check-binding">作品版本 ${esc(report.book_version)} · 已检查 ${report.checked_chapters.length} 章 · 模型调用 0 次</p><div class="check-counts">${Object.entries(names).map(([key,name]) => `<span class="check-count ${key}">${name} <b>${esc(report.counts[key])}</b></span>`).join("")}</div>` +
      Object.entries(names).map(([key,name]) => {
        const rows = report.findings.filter(f => f.disposition === key);
        if (!rows.length) return "";
        return `<details class="check-group" ${key !== "protected" ? "open" : ""}><summary>${name} · ${rows.length} 项</summary>${rows.map(f => `<article class="check-finding ${key}"><h3>${esc(f.reason)}</h3>${f.outline_quote ? `<p class="note">当前大纲：${esc(f.outline_quote)}</p>` : ""}${f.evidence.map(e => `<div class="check-evidence"><button type="button" data-check-chapter="${e.chapter}" data-check-paragraph="${e.paragraph}">第 ${e.chapter} 章 · 第 ${e.paragraph}${e.paragraph_end > e.paragraph ? `–${e.paragraph_end}` : ""} 段</button><blockquote>${esc(e.quote)}</blockquote></div>`).join("")}<button type="button" data-check-edit="${f.evidence[0].chapter}" ${batchBusy() ? "disabled" : ""}>手动修改并预览</button></article>`).join("")}</details>`;
      }).join("") + `<p class="note">${esc(report.boundary)}</p>${report.truncated ? '<p class="error">线索较多，仅展示前100项；请分批核对，不能将未展示部分视为通过。</p>' : ""}`;
    box.querySelectorAll("[data-check-edit]").forEach(b => b.onclick = () => openBatchEditor(+b.dataset.checkEdit));
    box.querySelectorAll("[data-check-chapter]").forEach(b => b.onclick = async () => {
      if (!reportCurrent(report)) return toast("报告已过期，请重新检查");
      $("#version").value = "candidate";
      setTab("body");
      await render();
      const paragraph = $(`#chapter-${b.dataset.checkChapter}-paragraph-${b.dataset.checkParagraph}`);
      paragraph?.scrollIntoView({behavior:"smooth",block:"center"});
      if (paragraph) { paragraph.classList.add("check-target"); setTimeout(() => paragraph.classList.remove("check-target"),2000); }
    });
  }
  if (batchDraft && (batchDraft.bookId !== current || batchDraft.version !== view?.book.version)) {
    $("#batch-error").textContent = "稿件或要求已变化，旧预览不可保存。请复制未保存的文字后关闭，并重新打开修改。";
    $("#batch-preview").disabled = true;
    $("#batch-save").disabled = true;
  }
};

async function runFreeCheck() {
  const id = current;
  ["#free-check","#free-check-again"].forEach(s => $(s).disabled = true);
  try {
    const report = await api(`/books/${id}/offline-check`);
    offlineReports.set(id,report);
    if (id === current) { setTab("issues"); await refresh(true); renderFreeCheck(); }
  } catch (e) { toast(e.message); }
  finally { if (view) renderFreeCheck(); }
}
$("#free-check").onclick = runFreeCheck;
$("#free-check-again").onclick = runFreeCheck;
$("#batch-edit").onclick = () => openBatchEditor();

function draftEdits() {
  return batchDraft.chapters.filter(c => batchDraft.texts.get(c.number) !== c.text)
    .map(c => ({number:c.number,text:batchDraft.texts.get(c.number)}));
}
function coloredDiff(text) {
  return text.split("\n").map(line => {
    const kind = line.startsWith("+++") || line.startsWith("---") || line.startsWith("@@") ? "diff-meta" : line.startsWith("+") ? "diff-added" : line.startsWith("-") ? "diff-removed" : "";
    return `<span class="${kind}">${esc(line)}</span>`;
  }).join("\n");
}
function invalidateBatchPreview() {
  batchDraft.generation++;
  batchDraft.preview = null;
  $("#batch-save").disabled = true;
  $("#batch-preview-result").hidden = true;
  $("#batch-preview-result").innerHTML = "";
  const edits = draftEdits();
  $("#batch-staged").textContent = edits.length ? `尚未保存：第 ${edits.map(e => e.number).join("、")} 章。继续切换章节修改，最后统一预览。` : "尚无修改。切换章节不会保存到正文。";
}
window.openBatchEditor = function (number) {
  if (!view?.candidate || batchBusy()) return toast("请先暂停任务，再修改当前候选");
  const chapters = structuredClone(view.candidate.chapters);
  batchDraft = {bookId:current,version:view.book.version,source:view.candidate.id,chapters,
    texts:new Map(chapters.map(c => [c.number,c.text])),generation:0,preview:null,saving:false};
  $("#batch-base").textContent = `当前候选 · 作品版本 ${view.book.version}。所有修改先暂存在此窗口。`;
  $("#batch-chapter").innerHTML = chapters.map(c => `<option value="${c.number}">第 ${c.number} 章</option>`).join("");
  $("#batch-chapter").value = number || chapters[0].number;
  $("#batch-text").value = batchDraft.texts.get(+$("#batch-chapter").value);
  $("#batch-error").textContent = "";
  $("#batch-preview").disabled = false;
  invalidateBatchPreview();
  $("#batch-dialog").showModal();
};
$("#batch-chapter").onchange = () => { $("#batch-text").value = batchDraft.texts.get(+$("#batch-chapter").value); };
$("#batch-text").oninput = () => {
  batchDraft.texts.set(+$("#batch-chapter").value,$("#batch-text").value);
  invalidateBatchPreview();
};
$("#batch-cancel").onclick = () => $("#batch-dialog").close();
$("#batch-dialog").addEventListener("cancel",e => { if (batchDraft?.saving) e.preventDefault(); });
$("#batch-dialog").addEventListener("close",() => { batchDraft = null; });
$("#batch-preview").onclick = async () => {
  const draft = batchDraft, generation = draft.generation;
  const edits = draftEdits();
  if (!edits.length) return $("#batch-error").textContent = "没有实际修改，无需预览或保存。";
  if (draft.bookId !== current) return;
  const payload = {expected_version:draft.version,source_revision:draft.source,edits};
  $("#batch-preview").disabled = true;
  $("#batch-error").textContent = "";
  try {
    const preview = await api(`/books/${draft.bookId}/chapter-edits/preview`,payload);
    if (batchDraft !== draft || draft.generation !== generation) return;
    draft.preview = {payload,token:preview.preview_token};
    const result = $("#batch-preview-result");
    result.hidden = false;
    result.innerHTML = `<h3>修改差异 · 尚未保存</h3><p>本次修改 ${preview.changed_chapters.length} 章，其他 ${preview.untouched_chapters.length} 章保持原样。一次保存生成一个新候选。</p>${preview.changes.map(c => `<details open><summary>第 ${c.number} 章 · ${c.before_chars} → ${c.after_chars} 字</summary><pre>${coloredDiff(c.diff)}</pre></details>`).join("")}<p class="note">修改后免费检查：程序确认 ${preview.after_check.counts.confirmed} 项，待作者判断 ${preview.after_check.counts.review} 项，保留提示 ${preview.after_check.counts.protected} 项。未命中不代表整稿通过。</p><details><summary>查看修改后的免费检查线索</summary>${preview.after_check.findings.map(f => `<p><b>${esc({confirmed:"程序确认",review:"待作者判断",protected:"保留提示"}[f.disposition])}</b> · ${esc(f.reason)}</p>${f.evidence.map(e => `<blockquote>第${e.chapter}章第${e.paragraph}段：${esc(e.quote)}</blockquote>`).join("")}`).join("") || "<p>本次程序检查未命中。</p>"}</details>`;
    $("#batch-save").disabled = !preview.changes.length;
    if (preview.impact) {
      const scope = preview.impact;
      result.insertAdjacentHTML("beforeend", `<p class="note">恢复任务后：状态重提取 ${scope.model_refresh_chapters.length} 章（调用模型），原文索引 ${scope.local_index_chapters.length} 章（免费）。承接复查范围：${scope.review_chapters.length ? "第 "+scope.review_chapters.map(esc).join("、")+" 章" : "无新增范围"}。依赖不明的内容仍待核验，最终整稿核验保留；保存不会恢复任务。</p>`);
    }
    result.focus({preventScroll:true});
    result.scrollIntoView({block:"start",behavior:"smooth"});
  } catch (e) { if (batchDraft === draft) $("#batch-error").textContent = e.message; }
  finally { if (batchDraft === draft) { $("#batch-preview").disabled = false; renderFreeCheck(); } }
};
$("#batch-form").onsubmit = async e => {
  e.preventDefault();
  const draft = batchDraft;
  if (!draft?.preview || draft.bookId !== current) return;
  draft.saving = true;
  ["#batch-save","#batch-cancel","#batch-preview","#batch-chapter","#batch-text"].forEach(s => $(s).disabled = true);
  try {
    const result = await api(`/books/${draft.bookId}/chapter-edits/batch`,{...draft.preview.payload,preview_token:draft.preview.token});
    offlineReports.set(draft.bookId,result.check);
    $("#batch-dialog").close();
    await refresh(true);
    toast(result.replayed ? "该保存已处理，未重复写入" : "全部修改已保存为一个新候选，任务保持暂停");
  } catch (error) { $("#batch-error").textContent = error.message; }
  finally {
    draft.saving = false;
    ["#batch-cancel","#batch-preview","#batch-chapter","#batch-text"].forEach(s => $(s).disabled = false);
    if (batchDraft === draft) { $("#batch-save").disabled = !draft.preview; renderFreeCheck(); }
  }
};
if (view) renderFreeCheck();
