// Keep account identity and the remote disease registry visible on every view.
let account = null, checkingAccount = false, loginInProgress = false;
const loginDialog = document.createElement('dialog');
loginDialog.style.cssText = 'width:440px;max-width:95vw;border:1px solid #dce3ea;border-radius:8px;padding:24px';
loginDialog.innerHTML = `<form id="loginForm"><h3>登录业务系统</h3><p class="hint">请输入系统账号和密码。登录成功后会重新获取该账号可访问的专病库并同步目录。</p><div class="field"><label for="loginUsername">系统用户名</label><input id="loginUsername" autocomplete="username" required></div><div class="field"><label for="loginPassword">系统密码</label><input id="loginPassword" type="password" autocomplete="current-password" required></div><p id="loginError" role="alert" style="color:#b42318"></p><div class="toolbar"><button id="loginSubmit" class="button primary" type="submit">登录并刷新专病库</button><button class="button" type="button" id="loginCancel">取消</button></div></form>`;
document.body.appendChild(loginDialog);
function authError(error) {
  try { const d = JSON.parse(error.message).detail; return d.message || d; }
  catch (_) { return error.message; }
}
function renderAccount(value) {
  account = value;
  const who = value.username || '未设置用户名（Token 账号）';
  document.getElementById('accountStatus').textContent = value.authenticated ? `已登录：${who}` : `未登录 · ${value.username || '未设置系统用户名'}`;
  document.getElementById('accountLogin').textContent = value.authenticated ? '重新登录 / 切换账号' : '登录系统';
  const sync = value.diseases || {};
  document.getElementById('accountHint').textContent = sync.ok
    ? `已获取当前账号的 ${sync.count} 个专病库，目录同步完成。`
    : `${value.authenticated ? '专病库同步失败' : '自动导入等待登录'}：${sync.message || value.message}`;
  document.getElementById('accountDiseases').textContent = sync.ok ? (sync.names.join('、') || '当前账号暂无可访问的专病库') : '专病库尚未成功获取';
  document.getElementById('runState').textContent = !value.authenticated ? '等待系统登录' : value.running ? '自动处理中' : '已暂停';
}
async function refreshAccount(promptLogin = false) {
  if (checkingAccount || loginInProgress) return;
  checkingAccount = true;
  document.getElementById('refreshDiseases').disabled = true;
  try {
    renderAccount(await api('/api/auth/status'));
    if (promptLogin === true && !account.authenticated) openLogin();
  } catch (e) {
    document.getElementById('accountStatus').textContent = '登录状态检查失败';
    document.getElementById('accountHint').textContent = authError(e);
  } finally {
    checkingAccount = false;
    document.getElementById('refreshDiseases').disabled = false;
  }
}
function openLogin() {
  document.getElementById('loginUsername').value = account?.username || config.auth_username || '';
  document.getElementById('loginPassword').value = '';
  document.getElementById('loginError').textContent = '';
  if (!loginDialog.open) loginDialog.showModal();
  document.getElementById(document.getElementById('loginUsername').value ? 'loginPassword' : 'loginUsername').focus();
}
document.getElementById('loginCancel').onclick = () => loginDialog.close();
document.getElementById('loginForm').onsubmit = async e => {
  e.preventDefault();
  loginInProgress = true;
  document.getElementById('loginSubmit').disabled = true;
  document.getElementById('loginError').textContent = '正在登录并同步专病库…';
  try {
    const value = await api('/api/auth/login', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({username:document.getElementById('loginUsername').value.trim(), password:document.getElementById('loginPassword').value})});
    renderAccount(value);
    document.getElementById('loginPassword').value = '';
    loginDialog.close();
    if (document.getElementById('config').style.display === 'block') await loadConfig();
  } catch (error) {
    const message = authError(error);
    renderAccount({authenticated:false, username:document.getElementById('loginUsername').value, diseases:{ok:false,message}});
    document.getElementById('loginError').textContent = message;
  } finally {
    loginInProgress = false;
    document.getElementById('loginSubmit').disabled = false;
  }
};
// The configuration screen uses the same login and refresh workflow.
testAuth = async () => {
  try { await saveConfig(false); renderAccount(await api('/api/auth/test', {method:'POST'})); }
  catch (e) { await refreshAccount(); openLogin(); document.getElementById('loginError').textContent = authError(e); }
};
const saveAccountConfig = saveConfig;
saveConfig = async (...args) => {
  await saveAccountConfig(...args);
  const password = document.getElementById('cfg_auth_password');
  if (password) password.value = '';
  await refreshAccount();
};
for (const action of ['scan', 'start']) {
  const original = action === 'scan' ? scan : start;
  const guarded = async () => {
    if (!account?.authenticated) { openLogin(); return; }
    try { await original(); } catch (e) { alert(authError(e)); }
  };
  if (action === 'scan') scan = guarded; else start = guarded;
}
refreshAccount(true);
setInterval(() => refreshAccount(), 60000);
