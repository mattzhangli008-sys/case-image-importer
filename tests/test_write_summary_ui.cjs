const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const html = fs.readFileSync(path.join(__dirname, '../web/index.html'), 'utf8');
const match = html.match(/function writeSummaryText\(task\)\{[\s\S]*?\n\}/);
assert.ok(match, 'write summary helper should be present');
const writeSummaryText = vm.runInNewContext(`${match[0]}; writeSummaryText`, {});

test('unverified batch writes warn that other fields may not have saved', () => {
  const message = writeSummaryText({write_status:'writing', verify_status:'failed'});
  assert.match(message, /不能保证其他字段已保存/);
  assert.match(message, /核对病例实际值/);
});

test('verified writes report the persisted field count', () => {
  assert.equal(writeSummaryText({write_status:'verified', verify_status:'verified', imported_field_count:4}),
    '已保存并回读核验 4 个字段。未通过校验的字段不会提交；其余已提交字段均已核验。');
});

test('partial writes show only the verified count and explain resumable retries', () => {
  const message = writeSummaryText({write_status:'partial', verify_status:'partial', imported_field_count:12});
  assert.match(message, /已保存并回读核验 12 个字段/);
  assert.match(message, /其余批次尚未全部完成/);
  assert.match(message, /先核验未确认批次/);
});

test('blocked writes expose the field and reason and ignore closed issues', () => {
  const message = writeSummaryText({issues:[
    {status:'open',field_id:'sex',issue_code:'enum_unmapped',payload:{write_blocked:true,message:'候选值无法匹配字段的允许选项，该字段未提交'}},
    {status:'superseded',field_id:'age',payload:{write_blocked:true,message:'旧问题'}},
  ]});
  assert.match(message, /写入校验拦截/);
  assert.match(message, /sex：候选值无法匹配字段的允许选项/);
  assert.match(message, /校验未通过的字段已跳过/);
  assert.match(message, /尚未完成其他字段的写入核验/);
  assert.doesNotMatch(message, /会继续写入/);
  assert.doesNotMatch(message, /旧问题/);
});

test('blocked field issues do not hide a stopped retry failure', () => {
  const message = writeSummaryText({status:'needs_review',error_code:'mapping_ambiguous',error_message:'没有可写入的已匹配字段，请先重试匹配',issues:[
    {status:'open',field_id:'sex',issue_code:'enum_unmapped',payload:{write_blocked:true,message:'选项无效'}},
  ]});
  assert.match(message, /原因：没有可写入的已匹配字段/);
  assert.match(message, /sex：选项无效/);
  assert.doesNotMatch(message, /会继续写入/);
});

test('successful fields and blocked fields are both visible', () => {
  const message = writeSummaryText({verify_status:'verified',imported_field_count:2,issues:[
    {status:'open',field_id:'flags',issue_code:'field_dependency_invalid',payload:{message:'依赖条件不满足，该字段未提交'}},
  ]});
  assert.match(message, /已保存并回读核验 2 个字段/);
  assert.match(message, /flags：依赖条件不满足/);
});

test('pre-write errors and readback failures show their actual reason', () => {
  assert.match(writeSummaryText({status:'needs_review',error_message:'未能读取病例提交状态，已停止字段写入'}), /原因：未能读取病例提交状态/);
  const message = writeSummaryText({write_status:'accepted',verify_status:'failed',error_message:'回读不一致字段: age'});
  assert.match(message, /回读不一致字段: age/);
  assert.doesNotMatch(message, /写入校验拦截/);
});
