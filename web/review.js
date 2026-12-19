// Phase D workbench. Values are always submitted to the controlled resolve API.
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
  const runningRun = (task.ai_runs || []).find(run => ['route_forms','route_fields','suggest'].includes(run.phase) && run.status === 'running');
  let text = suggestionsFinalized ? `报告建议进度：已完成 ${completed}/${groups.length} 份${failed ? `，失败 ${failed} 份` : ''}。` : `报告建议进度：已完成建议批次涉及 ${completedBatchReports}/${groups.length} 份${failed ? `，失败 ${failed} 份` : ''}。`;
  if (activeTaskStatuses.has(task.status)) {
    const activeReports = runningRun?.input?.reports;
    if (runningRun?.phase === 'route_forms') text += '正在根据 OCR 识别可能相关的完整表单。';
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
const outcomeLabels = {review:'待复核', reject:'拒绝写入', auto:'允许自动写入', consistent:'与已有值一致', duplicate:'重复证据', adjudicated:'沿用人工裁决'};
function reviewItem(issue, task) {
  const {id, payload, status} = issue;
  const item = payload.candidate || {};
  const bound = Boolean(payload.candidate_id);
  const pages = bound ? item.report_pages : task.images.map(image=>image.page);
  const label = item.field_label || issue.field_id || issue.issue_code;
  const evidence = bound ? `<p>候选 #${payload.candidate_id} · 目标 ${esc(item.instance_id==='scalar'?'单值字段':item.instance_id)} · ${esc(item.form_code)} / ${esc(item.field_id)}</p>
    <p>已有值　${esc(jsonText(item.current_value) || '空')}<br>建议值　${esc(jsonText(item.proposed_value))} · ${Math.round((item.confidence||0)*100)}%</p>
    <p>来源报告　${esc(item.source_report)} · ${esc(item.report_title)}</p>
    <p>原引文页　${esc(item.source_page ?? '缺失')}</p><pre style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(item.source_text || '无引文')}</pre>` : '';
  const controls = status==='open' ? `
    <label>证据页 <select id="page_${id}">${pages.map(n=>`<option value="${n}" ${n===issue.source_page?'selected':''}>第 ${n} 页</option>`).join('')}</select></label>
    <div class="toolbar">
      ${bound && item.disposition!=='reject' ? `<button class="button primary" onclick="actIssue(${id},'confirm')">确认此候选并回读</button>` : ''}
      <button class="button" onclick="editIssue(${id})">更正</button>
      ${bound ? `<button class="button" onclick="actIssue(${id},'leave_blank')">留空并保留已有值</button>` : ''}
      ${!bound && payload.resolved_by_rule ? `<button class="button" onclick="actIssue(${id},'acknowledge')">确认提示</button>` : ''}
      ${!bound && ['attachment_failed','mapping_ambiguous'].includes(issue.issue_code)?`<button class="button" onclick="linkIssue(${id})">选择子表单关联图片</button>`:''}
    </div><div id="edit_${id}"></div>` : '';
  return `<details style="overflow-wrap:anywhere"><summary>${esc(label)} · ${esc(payload.message || issue.issue_code)}</summary>
    ${evidence}${controls}
    ${issue.resolution ? `<p>${esc(issue.resolved_by)} · ${esc(issue.resolved_at)} · CRF ${esc(issue.resolution.schema_version)} · ${esc(issue.resolution.action)}</p>` : ''}
    <details><summary>审计明细</summary><pre style="white-space:pre-wrap">${esc(jsonText(issue.resolution || payload))}</pre></details></details>`;
}
function reviewQueue(task) {
  const open = task.issues.filter(x=>x.status==='open');
  const history = task.issues.filter(x=>x.status!=='open');
  return `<h4>待处理问题（${open.length}）</h4>${open.length ? `<label>操作者 <input id="reviewOperator" value="${esc((typeof account!=='undefined' && account?.username) || config.auth_username || '')}" placeholder="填写姓名或工号"></label>` : ''}
    ${open.map(x=>reviewItem(x,task)).join('')}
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
    // Keep any manual correction controls intact while updating progress.
    if (!activeTaskStatuses.has(task.status) && !document.querySelector('#reviewPanel .review-pick')) {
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

async function reevaluateCurrent(){try{await api(`/api/tasks/${current.id}/re-evaluate`,{method:'POST'});await openTask(current.id);await load()}catch(e){alert(e.message)}}
async function recheckCurrent(){try{await api(`/api/tasks/${current.id}/recheck`,{method:'POST'});await openTask(current.id);await load()}catch(e){alert(e.message)}}
async function actIssue(id,action,extra={}) {
  const issue = current.issues.find(x=>x.id===id);
  const operator_id = document.getElementById('reviewOperator').value.trim();
  if (!operator_id) return alert('请填写操作者');
  const source_page = Number(document.getElementById('page_'+id).value) || null;
  const item = issue.payload.candidate;
  const body = {action, operator_id, expected_value:item?.current_value, candidate_id:issue.payload.candidate_id, instance_id:item?.instance_id, source_page, ...extra};
  try {
    await api(`/api/tasks/${current.id}/issues/${id}/resolve`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    await openTask(current.id);
    document.getElementById('reviewOperator')?.setAttribute('value',operator_id);
    await load();
  } catch(e) { alert('处理未完成：'+e.message); }
}
function linkIssue(id){const target=document.getElementById('edit_'+id);const forms=[...new Set(current.field_definitions.map(x=>x.form_code))];target.innerHTML=`<label>子表单 <select id="link_${id}">${forms.map(code=>`<option value="${esc(code)}">${esc(code)}</option>`).join('')}</select></label><button class="button" onclick="actIssue(${id},'link_image',{form_code:document.getElementById('link_${id}').value})">保存图片关联</button>`}
function editIssue(id){const issue=current.issues.find(x=>x.id===id);const fields=current.field_definitions||[];document.getElementById('edit_'+id).innerHTML=`<select id="field_${id}" ${issue.payload.candidate_id && fields.some(x=>x.field_id===issue.field_id)?"disabled":""} onchange="editControls(${id})" style="max-width:100%">${fields.map((x,i)=>`<option value="${i}" ${x.field_id===issue.field_id?'selected':''}>${esc(x.form_path.join(' / '))} (${esc(x.field_id)})</option>`).join('')}</select><div id="controls_${id}"></div>`;editControls(id)}
function editControls(id){const fields=current.field_definitions;const chosen=fields[Number(document.getElementById('field_'+id).value)];if(!chosen)return;const issue=current.issues.find(x=>x.id===id);const group=!issue.payload.candidate_id && chosen.repeat_group?fields.filter(x=>x.repeat_group===chosen.repeat_group):[chosen];document.getElementById('controls_'+id).innerHTML=`${chosen.repeat_group?'<p class="hint">按目标实例保存，提交前请核对编号和证据页。勾选本次有证据的字段。</p>':''}`+group.map(x=>{
 const index=fields.indexOf(x),key=`value_${id}_${index}`;const proposal=issue.payload.candidate;let value=proposal?.field_id===x.field_id?(proposal.final_value??proposal.proposed_value):null;if(value&&typeof value==='object'&&!Array.isArray(value))value=value.value;
 const multi=['checkbox','multiselect','multi_select','select-multiple','select_multiple','multiple_select'].includes(x.show_type);
 let control;
 if(x.options?.length){const picked=multi?String(value??'').split(','):[String(value??'')];control=`<select id="${key}" ${multi?'multiple':''}>${!multi?'<option value="">请选择</option>':''}${x.options.map(o=>`<option value="${esc(o.key)}" ${picked.includes(o.key)?'selected':''}>${esc(o.label)}</option>`).join('')}</select>`}
 else if(x.data_type==='boolean')control=`<select id="${key}"><option value="true" ${value===true?'selected':''}>true</option><option value="false" ${value===false?'selected':''}>false</option></select>`;
 else {const type=x.data_type==='number'?'number':x.data_type==='date'?'date':x.data_type==='date-time'?'datetime-local':'text';control=`<input id="${key}" type="${type}" ${type==='number'?'step="any"':''} ${type==='datetime-local'?'step="1"':''} value="${esc(type==='datetime-local'?String(value??'').replace(' ','T'):String(value??''))}">`}
 return `<div class="field"><label><input class="review-pick" type="checkbox" data-index="${index}" ${x===chosen?'checked':''}> ${esc(x.label)} ${x.required==='Y'?'（必填）':''}</label>${control}</div>`;
 }).join('')+`<button class="button primary" onclick="saveIssue(${id})">校验、保存并回读</button>`}
async function saveIssue(id){const rows=[];for(const pick of document.querySelectorAll(`#controls_${id} .review-pick:checked`)){const index=Number(pick.dataset.index),d=current.field_definitions[index],el=document.getElementById(`value_${id}_${index}`);let value=el.multiple?Array.from(el.selectedOptions).map(x=>x.value):el.value;if(d.data_type==='number'){if(value===''){alert('数值不能为空');return}value=Number(value)}if(d.data_type==='boolean')value=value==='true';if(d.data_type==='date-time'){value=value.replace('T',' ');if(value.length===16){alert('日期时间需要完整到秒的证据');return}}rows.push({form_code:d.form_code,field_id:d.field_id,value})}await actIssue(id,'save',{fields:rows})}

const originalLoadConfig=loadConfig;
loadConfig=async function(){await originalLoadConfig();document.getElementById('configForm').insertAdjacentHTML('afterbegin',`<div class="toolbar"><button class="button" onclick="testLLM()">保存并测试 LLM 连接</button><span class="hint" style="margin:0">测试仅发送合成文本。</span></div>`);document.getElementById('cfg_llm_api_key').insertAdjacentHTML('afterend','<label style="width:auto"><input id="clearLLMKey" type="checkbox">清除密钥</label>');document.getElementById('cfg_llm_context_length').parentElement.insertAdjacentHTML('afterend',`<div class="field"><label>启用 LLM 思考模式</label><input id="cfg_llm_enable_thinking" type="checkbox" ${config.llm_enable_thinking?'checked':''}><span class="hint">默认关闭可减少长推理等待；部分模型关闭思考后识别质量可能降低。</span></div>`);document.getElementById('configForm').insertAdjacentHTML('beforeend',`<div class="field"><label>独立复核轮数（1–3）</label><input id="cfg_llm_dispute_rounds" type="number" min="1" max="3" value="${config.llm_dispute_rounds}"></div><div class="field"><label>LLM 超时（秒）</label><input id="cfg_llm_timeout_sec" type="number" min="5" max="3600" value="${config.llm_timeout_sec}"></div>`)};
const originalSaveConfig=saveConfig;
saveConfig=async function(showAlert=true){if(document.getElementById('clearLLMKey')?.checked){await api('/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({llm_api_key:''})})}await originalSaveConfig(showAlert);const input=document.getElementById('cfg_llm_api_key');if(input){input.value='';input.placeholder=config.llm_api_key_configured?'已配置；留空保持不变':'未配置'}};
async function testLLM(){try{await saveConfig(false);const result=await api('/api/llm/test',{method:'POST'});alert(result.message)}catch(e){alert('LLM 连接失败：'+e.message)}}

for(const [value,label] of [['needs_review','需要复核'],['succeeded_with_issues','已保存有提示'],['ai_suggesting','AI 建议'],['dispute_review','独立争议复核'],['verifying','回读核验']]){const option=document.createElement('option');option.value=value;option.textContent=label;document.getElementById('status').append(option)}
