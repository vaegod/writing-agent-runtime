const $ = s => document.querySelector(s);
const core = {runId:new URLSearchParams(location.search).get("run_id") || localStorage.getItem("story_forge_core_id"),
  run:null, chapters:[], selected:null, candidate:null, versions:[], restore:null, revision:null,revisionSelected:null,busy:false, poll:null, urls:[], planDirty:false};
const escapeHtml = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function friendlyError(message){
  if(String(message).startsWith("Generation call budget exhausted"))return "模型请求次数已用完，请打开预算设置提高额度后继续。";
  if(String(message).startsWith("Generation token budget cannot cover"))return "任务 token 预算不足，请打开预算设置提高额度后继续。";
  return message;
}
function budgetExhausted(run){
  if(!run)return false;
  const b=run.model.budget || {};
  return b.attempts>=b.max_calls || (run.status==="blocked" && String(run.errors.at(-1)?.message || "").startsWith("Generation token budget cannot cover"));
}
function toast(message) {message=friendlyError(message); $("#coreToast").textContent=message;$("#coreToast").classList.add("show");clearTimeout(toast.timer);toast.timer=setTimeout(()=>$("#coreToast").classList.remove("show"),3500); }
async function request(url, options={}) {
  const response=await fetch(url,{headers:{"Content-Type":"application/json"},...options});
  const data=await response.json().catch(()=>({}));
  if(!response.ok) throw new Error(typeof data.detail==="string"?data.detail:JSON.stringify(data.detail || "请求失败"));
  return data;
}
const path = suffix => `/api/runs/${encodeURIComponent(core.runId)}${suffix}`;
function revisionOpen(run=core.run){return ["running","blocked","ready"].includes(run?.input.automatic_revision?.status);}
function editable() {return core.run && !revisionOpen() && !core.run.input.automatic?.active && !core.run.input.plan_adjustment && !["running","cancelling","cancelled","waiting_approval"].includes(core.run.status) && !core.busy;}
function selectedChapter() {return core.chapters.find(c=>c.number===core.selected);}
function partialDraft(run){
  const p=run?.input.simple_text_pending, old=run?.input.simple_pending;
  return p || (old?.kind==="draft"?{number:old.number,operation:"draft",text:old.content,segments:1,
    quality_feedback:{issues:[{reason:"旧版待提交草稿尚未经过新版质量审查。请放弃后重新生成。"}],rejected_text:old.content}}:null);
}
function qualityBlocked(run) {
  return run?.input.writing_quality?.passed===false || !!run?.input.writing_quality_issue ||
    Object.values(run?.input.automatic?.reports || {}).some(r=>r.issues.some(i=>["BLOCK","FIX"].includes(i.severity) && !i.dismissal) ||
      (r.unverified_issues || []).some(i=>!i || ["BLOCK","FIX"].includes(i.severity)));
}
function controls() {
  document.body.classList.toggle("busy", core.busy || core.run?.status === "running");
  $("#copyChapter").disabled=!selectedChapter();
  $("#newStory").disabled=core.busy || ["running","cancelling"].includes(core.run?.status);
  const run=core.run, running=run && (["running","cancelling"].includes(run.status) || run.input.automatic?.active);
  const automatic=run?.input.automatic;
  const waitingCanRepair=run?.phase==="submission" && $("#autoRepair").checked && run?.input.automatic_revision?.status!=="ready";
  $("#autoStart").disabled=!run || core.busy || running || (run.status==="waiting_approval" && !waitingCanRepair) || run.status==="cancelled" || budgetExhausted(run) || (run.input.simple_text_pending?.operation==="rewrite" && !revisionOpen());
  $("#autoStart").textContent=revisionOpen()?"继续整稿自动修订":run?.phase==="submission"?($("#autoRepair").checked?"一键审稿并自动修订":"自动审稿与整理"):automatic?.reason?"继续自动推进":"开始自动推进";
  if(run?.input.automatic_revision?.status==="ready")$("#autoStart").disabled=true;
  $("#autoPause").classList.toggle("hidden",!automatic?.active);
  $("#autoPause").disabled=!!automatic?.pause_requested;
  $("#autoPause").textContent=automatic?.pause_requested?"正在保存并暂停…":"暂停自动推进";
  for(const id of ["autoEnabled","autoReview","autoCompliance","autoRepair"])$("#"+id).disabled=!!running || revisionOpen();
  $("#revisionAdopt").disabled=core.busy || running || run?.input.automatic_revision?.status!=="ready" || (core.revision?.stale && !run?.input.simple_batch_transaction);
  $("#revisionAdopt").textContent=run?.input.simple_batch_transaction?"恢复采用并导出":"统一采用修订稿并导出";
  $("#revisionDiscard").disabled=core.busy || running || !revisionOpen();
  $("#finalApprove").disabled=core.busy || run?.status!=="waiting_approval" || automatic?.stage!=="confirmation" || automatic?.review_stale || qualityBlocked(run);
  $("#finalRevise").disabled=core.busy || run?.status!=="waiting_approval" || automatic?.stage!=="confirmation";
  $("#finalRevise").textContent=$("#autoRepair").checked?"按报告自动修订整稿":"先修改，再重新审查";
  const partial=partialDraft(run);
  const noBudget=budgetExhausted(run);
  $("#resizeApply").disabled=!run || core.busy || running || revisionOpen() || run.status==="cancelled" || !!partial || !!run.input.simple_transaction || run.input.simple_pending?.kind==="draft";
  $("#discardPartial").disabled=!partial || core.busy || running;
  $("#discardPartial").textContent=partial?.segments===0?"清除待生成状态":"放弃片段并重新开始";
  if(partial?.quality_feedback)$("#discardPartial").textContent="放弃本轮草稿并重试";
  $("#qualityCheck").disabled=!run || core.busy || running || !core.chapters.length;
  $("#qualityReReview").disabled=!run || core.busy || running || run.status==="waiting_approval" || run.phase!=="submission" || run.input.writing_quality?.passed===false || budgetExhausted(run);
  $("#setBudget").disabled=!run || core.busy || running || ["completed","cancelled"].includes(run.status);
  $("#coreCreateButton").disabled=core.busy || running;
  $("#coreCreateButton").innerHTML=run?"新建另一篇 · 生成大纲 <span>↗</span>":"开始构思 · 生成大纲 <span>↗</span>";
  $("#coreAdvance").disabled=!run || core.busy || running || ["waiting_approval","completed","cancelled"].includes(run.status) || run.phase==="submission" || partial?.operation==="rewrite";
  $("#coreAdvance").textContent=!run?"写下一章":run.phase==="submission"?"章节已写完":run.status==="blocked"?"重试当前步骤":run.phase==="outline"?"生成大纲":`写第 ${run.draft.next_section} 章`;
  if(run?.input.plan_adjustment && run.phase==="outline")$("#coreAdvance").textContent=run.status==="blocked"?"重试后续大纲规划":"重新规划后续大纲";
  if(partial?.operation==="draft" && partial.segments>0)$("#coreAdvance").textContent=`继续第 ${partial.number} 章`;
  if(noBudget){$("#coreAdvance").disabled=true;$("#coreAdvance").textContent="先更新预算";}
  $("#coreApprove").textContent=$("#autoEnabled").checked?"确认并自动推进":core.chapters.length?"确认并继续写作":"确认并开始写作";
  $("#coreApprove").disabled=core.busy || !run || run.status!=="waiting_approval";
  $("#coreCancel").disabled=!run || !running;
  $("#coreCancel").textContent=automatic?.active?"取消任务":"取消当前请求";
  $("#coreRecover").classList.toggle("hidden",!running);
  $("#coreRecover").disabled=core.busy;
  $("#coreRewrite").disabled=!editable() || !selectedChapter() || partial?.operation==="draft" || noBudget;
  $("#coreRewrite").textContent=partial?.operation==="rewrite"?`继续第 ${partial.number} 章修改候选`:"生成修改候选";
  $("#coreInstruction").disabled=!!partial;
  $("#coreAdopt").disabled=!editable() || !core.candidate || !!core.candidate.applied_version || !!partial;
  $("#coreConfirmRestore").disabled=!editable() || !core.restore || !!partial;
  $("#coreExport").disabled=!run || core.busy || running || revisionOpen() || core.chapters.length!==run.input.chapter_count || ["cancelled","waiting_approval"].includes(run.status) || !!partial || qualityBlocked(run);
}
function render() {
  const run=core.run;if(!run){controls();return;}
  updateWorkflow(run);
  renderAutomatic(run);
  renderQuality(run);
  renderRevision(run);
  $("#planSettings").classList.remove("hidden");
  if(!core.planDirty){$("#resizeCount").value=run.input.chapter_count;$("#resizeTarget").value=run.input.target_chars;$("#resizeInstruction").value=run.input.plan_adjustment?.instruction || "";}
  $("#resizeCount").min=Math.max(1,core.chapters.length);
  resizeHint();
  const partial=partialDraft(run);
  $("#partialCard").classList.toggle("hidden",!partial);
  if(partial){$("#partialPreview").classList.toggle("hidden",!partial.text);$("#partialStatus").textContent=partial.segments===0?`第 ${partial.number} 章等待生成，尚未保存正文片段`:`第 ${partial.number} 章${partial.operation==="rewrite"?"修改候选":""}已保存 ${partial.char_count || 0} 字，${partial.segments} 个片段`;$("#partialText").textContent=partial.text;if(partial.operation==="rewrite")$("#coreInstruction").value=partial.author_instruction;}
  if(partial?.syntax_complete && ["awaiting_review","review_blocked"].includes(partial.quality_state))$("#partialStatus").textContent=`第 ${partial.number} 章完整草稿已保留，等待重新审查；无需重新生成。`;
  if(document.activeElement!==$("#budgetCalls"))$("#budgetCalls").value=run.model.budget?.max_calls || 20;
  if(document.activeElement!==$("#budgetTokens"))$("#budgetTokens").value=run.model.budget?.max_tokens || 2000000;
  $("#budgetStopCard").classList.toggle("hidden",!budgetExhausted(run));
  $("#budgetStopText").textContent=`已请求 ${run.model.budget?.attempts || 0} / ${run.model.budget?.max_calls || 0} 次。已写正文保留，提高预算本身不会调用模型。`;
  const title=run.input.simple_plan?.title || run.input.title_hint || "未命名故事";
  $("#coreTitle").textContent=title;
  const labels={created:"就绪",running:"生成中",cancelling:"正在取消",waiting_approval:run.phase==="outline"?"等待大纲确认":"等待终稿确认",blocked:"需要处理失败",completed:"已导出",cancelled:"已取消"};
  $("#coreStatus").textContent=`${labels[run.status] || run.status} · 已写 ${core.chapters.length}/${run.input.chapter_count} 章`;
  $("#coreDemoNote").classList.toggle("hidden",!run.input.simple_demo_fixture);
  $("#coreOutlineCard").classList.toggle("hidden",!(run.phase==="outline" && ["waiting_approval","blocked"].includes(run.status)));
  const skillLabels={"fanqie-hit-short-story":"故事创作","fanqie-short-story":"选题与局部修订","story-fanqie-compliance":"投稿合规检查"};
  $("#coreSkills").textContent="当前写作方法："+(run.selected_skills || []).map(s=>skillLabels[s.name] || s.name).join("、");
  const budget=run.model.budget || {}, usage=run.model.usage_totals || {};
  const metrics=`模型尝试 ${budget.attempts || 0} / ${budget.max_calls || 0} 次 · 接口报告 ${(usage.total_tokens || 0).toLocaleString()} tokens · 累计响应 ${Math.round((run.model.total_response_latency_ms || 0)/1000)} 秒`;
  $("#coreMetricSummary").textContent=metrics;
  $("#coreUsage").textContent=metrics+` · 未报告用量 ${budget.unknown_usage_attempts || 0} 次`;
  $("#coreChapterList").innerHTML=core.chapters.map(ch=>`<button type="button" class="${ch.number===core.selected?"selected":""}" data-chapter="${ch.number}">第 ${ch.number} 章 · ${escapeHtml(ch.title || "")}<small>${Array.from(ch.content.replace(/\s/g,"")).length} 字符</small></button>`).join("") || '<p class="hint">尚未写正文。</p>';
  document.querySelectorAll("[data-chapter]").forEach(button=>button.addEventListener("click",()=>{
    core.selected=Number(button.dataset.chapter);core.restore=null;$("#coreRestoreCard").classList.add("hidden");render();
  }));
  const selected=selectedChapter();
  $("#coreChapterTitle").textContent=selected?`第 ${selected.number} 章 · ${selected.title || ""}`:"正文";
  $("#coreChapterChars").textContent=selected?`${Array.from(selected.content.replace(/\s/g,"")).length} 字符`:"";
  if(selected) $("#coreBody").textContent=selected.content;
  const notices=[];
  if(run.input.simple_notice) notices.push(run.input.simple_notice);
  if(run.status==="blocked") notices.push(friendlyError(run.errors.at(-1)?.message) || "上一步失败，可查看记录后重试。");
  if(core.candidate && core.candidate.chapter_number!==core.selected) notices.push(`当前候选属于第 ${core.candidate.chapter_number} 章。`);
  $("#coreNotice").textContent=notices.join(" ");
  $("#coreNotice").classList.toggle("hidden",!notices.length);
  $("#coreCandidateCard").classList.toggle("hidden",!core.candidate || !!core.candidate.applied_version);
  if(core.candidate) {$("#coreDiff").textContent=core.candidate.diff || "候选与原文相同。";$("#coreCandidateBody").textContent=core.candidate.content;}
  const versions=core.versions.filter(v=>v.chapter_number===core.selected).reverse();
  $("#coreVersions").innerHTML=versions.map(v=>`<div class="version-row"><div>${escapeHtml(({generate:"生成",rewrite:"改写",restore:"恢复"})[v.operation] || v.operation)}<small> · ${escapeHtml(v.created_at)}${selected?.version_id===v.id?" · 当前":""}</small></div><button type="button" data-version="${escapeHtml(v.id)}" ${!editable() || core.run.input.simple_text_pending?"disabled":""}>预览恢复</button></div>`).join("") || '<p class="hint">暂无版本。</p>';
  document.querySelectorAll("[data-version]").forEach(button=>button.addEventListener("click",()=>previewRestore(button.dataset.version)));
  controls();
}
async function refresh() {
  if(!core.runId)return;
  try {
    core.run=await request(path(""));
    if(core.run.input.workflow_mode!=="simple") {
      $("#coreStatus").innerHTML=`这是旧流程任务，请到 <a href="/advanced?run_id=${encodeURIComponent(core.runId)}">兼容页面</a>打开。`;
      return;
    }
    const [chapters, versions]=await Promise.all([request(path("/chapters")),request(path("/versions"))]);
    core.chapters=chapters.chapters;core.versions=versions.versions;
    core.revision=revisionOpen()?await request(path("/revision")):null;
    if(!core.selected || !selectedChapter())core.selected=core.chapters.at(-1)?.number || null;
    if(core.run.artifacts.outline)$("#coreOutlineText").textContent=(await request(path("/artifacts/outline"))).content;
    const available=Object.values(core.run.input.simple_candidates || {}).filter(c=>!c.applied_version);
    if(core.candidate)core.candidate=core.run.input.simple_candidates[core.candidate.id] || null;
    else core.candidate=available.at(-1) || null;
    render();await downloads();
    clearTimeout(core.poll);
    if(["running","cancelling"].includes(core.run.status) || core.run.input.automatic?.active)core.poll=setTimeout(refresh,1800);
  } catch(error){toast(error.message);clearTimeout(core.poll);}
}
async function action(operation) {
  if(core.busy)return;
  core.busy=true;controls();
  try{await operation();await refresh();}
  catch(error){toast(error.message);await refresh();}
  finally{core.busy=false;render();}
}
$("#coreCreateForm").addEventListener("submit",event=>{
  event.preventDefault();
  action(async()=>{
    const initial_plan={};
    if($("#coreSetting").value.trim())initial_plan.setting_markdown=$("#coreSetting").value.trim();
    if($("#coreOutline").value.trim()){initial_plan.outline_markdown=$("#coreOutline").value.trim();initial_plan.section_count=Number($("#coreChapterCount").value);}
    $("#nextStep").textContent="正在整理你的设定与章节大纲，请稍候…";
    const run=await request("/api/runs",{method:"POST",body:JSON.stringify({workflow_mode:"simple",premise:$("#corePremise").value,
      genre_hint:$("#coreGenre").value || null,chapter_count:Number($("#coreChapterCount").value),target_chars:Number($("#coreTarget").value),
      narrative_pov:$("#corePov").value,narrator_name:$("#coreNarrator").value.trim(),
      initial_plan:Object.keys(initial_plan).length?initial_plan:null})});
    history.replaceState(null,"",`/?run_id=${encodeURIComponent(run.run_id)}`);
    core.runId=run.run_id;localStorage.setItem("story_forge_core_id",run.run_id);
    core.selected=null;core.candidate=null;core.restore=null;core.planDirty=false;
    $("#coreRestoreCard").classList.add("hidden");
    if(run.status!=="waiting_approval"){if($("#autoEnabled").checked)await startAutomatic(run);else await request(path("/advance"),{method:"POST",body:"{}"});}
  });
});
async function startAutomatic(run=core.run,forceReview=false){
  return request(`/api/runs/${encodeURIComponent(run.run_id)}/automatic`,{method:"POST",body:JSON.stringify({expected_revision:run.revision,review:forceReview || $("#autoReview").checked,compliance:$("#autoCompliance").checked,repair:$("#autoRepair").checked,force_review:forceReview || run.status==="completed" || run.input.automatic?.stage==="revision_requested"})});
}
$("#autoStart").addEventListener("click",()=>action(()=>startAutomatic()));
$("#autoPause").addEventListener("click",async()=>{try{await request(path("/automatic/pause"),{method:"POST",body:"{}"});toast("已请求暂停，当前返回结果会先保存");await refresh();}catch(error){toast(error.message);}});
for(const id of ["autoEnabled","autoReview","autoCompliance","autoRepair"])$("#"+id).addEventListener("change",controls);
$("#finalApprove").addEventListener("click",()=>action(async()=>{await request(path("/approval"),{method:"POST",body:JSON.stringify({checkpoint:"final_submission",decision:"approve"})});toast("当前稿已确认并导出");}));
$("#finalRevise").addEventListener("click",()=>action(async()=>{if($("#autoRepair").checked){await startAutomatic();return;}await request(path("/approval"),{method:"POST",body:JSON.stringify({checkpoint:"final_submission",decision:"revise",feedback:"作者将按报告进行范围明确的修改"})});toast("可选择章节生成修改候选，采用后重新审查");}));
function renderAutomatic(run){
  const a=run.input.automatic;
  $("#automaticCard").classList.toggle("hidden",!a);
  if(!a)return;
  const stages={outline:"整理大纲",package:"生成标题导语",writing:`连续写作 · 第 ${run.draft.next_section} 章`,editorial:"编辑审稿与去 AI 味检查",compliance:"本机合规检查",confirmation:"等待终稿确认",revision_requested:"等待作者修改",done:"终稿已导出"};
  Object.assign(stages,{repair_check:"定位整稿问题",revision_plan:"核实问题与安排修订",revision_writing:`第${run.input.automatic_revision?.round || 1}轮整稿修订`,revision_editorial:"复审修订稿与前后衔接",revision_compliance:"复查修订稿合规风险",revision_confirmation:"等待统一采用修订稿"});
  $("#automaticStatus").textContent=a.active?`自动推进中：${stages[a.stage] || a.stage}`:run.status==="completed"?"终稿已导出":run.status==="waiting_approval"?(run.phase==="outline"?"等待大纲确认":"等待终稿确认"):a.reason || "自动流程已暂停，可继续";
  if(run.input.automatic_revision?.status==="ready")$("#automaticStatus").textContent="修订稿已完成，等待统一采用";
  $("#automaticDetail").textContent=a.active?"服务端持续运行，关闭网页也会继续。遇到确认、预算不足或生成失败会保存进度并暂停。":"选择继续可从已保存的阶段接续；修改候选仍由你决定是否采用。";
  const reports=a.reports || {}, present=Object.keys(reports).length>0 || a.stage==="confirmation";
  $("#automaticReviewCard").classList.toggle("hidden",!present);
  $("#reviewFreshness").textContent=a.review_stale?"正文或规划已变化，请重新审查":"报告引用会校验原文，语义判断仍需作者复核";
  $("#automaticPackage").textContent=a.package?`当前标题：${a.package.title}\n\n主导语：\n${a.package.lead}\n\n备选导语：\n${a.package.lead_options.slice(1).join("\n\n")}\n\n标题候选：\n${a.package.title_options.join("\n")}`:"尚未生成标题导语。";
  for(const [kind,id] of [["editorial","editorialReport"],["compliance","complianceReport"]]){
    const r=reports[kind];
    $("#"+id).textContent=r?`${r.summary}\n\n${r.issues.map(i=>`${i.severity} · ${i.source || "body"} · 第${i.chapter_number}章\n引用：${i.quote}\n${i.reason}\n建议：${i.suggestion}`).join("\n\n")}\n\n${r.unverified_issues.length?"存在未能匹配原文的模型判断，请人工复核。":""}\n\n${r.static_preflight?(r.static_preflight.skipped?"静态预检未执行，需另行检查。":r.static_preflight.ok?"静态预检未发现确定性阻断，仍需语义复核。":"静态预检发现阻断或运行错误，请核查。"):""}\n\n${r.lengths.map(row=>`第${row.chapter_number}章：${row.chars}字符${row.outside_target_band?"，篇幅建议复核":""}`).join("\n")}`:"此项尚未执行，或本轮未启用。";
  }
}
function renderRevision(run){
  const r=core.revision, meta=run.input.automatic_revision;
  $("#revisionCard").classList.toggle("hidden",!r);
  if(!r)return;
  $("#revisionStatus").textContent=meta.status==="ready"?"修订稿已通过整稿检查":`第 ${meta.round || 1} 轮修订 · ${run.input.automatic?.active?"正在推进":"已暂停"}`;
  $("#revisionSummary").textContent=`已修改 ${r.chapters.length} 章。原稿保持原样；统一采用后替换相关章节，并保留恢复版本。`;
  if(r.stale && !run.input.simple_batch_transaction)$("#revisionSummary").textContent="原稿或规划已变化，当前候选不能覆盖新内容。请放弃候选，再基于最新原稿修订。";
  const valid=r.chapters.some(c=>c.number===core.revisionSelected);
  if(!valid)core.revisionSelected=r.chapters[0]?.number || null;
  $("#revisionChapter").innerHTML=r.chapters.map(c=>`<option value="${c.number}" ${c.number===core.revisionSelected?"selected":""}>第 ${c.number} 章</option>`).join("");
  showRevisionChapter();
  const report=r.reports.editorial;
  $("#revisionReview").textContent=report?`${report.summary}\n\n${report.issues.map(i=>`${i.severity} · 第${i.chapter_number}章 · ${i.reason}${i.dismissal?"\n独立复核已判为误报："+i.dismissal.reason:""}`).join("\n\n")}`:"完成修订后会复审全文及前后衔接。";
  $("#revisionQuestions").textContent=meta.author_question || run.input.automatic?.reason || "";
}
function showRevisionChapter(){
  const c=core.revision?.chapters.find(c=>c.number===core.revisionSelected);
  $("#revisionDiff").textContent=c?.diff || "还没有保存完成的章节修改。";
  $("#revisionProse").textContent=c?.content || "";
}
$("#revisionChapter").addEventListener("change",()=>{core.revisionSelected=Number($("#revisionChapter").value);showRevisionChapter();});
$("#revisionAdopt").addEventListener("click",()=>action(async()=>{await request(path("/revision/adopt"),{method:"POST",body:JSON.stringify({candidate_id:core.revision.id,expected_revision:core.run.revision,export:true})});core.revision=null;toast("整稿修订已统一采用并导出，原稿快照保留");}));
$("#revisionDiscard").addEventListener("click",()=>action(async()=>{await request(path("/revision/discard"),{method:"POST",body:JSON.stringify({expected_revision:core.run.revision})});core.revision=null;toast("已放弃修订候选，原稿保留");}));
function renderQuality(run){
  const report=run.input.writing_quality, rejected=partialDraft(run)?.quality_feedback;
  const voice=run.input.narrative_contract || {pov:"first_person",narrator_name:""};
  $("#qualityVoice").textContent=`本故事：${voice.pov==="third_person"?"第三人称":"第一人称"}${voice.narrator_name?" · 叙述者 "+voice.narrator_name:""}。新章节通过检查后才写入正文。`;
  $("#qualitySummary").textContent=rejected?"当前草稿未通过检查，尚未写入正文。":report?(report.passed?"程序检查未发现重复循环或明显篇幅异常；还需要对应版本的语义审查。":"现稿存在质量问题，终稿导出已暂停。"):"可检查现稿中的重复、篇幅和明显视角变化；不消耗模型额度。";
  if(["awaiting_review","review_blocked"].includes(partialDraft(run)?.quality_state))$("#qualitySummary").textContent="完整草稿已保存，审稿引用需要重新核对。系统会重试审查，不会按无效引用重写正文。";
  $("#qualityDetails").textContent=report?`${report.chars} 字符\n${report.chapters.map(c=>`第${c.chapter_number}章：${c.chars} / 目标约${c.target} 字符`).join("\n")}\n\n${report.issues.map(i=>`第${i.chapter_number || "—"}章 · ${i.reason}${i.count?" · "+i.count+"次":""}`).join("\n")}`:"";
  $("#qualityRejected").classList.toggle("hidden",!rejected);
  $("#qualityRejectedText").textContent=rejected?`${(rejected.issues || []).map(i=>i.reason).join("\n")}\n\n${rejected.manual_review_required?"审查证据不足，请人工复核。":""}\n未采用的草稿：\n${rejected.rejected_text || ""}`:"";
  const rows=[];
  for(const [kind,r] of Object.entries(run.input.automatic?.reports || {})){
    r.issues.forEach((i,index)=>{
      if(!["BLOCK","FIX"].includes(i.severity))return;
      rows.push(`<div class="review-issue"><p><strong>${escapeHtml(i.severity)} · 第${i.chapter_number}章</strong> · ${escapeHtml(i.reason)}</p><p class="hint">引用：${escapeHtml(i.quote)}</p>${i.dismissal?`<p class="hint">作者复核：${escapeHtml(i.dismissal.reason)}</p>`:`<button type="button" class="quiet" data-dismiss-kind="${escapeHtml(kind)}" data-dismiss-index="${index}" ${run.input.automatic?.review_stale || core.busy?"disabled":""}>填写误报复核理由</button>`}</div>`);
    });
  }
  $("#qualityReviewIssues").innerHTML=rows.join("");
  document.querySelectorAll("[data-dismiss-kind]").forEach(b=>b.addEventListener("click",()=>{
    const reason=prompt("请写明该项为何属于误报（至少10个字符）。程序检查确认的重复和篇幅异常仍需修订。");
    if(reason===null)return;
    action(()=>request(path("/review-issues/dismiss"),{method:"POST",body:JSON.stringify({kind:b.dataset.dismissKind,index:Number(b.dataset.dismissIndex),reason,expected_revision:core.run.revision})}));
  }));
}
$("#qualityCheck").addEventListener("click",()=>action(async()=>{await request(path("/writing-quality"),{method:"POST",body:"{}"});toast("现稿程序检查已完成，未调用模型");}));
$("#qualityReReview").addEventListener("click",()=>action(()=>startAutomatic(core.run,true)));
$("#coreAdvance").addEventListener("click",()=>action(async()=>{
  await request(path("/advance"),{method:"POST",body:JSON.stringify({feedback:core.run.status==="blocked"?"重试当前步骤":null})});
}));
$("#coreApprove").addEventListener("click",()=>action(async()=>{
    await request(path("/approval"),{method:"POST",body:JSON.stringify({checkpoint:"outline",decision:"approve",auto_continue:$("#autoEnabled").checked,review:$("#autoReview").checked,compliance:$("#autoCompliance").checked,repair:$("#autoRepair").checked})});
}));
$("#coreReviseOutline").addEventListener("click",()=>action(async()=>{
  const feedback=$("#coreOutlineFeedback").value.trim();if(!feedback)throw new Error("请先填写大纲修改意见");
  if(core.run.status==="waiting_approval") {
    await request(path("/approval"),{method:"POST",body:JSON.stringify({checkpoint:"outline",decision:"revise",feedback})});
    await request(path("/advance"),{method:"POST",body:"{}"});
  } else await request(path("/advance"),{method:"POST",body:JSON.stringify({feedback})});
}));
$("#coreRewrite").addEventListener("click",()=>action(async()=>{
  const instruction=(core.run.input.simple_text_pending?.author_instruction || $("#coreInstruction").value).trim();if(!instruction)throw new Error("请填写本章修改要求");
  const response=await request(path(`/chapters/${core.run.input.simple_text_pending?.number || core.selected}/rewrite`),{method:"POST",body:JSON.stringify({instruction,expected_revision:core.run.revision})});
  core.candidate=response.candidate;toast("候选已生成，原文尚未修改");
}));
$("#coreAdopt").addEventListener("click",()=>action(async()=>{
  await request(path(`/candidates/${core.candidate.id}/adopt`),{method:"POST",body:JSON.stringify({expected_revision:core.run.revision})});
  core.candidate=null;toast("已采用本章修改，其它章节保留");
}));
async function previewRestore(id) {
  try {
    core.restore=await request(path(`/versions/${id}`));
    const old=selectedChapter()?.content || "";
    $("#coreRestoreDiff").textContent=`当前版本：\n${old}\n\n恢复目标：\n${core.restore.content}`;
    $("#historyPanel").open=true;$("#coreRestoreCard").classList.remove("hidden");controls();
  }catch(error){toast(error.message);}
}
$("#coreConfirmRestore").addEventListener("click",()=>action(async()=>{
  await request(path(`/versions/${core.restore.id}/restore`),{method:"POST",body:JSON.stringify({expected_revision:core.run.revision})});
  core.restore=null;core.candidate=null;$("#coreRestoreCard").classList.add("hidden");toast("已恢复本章，历史版本仍保留");
}));
function resizeHint(){
  if(!core.run)return;
  const n=Number($("#resizeCount").value), total=Number($("#resizeTarget").value);
  const written=core.chapters.length, used=core.chapters.reduce((sum,ch)=>sum+Array.from(ch.content.replace(/\s/g,"")).length,0);
  $("#resizeHint").textContent=n>written?`已写 ${written} 章、${used} 个字符；剩余 ${n-written} 章，平均目标约 ${Math.max(100,Math.round(total/n*.75),Math.round((total-used)/(n-written)))} 字。`:`已写 ${written} 章。不会删除已写正文，只有未写章节可以减少。`;
}
for(const id of ["resizeCount","resizeTarget","resizeInstruction"])$("#"+id).addEventListener("input",()=>{core.planDirty=true;resizeHint();});
$("#resizePlanForm").addEventListener("submit",event=>{event.preventDefault();action(async()=>{
  const result=await request(path("/chapter-plan"),{method:"PUT",body:JSON.stringify({chapter_count:Number($("#resizeCount").value),target_chars:Number($("#resizeTarget").value),instruction:$("#resizeInstruction").value.trim(),expected_revision:core.run.revision})});
  core.planDirty=false;$("#resizeInstruction").value="";core.candidate=null;
  toast(result.input.plan_adjustment?"新安排已保存，请重新规划后续大纲":"章节与篇幅安排已更新，已写正文保持不变");
});});
$("#discardPartial").addEventListener("click",()=>action(async()=>{await request(path("/discard-partial"),{method:"POST",body:JSON.stringify({expected_revision:core.run.revision})});toast("未完成片段已移至诊断记录，已提交的正文保持不变");}));
$("#openBudget").addEventListener("click",()=>{const panel=$("#budgetCalls").closest("details");panel.open=true;panel.parentElement.open=true;panel.scrollIntoView({behavior:"smooth",block:"center"});$("#budgetCalls").focus();});
$("#setBudget").addEventListener("click",()=>action(async()=>{await request(path("/budget"),{method:"PUT",body:JSON.stringify({max_calls:Number($("#budgetCalls").value),max_tokens:Number($("#budgetTokens").value)})});toast("预算已更新，尚未开始新的生成");}));
$("#coreExport").addEventListener("click",()=>action(async()=>{await request(path("/export"),{method:"POST",body:"{}"});toast("已导出当前版本");}));
$("#coreCancel").addEventListener("click",async()=>{try{await request(path("/cancel"),{method:"POST",body:"{}"});await refresh();}catch(error){toast(error.message);}});
$("#coreRecover").addEventListener("click",()=>action(async()=>{await request(path("/recover"),{method:"POST",body:"{}"});}));
$("#coreRefresh").addEventListener("click",refresh);
async function downloads() {
  const found=core.run.artifacts.simple_markdown && core.run.artifacts.simple_text;
  $("#coreDownloads").classList.toggle("hidden",!found);
  if(!found)return;
  core.urls.forEach(URL.revokeObjectURL);core.urls=[];
  for(const [key,id,suffix] of [["simple_markdown","coreMarkdownDownload","md"],["simple_text","coreTextDownload","txt"]]) {
    const artifact=await request(path(`/artifacts/${key}`));
    const url=URL.createObjectURL(new Blob([artifact.content],{type:"text/plain;charset=utf-8"}));core.urls.push(url);
    $("#"+id).href=url;$("#"+id).download=(core.run.input.simple_plan.title || "故事")+"."+suffix;
  }
  $("#coreExportNotice").textContent=core.run.input.simple_export_stale?"正文已有更新，请重新导出；当前链接仍是上次导出的版本。":"导出与当前正文一致。";
}
function updateWorkflow(run) {
  const count=core.chapters.length, total=run.input.chapter_count;
  const step=run.phase==="submission"?3:run.phase==="draft"?2:run.status==="waiting_approval"?1:0;
  document.querySelectorAll("[data-step]").forEach((el,i)=>{el.classList.toggle("active",i===step);el.classList.toggle("done",i<step);if(i===step)el.setAttribute("aria-current","step");else el.removeAttribute("aria-current");});
  $("#storyProgress").style.width=`${total?Math.round(count/total*100):0}%`;
  let next=run.phase==="submission"?"章节已完成。你可以逐章精修，或导出当前作品。":step===1?"大纲已准备好。读一遍，确认方向后开始写第一章。":step===2?`已完成 ${count} 章。点击“写下一章”继续，也可以先选一章进行修改。`:"点击生成大纲，先把故事方向理清楚。";
  if(run.status==="running" || core.busy)next="AI 正在处理当前请求，完成后会显示结果。你可以取消正在生成的请求。";
  if(run.status==="blocked")next="上一步未能完成。原有正文仍保留，请查看下方提示后重试。";
  if(run.status==="cancelled")next="任务已取消。已保存的文字仍可阅读，你可以新建另一个故事。";
  if(run.input.simple_text_pending && !core.busy && run.status!=="running")next=run.input.simple_text_pending.segments>0?"本章片段已保存，尚未提交。点击继续接续剩余内容，或放弃片段后重新生成。":"当前章节尚未生成正文。已有章节保持不变，预算充足后可以开始生成。";
  if(run.input.plan_adjustment && !core.busy && run.status!=="running")next=run.status==="waiting_approval"?"新大纲只调整了未写章节。确认后从已保存的正文继续。":"新章节数和总字数已保存。点击重新规划后续大纲，已写正文将保持不变。";
  if(budgetExhausted(run))next="模型请求预算已用完，请更新预算后继续。反复点击重试不会增加额度。";
  if(run.input.automatic?.active)next="自动流程正在推进，章节会逐步保存，无需重复点击。你可以随时请求暂停。";
  if(run.status==="waiting_approval" && run.input.automatic?.stage==="confirmation")next="正文及所选检查已完成。先阅读报告，决定修改，或确认当前稿并导出。";
  if(qualityBlocked(run))next="质量检查发现问题。请查看质量报告；现稿需先修改或复核，才能确认并导出终稿。";
  if(qualityBlocked(run) && run.phase==="submission" && $("#autoRepair").checked && !run.input.automatic?.active)next="现稿存在质量问题。点击“一键审稿并自动修订”，系统会连续处理问题章节，原稿保留。";
  if(revisionOpen(run))next=run.input.automatic_revision.status==="ready"?"修订稿已完成并复审。查看整稿修改差异后，可以一次采用并导出。":run.input.automatic?.active?"系统正在工作副本中连续修订，并检查前后章节衔接；原稿保留，无需逐章操作。":"整稿修订已暂停，已完成的候选与原稿均已保留。查看原因后继续，或放弃候选。";
  $("#nextStep").textContent=next;
}
const formFields=["corePremise","coreGenre","coreChapterCount","coreTarget","coreSetting","coreOutline","corePov","coreNarrator"];
try { const draft=JSON.parse(localStorage.getItem("story_atelier_form") || "{}");formFields.forEach(id=>{if(draft[id]!==undefined)$("#"+id).value=draft[id];}); }catch{}
function saveDraft(){try{localStorage.setItem("story_atelier_form",JSON.stringify(Object.fromEntries(formFields.map(id=>[id,$("#"+id).value]))));}catch{}$("#premiseCount").textContent=`${$("#corePremise").value.length} / 6000`;}
formFields.forEach(id=>$("#"+id).addEventListener("input",saveDraft));saveDraft();
$("#useExample").addEventListener("click",()=>{if($("#corePremise").value.trim()){toast("先清空设定，再尝试示例，避免覆盖你的想法。");return;}$("#corePremise").value="复工前夜，婆婆把我的工牌挂进了保姆房。我终于意识到，这个家从来没有为我重返职场做过准备。第二天，我没有走进保姆房，而是推开了公司的门。";$("#coreGenre").value="女性成长";saveDraft();$("#corePremise").focus();});
document.querySelectorAll("[data-revise]").forEach(button=>button.addEventListener("click",()=>{$("#coreInstruction").value=button.dataset.revise;$("#coreInstruction").focus();}));
let proseSize=20;
for(const [id,delta] of [["fontDown",-1],["fontUp",1]])$("#"+id).addEventListener("click",()=>{proseSize=Math.max(14,Math.min(28,proseSize+delta));document.documentElement.style.setProperty("--prose-size",proseSize+"px");});
$("#copyChapter").addEventListener("click",async()=>{try{await navigator.clipboard.writeText(selectedChapter().content);toast("本章正文已复制");}catch{toast("浏览器未允许复制，请选择正文后手动复制。");}});
$("#newStory").addEventListener("click",()=>{if(core.run&&!confirm("新建故事？当前故事已保存，不会删除。可使用当前页面地址再次打开。"))return;localStorage.removeItem("story_forge_core_id");localStorage.removeItem("story_atelier_form");location.href="/";});
request("/api/health").then(health=>{$("#connectionStatus").classList.add("ready");$("#connectionStatus").textContent=health.offline?"离线演示":"服务已连接";$("#coreHealth").textContent=health.offline?"离线模式：可查看、采用候选及恢复版本；生成暂停。":`模型：${health.model}`;if(!health.offline&&!health.api_key_configured){$("#nextStep").textContent="服务已启动。开始生成前，请先在项目 .env 文件配置模型密钥。";}}).catch(()=>{$("#connectionStatus").textContent="连接中断";toast("无法连接写作服务，请双击启动入口后刷新页面。");});
if(core.runId)refresh();
