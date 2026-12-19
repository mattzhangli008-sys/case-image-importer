const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../web/review.js'), 'utf8');

test('pending issue details are collapsed by default',()=>{
  const {context}=setup();
  const html=context.reviewItem({id:1,status:'open',issue_code:'example',payload:{}},{images:[]});
  assert.match(html,/^<details[^>]*><summary>example/);
  assert.doesNotMatch(html,/<details[^>]*\bopen\b/);
});

test('task details link to the current task log even while processing',async()=>{
  const {task}=taskData();
  task.issues=[]; task.assessments=[];
  const {context,element}=setup(task);
  await context.openTask(task.id);
  assert.match(element('reviewPanel').innerHTML,/href="\/api\/tasks\/16\/log\.txt" download>log导出</);
  assert.match(element('reviewPanel').innerHTML,/患者信息/);
});

function setup(task = null) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {textContent:'', innerHTML:'', append(){}, querySelectorAll:()=>[], classList:{contains:()=>true}});
    return elements.get(id);
  };
  const calls = [];
  const context = vm.createContext({
    current:task, config:{}, esc:value=>String(value??""), document:{hidden:false, getElementById:element, createElement:()=>({}), querySelector:()=>null},
    openTask:async id=>{calls.push(['open',id])}, loadConfig:async()=>{}, saveConfig:async()=>{}, renderWriteSummary:()=>{}, load:async()=>{},
    setInterval:()=>{}, fetch:async()=>{throw Error('Unexpected fetch')}, api:async()=>{throw Error('Unexpected API')}, URLSearchParams,
  });
  vm.runInContext(source, context);
  return {context, element, calls};
}
function taskData() {
  const groups = [1,2,3].map(page=>({id:`pages-${page}`, title:`Report ${page}`, pages:[page]}));
  const task = {id:16,patient_no:'test100',status:'ai_suggesting',schema_hash:'hash',schema_version:'1',report_groups_json:JSON.stringify(groups),updated_at:'before'};
  const run = (id,page,status,hash='hash') => ({id,phase:'suggest',round_no:0,status,model:'model',input:{report:groups[page-1],schema:{snapshot_hash:hash,version_number:'1'}}});
  task.ai_runs = [run(1,1,'completed'),run(2,2,'completed'),run(3,3,'running')];
  return {task,groups,run};
}

test('same round zero on different reports has distinct report and page labels',()=>{
  const {context}=setup();
  const {task,groups}=taskData();
  assert.match(context.reportRunLabel(task.ai_runs[0],groups),/报告 1\/3 · Report 1 \/ 第 1 页 \/ 字段建议/);
  assert.match(context.reportRunLabel(task.ai_runs[1],groups),/报告 2\/3 · Report 2 \/ 第 2 页 \/ 字段建议/);
  assert.match(context.reportRunLabel(task.ai_runs[0],groups),/本批调用完成/);
});

test('form routing and large-form field recall progress are visible',()=>{
  const {context}=setup();
  const {task,groups}=taskData();
  task.ai_runs=[
    {id:30,phase:'route_forms',round_no:0,status:'running',model:'model',input:{reports:[{id:groups[0].id,title:groups[0].title,pages:groups[0].pages}]}},
  ];
  assert.match(context.reportRunLabel(task.ai_runs[0],groups),/表单路由/);
  assert.match(context.reportProgressText(task),/正在根据 OCR 识别可能相关的完整表单/);
  task.ai_runs[0]={id:31,phase:'route_fields',round_no:0,status:'running',model:'model',input:{report:groups[0]}};
  assert.match(context.reportRunLabel(task.ai_runs[0],groups),/字段召回/);
  assert.match(context.reportProgressText(task),/候选字段/);
});

test('progress counts distinct reports in current schema and shows active report',()=>{
  const {context}=setup();
  const {task,run}=taskData();
  task.ai_runs.unshift(run(0,3,'completed','old-schema'),run(-1,1,'completed'));
  const text=context.reportProgressText(task);
  assert.match(text,/已完成建议批次涉及 2\/3 份/);
  assert.match(text,/正在处理第 3\/3 份：Report 3（第 3 页）/);
  assert.match(text,/completed 只表示本批 AI 调用完成/);
});

test('failed report is separate from completed and terminal task is not shown as processing',()=>{
  const {context}=setup();
  const {task}=taskData();
  task.ai_runs[1].status='failed';
  task.ai_status='completed';
  task.status='needs_review';task.status_label='需要复核';
  const text=context.reportProgressText(task);
  assert.match(text,/已完成 1\/3 份，失败 1 份/);
  assert.match(text,/任务当前状态：需要复核/);
  assert.doesNotMatch(text,/正在处理/);
});

test('all reports completed is distinct from final case persistence',()=>{
  const {context}=setup();
  const {task}=taskData();task.ai_runs[2].status='completed';
  task.ai_status='completed';
  assert.match(context.reportProgressText(task),/已完成 3\/3 份。报告建议已处理完，正在进行后续校验/);
});

test('one completed merged call advances all reports and shows batch pages',()=>{
  const {context}=setup();
  const {task,groups}=taskData();
  const inputReports=groups.map(group=>({id:group.id,title:group.title,pages:group.pages}));
  task.ai_runs=[{id:20,phase:'suggest',round_no:0,status:'running',model:'model',input:{reports:inputReports,ocr:{pages:[1,2,3].map(page=>({page}))}}}];
  assert.match(context.reportProgressText(task),/已完成建议批次涉及 0\/3 份/);
  assert.match(context.reportProgressText(task),/正在处理合并批次：3 份报告、第 1、2、3 页/);
  task.ai_runs[0].status='completed';
  task.ai_status='completed';
  assert.match(context.reportProgressText(task),/已完成 3\/3 份/);
});

test('unchanged task only requests small summary, not huge detail',async()=>{
  const {task}=taskData();const {context}=setup(task);
  let details=0;
  context.fetch=async()=>({ok:true,json:async()=>({items:[task]})});
  context.api=async()=>{details++;return task};
  await context.refreshAIProgress();
  assert.equal(details,0);
});

test('changed task refreshes live progress without replacing manual controls',async()=>{
  const {task}=taskData();const {context,element}=setup(task);
  const updated={...task,updated_at:'after'};
  context.fetch=async()=>({ok:true,json:async()=>({items:[updated]})});
  context.api=async()=>updated;
  await context.refreshAIProgress();
  assert.match(element('reportProgress').textContent,/已完成建议批次涉及 2\/3/);
  assert.equal(context.current.updated_at,'after');
});

test('response for previous patient cannot overwrite newly opened task',async()=>{
  const {task}=taskData();const {context,element}=setup(task);
  context.fetch=async()=>({ok:true,json:async()=>({items:[{...task,updated_at:'after'}]})});
  context.api=async()=>{context.current={id:99,status:'ai_suggesting'};return task};
  await context.refreshAIProgress();
  assert.equal(context.current.id,99);
  assert.equal(element('reportProgress').textContent,'');
});

test('closed drawer does not fetch progress',async()=>{
  const {task}=taskData();const {context,element}=setup(task);
  element('drawer').classList.contains=()=>false;
  await context.refreshAIProgress();
  // The default fetch throws; a failed request would change this text.
  assert.equal(element('reportProgress').textContent,'');
});

test('completion refreshes the full drawer to show final saved fields',async()=>{
  const {task}=taskData();const {context}=setup(task);
  const updated={...task,status:'succeeded',updated_at:'after'};
  context.fetch=async()=>({ok:true,json:async()=>({items:[updated]})});
  context.api=async()=>updated;
  const opened=[];context.openTask=async id=>opened.push(id);
  await context.refreshAIProgress();
  assert.deepEqual(opened,[16]);
});

test('review separates matched fields, candidates and verified writes',()=>{
  const {context}=setup();
  const html=context.reportPanel({
    matching_counts:{round:2,candidates:21,matched_fields:8,verified:2,open_candidates:17},
    assessments:[],status:'succeeded_with_issues'
  });
  assert.match(html,/21 条候选 · 涉及 8 个字段/);
  assert.match(html,/未写入 17 条 · 累计回读核验 2 个字段实例/);
  assert.doesNotMatch(source,/按报告预览补录|确认此候选|人工确认|reviewOperator|actIssue|editIssue/);
  assert.match(source,/用已有识别结果自动补空/);
});

test('smart controls preserve a zero budget and show active review progress', () => {
  const {context}=setup();
  const form=context.thinkingConfig({llm_thinking_mode:'smart',llm_review_budget_min:0,llm_review_objects:false});
  assert.match(form,/value="smart" selected/);
  assert.match(form,/cfg_llm_review_budget_min"[^>]*value="0"/);
  assert.doesNotMatch(form,/id="cfg_llm_review_objects" checked/);
  assert.match(context.thinkingConfig({llm_thinking_mode:'deep'}),/id="smartReviewOptions" hidden/);
  const {task}=taskData();
  task.status='dispute_review';
  task.ai_runs=[{phase:'dispute',round_no:1,status:'running',input:{fields:{x:{},y:{}}}}];
  assert.match(context.reportProgressText(task),/智能复核，核对 2 个字段/);
});
