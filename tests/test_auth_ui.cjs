const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../web/auth.js'), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));
function setup(status) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {value:'',style:{},focus(){}});
    return elements.get(id);
  };
  const dialog = {style:{},open:false,showModal(){this.open=true},close(){this.open=false}};
  const requests = [];
  const state = {status, login:status, scans:0};
  const context = vm.createContext({
    document:{createElement:()=>dialog,body:{appendChild(){}},getElementById:element},
    config:{}, saveConfig:async()=>{}, loadConfig:async()=>{},
    scan:async()=>{state.scans++}, start:async()=>{}, alert:()=>{}, setInterval:()=>{},
    api:async(url,options)=>{
      requests.push({url, options});
      if (url === '/api/auth/login') {
        if (state.login instanceof Error) throw state.login;
        return state.login;
      }
      return state.status;
    },
  });
  vm.runInContext(source, context);
  return {elements,element,dialog,context,state,requests};
}
const loggedIn = names => ({authenticated:true, username:'user-b', running:true, diseases:{ok:true,count:names.length,names}});
test('missing login opens password dialog and scan waits for login', async()=>{
  const ui=setup({authenticated:false,username:'user-a',diseases:{ok:false,message:'请登录'}});
  await tick();
  assert.equal(ui.dialog.open,true);
  assert.equal(ui.element('loginUsername').value,'user-a');
  await ui.context.scan();
  assert.equal(ui.state.scans,0);
  assert.match(ui.element('runState').textContent,/等待系统登录/);
});
test('relogin submits password and replaces visible libraries with fresh response', async()=>{
  const ui=setup(loggedIn(['Old']));
  await tick();
  ui.context.openLogin();
  ui.element('loginUsername').value='user-b';
  ui.element('loginPassword').value='secret';
  ui.state.login=loggedIn(['New','Added']);
  await ui.element('loginForm').onsubmit({preventDefault(){}});
  assert.equal(ui.element('accountDiseases').textContent,'New、Added');
  assert.equal(ui.element('loginPassword').value,'');
  assert.equal(ui.dialog.open,false);
  assert.deepEqual(JSON.parse(ui.requests.at(-1).options.body),{username:'user-b',password:'secret'});
});
test('failed login leaves a visible error and removes stale disease names', async()=>{
  const ui=setup(loggedIn(['Old']));
  await tick();
  ui.context.openLogin();
  ui.element('loginUsername').value='user-b';
  ui.state.login=new Error(JSON.stringify({detail:{message:'密码错误'}}));
  await ui.element('loginForm').onsubmit({preventDefault(){}});
  assert.equal(ui.dialog.open,true);
  assert.equal(ui.element('loginError').textContent,'密码错误');
  assert.equal(ui.element('accountDiseases').textContent,'专病库尚未成功获取');
});
test('manual refresh clears removed libraries including empty registry', async()=>{
  const ui=setup(loggedIn(['Old']));
  await tick();
  ui.state.status=loggedIn([]);
  await ui.context.refreshAccount();
  assert.equal(ui.element('accountDiseases').textContent,'当前账号暂无可访问的专病库');
  assert.match(ui.element('accountHint').textContent,/0 个专病库/);
});
