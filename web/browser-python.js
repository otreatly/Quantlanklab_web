'use strict';

class BrowserPython {
  static runtimeFrame() {
    if (!this.frame) {
      const frame=this.frame=document.createElement('iframe');
      frame.hidden=true; frame.sandbox='allow-scripts'; frame.src='/python-frame.html'; frame.title='本机 Python';
      this.ready=new Promise((resolve,reject)=>{
        frame.onload=()=>resolve(frame);
        frame.onerror=()=>reject(Error('本机 Python 环境加载失败，请刷新后重试。'));
      });
      document.body.append(frame);
    }
    return this.ready;
  }
  static releaseFrame() {
    this.frame?.remove(); this.frame=this.ready=null;
  }
  constructor(onLog = () => {}) {
    this.onLog = onLog;
    this.sequence = 0;
    const channel = new MessageChannel();
    this.port = channel.port1;
    BrowserPython.runtimeFrame().then(frame=>{
      if(!this.closed && frame.isConnected) frame.contentWindow.postMessage('connect','*',[channel.port2]);
    }).catch(e=>this.close(e));
    this.port.onmessageerror = () => this.close(new Error('本机 Python 通信失败，请刷新后重试。'));
    this.port.onmessage = ({data}) => {
      const task = this.pending;
      if (data.fatal) { this.close(new Error(data.fatal)); return; }
      if (!task) return;
      if (data.id !== task.id) return;
      this.pending = null;
      clearTimeout(task.timer);
      try {
        if (data.log) this.onLog(data.log);
        if (data.error) throw new Error(data.error);
        task.resolve(data.value);
      } catch (e) { task.reject(e); }
    };
  }
  call(op, data, timeout = 30000) {
    if (this.closed || this.pending) return Promise.reject(this.failure || new Error('本机 Python 已关闭或正在计算。'));
    return new Promise((resolve, reject) => {
      const id = ++this.sequence;
      const timer = setTimeout(() => this.close(new Error(['file','inspect'].includes(op) ? '读取算法超时，请检查局域网连接后点「刷新」。' :
        op === 'load' ? '导入算法和依赖超时，请检查模块顶层的计算。' : '本机算法计算超时，已结束这次 Python 运行。')), timeout);
      this.pending = {id, timer, resolve, reject};
      this.port.postMessage({id, op, data});
    });
  }
  close(error = new Error('本机算法已结束。')) {
    if (this.closed) return;
    this.closed = true;
    this.failure = error;
    if (this.pending) { clearTimeout(this.pending.timer); this.pending.reject(error); this.pending = null; }
    this.port.postMessage({close:true});
    this.port.close();
  }
  async load(project, handle) {
    const example = handle instanceof File;
    const relative = example ? null : await project.root.resolve(handle);
    this.entry = relative ? '/project/' + relative.join('/') : '/selected/' + handle.name;
    const source = await (example ? handle : await handle.getFile()).arrayBuffer();
    this.source = source;
    const files = new Set(), queued = new Set();
    const entryDirectory = relative?.slice(0,-1) || [];
    const queue = [{path:this.entry, bytes:source}];
    const roots = [entryDirectory, []];
    this.numpy = false;
    const identifier = /^[\p{L}_][\p{L}\p{N}_]*$/u;
    const getModule = async (parts) => {
      const filename = '/project/' + parts.join('/');
      if (queued.has(filename) || files.has(filename)) return;
      queued.add(filename);
      let folder = project.root;
      try {
        for (const name of parts.slice(0,-1)) folder = await folder.getDirectoryHandle(name);
        const file = await (await folder.getFileHandle(parts.at(-1))).getFile();
        queue.push({path:filename, bytes:await file.arrayBuffer()});
      } catch (e) {
        if (e.name !== 'NotFoundError' && e.name !== 'TypeMismatchError') throw e;
      }
    };
    for (let i = 0; i < queue.length; i++) {
      const item = queue[i];
      if (files.has(item.path)) continue;
      files.add(item.path);
      const metadata = await this.call('file', {...item, entry:i === 0});
      if (i === 0) {
        if (!metadata.synchronous_step) throw new Error('所选文件需要定义同步函数 step(model, observation, state)。');
        Object.assign(this, BrowserPython.declaration(metadata,handle.name));
        this.digest = metadata.digest;
      }
      for (const name of new Set(metadata.imports)) {
        const dots = name.match(/^\.*/)[0].length;
        const parts = name.slice(dots).split('.');
        if (!parts.every(p => identifier.test(p))) continue;
        if (!dots && parts[0] === 'numpy') { this.numpy = true; continue; }
        const here = item.path.split('/').slice(2,-1);
        if (dots && (!item.path.startsWith('/project/') || dots > here.length + 1)) continue;
        const bases = dots ? [here.slice(0, here.length - dots + 1)] : roots;
        for (const base of bases) {
          for (let level = 1; level <= parts.length; level++) {
            await getModule([...base, ...parts.slice(0,level), '__init__.py']);
            await getModule([...base, ...parts.slice(0,level-1), parts[level-1] + '.py']);
          }
        }
      }
    }
    return this;
  }
  static declaration(metadata,filename) {
    const info = metadata.info;
    if (!info || typeof info !== 'object' || Array.isArray(info) ||
        Object.keys(info).some(k => !['name','observes','variants'].includes(k))) throw Error('ALGORITHM 声明无效。');
    const validName = name => typeof name === 'string' && name.trim() && name.length <= 80;
    const name = info.name ?? filename.slice(0,-3), variants = info.variants ?? {};
    if (!validName(name) || !variants || typeof variants !== 'object' || Array.isArray(variants) ||
        Object.entries(variants).some(([id,title]) => !validName(id) || !validName(title))) throw Error('请核对 ALGORITHM 的名称和模式。');
    const observes = info.observes ?? desktop.controllerInterface.defaultObservations;
    if (!Array.isArray(observes) || new Set(observes).size !== observes.length ||
        observes.some(key => !desktop.controllerInterface.observations.includes(key))) throw Error('observes 含有重复或无效的观测通道。');
    return {choices:Object.keys(variants).length ? Object.entries(variants) : [['',name]], observes};
  }
  description(variant) {
    const selected = this.choices.find(([id]) => id === variant);
    if (!selected) throw new Error('所选算法模式已变化，请重新选择。');
    return {name:selected[1], variant, source_sha256:this.digest, observes:this.observes};
  }
}
