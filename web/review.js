// Read-only import progress, diagnostic messages and recorded field evidence.
const jsonText = value => JSON.stringify(value, null, 2) ?? '';
const activeTaskStatuses = new Set(['discovered','queued','matching','case_snapshot','schema_loading','image_uploading','ocr_running','ai_suggesting','dispute_review','validating','importing','verifying']);
function taskReportGroups(task) {
  try { return JSON.parse(task.report_groups_json || '[]'); } catch (_) { return []; }
}
function reportRunLabel(run, groups) {
  const reports = run.input?.reports || (run.input?.report ? [run.input.report] : []);
  const report = run.input?.report;
  const index = groups.findIndex(group => group.id === report?.id);
  const pages = report?.pages || (reports.length ? reports.flatMap(item => item.pages || []) : run.input?.ocr?.pages?.map(page => page.page) || []);
  const location = pages.length ? `第 ${pages.join('、')} 页` : '';
  const phase = run.phase === 'suggest' ? (run.round_no === 0 ? '字段建议' : `第 ${run.round_no} 轮建议`) : run.phase === 'group_reports' ? '报告分组' : run.phase === 'route_forms' ? '表单路由' : run.phase === 'route_fields' ? '字段召回' : run.phase === 'dispute' ? `第 ${run.round_no} 轮复核` : run.phase;
  const label = report ? `报告 ${index < 0 ? '' : `${index + 1}/${groups.length} · `}${report.title}` : reports.length ? `${reports.length} 份报告：${reports.map(item => item.title).join('、')}` : '';
  return [label, location, phase, run.model, run.status === 'completed' ? '本批调用完成 (completed)' : run.status === 'running' ? '本批调用中 (running)' : run.status].filter(Boolean).join(' / ');
}
function reportProgressText(task) {
  const groups = taskReportGroups(task);
  if (!groups.length) return task.status === 'ai_suggesting' ? '正在识别报告边界，尚未开始逐份提取字段。' : '';
  const groupRuns = new Map();
  for (const run of task.ai_runs || []) {
    const schema = run.input?.schema;
    if (run.phase !== 'suggest' || (!run.input?.report && !run.input?.reports) || (schema && (schema.snapshot_hash !== task.schema_hash || schema.version_number !== task.schema_version))) continue;
    const reports = run.input.reports || (run.input.report ? [run.input.report] : []);
    for (const report of reports) {
      if (!groupRuns.has(report.id)) groupRuns.set(report.id, []);
      groupRuns.get(report.id).push(run);
    }
  }
  const completed = groups.filter(group => (groupRuns.get(group.id) || []).length && groupRuns.get(group.id).every(run => run.status === 'completed')).length;
  const completedBatchReports = groups.filter(group => (groupRuns.get(group.id) || []).some(run => run.status === 'completed')).length;
  const suggestionsFinalized = task.ai_status === 'completed' || ['validating','importing','verifying','succeeded','succeeded_with_issues'].includes(task.stage || task.status);
  const failed = groups.filter(group => (groupRuns.get(group.id) || []).some(run => run.status === 'failed')).length;
  const index = groups.findIndex(group => (groupRuns.get(group.id) || []).some(run => run.status === 'running'));
  const runningRun = (task.ai_runs || []).find(run => ['route_forms','route_fields','suggest','dispute'].includes(run.phase) && run.status === 'running');
  let text = suggestionsFinalized ? `报告建议进度：已完成 ${completed}/${groups.length} 份${failed ? `，失败 ${failed} 份` : ''}。` : `报告建议进度：已完成建议批次涉及 ${completedBatchReports}/${groups.length} 份${failed ? `，失败 ${failed} 份` : ''}。`;
  if (activeTaskStatuses.has(task.status)) {
    const activeReports = runningRun?.input?.reports;
    if (runningRun?.phase === 'dispute') text += `正在进行第 ${runningRun.round_no} 轮智能复核，核对 ${Object.keys(runningRun.input?.fields || {}).length} 个字段。`;
    else if (runningRun?.phase === 'route_forms') text += '正在根据 OCR 识别可能相关的完整表单。';
    else if (runningRun?.phase === 'route_fields') text += '正在完整表单中召回候选字段，随后会加载候选字段的选项进行详细匹配。';
    else if (activeReports?.length > 1) {
      const activePages = [...new Set(activeReports.flatMap(report => report.pages || []))].sort((a,b)=>a-b);
      text += `正在处理合并批次：${activeReports.length} 份报告、第 ${activePages.join('、')} 页。`;
    } else if (index >= 0) {
      const group = groups[index];
      text += `正在处理第 ${index + 1}/${groups.length} 份：${group.title}（第 ${group.pages.join('、')} 页）。`;
    } else if (completed + failed === groups.length) text += '报告建议已处理完，正在进行后续校验、关联或保存。';
    text += '逐份处理报告；匹配完成后按报告和表单分批写入，每批回读通过后再继续。completed 只表示本批 AI 调用完成。';
  } else text += `任务当前状态：${task.status_label || task.status}。`;
  return text;
}
function renderAIProgress(task) {
  const progress = document.getElementById('reportProgress');
  if (progress) progress.textContent = reportProgressText(task);
  const writes = document.getElementById('writeBatchHistory');
  if (writes) writes.innerHTML = (task.write_batches || []).map((batch,index)=>`<p>第 ${index+1} 批 · ${esc(batch.status)} · ${batch.candidate_count} 个候选字段</p>`).join('') || '<p class="hint">尚未提交写入批次。</p>';
  if (typeof renderWriteSummary === 'function') renderWriteSummary(task);
  const history = document.getElementById('aiRunHistory');
  if (history) {
    const opened = new Set(Array.from(history.querySelectorAll('details[open]'), element => element.dataset.runId));
    const groups = taskReportGroups(task);
    history.innerHTML = (task.ai_runs || []).map(run => `<details data-run-id="${run.id}" ${opened.has(String(run.id)) ? 'open' : ''}><summary>${esc(reportRunLabel(run, groups))}</summary><pre style="white-space:pre-wrap">${esc(run.output == null ? run.error_json || '' : jsonText(run.output))}</pre></details>`).join('');
  }
}
const outcomeLabels = {review:'未写入', reject:'拒绝写入', auto:'允许自动写入', consistent:'与已有值一致', duplicate:'重复证据', adjudicated:'沿用人工裁决'};
function reviewItem(issue, task) {
  const {payload} = issue;
  const item = payload.candidate || {};
  const bound = Boolean(payload.candidate_id);
  const label = item.field_label || issue.field_id || issue.issue_code;
  const evidence = bound ? `<p>候选 #${payload.candidate_id} · 目标 ${esc(item.instance_id==='scalar'?'单值字段':item.instance_id)} · ${esc(item.form_code)} / ${esc(item.field_id)}</p>
    <p>已有值　${esc(jsonText(item.current_value) || '空')}<br>建议值　${esc(jsonText(item.proposed_value))} · ${Math.round((item.confidence||0)*100)}%</p>
    <p>来源报告　${esc(item.source_report)} · ${esc(item.report_title)}</p>
    ${item.smart_review?.rounds ? `<details><summary>查看智能复核建议</summary><pre style="white-space:pre-wrap">${esc(jsonText(item.smart_review.rounds))}</pre></details>` : ''}
    ${(item.notices||[]).map(n=>`<p>${esc(n.message)}</p>`).join('')}
    <p>原引文页　${esc(item.source_page ?? '缺失')}</p><pre style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(item.source_text || '无引文')}</pre>` : '';
  return `<details style="overflow-wrap:anywhere"><summary>${esc(label)} · ${esc(payload.message || issue.issue_code)}</summary>
    ${evidence}
    ${issue.resolution ? `<p>${esc(issue.resolved_by)} · ${esc(issue.resolved_at)} · CRF ${esc(issue.resolution.schema_version)} · ${esc(issue.resolution.action)}</p>` : ''}
    <details><summary>审计明细</summary><pre style="white-space:pre-wrap">${esc(jsonText(issue.resolution || payload))}</pre></details></details>`;
}
function reportPanel(task) {
  const m=task.matching_counts;
  if(!m?.candidates)return '';
  return `<div class="drawer-status"><strong>${m.candidates} 条候选 · 涉及 ${m.matched_fields} 个字段</strong>
    <p>本轮未写入 ${m.open_candidates} 条 · 累计回读核验 ${m.verified} 个字段实例</p>
    <p>患者按文件夹归档，数据审核在专病库完成。</p>
    ${!activeTaskStatuses.has(task.status) && task.ocr ? '<button class="button" onclick="retryCurrent(&quot;retry-saved&quot;)">用已有识别结果自动补空</button>' : ''}</div>`;
}

function reviewQueue(task) {
  const open = task.issues.filter(x=>x.status==='open');
  const history = task.issues.filter(x=>x.status!=='open');
  return `<details><summary>导入提示与未写入原因（${open.length}）</summary>
    ${open.map(x=>reviewItem(x,task)).join('')}</details>
    <details><summary>处理记录与历史问题（${history.length}）</summary>${history.map(x=>reviewItem(x,task)).join('')}</details>
    <details><summary>各轮候选与证据（${task.assessments.length}）</summary>${task.assessments.map(x=>`<details><summary>第 ${x.round_no} 轮 · #${x.id} · ${esc(x.candidate.field_label)} · ${esc(outcomeLabels[x.disposition])}</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(jsonText(x.candidate))}</pre></details>`).join('')}</details>`;
}

const originalOpenTask = openTask;
openTask = async function(id) {
  await originalOpenTask(id);
  if (current?.id !== id) return;
  let panel = document.getElementById('reviewPanel');
  if (!panel) {
    panel = document.createElement('section'); panel.id = 'reviewPanel';
    document.getElementById('drawerMeta').after(panel);
  }
  const task = current;
  const fields = task.field_definitions || [];
  panel.innerHTML = `<div class="toolbar" style="margin-bottom:12px">
    <a class="button" style="text-decoration:none;font-size:14px" href="/api/tasks/${id}/log.txt" download>log导出</a>
    <span class="hint" style="margin:0">导出当前任务截至此刻的完整日志（TXT），含患者信息，请妥善保管。</span>
  </div><div id="reportProgress" class="drawer-status" role="status" aria-live="polite"></div><div class="drawer-status">CRF ${esc(task.schema_version || '--')}<br><small style="overflow-wrap:anywhere">${esc(task.schema_hash || '')}</small><p>图片：${esc(task.image_status || '--')} / AI：${esc(task.ai_status || '--')} / 保存：${esc(task.write_status || '--')} / 回读：${esc(task.verify_status || '--')}</p></div>
    <p><a href="/api/tasks/${id}/file" target="_blank" rel="noopener">查看原图 / PDF</a></p>
    <details><summary>图片证据与表单关联（${(task.images||[]).length} 页）</summary>${(task.images||[]).map(x=>`<p>第 ${x.page} 页 · ${esc(x.status)} · ${esc(x.metadata.file_key)}<br>表单：${esc(x.form_codes.join(', ')||'对象已保存，表单关联待确认')}</p>`).join('')}</details>
    <details><summary>写入批次记录</summary><div id="writeBatchHistory"></div></details>
    ${(task.coverage||[]).length ? `<details><summary>主题覆盖记录</summary>${task.coverage.map(c=>`<p>${esc(c.report_id)} · ${esc(c.topic)} · ${esc(({covered:"已提取",missing:"待补查",no_evidence:"未见触发证据"})[c.status])} · 缺项 ${esc(c.missing.join(", ")||"无")}</p>`).join("")}</details>` : ""}
    ${reportPanel(task)}
    ${reviewQueue(task)}
    <h4>字段建议与实际保存值</h4>${(task.fields||[]).map(x=>{
      const p=JSON.parse(x.proposal_json||'{}'); const d=fields.find(f=>f.field_id===x.field_id);
      return `<details><summary>${esc((d?.form_path||[x.form_code,x.field_label]).join(' / '))} · ${esc(x.decision)} ${esc(x.occurrence_id||"")}</summary>${(p.sources||[]).map(s=>`<p>来源 ${esc(s.source_report)} · 第 ${esc(s.source_page)} 页</p><pre>${esc(s.source_text)}</pre>`).join("")}<p>${esc(x.field_id)} · 第 ${esc(x.source_page)} 页 · 置信度 ${Math.round((x.confidence||0)*100)}%</p><pre>${esc(x.source_text)}</pre><p>原值：${esc(jsonText(p.current_value))}</p><p>最终建议：${esc(x.final_value_json)}</p><p>实际回读：${esc(x.actual_value_json??'尚未回读')}</p><p>${esc(p.reason||'')}</p></details>`;
    }).join('')||'<p class="hint">尚无写入记录。</p>'}
    <details><summary>AI 调用记录（按报告）</summary><p class="hint">每次调用只匹配一份报告及其续页；超大表单在本报告内按完整字段分阶段处理。completed 表示本次调用完成，任务是否结束以任务状态和回读核验为准。</p><div id="aiRunHistory"></div></details>`;
  renderAIProgress(task);
};

let refreshingAIProgress = false;
async function refreshAIProgress() {
  if (refreshingAIProgress || document.hidden || !current || !activeTaskStatuses.has(current.status) || !document.getElementById('drawer').classList.contains('open')) return;
  const id = current.id;
  refreshingAIProgress = true;
  try {
    // Check the small task list first: a full detail includes all OCR, schemas
    // and AI inputs and may exceed 10 MB for a long PDF.
    const response = await fetch('/api/tasks?' + new URLSearchParams({patient: current.patient_no, page_size: '50'}));
    if (!response.ok) throw new Error('任务进度读取失败');
    const list = await response.json();
    const summary = list.items.find(task => task.id === id);
    if (!summary || current?.id !== id || summary.updated_at === current.updated_at) return;
    const task = await api('/api/tasks/' + id);
    if (current?.id !== id || !document.getElementById('drawer').classList.contains('open')) return;
    if (!activeTaskStatuses.has(task.status)) {
      await openTask(id);
    } else {
      current = task;
      renderAIProgress(task);
      renderWriteSummary(task);
      document.getElementById('drawerMeta').textContent = `${task.disease_dir} / ${task.patient_no} · ${task.status_label || task.status} · ${task.status_message || ''}`;
    }
  } catch (_) {
    const progress = document.getElementById('reportProgress');
    if (current?.id === id && progress) progress.textContent = reportProgressText(current) + ' 自动刷新暂时失败，将再次尝试。';
  } finally { refreshingAIProgress = false; }
}
setInterval(refreshAIProgress, 30000);

const originalLoadConfig=loadConfig;
function thinkingConfig(c) {
  const mode = c.llm_thinking_mode || (c.llm_enable_thinking ? 'deep' : 'off');
  const toggle = (key, label) => `<label style="width:auto"><input type="checkbox" id="cfg_${key}" ${c[key] !== false ? 'checked' : ''}> ${label}</label>`;
  return `<div class="field"><label for="cfg_llm_thinking_mode">思考策略</label>
    <select id="cfg_llm_thinking_mode" onchange="document.getElementById('smartReviewOptions').hidden=this.value!=='smart'">
    ${[['off','极速 · 全程关闭'],['smart','智能 · 仅复核疑点'],['deep','深度 · 全程开启']].map(([key,label])=>`<option value="${key}" ${mode===key?'selected':''}>${label}</option>`).join('')}</select></div>
    <div id="smartReviewOptions" ${mode==='smart'?'':'hidden'}>
      <p class="hint">首次匹配关闭思考。复核只发送相关字段和原页片段，证据不足或超出预算时保留人工核对提示。</p>
      <div class="field"><label for="cfg_llm_review_effort">复核强度</label><select id="cfg_llm_review_effort">
        <option value="low" ${c.llm_review_effort==='low'?'selected':''}>Low · 轻量</option>
        <option value="high" ${c.llm_review_effort!=='low'?'selected':''}>High · 深入</option></select>
        <span class="hint">仅支持开关的服务使用模型默认强度。</span></div>
      <div class="field"><label for="cfg_llm_review_budget_min">每次匹配的复核预算（分钟）</label><input id="cfg_llm_review_budget_min" type="number" min="0" max="1440" value="${c.llm_review_budget_min ?? 15}"><span class="hint">0 表示只标记疑点。</span></div>
      <div class="field"><label for="cfg_llm_dispute_rounds">每批复核轮数（1–3）</label><input id="cfg_llm_dispute_rounds" type="number" min="1" max="3" value="${c.llm_dispute_rounds || 1}"></div>
      <div class="field"><label>复核范围</label>${toggle('llm_review_conflicts','冲突候选')}${toggle('llm_review_objects','多对象归属')}${toggle('llm_review_coverage','原文漏填检查')}</div>
    </div>`;
}
loadConfig=async function(){
  await originalLoadConfig();
  const form=document.getElementById('configForm');
  form.insertAdjacentHTML('afterbegin',`<div class="toolbar"><button class="button" onclick="testLLM()">保存并测试 LLM 连接</button><span class="hint" style="margin:0">测试仅发送合成文本。</span></div>`);
  document.getElementById('cfg_llm_api_key').insertAdjacentHTML('afterend','<label style="width:auto"><input id="clearLLMKey" type="checkbox">清除密钥</label>');
  document.getElementById('cfg_llm_context_length').parentElement.insertAdjacentHTML('afterend',thinkingConfig(config));
  form.insertAdjacentHTML('beforeend',`<div class="field"><label>LLM 超时（秒）</label><input id="cfg_llm_timeout_sec" type="number" min="5" max="3600" value="${config.llm_timeout_sec}"></div>`);
};
const originalSaveConfig=saveConfig;
saveConfig=async function(showAlert=true){if(document.getElementById('clearLLMKey')?.checked){await api('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({llm_api_key:''})})}await originalSaveConfig(showAlert);const input=document.getElementById('cfg_llm_api_key');if(input){input.value='';input.placeholder=config.llm_api_key_configured?'已配置；留空保持不变':'未配置'}};
async function testLLM(){try{await saveConfig(false);const result=await api('/api/llm/test',{method:'POST'});alert(result.message)}catch(e){alert('LLM 连接失败：'+e.message)}}

for(const [value,label] of [['needs_review','需要复核'],['succeeded_with_issues','已保存有提示'],['ai_suggesting','AI 建议'],['dispute_review','独立争议复核'],['verifying','回读核验']]){const option=document.createElement('option');option.value=value;option.textContent=label;document.getElementById('status').append(option)}
