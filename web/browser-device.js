'use strict';

// Directory handles and pending samples belong to this browser profile and workbench account.
function idbResult(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}
function serialDeferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}
async function writeLocalFile(directory, name, content) {
  const file = await directory.getFileHandle(name, { create: true });
  const stream = await file.createWritable();
  try {
    await stream.write(content);
    await stream.close();
  } catch (error) {
    await stream.abort().catch(() => {});
    throw error;
  }
}
async function relocateRun(parent, source, targetParent, name, id) {
  const owned = async folder => {
    const file = await (await folder.getFileHandle('request.json')).getFile();
    return JSON.parse(await file.text()).id === id;
  };
  if (!await owned(source) || !await (await parent.getDirectoryHandle(source.name)).isSameEntry(source))
    throw new Error('原运行目录或运行 ID 已变化，请刷新。');
  let existing;
  try { existing = await targetParent.getDirectoryHandle(name); }
  catch (e) { if (e.name !== 'NotFoundError') throw e; }
  if (existing) throw new Error('该目录已存在，请重新核对名称。');
  if (typeof source.move === 'function') {
    try { await source.move(targetParent, name); return await targetParent.getDirectoryHandle(name); }
    catch (e) { if (!['NotSupportedError','InvalidStateError','NotAllowedError'].includes(e.name)) throw e; }
  }
  const dest = await targetParent.getDirectoryHandle(name,{create:true});
  for await (const _ of dest.keys()) throw new Error('目标文件夹已被其他程序使用。');
  // Commit the manifest last. An incomplete copy is never presented as a saved run.
  const inventory = new Map();
  async function copy(from, to, prefix) {
    const children = [];
    for await (const handle of from.values()) children.push(handle);
    children.sort((a,b) => Number(a.name === 'request.json') - Number(b.name === 'request.json'));
    for (const handle of children) {
      const key = prefix + handle.name;
      if (handle.kind === 'directory') {
        inventory.set(key, null);
        await copy(handle, await to.getDirectoryHandle(handle.name,{create:true}), key + '/');
      } else {
        const file = await handle.getFile();
        inventory.set(key, [file.size,file.lastModified]);
        await writeLocalFile(to,handle.name,file);
        if ((await (await to.getFileHandle(handle.name)).getFile()).size !== file.size) throw new Error('复制未完成。');
      }
    }
  }
  async function verify(folder,prefix) {
    for await (const handle of folder.values()) {
      const key = prefix + handle.name, stat = inventory.get(key);
      if (!inventory.delete(key)) throw new Error('复制期间原目录已变化，已保留原件。');
      if (handle.kind === 'directory' && stat === null) await verify(handle,key+'/');
      else {
        const f = await handle.getFile();
        if (!stat || f.size !== stat[0] || f.lastModified !== stat[1]) throw new Error('复制期间原件已变化。');
      }
    }
  }
  await copy(source,dest,'');
  await verify(source,'');
  if (inventory.size || !await owned(dest) || !await owned(source)) throw new Error('运行副本未通过核对。');
  await parent.removeEntry(source.name,{recursive:true});
  return dest;
}
async function existingFile(folder,name) {
  try {return await (await folder.getFileHandle(name)).getFile();}
  catch(e){if(e.name!=='NotFoundError')throw e;return null;}
}
async function transferRecordFiles({from,to,files}) {
  // The primary file is last. A durable move intent allows a partial move to be retried.
  for(const {name,size,modified} of files) {
    const source=await existingFile(from,name),dest=await existingFile(to,name);
    if(!source && dest?.size===size) continue;
    if(!source || source.size!==size || source.lastModified!==modified)
      throw Error('原文件在转移期间发生变化：'+name);
    if (!dest) await writeLocalFile(to,name,source);
    const copy=dest || await existingFile(to,name);
    if(copy.size!==size)throw Error('目标文件大小不符：'+name);
    for(let i=0;i<size;i+=131072) {
      const [a,b]=await Promise.all([source,copy].map(f=>f.slice(i,i+131072).arrayBuffer()));
      const bytes=new Uint8Array(b);
      if(!new Uint8Array(a).every((byte,j)=>byte===bytes[j])) throw Error('目标文件内容不符：'+name);
    }
  }
  for(const {name,size,modified} of files) {
    const file=await existingFile(from,name);
    if(!file)continue;
    if(file.size!==size || file.lastModified!==modified)throw Error('原文件在转移期间发生变化：'+name);
    await from.removeEntry(name);
  }
}
async function writeManifest(directory, files) {
  // A desktop history reader must see the result before the final status.
  const metadata = Object.keys(files).filter(key => /^[\p{L}\p{N}_.-]+\.json$/u.test(key) &&
    !['result.json','status.json'].includes(key));
  for (const name of [...metadata, 'result.json', 'status.json']) {
    if (files[name]) await writeLocalFile(directory, name, JSON.stringify(files[name], null, 2));
  }
}
function interruptedRecord(entry, reason) {
  Object.assign(entry.run, { status: 'failed', stop_confirmed: false, saved: false,
    message: reason, finished_at: new Date().toISOString() });
  entry.files['result.json'] = { note: reason, metrics: [], charts: [] };
  entry.files['status.json'] = { state: 'failed', web_status: 'failed', stop_confirmed: false,
    error: reason, message: reason, finished_at: entry.run.finished_at };
}
function sampleLine(columns, row) {
  return columns.map((key) => Number.isFinite(row[key]) ? row[key] : '').join(',') + '\r\n';
}
async function countSampleRows(file) {
  const reader = file.stream().pipeThrough(new TextDecoderStream()).getReader();
  let tail = '', lines = 0;
  try {
    for (;;) {
      const {value,done} = await reader.read();
      if (done) break;
      const rows = (tail + value).split('\n');
      tail = rows.pop();
      for (const row of rows) if (row.trim()) lines++;
    }
    if (tail.trim()) lines++;
    return Math.max(0,lines-1);
  } finally { reader.releaseLock(); }
}

class BrowserDevice {
  static supported() {
    return window.isSecureContext && typeof window.showDirectoryPicker === 'function'
      && !!window.indexedDB && !!navigator.locks;
  }
  constructor(account, changed) {
    this.account = account;
    this.changed = changed;
    this.ports = new Map();
    this.portSerial = 0;
    this.portScan = 0;
    this.projects = [];
    this.catalogs = new Map();
    this.entries = [];
    this.directories = {};
    this.samples = [];
    this.sensors = { port: '', samples: [], error: '' };
    this.operation = null;
    this.ready = false;
    this.closed = false;
    this.portChange = () => this.refreshPorts().catch(() => {});
    this.pageHide = () => this.operation?.interrupt('网页已关闭，停泵回执需要现场核对。');
  }
  async init() {
    const open = indexedDB.open('tank-browser-' + this.account, 1);
    open.onupgradeneeded = () => {
      open.result.createObjectStore('projects', { keyPath: 'id' });
      open.result.createObjectStore('runs', { keyPath: 'id' });
      open.result.createObjectStore('samples', { keyPath: ['id','n'] });
    };
    this.db = await idbResult(open);
    if (this.closed) { this.db.close(); return; }
    [this.projects, this.entries] = await Promise.all(['projects', 'runs'].map((name) =>
      idbResult(this.db.transaction(name).objectStore(name).getAll())));
    for (const entry of this.entries.filter((e) => e.run.status === 'running')) {
      await navigator.locks.request(this.lockName(entry.id), { ifAvailable: true }, async (lock) => {
        if (!lock) return;
        const current = await idbResult(this.db.transaction('runs').objectStore('runs').get(entry.id));
        if (current.run.status === 'running') {
          interruptedRecord(current, current.run.source === 'simulation'
            ? '上次仿真中断，可在运行历史保存已生成的数据。'
            : '上次网页采集中断，未取得板端停泵确认。可在运行历史保存已采集数据。');
          await this.put('runs', current);
        }
        Object.assign(entry, current);
      });
    }
    if (this.closed) { this.db.close(); return; }
    // A browser can read a registered project even when USB enumeration is unavailable.
    navigator.serial?.addEventListener('connect', this.portChange);
    navigator.serial?.addEventListener('disconnect', this.portChange);
    window.addEventListener('pagehide', this.pageHide);
    this.ready = true;
    this.refreshPorts().catch(()=>{});
  }
  lockName(id) { return 'tank-browser-run-' + this.account + '-' + id; }
  put(store, object) {
    const tx = this.db.transaction(store, 'readwrite');
    return new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onabort = tx.onerror = () => reject(tx.error || new Error('本机存储失败。'));
      tx.objectStore(store).put(object);
    });
  }
  async refreshPorts() {
    const scan=++this.portScan;
    const ports = navigator.serial ? await navigator.serial.getPorts() : [];
    if (this.closed || scan!==this.portScan) return;
    for (const [port, item] of this.ports) {
      if (!ports.includes(port)) {
        this.ports.delete(port);
        if (this.operation?.port === port) this.operation.interrupt('所选 USB 串口已断开，停泵回执需要现场核对。');
      }
    }
    for (const port of ports) this.addPort(port);
    if (this.ready) this.changed();
  }
  addPort(port) {
    if (!this.ports.has(port)) {
      const info = port.getInfo(), id = 'USB-' + (++this.portSerial);
      const describe = (n) => n.toString(16).toUpperCase().padStart(4, '0');
      const usb = info.usbVendorId !== undefined && info.usbProductId !== undefined
        ? ' · ' + describe(info.usbVendorId) + ':' + describe(info.usbProductId) : '';
      this.ports.set(port, { id, label: id + usb });
    }
    return this.ports.get(port);
  }
  async choosePort() {
    if (this.operation) throw new Error('请先结束当前串口操作。');
    if (!navigator.serial) throw new Error('此浏览器没有可用的网页串口接口。');
    const port = await navigator.serial.requestPort();
    if (this.closed) throw new Error('账号已退出。');
    this.portScan++;
    const item = this.addPort(port);
    this.changed();
    return item.id;
  }
  async chooseDirectory(kind) {
    const options = { id: 'tank-' + kind, mode: 'readwrite' };
    if (this.directories[kind]) options.startIn = this.directories[kind];
    const handle = await window.showDirectoryPicker(options);
    if (this.closed) return;
    this.directories[kind] = handle;
    this.changed();
  }
  snapshot() {
    return {
      ports: [...this.ports.values()], projects: this.projects.map(({ id, name }) => ({ id, name })),
      runs: this.entries.filter(e => !e.recycled).map((e) => e.run).sort((a, b) =>
        Date.parse(b.created_at) - Date.parse(a.created_at) || b.created_at.localeCompare(a.created_at)),
      active: this.operation?.entry?.run.status === 'running' ? this.operation.entry.run : null,
      samples: this.samples, sensors: this.sensors
    };
  }
  async register(name) {
    const root = this.directories.project;
    if (!root) throw new Error('请先选择项目资料目录。');
    const archive=this.directories.archive || await root.getDirectoryHandle(desktop.historyDiscovery.archive,{create:true});
    const project = { id: crypto.randomUUID().replaceAll('-', ''), name, root, archive };
    await this.put('projects', project);
    this.projects.push(project);
    await this.discover(project);
    this.directories = {};
    return { id: project.id, name };
  }
  async algorithms(project, extra, requestAccess, signal) {
    const check = () => { signal.throwIfAborted(); if(this.closed) throw new DOMException('账号已退出。','AbortError'); };
    const granted = await project.root[requestAccess ? 'requestPermission' : 'queryPermission']({mode:'read'});
    if (granted !== 'granted') throw new Error('点「刷新」以授权读取本机项目目录。');
    check();
    let handles = [];
    try {
      const dir = await project.root.getDirectoryHandle('controllers');
      for await (const handle of dir.values()) {
        if (handle.kind === 'file' && !handle.name.startsWith('_') && handle.name.toLowerCase().endsWith('.py')) handles.push(handle);
      }
    } catch (e) { if (e.name !== 'NotFoundError') throw e; }
    handles.sort((a,b) => a.name.localeCompare(b.name));
    const chosen = extra || project.chosen, added = [...(project.algorithmFiles || [])];
    for (const handle of [project.chosen,extra].filter(Boolean)) {
      if (!(await Promise.all(added.map(h=>h.isSameEntry(handle)))).includes(true)) added.push(handle);
    }
    for (const file of added) if (!(await Promise.all(handles.map(h=>h.isSameEntry(file)))).includes(true)) handles.push(file);
    let templateNotice='';
    try {
      const template = await algorithmTemplate();
      handles.push(new File([template.example],template.name));
    } catch(e) {
      if(!handles.length)throw e;
      templateNotice='工作台接口示例暂不可用。';
    }
    check();
    const rows = [], python = this.takePython();
    const abort = () => python.close(signal.reason);
    signal.addEventListener('abort',abort,{once:true});
    try {
      for (const handle of handles) {
        check();
        const example = handle instanceof File;
        try {
          const bytes = await (example ? handle : await handle.getFile()).arrayBuffer();
          const meta = await python.call('inspect', {path:'/selected/' + handle.name, bytes},90000);
          const {choices,observes} = BrowserPython.declaration(meta,handle.name);
          for (const [variant, name] of choices) rows.push({handle, variant, observes, digest:meta.digest,
            title:example ? '工作台接口示例' : name + ' · ' + handle.name});
        } catch (e) {
          check();
          if (python.closed) throw e;
          rows.push({handle,variant:'',title:handle.name+'（待修复）',error:algorithmError(e)});
        }
      }
    } finally {
      signal.removeEventListener('abort',abort);
      if(!python.closed && !this.closed && !this.idlePython)this.idlePython=python;
      else python.close();
    }
    let current = 0;
    if (!extra && project.useExample) current=rows.findIndex(row=>row.handle instanceof File);
    else if (chosen) {
      const match = await Promise.all(rows.map(row => !(row.handle instanceof File) && row.handle.isSameEntry(chosen)));
      const index = rows.findIndex((r,i) => match[i] && r.variant === (extra?'':project.variant));
      current = Math.max(0, index >= 0 ? index : match.indexOf(true));
    }
    check();
    if (extra) {
      Object.assign(project,{chosen:extra,variant:rows[current].variant,algorithmFiles:added,useExample:false});
      await this.put('projects',project);
      check();
    }
    this.catalogs.set(project.id, {rows,current,templateNotice});
    return rows;
  }
  async selectAlgorithm(project, index) {
    const catalog = this.catalogs.get(project.id), row = catalog?.rows[index];
    if (!row) return;
    catalog.current = index;
    project.useExample = row.handle instanceof File;
    if (!project.useExample) project.chosen = row.handle;
    project.variant = row.variant;
    await this.put('projects', project);
  }
  takePython(onLog = ()=>{}) {
    const python=this.idlePython || new BrowserPython();
    this.idlePython=null;
    python.onLog=onLog;
    return python;
  }
  async folderFor(entry) {
    const project = this.projects.find((p) => p.id === entry.run.project_id);
    if (entry.raw) {
      await entry.folder.getFileHandle(entry.raw);
      return entry.folder;
    }
    const matches = async (folder) => {
      try {
        const f = await (await folder.getFileHandle('request.json')).getFile();
        return JSON.parse(await f.text()).id === entry.id;
      } catch(e) {
        if(e.name==='NotFoundError'||e instanceof SyntaxError)return false;
        throw e;
      }
    };
    if (entry.transfer) {
      const {parent,name,recycled} = entry.transfer;
      let destination;
      try {destination=await parent.getDirectoryHandle(name);}
      catch(e){if(e.name!=='NotFoundError')throw e;}
      if (destination && await matches(destination) &&
          (!await matches(entry.folder) || await destination.isSameEntry(entry.folder))) {
        Object.assign(entry,{folder:destination,parent,recycled});
        delete entry.transfer;
        await this.put('runs',entry);
      }
    }
    if (await matches(entry.folder)) return entry.folder;
    for await (const folder of (entry.parent || project.archive).values()) {
      if (folder.kind === 'directory' && await matches(folder)) {
        entry.folder = folder;
        await this.put('runs', entry);
        return folder;
      }
    }
    throw new Error('该项目的归档目录中找不到原运行。');
  }
  async replayFile(entry,folder) {
    const req=entry.files['request.json'],project=this.projects.find(p=>p.id===entry.run.project_id);
    const path=String(req.record_path).replaceAll('\\','/'),name=path.split('/').at(-1);
    if(!name || !name.toLowerCase().endsWith('.csv'))return null;
    const open=async(base,relative)=>{
      const parts=relative.split('/').filter(p=>p && p!=='.');
      if(!parts.length||parts.some(p=>p==='..'||p.includes(':')))return null;
      try{
        let dir=base;
        for(const part of parts.slice(0,-1))dir=await dir.getDirectoryHandle(part);
        return {folder:dir,file:await dir.getFileHandle(parts.at(-1))};
      }catch(e){if(['NotFoundError','TypeMismatchError'].includes(e.name))return null;throw e;}
    };
    const base=String(req.workspace?.path||'').replaceAll('\\','/').replace(/\/+$/,'');
    if(base && path.toLowerCase().startsWith(base.toLowerCase()+'/')){
      const original=await open(project.root,path.slice(base.length+1));
      if(original)return original;
    }
    if(!/^(?:[A-Za-z]:|\/)/.test(path))return await open(folder,path)||await open(project.root,path);
    return null;
  }
  async history(args) {
    const entry = this.entries.find((e) => e.id === args.run_id && e.run.project_id === args.project_id);
    if (!entry) throw new Error('未找到本机运行记录。');
    const project = this.projects.find((p) => p.id === args.project_id);
    const location=entry.parent || entry.folder || project.archive;
    if (await location.queryPermission({mode:'read'}) !== 'granted' && await location.requestPermission({mode:'read'}) !== 'granted')
      throw new Error('需要归档目录读取授权。');
    const folder = await this.folderFor(entry);
    let sampleCount = 0;
    try {
      if (entry.run.kind !== 3) {
        const file = await (await folder.getFileHandle('samples.csv')).getFile();
        sampleCount = await countSampleRows(file);
      }
    } catch (error) { if (error.name !== 'NotFoundError') throw error; }
    if (entry.raw) return {run:entry.run,sampleCount,raw:entry.raw,notes:entry.files['工作台标注.json']?.notes};
    const req = entry.files['request.json'];
    let model = entry.files['model.json'];
    if (!req.pid && !model) {
      try { model = JSON.parse(await (await (await folder.getFileHandle('model.json')).getFile()).text()); }
      catch (error) { if (error.name !== 'NotFoundError') throw error; }
    }
    let result=entry.files['result.json'];
    if (!result) {
      try {result=JSON.parse(await (await (await folder.getFileHandle('result.json')).getFile()).text());}
      catch(e){if(e.name!=='NotFoundError')throw e;}
    }
    return { run: entry.run, sampleCount, result, notes:entry.files['工作台标注.json']?.notes, settings: req.pid || model, mode:req.project,
      algorithm:entry.files['request.json'].controller };
  }
  range(id) { return IDBKeyRange.bound([id, 0], [id, Number.MAX_SAFE_INTEGER]); }
  async clearJournal(id) {
    const tx = this.db.transaction('samples','readwrite');
    await idbResult(tx.objectStore('samples').delete(this.range(id)));
  }
  async saveNative(entry, folder) {
    const streams = new Map();
    try {
      let from = 0;
      for (;;) {
        const range = IDBKeyRange.bound([entry.id, from], [entry.id, Number.MAX_SAFE_INTEGER]);
        const batch = await idbResult(this.db.transaction('samples').objectStore('samples').getAll(range, 32));
        if (!batch.length) break;
        for (const item of batch) for (const [name, content] of Object.entries(item.chunks)) {
          if (!/^[\p{L}\p{N}_.-]+\.(csv|log|jsonl)$/u.test(name)) throw new Error('工作台归档文件名无效。');
          if (!streams.has(name)) {
            const handle = await folder.getFileHandle(name, {create:true});
            streams.set(name, await handle.createWritable());
          }
          await streams.get(name).write(content);
        }
        from = batch.at(-1).n + 1;
      }
      for (const stream of streams.values()) await stream.close();
    } catch (error) {
      await Promise.allSettled([...streams.values()].map(stream => stream.abort()));
      throw error;
    }
  }
  async materialize(entry, folder) {
    if (entry.materialized || entry.run.saved) return;
    if (entry.native) await this.saveNative(entry, folder);
    else {
      const handle = await folder.getFileHandle('samples.csv', { create:true });
      const stream = await handle.createWritable();
      try {
        await stream.write(entry.columns.join(',') + '\r\n');
        let from = 0;
        for (;;) {
          const range = IDBKeyRange.bound([entry.id, from], [entry.id, Number.MAX_SAFE_INTEGER]);
          const batch = await idbResult(this.db.transaction('samples').objectStore('samples').getAll(range, 256));
          if (!batch.length) break;
          await stream.write(batch.map(p => sampleLine(entry.columns,p.row)).join(''));
          from = batch.at(-1).n + 1;
        }
        await stream.close();
      } catch (e) { await stream.abort().catch(() => {}); throw e; }
    }
    await writeManifest(folder, entry.files);
    entry.materialized = true;
    await this.put('runs', entry);
  }
  async proposal(entry, description, parent, currentName) {
    const occupied = [];
    for await (const name of parent.keys()) if (name !== currentName) occupied.push(name);
    const request = entry.files['request.json'];
    return api('/api/archive-name', {request:{created_at:request.created_at,
      archive_naming:request.archive_naming, pid:request.pid}, description, occupied});
  }
  async editRun(entry, action, description, notes = '') {
    if (!entry || entry.run.status === 'running') throw new Error('请先结束本轮实验。');
    const project = this.projects.find(p => p.id === entry.run.project_id);
    if (await project.archive.requestPermission({mode:'readwrite'}) !== 'granted') throw new Error('需要归档目录写入授权。');
    return navigator.locks.request('tank-browser-archive-folders', async () =>
      navigator.locks.request(this.lockName(entry.id), {ifAvailable:true}, async lock => {
        if (!lock) throw new Error('这条记录仍在写入。');
        const current = await idbResult(this.db.transaction('runs').objectStore('runs').get(entry.id));
        if (!current) throw new Error('记录已变化，请刷新。');
        Object.assign(entry, current);
        if (entry.fileTransfer) {
          const job=entry.fileTransfer;
          await transferRecordFiles(job);
          Object.assign(entry,{folder:job.to,recycled:job.recycle});
          delete entry.fileTransfer;
          await this.put('runs',entry);
          if(action===(job.recycle?'recycle':'restore'))return {run:entry.run};
        }
        const folder = await this.folderFor(entry), parent = entry.parent || project.archive;
        if (entry.raw) {
          if (action==='edit') {
            const label={...entry.files['工作台标注.json'],title:description.trim(),notes:notes.trim()};
            if (/[\r\n\t\u0000]/u.test(label.title)) throw Error('记录名称请填写为单行文本。');
            await writeManifest(folder,{'工作台标注.json':label});
            entry.files['工作台标注.json']=label;entry.run.title=label.title||folder.name;
          } else if ((action==='recycle' && !entry.recycled)||(action==='restore' && entry.recycled)) {
            const recycle=action==='recycle';
            const dest=recycle ? await (await project.archive.getDirectoryHandle('.工作台回收站',{create:true})).getDirectoryHandle(crypto.randomUUID(),{create:true}) : entry.originalFolder;
            const rules=desktop.historyDiscovery, known=new Set([entry.raw,'工作台标注.json',...rules.reports,...rules.metadata]);
            if(entry.run.kind===2) for(const n of ['samples.csv','adc.csv','adc_raw.csv','control.csv','raw.log','piping.csv','quality.json'])known.add(n);
            const names=[];
            for await(const h of folder.values())if(h.kind==='file'&&known.has(h.name)&&h.name!==entry.raw)names.push(h.name);
            names.push(entry.raw);
            const files=[];
            for(const name of names){
              if(await existingFile(dest,name))throw Error('目标位置已有同名文件：'+name);
              const file=await (await folder.getFileHandle(name)).getFile();
              files.push({name,size:file.size,modified:file.lastModified});
            }
            if(recycle)entry.originalFolder=folder;
            entry.fileTransfer={from:folder,to:dest,files,recycle};
            await this.put('runs',entry);
            await transferRecordFiles(entry.fileTransfer);
            Object.assign(entry,{folder:dest,recycled:recycle});
            delete entry.fileTransfer;
          } else throw Error('记录状态已变化，请刷新。');
          await this.put('runs',entry);
          return {run:entry.run};
        }
        if (action === 'defer') {
          entry.files['status.json'].archive_description = description;
          await writeManifest(folder, {'status.json':entry.files['status.json']});
          await this.put('runs',entry);
          return {run:entry.run};
        }
        await this.materialize(entry, folder);
        const recycle = action === 'recycle', restore = action === 'restore';
        if (recycle && entry.recycled || restore && !entry.recycled) throw new Error('记录位置已变化，请刷新。');
        const destinationParent = recycle ? await parent.getDirectoryHandle('.工作台回收站',{create:true}) :
          restore ? entry.originalParent || project.archive : parent;
        const proposal = await this.proposal(entry, description, destinationParent, !recycle && !restore ? folder.name : null);
        const name = recycle ? entry.id : restore && !entry.run.saved ? '.pending-' + entry.id : proposal.name;
        if (recycle) entry.originalParent = parent;
        const oldName = folder.name;
        if (!(await destinationParent.isSameEntry(parent)) || name !== oldName) {
          entry.transfer={parent:destinationParent,name,recycled:recycle};
          await this.put('runs',entry);
          const moved = await relocateRun(parent, folder, destinationParent, name, entry.id);
          entry.folder = moved;
          entry.parent = destinationParent;
          entry.recycled = recycle;
          delete entry.transfer;
          await this.put('runs',entry);
        }
        const status = entry.files['status.json'];
        if (action === 'save' || action === 'edit') {
          status.archive_description = proposal.description;
          entry.run.title = proposal.description;
          if (action === 'edit') {
            const label = {notes:notes.trim(), original_folder:entry.files['工作台标注.json']?.original_folder || oldName};
            entry.files['工作台标注.json'] = label;
            await writeManifest(entry.folder, {'工作台标注.json':label});
          }
          await writeManifest(entry.folder, {'status.json':status});
          entry.run.saved = true;
        }
        if (recycle || restore) entry.recycled = recycle;
        await this.put('runs', entry);
        await this.clearJournal(entry.id);
        return {run:entry.run};
      }));
  }
  async discover(project,onDenied=()=>{}) {
    if(!project)return;
    const readable=async h=>{
      const allowed=await h.queryPermission({mode:'read'})==='granted';
      if(!allowed)onDenied(h);
      return allowed;
    };
    const rootAccess=await readable(project.root),archiveAccess=await readable(project.archive);
    const rules=desktop.historyDiscovery, visited=new Set();
    const scan=async (folder,parent,relative,anchor=false) => {
      const parts=(rootAccess && await project.root.resolve(folder)) ||
        ['@archive',...(archiveAccess && await project.archive.resolve(folder) || relative)];
      const location=JSON.stringify(parts);
      if(visited.has(location))return;
      visited.add(location);
      const handles=new Map();
      for await(const h of folder.values())handles.set(h.name,h);
      const get = async name => {
        try { return JSON.parse(await (await (await folder.getFileHandle(name)).getFile()).text()); }
        catch (e) { if (e.name === 'NotFoundError' || e instanceof SyntaxError) return {}; throw e; }
      };
      const req = handles.has('request.json') ? await get('request.json') : {}, id = req.id;
      if (!/^[a-f0-9]{32}$/.test(id || '') || !req.created_at || !req.project || !req.algorithm_label) {
        if (folder.name.startsWith('.pending-')) return;
        let file;
        if (!anchor && handles.get('samples.csv')?.kind === 'file') {
          const h=handles.get('samples.csv'), prefix=await (await h.getFile()).slice(0,65536).text();
          if(prefix.trim().split('\n').length>1) file=h;
        }
        file ||= !anchor && rules.reports.map(name=>handles.get(name)).find(h=>h?.kind==='file');
        if (file) {
          const stat=await file.getFile(), key='native:'+project.id+':'+parts.join('/');
          const kind=file.name==='samples.csv'?2:3, label=await get('工作台标注.json');
          let details={};
          for(const n of rules.metadata)if(handles.has(n)){details=await get(n);if(Object.keys(details).length)break;}
          const source=kind===2?'项目采集':details.profile==='demo'?'合成自检':'项目分析';
          const entry=this.entries.find(e=>e.id===key)||{id:key,run:{}};
          Object.assign(entry,{folder,parent,raw:file.name,materialized:true,files:{'工作台标注.json':label}});
          Object.assign(entry.run,{id:key,project_id:project.id,kind,saved:true,imported:true,title:label.title||folder.name,
            created_at:new Date(stat.lastModified).toISOString(),status:rules.states[details.status||details.state]||'已有文件',source});
          if(!this.entries.includes(entry))this.entries.push(entry);
          await this.put('runs',entry);
        }
        const config=handles.has('config.json') && await get('config.json');
        for(const child of handles.values()) {
          if(child.kind!=='directory'||(child.name.startsWith('.')&&!child.name.startsWith('.pending-'))||rules.skip.includes(child.name)
              || child.name==='传感器标定' || (config?.profile==='demo' && ['raw','pilot'].includes(child.name)))continue;
          await scan(child,folder,[...relative,child.name]);
        }
        return;
      }
      const old = this.entries.find(e => e.id === id);
      if (old && (old.run.project_id !== project.id || old.run.status === 'running' || (!old.run.saved && folder.name.startsWith('.pending-')))) return;
      if (!old && req.workspace?.id && req.workspace.id !== project.id) {
        const known = this.projects.find(p => p.id === req.workspace.id);
        if (known && known !== project) return;
        const owners = await Promise.all(this.projects.map(p => p.archive.isSameEntry(project.archive)));
        if (!known && owners.filter(Boolean).length > 1 && req.project_label !== project.name) return;
      }
      const status = await get('status.json'), label = await get('工作台标注.json'), live = await get('live.json');
      if (status.state === 'running') return;
      const pending = folder.name === '.pending-' + id;
      const entry = old || {id, native:true, materialized:true, run:{}};
      Object.assign(entry.run, {id, project_id:project.id, status:status.state || 'complete', saved:!pending,
        title:label.title || status.archive_description || (!pending && !/^[a-f0-9]{32}$/.test(folder.name) &&
          folder.name.replace(/^\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_/u,'')) || req.archive_naming?.description || req.scenario_label,
        source:req.project === 'controller-sim' ? 'simulation' : 'uno-r4', created_at:req.created_at,
        algorithm_label:req.algorithm_label, stop_confirmed:live.stop_confirmed ?? status.stop_confirmed ?? false,
        message:status.error || status.message || ''});
      Object.assign(entry,{folder, parent, files:{...entry.files, 'request.json':req,'status.json':status,'工作台标注.json':label}});
      if (!old) this.entries.push(entry);
      await this.put('runs',entry);
    };
    if(archiveAccess)await scan(project.archive,project.archive,[],await project.archive.isSameEntry(project.root));
    if(!rootAccess)return;
    for (const parts of rules.roots) {
      let folder=project.root;
      try {for(const name of parts)folder=await folder.getDirectoryHandle(name);}
      catch(e){if(e.name==='NotFoundError' || e.name==='TypeMismatchError')continue;throw e;}
      await scan(folder,project.root,parts,await folder.isSameEntry(project.root));
    }
  }
  async command(action, args) {
    if (action === 'project') return this.register(args.name);
    if (action === 'history') return this.history(args);
    if (['save','edit','recycle','restore','defer'].includes(action))
      return this.editRun(this.entries.find(e => e.id === args.run_id && e.run.project_id === args.project_id),
        action, args.description, args.notes);
    if (['pause','zero','pumps','targets'].includes(action)) {
      if (!this.operation || args.run_id !== this.operation.entry?.id) throw new Error('运行已变化，请核对当前记录。');
      return this.operation.control(action, args);
    }
    if (action === 'stop' || (action === 'sensor-watch' && !args.enabled)) {
      if (action === 'stop' && this.operation?.entry?.id !== args.run_id) throw new Error('运行已变化，请重新核对。');
      this.operation?.stop();
      return {};
    }
    if (action === 'sensor-watch' && this.operation?.mode === 'sensors' && this.sensors.port === args.port) return {};
    if (this.operation || this.nativePort) throw new Error('本机串口正在使用。');
    const port = [...this.ports].find(([,item]) => item.id === args.port)?.[0];
    if (!port && !(action === 'start' && args.external && args.port === 'SIM')) throw new Error('请重新选择本机串口。');
    const project = this.projects.find((p) => p.id === args.project_id);
    if (action === 'start' && !project) throw new Error('请先登记本机项目。');
    if (action !== 'start' && action !== 'sensor-watch') throw new Error('未知的本机操作。');
    const op = new BrowserOperation(this, port, action === 'start' ? 'run' : 'sensors', args, project);
    this.operation = op;
    try {
      if(args.external){op.progress='正在检查项目归档权限…'; this.changed();}
      if (project && await project.archive.requestPermission({ mode:'readwrite' }) !== 'granted')
        throw new Error('请允许浏览器写入本项目的归档目录。');
      if(op.cancelled) throw Error(op.reason);
      if (action === 'start' && args.external) {
        const catalog = this.catalogs.get(project.id), choice = catalog?.rows[catalog.current];
        if (!choice) throw new Error('请先选择本机 Python 算法文件。');
        if (choice.error) throw new Error(choice.error);
        op.progress='正在读取算法和项目模块…'; this.changed();
        op.python = this.takePython(log => op.localLog(log));
        await op.python.load(project, choice.handle);
        if (op.python.digest !== choice.digest) throw new Error('算法自选择后已修改，请点「刷新」确认当前版本。');
        op.progress='正在导入算法和依赖…'; this.changed();
        await op.python.call('load',{entry:op.python.entry,numpy:op.python.numpy});
        op.progress='正在启动实验…'; this.changed();
        op.args = {...args, algorithm:op.python.description(choice.variant)};
        delete op.args.external;
        op.algorithmFile = choice.handle.name;
      }
      if (this.closed || op.cancelled) throw new Error(op.reason || '账号已退出。');
      return await op.begin();
    } catch (error) {
      await op.finish(null, error.message);
      if(op.reason)throw Error(op.reason);
      throw error;
    }
  }
  dispose() {
    this.closed = true;
    this.idlePython?.close();
    BrowserPython.releaseFrame();
    navigator.serial?.removeEventListener('connect', this.portChange);
    navigator.serial?.removeEventListener('disconnect', this.portChange);
    window.removeEventListener('pagehide', this.pageHide);
    if (this.operation) {
      const op = this.operation;
      op.interrupt('账号已退出，未取得最终停泵回执。');
      op.finished.promise.finally(() => this.db?.close());
    } else this.db?.close();
  }
}

class BrowserOperation {
  constructor(device, port, mode, args, project) {
    Object.assign(this, { device, port, mode, args, project });
    this.zeroPrecheck=!!args.zero_before_start;
    this.started = serialDeferred();
    this.started.promise.catch(() => {});
    this.finished = serialDeferred();
    this.events = this.disk = Promise.resolve();
    this.sample = 0;
    this.pendingSamples = 0;
    this.controlSequence = 0;
    this.controls = new Map();
  }
  async begin() {
    if(this.port && this.project) {
      const owners=await Promise.all(this.device.projects.map(p=>p.archive.isSameEntry(this.project.archive)));
      this.sharedCalibration=owners.filter(Boolean).length>1;
    }
    const ws = this.ws = new WebSocket(location.origin.replace(/^http/, 'ws') + '/api/browser-serial');
    ws.onopen = () => {
      this.send({ op:'begin', mode:this.mode, args:this.args, name:this.project?.name,sharedCalibration:this.sharedCalibration });
      this.heartbeat = setInterval(() => this.send({ op:'alive' }), 650);
    };
    ws.onmessage = ({data}) => {
      this.events = this.events.then(() => this.message(JSON.parse(data))).catch((e) => this.interrupt(e.message));
    };
    ws.onclose = () => {
      this.events = this.events.finally(() => this.finish(null, '串口与总机的连接已断开，未取得最终停泵回执。'));
    };
    ws.onerror = () => this.interrupt('无法连接串口服务，请核对登录状态、网址证书以及其他标签页的串口占用。');
    return this.started.promise;
  }
  send(msg) {
    if (this.ws?.readyState === WebSocket.OPEN) this.ws.send(JSON.stringify(msg));
  }
  async calibrationFiles() {
    for (const project of this.device.projects) {
      if (await project.archive.queryPermission({mode:'read'})!=='granted')continue;
      let root;
      try {root=await project.archive.getDirectoryHandle('传感器标定');}
      catch(e){if(e.name==='NotFoundError')continue;throw e;}
      const same=await project.archive.isSameEntry(this.project.archive);
      const done=this.calibrationRounds ||= new Set();
      for await(const round of root.values()) {
        if(round.kind!=='directory'||!/^[0-9a-f]{32}$/.test(round.name)||done.has(round.name))continue;
        const draft=await existingFile(round,'draft.json');
        if(!draft)continue;
        let meta;try{meta=JSON.parse(await draft.text());}catch(e){if(e instanceof SyntaxError)continue;throw e;}
        if(meta?.id!==round.name || !(meta.project_id===this.project.id || (!meta.project_id && same && !this.sharedCalibration)))continue;
        done.add(round.name);
        for(const file of [draft,await existingFile(round,'report.json')]) {
          if(!file)continue;
          for(let offset=0;offset<file.size;offset+=8192) {
            if(this.ws.readyState!==WebSocket.OPEN||this.cancelled)throw Error('读取标定资料时本轮已结束。');
            while(this.ws.bufferedAmount>131072 && this.ws.readyState===WebSocket.OPEN)
              await new Promise(resolve=>setTimeout(resolve,10));
            const bytes=new Uint8Array(await file.slice(offset,offset+8192).arrayBuffer());
            this.send({op:'calibration',round:round.name,name:file.name,offset,last:offset+bytes.length===file.size,bytes:b64Bytes(bytes)});
          }
        }
      }
    }
  }
  async prepare(msg) {
    if (this.device.closed || this.ending || this.cancelled) throw new Error('本次串口连接已取消。');
    if (this.mode === 'run') {
      const run = msg.run, locked = serialDeferred();
      this.lockTask = navigator.locks.request(this.device.lockName(run.id), async () => {
        locked.resolve();
        await this.finished.promise;
      });
      await locked.promise;
      const folder = await this.project.archive.getDirectoryHandle('.pending-' + run.id, { create:true });
      this.entry = { id:run.id, run, folder, files:msg.files, columns:msg.columns, native:msg.native };
      if (this.python) {
        msg.files['request.json'].algorithm_origin = this.algorithmFile;
        await writeLocalFile(folder, 'controller_source.py', this.python.source);
        await writeLocalFile(folder, 'algorithm.log', '');
        if(this.importLog)this.localLog(this.importLog);
      }
      await writeManifest(folder, msg.files);
      const header = msg.columns.join(',') + '\r\n';
      if (!msg.native) await writeLocalFile(folder,'samples.csv',header);
      await this.device.put('runs', this.entry);
      this.device.entries.push(this.entry);
      openLive(this.entry);
      this.device.samples = [];
      if (!msg.native) {
        const handle = await folder.getFileHandle('samples.csv');
        this.stream = await handle.createWritable();
        await this.stream.write(header);
      }
    }
    if (this.device.closed || this.cancelled || this.ws.readyState !== WebSocket.OPEN) throw new Error('串口连接已取消。');
    if (this.port && this.project) await this.calibrationFiles();
    if (this.port) await this.openPort();
    if (this.device.closed || this.cancelled || this.ws.readyState !== WebSocket.OPEN) throw new Error('串口连接已取消。');
    if (this.mode === 'sensors') this.device.sensors = { port:this.args.port, samples:[], error:'' };
    this.send({ op:'ready' });
    if (this.port) this.reading = this.read();
    this.started.resolve({ run_id:this.entry?.id });
    this.device.changed();
  }
  async openPort() {
    await this.port.open({ baudRate:115200, bufferSize:32768 });
    this.opened = true;
    await this.port.setSignals({ dataTerminalReady:true, requestToSend:false });
    this.reader = this.port.readable.getReader();
    this.writer = this.port.writable.getWriter();
  }
  async closePort() {
    this.reconnecting = true;
    try {
      await this.reader?.cancel().catch(() => {});
      await this.reading;
      this.reader?.releaseLock();
      this.writer?.releaseLock();
      this.reader = this.writer = null;
      if (this.opened) await this.port.close();
      this.opened = false;
    } finally { this.reconnecting = false; }
  }
  control(kind, {run_id, ...args}) {
    if (this.ending || this.cancelled) throw new Error('本轮正在结束。');
    const seq = ++this.controlSequence, receipt = serialDeferred();
    this.controls.set(seq, receipt);
    this.send({op:'control', kind, seq, id:run_id, args});
    return receipt.promise;
  }
  async read() {
    try {
      while (!this.ending) {
        const { value, done } = await this.reader.read();
        if (done) {
          if (!this.ending && !this.reconnecting) throw new Error('USB 串口已断开。');
          break;
        }
        if (this.ws.readyState === WebSocket.OPEN && value?.length) {
          if (this.ws.bufferedAmount > 65536) throw new Error('串口网络传输积压。');
          this.ws.send(value);
        }
      }
    } catch (error) {
      if(this.ending || this.reconnecting)return;
      const detail=error.name+' · '+error.message;
      if(this.zeroPrecheck && this.ws.readyState===WebSocket.OPEN){
        this.send({op:'read_error',detail});
      }else this.interrupt('USB 串口读取中断。'+detail);
    }
  }
  persist(task) {
    if (++this.pendingSamples > 64) this.localFailure('本机存储积压。');
    this.disk = this.disk.then(task).catch((e) => this.localFailure(e.message)).finally(() => this.pendingSamples--);
  }
  localFailure(reason) {
    if (this.diskError) return;
    this.diskError = '本机归档写入失败。' + reason;
    this.send({ op:'failed' });
  }
  localLog(log) {
    if (!this.entry && log) this.importLog=((this.importLog||'')+log).slice(-65536);
    if (this.entry && log) this.journal({'algorithm.log':log});
  }
  journal(chunks, batch) {
    const n = this.sample++;
    this.persist(async () => {
      await this.device.put('samples', {id:this.entry.id, n, chunks});
      if (batch) this.send({op:'archived',batch});
    });
  }
  async runPython(msg) {
    try {
      const init = msg.action === 'initialize', frame = msg.payload;
      const value = await this.python.call(init ? 'prepare' : 'step',
        init ? {entry:this.python.entry,model:frame} : frame, msg.timeout_ms);
      this.send({op:'python', seq:msg.seq, value:init ? value :
        {run_id:frame.run_id, sample_index:frame.sample_index, revision:frame.revision, inputs:value}});
    } catch (error) {
      if (!this.ending && !this.cancelled) {
        const detail=algorithmError(error);
        if(this.entry)this.entry.algorithmError=detail;
        notify(detail,true);
      }
      this.localLog(error.message + '\n');
      this.send({op:'python', seq:msg.seq, error:true});
    }
  }
  async message(msg) {
    if (this.ending) return;
    const d = this.device;
    if (msg.op === 'prepare') return this.prepare(msg);
    if (msg.op === 'python') {
      // Keep reading the board and accepting a stop while Python computes in its worker.
      this.runPython(msg).catch(e => this.interrupt(e.message));
    } else if (msg.op === 'control') {
      const action = this.controls.get(msg.seq);
      this.controls.delete(msg.seq);
      if (msg.ok) action?.resolve({}); else action?.reject(new Error(msg.error));
    } else if (msg.op === 'close_port' || msg.op === 'open_port') {
      if (msg.op === 'close_port') await this.closePort();
      else { await this.openPort(); this.reading = this.read(); }
      this.send({op:'written', seq:msg.seq});
    } else if (msg.op === 'archive') {
      const entry = this.entry;
      feedLive(entry.id,msg.documents,msg.chunks,null,msg.signals);
      if (msg.documents['request.json'] && this.algorithmFile)
        msg.documents['request.json'].algorithm_origin = this.algorithmFile;
      Object.assign(entry.files, msg.documents);
      if (msg.documents['live.json']?.phase) entry.run.phase = msg.documents['live.json'].phase;
      const csv = msg.chunks['samples.csv'];
      if (csv) for (const line of csv.trimEnd().split(/\r?\n/)) {
        const values = line.split(',');
        if (!this.nativeColumns) { this.nativeColumns = values; continue; }
        const row = {};
        values.forEach((v,i) => { if (v && Number.isFinite(Number(v))) row[this.nativeColumns[i]] = Number(v); });
        if (this.firstMs === undefined) this.firstMs = row.board_ms;
        row.t_s = (row.board_ms - this.firstMs) / 1000;
        d.samples.push(row);
        if (d.samples.length > 2500) d.samples.shift();
      }
      if (Object.keys(msg.documents).length) this.persist(() => d.put('runs', entry));
      this.journal(msg.chunks, msg.batch);
      if (csv || msg.documents['live.json']) d.changed();
    } else if (msg.op === 'write') {
      if (this.cancelled && msg.data !== 'S\n') {
        this.send({ op:'skipped', seq:msg.seq });
        return;
      }
      if (!msg.query) this.zeroPrecheck=false;
      if (msg.arm || msg.data==='INIT EMPTY\n') this.armed = true;
      await this.writer.write(new TextEncoder().encode(msg.data));
      this.send({ op:'written', seq:msg.seq });
    } else if (msg.op === 'sample') {
      const rows = this.mode === 'run' ? d.samples : d.sensors.samples;
      rows.push(msg.row);
      if (rows.length > 60) rows.shift();
      if (this.entry) {
        const row = { ...msg.row }, n = this.sample++;
        for (const [ch,v] of Object.entries(this.args.targets_cm)) row['target_' + ch + '_cm'] = v;
        this.persist(async () => {
          await d.put('samples', {id:this.entry.id, n, row});
          await this.stream.write(sampleLine(this.entry.columns,row));
        });
      }
      d.changed();
    } else if (msg.op === 'board') {
      this.entry.files['board.json'] = msg.data;
      this.persist(async () => {
        await d.put('runs',this.entry);
        await writeManifest(this.entry.folder, {'board.json':msg.data});
      });
    } else if (msg.op === 'end') {
      if (msg.run?.stop_confirmed) this.armed = false;
      await this.finish(msg, msg.error || '');
    } else if (msg.op === 'error') {
      this.interrupt(msg.message);
    }
  }
  stop() {
    this.cancelled = true;
    this.send({op:'stop'});
  }
  interrupt(reason) {
    if (this.ending) return;
    this.cancelled = true;
    this.reason = reason;
    this.send({op:'failed'});
    if (this.armed && this.writer && !this.emergency) {
      this.emergency = this.writer.write(new TextEncoder().encode('S\n')).catch(() => {});
    }
    this.ws?.close();
    if (!this.ws) this.finish(null, reason);
  }
  async finish(msg, reason) {
    if (this.ending) return this.finished.promise;
    this.ending = true;
    const d = this.device;
    reason = this.reason || reason;
    clearInterval(this.heartbeat);
    for (const receipt of this.controls.values()) receipt.reject(new Error('本轮运行已结束。'));
    this.controls.clear();
    this.python?.close();
    this.started.reject(new Error(reason || '串口操作已结束。'));
    try {
      if (this.armed && this.writer && !this.emergency)
        this.emergency = this.writer.write(new TextEncoder().encode('S\n')).catch(() => {});
      if (this.reader) await this.reader.cancel().catch(() => {});
      if (this.reading) await this.reading;
      this.reader?.releaseLock();
      if (this.emergency) await this.emergency;
      this.writer?.releaseLock();
      if (this.opened) await this.port.close().catch(() => {});
      this.ws?.close();
      await this.disk;
      if (this.entry) {
        const entry = this.entry;
        if (msg?.run) { entry.run = msg.run; Object.assign(entry.files, msg.files); }
        else interruptedRecord(entry, reason || '未取得板端停泵确认。');
        await d.put('runs',entry);
        if (this.diskError) throw new Error(this.diskError);
        if (entry.native) await d.saveNative(entry, entry.folder);
        else {
          if (!this.stream) throw new Error('采样文件未完成。');
          await this.stream.close();
          this.stream = null;
        }
        await writeManifest(entry.folder,entry.files);
        entry.materialized = true;
        await d.put('runs',entry);
        await d.clearJournal(entry.id).catch(() => {});
      }
    } catch (error) {
      if (this.entry) {
        const entry = this.entry;
        entry.run.saved = false;
        if (entry.run.status === 'running') interruptedRecord(entry, reason || '采集中断。');
        entry.run.message += ' 归档待保存。' + error.message;
        await d.put('runs',entry).catch(() => {});
      }
      await this.stream?.abort().catch(() => {});
    } finally {
      if (this.mode === 'sensors') d.sensors = {port:'', samples:[], error:reason};
      if (d.operation === this) d.operation = null;
      this.finished.resolve();
      if (!d.closed) {
        d.changed();
        if (this.entry) {feedLive(this.entry.id,null,null,this.entry.run);d.onDraft?.(this.entry);}
      }
    }
  }
}
