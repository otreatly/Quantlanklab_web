'use strict';
const $ = (id) => document.getElementById(id);
let desktop, publication, direct, directInit, liveView, opening, syncKey='', historyKey='';
const state={user:'',connected:false,projectId:'',page:'experiment',generation:0,selectedRun:''};
const pending=new Set();
const snapshot=()=>direct?.ready ? direct.snapshot() : {};
const online=()=>state.connected && direct?.ready;
const browserRequirement='请在接板电脑用桌面版 Edge 或 Chrome 打开受信任的工作台网址。';
const busy=(action)=>pending.has(action);
const selectedRun=()=>direct?.entries.find(e=>e.id===state.selectedRun)?.run;
const text = (id, value) => {
  if ($(id).textContent !== value) $(id).textContent = value;
};
function localValue(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
function remember(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    /* Browser storage is optional. */
  }
}
function notify(message, failed = false) {
  notice('feedback', message, failed);
}
function openDialog(id) {
  if (!$(id).open) $(id).showModal();
}
function message(title, body) {
  text('message-title', title);
  text('message-body', body);
  openDialog('message');
}
let guideBook, guidePage, guideTopic, guideTimer, guideRequest = 0;
const guideHistory = [];
function drawGuide(pageId, section = '', position = 0) {
  const page = guideBook.pages[pageId], body = $('guide-page');
  if (!page) return;
  guidePage = pageId;
  const topic = guideBook.topics.find((t) => t.id === pageId);
  if (topic) guideTopic = topic.id;
  const tabs = guideBook.topics.map((t) => {
    const button = element('button', t.title);
    button.type = 'button';
    if (t.id === guideTopic) button.setAttribute('aria-current', 'page');
    button.onclick = () => { guideHistory.length = 0; drawGuide(t.id); buttonForTopic(t.id)?.focus(); };
    button.dataset.topic = t.id;
    return button;
  });
  $('guide-tabs').replaceChildren(...tabs);
  $('guide-back').hidden = !guideHistory.length;
  $('guide-copy').hidden = typeof page.example !== 'string';
  text('guide-copy', '复制完整代码');
  text('guide-title', topic ? (document.querySelector('[data-local="help"]') || $('access-guide')).textContent : page.name);
  const nodes = document.createDocumentFragment();
  let anchor;
  if (page.error) nodes.append(document.createTextNode(page.error));
  else if (typeof page.example === 'string') nodes.append(element('pre', page.example));
  else for (const part of page.spans) {
    if (part.anchor !== undefined) {
      const marker = element('span');
      if (section && part.anchor === section) anchor = marker;
      nodes.append(marker);
    } else {
      const node = element(part.target ? 'a' : 'span', part.text);
      for (const style of part.styles || []) node.classList.add(style);
      if (part.target) {
        node.href = '#guide-' + part.target;
        node.onclick = (event) => {
          event.preventDefault();
          guideHistory.push({page:guidePage, position:body.scrollTop, topic:guideTopic});
          drawGuide(part.target, part.section);
          body.focus({preventScroll:true});
        };
      }
      nodes.append(node);
    }
  }
  body.replaceChildren(nodes);
  if (anchor) anchor.scrollIntoView({block:'start'});
  else body.scrollTop = position;
}
function buttonForTopic(id) { return Array.from($('guide-tabs').children).find((b) => b.dataset.topic === id); }
async function refreshGuide(request, entry) {
  const current = () => request === guideRequest && $('help').open && state.user;
  try {
    const response = await fetch('/api/help', {
      credentials:'same-origin', cache:'no-store', signal:AbortSignal.timeout(8000),
      headers: guideBook ? {'If-None-Match':'"' + guideBook.revision + '"'} : {}
    });
    if (response.status !== 304 && !response.ok) throw new Error((await response.json()).error);
    const book = response.status === 304 ? null : await response.json();
    if (!current()) return;
    if (book) guideBook = book;
    notice('guide-status', '');
    if (entry || book) {
      const id = entry === 'algorithm' ? guideBook.algorithm : entry ? null : guidePage;
      drawGuide(guideBook.pages[id] ? id : guideBook.topics[0].id, '', entry ? 0 : $('guide-page').scrollTop);
    }
  } catch (err) {
    if (current()) notice('guide-status', err.message || '暂时无法读取使用说明。', true);
    if (entry && !guidePage && current()) {
      guideTimer = setTimeout(() => refreshGuide(request, entry), 3000);
      return;
    }
  }
  if (current()) guideTimer = setTimeout(() => refreshGuide(request), 3000);
}
function openGuide(entry = 'first') {
  clearTimeout(guideTimer);
  guideHistory.length = 0;
  openDialog('help');
  if (!guideBook) notice('guide-status', '正在读取使用说明…');
  refreshGuide(++guideRequest, entry);
}
$('help').onclose = () => { guideRequest++; clearTimeout(guideTimer); };
$('guide-back').onclick = () => {
  const previous = guideHistory.pop();
  if (previous) { guideTopic = previous.topic; drawGuide(previous.page, '', previous.position); }
};
$('guide-copy').onclick = async () => {
  try {
    await navigator.clipboard.writeText(guideBook.pages[guidePage].example);
    text('guide-copy', '已复制完整代码');
  } catch { notice('guide-status', '请选中示例正文后复制。', true); }
};
function element(tag, message, className) {
  const node = document.createElement(tag);
  if (message !== undefined) node.textContent = message;
  if (className) node.className = className;
  return node;
}

function notice(id, message, failed = false) {
  const node = $(id);
  node.hidden = !message;
  node.textContent = message || '';
  node.classList.toggle('error', failed);
}

function options(select, items, placeholder, desired) {
  const valid = items.filter((x) => typeof x.id === 'string' && x.id.length);
  const key = JSON.stringify([valid.map(({ id, label }) => [id, label]), placeholder]);
  if (select.dataset.options !== key) {
    const nodes = valid.map(({ id, label }) => new Option(label, id));
    select.replaceChildren(...(nodes.length ? nodes : [new Option(placeholder, '')]));
    select.dataset.options = key;
  }
  if (valid.some((item) => item.id === desired)) select.value = desired;
  return select.value;
}

function localTime(value) {
  if (!value) return '';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false });
}

async function api(path, body, timeout=6000) {
  const opts = {
    headers: { 'X-Workbench': '1' },
    cache: 'no-store',
    credentials: 'same-origin',
    signal: AbortSignal.timeout(timeout)
  };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const response = await fetch(path, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const err = new Error(data.error || data.detail || '请求未完成（HTTP ' + response.status + '）');
    err.status = response.status;
    throw err;
  }
  return data;
}

function showAuthForm(focus = false) {
  const register = location.hash === '#register';
  text('auth-title', register ? '注册账号' : '登录工作台');
  text('login-button', register ? '提交注册申请' : '登录');
  text('auth-switch', register ? '返回登录' : '注册账号');
  $('auth-switch').href = register ? '#login' : '#register';
  $('confirm-field').hidden = !register;
  Object.assign($('confirm-password'), { disabled: !register, required: register, value: '' });
  $('password').autocomplete = register ? 'new-password' : 'current-password';
  $('password').value = '';
  notice('login-error', '');
  notice(
    'auth-status',
    register
      ? '提交后由总机审核。'
      : location.hash === '#submitted'
        ? '申请已提交。总机审核通过后即可登录。'
        : ''
  );
  if (focus && !$('login-view').hidden) $('username').focus();
}
window.addEventListener('hashchange', () => {
  if (!state.user) showAuthForm(true);
});
$('login-form').onsubmit = async (event) => {
  event.preventDefault();
  const register = location.hash === '#register';
  if ($('login-button').disabled) return;
  if (register && $('password').value !== $('confirm-password').value) {
    notice('login-error', '两次输入的密码不同。', true);
    $('confirm-password').focus();
    return;
  }
  $('login-button').disabled = true;
  try {
    const credentials = { username: $('username').value, password: $('password').value };
    await api(register ? '/api/register' : '/api/login', credentials);
    history.replaceState(null, '', location.pathname + (register ? '#submitted' : ''));
    showAuthForm();
    if (!register) {
      try { await applyState(await api('/api/state')); }
      finally { refresh(); }
    }
  } catch (err) {
    notice('login-error', err.message, true);
  } finally {
    $('login-button').disabled = false;
  }
};
$('account-button').onclick = () => {
  $('account-form').reset();
  $('account-name').value = state.user;
  notice('account-error', '');
  openDialog('account');
};
$('account-form').onsubmit = async (event) => {
  event.preventDefault();
  const form = $('account-form'),
    password = $('new-password').value;
  if (password !== $('repeat-password').value) {
    notice('account-error', '两次输入的新密码不同。', true);
    return;
  }
  const values = { username: $('account-name').value, current_password: $('current-password').value };
  if (password) values.new_password = password;
  $('account-save').disabled = true;
  try {
    const result = await api('/api/account', values);
    state.user = result.username;
    form.reset();
    $('account').close();
    notify('账号设置已保存。');
    render();
  } catch (err) {
    notice('account-error', err.message, true);
  } finally {
    $('account-save').disabled = false;
  }
};
$('logout').onclick = async () => {
  try {
    await api('/api/logout', {});
    loggedOut();
  } catch (err) {
    notice('account-error', err.message, true);
  }
};

const prefsKey=id=>JSON.stringify(['native-workbench',direct?.account||state.user,id||'']);
function preferences(id) {
  try {
    const native=localValue(prefsKey(id));
    if(native) return JSON.parse(native);
    const old=JSON.parse(localValue(JSON.stringify(['bench-plan',direct?.account||state.user,id]))||'{}');
    if(!old.stages) return {};
    return {routes:old.routes,drains:Object.fromEntries((old.drains||[]).map((v,i)=>['L'+(i+1),v])),
      response:old.response,stages:old.stages.map(s=>({targets_cm:s.targets,duration_s:s.duration===''?null:s.duration,...(s.rest?{mode:'rest'}:{})}))};
  } catch {return {};}
}
function configData() {
  const catalog=direct?.catalogs.get(state.projectId);
  const entry=catalog?.rows[catalog.current], scanning=loadingAlgorithms.has(localProject());
  const detail=algorithmDetail(catalog);
  return {client:nativeTabKey,pane:'workbench',active:state.projectId||null,projects:direct.projects.map(({id,name})=>({id,name})),
    ports:[...direct.ports.values()].map(p=>p.id),running:!!direct.operation?.port,blocked:!online()||!!state.sourceNotice||!!direct.operation,
    catalog:catalog||scanning?{project:state.projectId,current:catalog?.current??-1,names:(catalog?.rows||[]).map((_,i)=>'本机算法 '+(i+1)),
      runnable:!!entry && !entry.error && !catalog?.error && !scanning,
      detail:detail.split('\n').map(()=>'　').join('\n')}:{},
    plans:Object.fromEntries([...direct.projects.map(p=>p.id),''].map(id=>[id,preferences(id)]))};
}
function loggedOut() {
  for (const scan of loadingAlgorithms.values()) scan.abort();
  loadingAlgorithms.clear();
  $('workspace').classList.remove('opening');
  ++state.generation; clearTimeout(pollTimer);clearTimeout(guideTimer);guideRequest++;
  if(liveView)liveView.close();liveView=null;opening=null;
  direct?.dispose?.();direct=directInit=null;desktop=publication=null;
  Object.assign(state,{user:'',connected:false,projectId:'',selectedRun:'',page:'experiment'});
  syncKey=historyKey=''; pending.clear(); guideBook=guidePage=guideTopic=null;
  historyGrants.clear();showHistoryPermission();
  $('guide-page').replaceChildren();$('guide-tabs').replaceChildren();guideHistory.length=0;
  document.querySelectorAll('dialog[open]').forEach(d=>d.close());
  $('account-form').reset();$('project-form').reset();$('workspace').hidden=true;
  $('login-view').hidden=false;notify('');showAuthForm();
}
async function applyState(data) {
  const gen=state.generation;
  state.user=data.username;state.connected=true;state.sourceNotice=data.source_notice;
  if($('workspace').hidden){
    $('workspace').classList.add('opening');
    notice('auth-status','正在打开实验面板…');
  }
  notice('source-notice',data.source_notice);notice('network-error','');
  $('access-guide').hidden=data.source_ready;
  if(!data.source_ready) throw Error('总机未能打开绿色版工作台，请查看发布管理窗口。');
  if(!direct || direct.account!==data.browser_id) {
    if(direct)direct.dispose?.();
    if(BrowserDevice.supported()){
      const owner=new BrowserDevice(data.browser_id,()=>{if(owner===direct)render();});
      direct=owner;owner.onDraft=entry=>{render();openSave(entry);};
      directInit=owner.init();
    } else {
      direct={account:data.browser_id,ready:false,projects:[],ports:new Map(),catalogs:new Map(),entries:[]};
      directInit=Promise.resolve();
    }
  }
  const owner=direct;
  await directInit;
  if(gen!==state.generation || direct!==owner)return;
  if(!state.projectId){
    const last=localValue('tank-active-'+data.browser_id);
    state.projectId=(direct.projects.find(p=>p.id===last)||direct.projects[0])?.id||'';
  }
  if(opening){await opening;return;}
  if(!liveView||liveView.dead||publication!==data.publication){
    if(direct.operation || direct.nativePort)return;
    opening=(async()=>{
      if(liveView)await liveView.close();
      if(gen!==state.generation)return;
      desktop=await api('/api/desktop');
      if(gen!==state.generation)return;
      const view=liveView=new WorkbenchView('workbench',$('native-workbench'),direct);
      syncKey=historyKey='';
      try {
        await view.open();publication=data.publication;
        if(!view.dead){
          $('login-view').hidden=true;$('workspace').classList.remove('opening');$('workspace').hidden=false;
          view.wake();render();
        }
      }catch(e){await view.close();throw e;}
    })();
    try{await opening;}finally{opening=null;}
  } else render();
}
let pollTimer,polling=false;
async function refresh(){
  clearTimeout(pollTimer);if(polling)return;polling=true;
  const gen=state.generation;
  try{const data=await api('/api/state');if(gen===state.generation)await applyState(data);}
  catch(e){if(gen===state.generation){if(e.status===401){if(state.user)loggedOut();}
    else notice($('workspace').hidden?'login-error':'network-error',e.message,true);}}
  finally{polling=false;if(state.user)pollTimer=setTimeout(refresh,1200);}
}
function setControls(){render();}
function render(){
  if(!state.user||!direct)return;
  showHistoryPermission();
  $('account-button').title=state.user+' · 账号设置';
  const items=direct.projects.map(p=>({id:p.id,label:p.name}));
  options($('project-list'),[...items,{id:'new',label:'＋ 新项目'}],'',$('projects').open?$('project-list').value:state.projectId||'new');
  if($('projects').open)renderProjectEditor();
  if(!liveView?.ready||liveView.dead)return;
  liveView.updateCatalog(direct.catalogs.get(state.projectId));
  const data=configData(),key=JSON.stringify(data);
  if(key!==syncKey){syncKey=key;liveView.api('configure',data).then(()=>liveView?.wake()).catch(e=>notify(e.message,true));}
  if(state.page==='history')syncRecords();
}
function syncRecords(){
  const records=direct.entries.filter(e=>!e.recycled).map(e=>{
    const r=e.run,req=e.files['request.json']||{};
    return {id:e.id,kind:r.kind||1,created_at:r.created_at,title:r.title||req.scenario_label||r.algorithm_label||'',
      state:r.status,error:r.message||'',source:req.source||r.source,owner:direct.projects.find(p=>p.id===r.project_id)?.name||'',
      notes:e.files['工作台标注.json']?.notes||'',algorithm_label:req.algorithm_label||r.algorithm_label||'',
      scenario_label:req.scenario_label||r.title||'',project:req.project||'',project_id:r.project_id,file:e.raw,folder:e.folder?.name||'',
      project_label:req.project_label,run_kind:req.kind,replay:req.replay,...(req.project==='control'?{scenario:req.scenario,settings:req.settings,plan:req.plan,
        recipe:req.recipe,plant_version:req.plant_version,step_cm:req.step_cm}:{})};
  });
  const key=JSON.stringify(records);
  if(key!==historyKey){historyKey=key;liveView.wake({records});}
}
const historyGrants=new Map();
function showHistoryPermission(){
  const button=$('history-permission'),handle=[...historyGrants].find(([,owner])=>owner===direct)?.[0];
  button.hidden=state.page!=='history'||!handle;
  if(handle)button.textContent='允许读取「'+handle.name+'」';
}
function historyPermission(owner,handle){
  if(owner===direct && handle){historyGrants.set(handle,owner);showHistoryPermission();}
}
$('history-permission').onclick=async()=>{
  const owner=direct,handle=[...historyGrants].find(([,o])=>o===owner)?.[0];
  if(!handle)return;
  try{
    if(await handle.requestPermission({mode:'read'})!=='granted'){
      notify('归档读取权限尚未授予。',true);return;
    }
    for(const [h,o] of historyGrants)if(o===owner && await h.queryPermission({mode:'read'})==='granted')historyGrants.delete(h);
    if(owner!==direct)return;
    showHistoryPermission();notify('');
    await discoverHistory();liveView?.wake({reloadRecord:true});
  }catch(e){notify(e.message,true);}
};
let discovery;
async function discoverHistory(){
  const owner=direct;
  if(!owner?.ready)return;
  if(!discovery)discovery=(async()=>{for(const p of owner.projects)await owner.discover(p,h=>historyPermission(owner,h));
    if(owner===direct)syncRecords();})().finally(()=>{discovery=null;});
  return discovery;
}
async function command(action,args,onDone=()=>{}){
  const owner=direct;
  if(!online()||pending.has(action))return;
  pending.add(action);render();
  try{const result=await owner.command(action,args);if(owner===direct)onDone(result||{});}
  catch(e){if(owner===direct)notice(action==='project' && $('projects').open?'project-status':'feedback',
    action==='start' && args.external?algorithmError(e):e.message,true);}
  finally{pending.delete(action);if(owner===direct)render();}
}
function openProjects(){
  render();notice('project-status','');openDialog('projects');renderProjectEditor();
}
$('project-list').onchange=()=>{
  if($('project-list').value!=='new'){
    state.projectId=$('project-list').value;remember('tank-active-'+direct.account,state.projectId);
  }
  $('new-project').value='';render();
};
async function chooseWorkbenchPort(view,id){
  if(view!==liveView||!online()||direct.operation||direct.nativePort)return;
  try{
    const port=await direct.choosePort();
    if(view!==liveView||view.dead)return;
    render();view.wake({selectedPort:{id,port}});
  }
  catch(e){if(!['NotFoundError','AbortError'].includes(e.name))notify(e.message,true);}
}
$('access-guide').onclick=()=>openGuide();
for(const b of document.querySelectorAll('[data-dialog]'))b.onclick=()=>openDialog(b.dataset.dialog);
for(const b of document.querySelectorAll('[data-close]'))b.onclick=()=>b.closest('dialog').close();
function browserAction(kind){
  if(kind==='help')return openGuide();
  if(kind==='refresh-ports')return direct.ready ? direct.refreshPorts().catch(e=>notify(e.message,true)) : notify(browserRequirement,true);
  if(kind==='external-file')return updateAlgorithms('pick',true);
  if(kind==='external-template')return saveTemplate();
  if(kind==='external-refresh')return updateAlgorithms(null,true);
  if(kind==='external-python')return message('本机 Python 运行环境','项目 Python 文件在这台电脑的浏览器中执行。');
  if(kind==='board')return message('板卡与固件', [...direct.ports.values()].map(p=>p.label).join('\n')||'请先选择本机串口。');
  if(kind==='project-folder'||kind==='archive-folder'){const p=localProject();return message(kind==='project-folder'?'项目资料':'项目归档',p?.[kind==='project-folder'?'root':'archive']?.name||'请先选择项目。');}
  if(kind==='history-refresh')return discoverHistory().then(()=>liveView?.wake({reloadRecord:true})).catch(e=>notify(e.message,true));
  if(kind==='import-samples')return importSamples();
}
function openLive(entry){
  const v=liveView;if(!v||v.dead)return;
  v.runId=entry.id;const m=entry.files['request.json'];
  const request=Object.fromEntries(['id','project','source','project_label','scenario_label','algorithm_label','port'].map(k=>[k,m[k]]));
  v.api('open',{mode:'live',request,...v.size()}).then(msg=>v.display(msg)).catch(e=>notify(e.message,true));
}
function feedLive(id,documents,chunks,ended=null,signals=null){
  const v=liveView;if(!v||v.dead||id!==v.runId)return;
  const data={id};
  if(ended)data.ended=ended;
  if(signals)data.signals=signals;
  if(documents)data.documents=Object.fromEntries(Object.entries(documents).filter(([k])=>['board.json','live.json'].includes(k)));
  if(chunks)data.chunks=Object.fromEntries(Object.entries(chunks).filter(([k])=>['samples.csv','stages.csv','adc.csv'].includes(k)));
  v.feed(data);
}
function renderProjectEditor() {
  const existing = (snapshot().projects || []).find((p) => p.id === $('project-list').value);
  const project = direct?.projects.find((p) => p.id === existing?.id);
  const root = project?.root || direct?.directories.project;
  const archive = project?.archive || direct?.directories.archive || root;
  text('browser-folder-names', online() ? '资料目录　' + (root?.name || '待选择') +
    '　归档目录　' + (archive?.name || '默认使用资料目录') : browserRequirement);
  $('pick-project').disabled = $('pick-archive').disabled = !online() || !!existing || !!direct?.operation;
  $('new-project').readOnly = !!existing;
  if (existing) $('new-project').value = existing.name;
  $('add-project').disabled = !!existing || !online() || !!snapshot().active || busy('project') ||
    !direct?.directories.project;
}
for (const [id, kind] of [['pick-project','project'], ['pick-archive','archive']]) {
  $(id).onclick = async () => {
    try { await direct.chooseDirectory(kind); } catch (err) {
      if (err.name !== 'AbortError') notice('project-status', err.message, true);
    }
  };
}
$('project-form').onsubmit = (e) => {
  e.preventDefault();
  if ($('add-project').disabled) return;
  const name = $('new-project').value.trim();
  if (!name) return;
  command('project', { name }, (result) => {
    if (result.id && !snapshot().projects.some((p) => p.id === result.id))
      snapshot().projects.unshift(result);
    state.projectId = result.id;
    remember('tank-active-'+direct.account,state.projectId);
    $('new-project').value = '';
    $('projects').close();
    notify('已登记「' + result.name + '」。');
  });
};
const localProject = () => direct?.projects.find(p => p.id === state.projectId);
const loadingAlgorithms = new Map();
function algorithmError(error) {
  const detail=String(error.message||error).trim();
  return detail.split('\n').findLast(line=>/^\w*(?:Error|Exception):/.test(line)) || detail;
}
function algorithmDetail(catalog) {
  if(loadingAlgorithms.has(localProject()))return '正在读取本机项目的算法…';
  if(direct?.operation?.progress && !direct.operation.entry)return direct.operation.progress;
  const row=catalog?.rows[catalog.current];
  if(catalog?.error)return catalog.error;
  if(!row)return catalog?.templateNotice || (localProject()?'请选择本机 Python 文件。':'请先选择实验项目。');
  if(row.error)return row.handle.name+'\n'+row.error;
  return ['入口  '+row.handle.name,'观测  '+(row.observes.join('、')||'无需传感通道'),'输出  泵 A、B 的 PWM',
    '程序  本机浏览器 Python',catalog.templateNotice].filter(Boolean).join('\n');
}
async function updateAlgorithms(extra, ask = false) {
  const p = localProject(), owner = direct;
  if (!p) return;
  let scan;
  try {
    if (extra === 'pick') {
      const [handle] = await window.showOpenFilePicker({startIn:p.root, types:[
        {description:'Python 算法',accept:{'text/x-python':['.py']}}]});
      extra = handle;
    }
    if (direct!==owner || localProject()!==p) return;
    const previous=loadingAlgorithms.get(p);
    if (previous && !ask) return;
    previous?.abort();
    scan=new AbortController(); loadingAlgorithms.set(p,scan);
    setControls();
    await owner.algorithms(p,extra,ask,scan.signal);
  } catch (e) {
    if (e.name !== 'AbortError' && e.name !== 'NotFoundError') {
      const catalog = owner.catalogs.get(p.id) || {rows:[],current:0};
      catalog.error = algorithmError(e);
      owner.catalogs.set(p.id,catalog);
    }
  } finally {
    if(scan && loadingAlgorithms.get(p)===scan)loadingAlgorithms.delete(p);
    if (direct === owner && state.projectId === p.id) setControls();
  }
}


async function algorithmTemplate() {
  const book=await api('/api/help');
  const template=Object.values(book.pages).find(page=>page.name===desktop.controllerInterface.template && typeof page.example==='string');
  if(!template)throw Error('当前绿色版接入说明中没有单文件模板。');
  return template;
}
async function saveTemplate() {
  const p = localProject();
  if (!p) return;
  try {
    const file = await window.showSaveFilePicker({startIn:p.root, suggestedName:'my_algorithm.py',
      types:[{description:'Python 算法',accept:{'text/x-python':['.py']}}]});
    const template = await algorithmTemplate();
    const stream = await file.createWritable();
    try { await stream.write(template.example); await stream.close(); }
    catch (error) { await stream.abort().catch(() => {}); throw error; }
    if (localProject() === p) await updateAlgorithms(file,true);
  } catch (e) { if (e.name !== 'AbortError') notify(e.message,true); }
};
let savingEntry, editingRecord = false, namePreview = 0;
function openSave(entry, edit = false) {
  if (!entry || !direct || entry.recycled) return;
  savingEntry = entry;
  editingRecord = edit;
  const req = entry.files['request.json']||{}, status = entry.files['status.json']||{};
  text('save-heading', edit ? '编辑记录 / 工况' : '保存本轮实验');
  const summary=entry.raw ? entry.run.source : [req.project_label,req.algorithm_label].join(' · ');
  const failure=entry.run.status==='failed' ? (entry.algorithmError||status.error||entry.run.message) : '';
  text('save-summary',[summary,failure].filter(Boolean).join('\n'));
  $('save-name').value = edit ? entry.run.title || entry.folder.name : status.archive_description ?? req.archive_naming?.description ?? '';
  $('save-recycle').hidden = !!entry.raw;
  $('save-notes').value = entry.files['工作台标注.json']?.notes || '';
  $('save-notes-label').hidden = !edit;
  text('save-confirm',edit ? '保存修改' : '保存到历史');
  text('save-later',edit ? '取消' : '稍后决定');
  openDialog('save-dialog'); previewSave();
}
async function previewSave() {
  const entry = savingEntry, seq = ++namePreview;
  if (!entry) return;
  if (entry.raw) {text('save-location','标注位置　'+entry.folder.name+' / 工作台标注.json');return;}
  const project = direct.projects.find(p => p.id === entry.run.project_id);
  try {
    const folder = entry.parent || project.archive;
    const result = await direct.proposal(entry,$('save-name').value,folder, entry.folder.name);
    if (seq === namePreview) text('save-location','保存位置　' + folder.name + ' / ' + result.name);
  } catch (e) { if (seq === namePreview) text('save-location',e.message); }
}
$('save-name').oninput = previewSave;
function decideSave(action) {
  const entry = savingEntry;
  if (!entry) return;
  if (action === 'recycle' && !window.confirm('将此运行的文件移到本机归档目录的工作台回收站？')) return;
  command(action,{run_id:entry.id,project_id:entry.run.project_id,description:$('save-name').value,notes:$('save-notes').value},() => {
    if(liveView?.runId===entry.id) feedLive(entry.id,null,null,entry.run);
    $('save-dialog').close(); state.selectedRun=''; historyKey=''; render();
    notify(action === 'defer' ? '草稿已保留。' : action === 'recycle' ? '记录已移到工作台回收站。' : '已保存到本机归档目录。');
  });
}
$('save-confirm').onclick = () => decideSave(editingRecord ? 'edit' : 'save');
$('save-later').onclick = () => editingRecord ? $('save-dialog').close() : decideSave('defer');
$('save-recycle').onclick = () => decideSave('recycle');
$('save-dialog').oncancel = e => { if (!editingRecord) { e.preventDefault(); decideSave('defer'); } };
const selectedEntry = () => direct?.entries.find(e => e.id === selectedRun()?.id);
$('menu-edit').onclick = () => { $('record-menu').close(); openSave(selectedEntry(),true); };
$('menu-recycle').onclick = () => {
  $('record-menu').close(); savingEntry = selectedEntry(); if (savingEntry) {
    $('save-name').value = savingEntry.files['status.json']?.archive_description || ''; decideSave('recycle');
  }
};
$('recycle-bin').onclick = () => {
  const list = $('recycle-rows'); list.replaceChildren();
  const entries = (direct?.entries || []).filter(e => e.recycled);
  if (!entries.length) list.textContent = '回收站为空。';
  for (const entry of entries) {
    const row = element('p', (entry.run.title || entry.run.algorithm_label) + '　' + localTime(entry.run.created_at) + '　');
    const restore = element('button','恢复'); row.append(restore); list.append(row);
    restore.onclick = () => command('restore',{run_id:entry.id,project_id:entry.run.project_id,
      description:entry.files['status.json']?.archive_description},() => { $('recycle-dialog').close(); render(); });
  }
  openDialog('recycle-dialog');
};
function openRecordActions() {
  if (!selectedRun()) return;
  openDialog('record-menu');
  $('menu-edit').disabled = !selectedRun().saved;
  $('menu-recycle').disabled = ['running','运行中'].includes(selectedRun().status);
  $('menu-save').disabled = selectedRun().saved || selectedRun().status === 'running';
}
$('menu-save').onclick=()=>{$('record-menu').close();openSave(selectedEntry());};
$('menu-view').onclick=()=>{$('record-menu').close();liveView?.wake({showSelected:true});};
$('close-native').onclick=()=>liveView?.wake({closeOverlay:true});
$('native-dialog').oncancel=e=>{
  e.preventDefault();
  if(liveView?.handlesEscape)liveView.interaction({id:liveView.order[0]},'escape');
  else $('close-native').click();
};
async function restoreRecord(entry){
  const data=await direct.history({project_id:entry.run.project_id,run_id:entry.id});
  const cfg=data.settings;
  if(!cfg?.routes)throw Error('此记录缺少可重复使用的设置。');
  state.projectId=entry.run.project_id;
  const owner=direct,project=localProject();
  const mode=data.mode==='board-manual'?'manual':data.algorithm?'external':'pid';
  if(data.algorithm){
    await updateAlgorithms(null,true);
    const index=owner.catalogs.get(project.id)?.rows.findIndex(r=>r.digest===data.algorithm.source_sha256 && r.variant===data.algorithm.variant);
    if(index>=0)await owner.selectAlgorithm(project,index);else notify('请重新选择该记录使用的本机算法文件。',true);
  }
  render();
  liveView.wake({experiment:true,restoreForm:{routes:cfg.routes,drains:cfg.drain_diameters_mm||{},response:cfg.response_s,
    control_mode:mode,...(mode==='manual'?{pump_stages:cfg.stages||[{pwm:{A:0,B:0},duration_s:null}]}:
      {stages:cfg.stages||[{targets_cm:cfg.targets_cm||{},duration_s:cfg.duration_s??null}]})}});
}
const resultFiles=['result.json','guided_result.json','board.json','samples.csv','control.csv','stages.csv','stage_events.jsonl','data.csv','adc.csv','adc_raw.csv'];
const plotFiles=['samples.csv','control.csv','adc.csv','adc_raw.csv','stages.csv','stage_events.jsonl','data.csv','model.json'];
async function recordFiles(view,entry,names,folder,replay=false,preview=false){
  for(const name of new Set(names.filter(Boolean))){
    let file;try{file=await folder.getFileHandle(name);}catch(e){if(e.name!=='NotFoundError')throw e;}
    await view.file(file,[name],entry.id,replay,preview && (name==='adc.csv'||name==='adc_raw.csv'));
  }
}
async function loadRecord(view,entry,details){
  const folder=await view.owner.folderFor(entry),req=entry.files['request.json'];
  await recordFiles(view,entry,details?plotFiles:[...resultFiles,entry.raw],folder,false,!details);
  if(req?.project!=='replay' || !req.record_path)return;
  const source=await view.owner.replayFile(entry,folder);
  if(!source)return;
  if(req.kind==='csv'){
    await view.file(source.file,['input.csv'],entry.id,true);return 'input.csv';
  }
  if(source.file.name==='samples.csv'){
    await recordFiles(view,entry,details?plotFiles:['samples.csv'],source.folder,true);return 'samples.csv';
  }
}
async function importSamples(){
  try{
    const folder=await window.showDirectoryPicker({id:'tank-plot',mode:'read'}),view=liveView;
    await view.api('reset-plot',{});
    for(const n of plotFiles){
      let f;try{f=await folder.getFileHandle(n);}catch(e){if(e.name==='NotFoundError')continue;throw e;}
      await view.file(f,[n]);
    }
    await view.display(await view.api('open',{mode:'plot',...view.size()}));
  }catch(e){if(e.name!=='AbortError')notify(e.message,true);}
}
async function nativeAction(v,a){
  if(v!==liveView||v.dead)return;
  const owner=v.owner,entry=owner.entries.find(e=>e.id===a.id);
  switch(a.kind){
    case 'projects':openProjects();break;
    case 'guide':openGuide(a.topic);break;
    case 'catalog':if(state.projectId===a.id && !owner.catalogs.has(a.id))await updateAlgorithms(null);break;
    case 'algorithm':await owner.selectAlgorithm(localProject(),a.index);render();break;
    case 'preferences':
      remember(prefsKey(a.id),JSON.stringify(a.plan));
      if(a.id && a.id!==state.projectId){state.projectId=a.id;remember('tank-active-'+owner.account,a.id);}
      render();break;
    case 'readRecord':
      if(entry){
        try{const replay=await loadRecord(v,entry,false);v.wake({recordReady:a.id,replay});}
        catch(e){
          if(e.name==='NotAllowedError')historyPermission(owner,entry.folder);
          const reason=e.name==='NotAllowedError'?'需要允许浏览器读取本机归档。':e.message;
          v.wake({recordReady:a.id,recordError:reason});notify(reason,true);
        }
      }
      break;
    case 'recordMenu':state.selectedRun=a.id;openRecordActions();break;
    case 'repeat':if(entry)await restoreRecord(entry);break;
    case 'plot':if(entry){
      try{
        const replay=await loadRecord(v,entry,true);
        const name=String(entry.files['request.json']?.record_path||'').split(/[\\/]/).at(-1);
        await v.display(await v.api('open',{mode:'plot',id:a.id,replay,replayName:name,...v.size()}));
      }catch(e){
        if(e.name==='NotAllowedError')historyPermission(owner,entry.folder);
        throw e;
      }
    }break;
    case 'openLocal':if(entry?.raw===a.name)message(a.name,await (await (await entry.folder.getFileHandle(a.name)).getFile()).text());break;
    case 'calReport':await v.loadReport(a.round,a.file);break;
    case 'review':{const e=owner.entries.find(e=>e.id===a.run_id);if(e){if(e.run.saved)v.wake({selectRecord:e.id});else openSave(e);}break;}
    case 'start':if(online() && !state.sourceNotice)await command('start',a.args);break;
    default:await command(a.kind,{run_id:a.run_id,...a.args});
  }
}
window.addEventListener('resize',()=>liveView?.wake());
showAuthForm();refresh();
