'use strict';

// A reload can finish before the old page's keepalive close reaches the publisher.
const nativeTabKey = (() => {
  const key='tank-view-tab';
  const previous=sessionStorage.getItem(key);
  if (previous && performance.getEntriesByType('navigation')[0]?.type==='reload') return previous;
  const id=crypto.randomUUID().replaceAll('-','');
  sessionStorage.setItem(key,id);
  return id;
})();

// The private Tk interpreter supplies placement, states, captions and graphics for each visible widget.
const nativeColor = value => ({SystemButtonFace:'#f0f0f0',SystemWindow:'#ffffff',SystemWindowText:'#161616',
  SystemButtonText:'#161616',SystemHighlight:'#0078d4',SystemGrayText:'#707070',SystemButtonHighlight:'#ffffff'}[value] || value);
function nativeFont(font) {
  if (!Array.isArray(font)) return '13px "Microsoft YaHei UI", sans-serif';
  const [family,size,weight,slant] = font;
  return (slant === 'italic' ? 'italic ' : '') + (weight === 'bold' ? 'bold ' : '') +
    (size < 0 ? -size + 'px' : size + 'pt') + ' "' + family.replaceAll('"','') + '",sans-serif';
}
function drawTk(canvas, row) {
  const ratio = Math.min(3,window.devicePixelRatio || 1);
  canvas.width = Math.max(1,Math.round(row.w*ratio)); canvas.height = Math.max(1,Math.round(row.h*ratio));
  const c = canvas.getContext('2d'); c.scale(ratio,ratio);
  for (const item of row.items || []) {
    if (item.state === 'hidden') continue;
    const xy=item.xy, [x,y,x2,y2]=xy;
    c.save(); c.beginPath(); c.lineWidth=Number(item.width)||1;
    c.setLineDash((item.dash?.match(/\d+/g)||[]).map(Number));
    c.strokeStyle=nativeColor(item.type==='line' ? item.fill : item.outline) || 'black';
    c.fillStyle=nativeColor(item.fill)||'black';
    if (item.type==='text') {
      c.font=nativeFont(item.font);
      const anchor=item.anchor||'center';
      c.textAlign=anchor.includes('w')?'left':anchor.includes('e')&&anchor!=='center'?'right':'center';
      const lines=(item.text||'').split('\n'), line=c.measureText('国').width*1.24;
      c.textBaseline='middle';
      const start=anchor.includes('n')&&anchor!=='center'?y+line/2:anchor.includes('s')?y-(lines.length-.5)*line:y-(lines.length-1)*line/2;
      lines.forEach((v,i)=>c.fillText(v,x,start+i*line));
    } else {
      if (item.type==='line'||item.type==='polygon') {
        c.moveTo(x,y);
        for (let i=2;i<xy.length;i+=2)c.lineTo(xy[i],xy[i+1]);
        if (item.type==='polygon')c.closePath();
      } else if (item.type==='rectangle') c.rect(x,y,x2-x,y2-y);
      else if (item.type==='oval'||item.type==='arc') {
        const start=item.type==='arc'?-Number(item.start)*Math.PI/180:0;
        const end=item.type==='arc'?start-Number(item.extent)*Math.PI/180:2*Math.PI;
        c.ellipse((x+x2)/2,(y+y2)/2,Math.abs(x2-x)/2,Math.abs(y2-y)/2,0,start,end,item.type==='arc');
      }
      if (item.fill && item.type!=='line') c.fill();
      if (item.type==='line'||item.outline) c.stroke();
    }
    c.restore();
  }
}
function b64Bytes(bytes) {
  let text='';
  for (let i=0;i<bytes.length;i+=8192) text+=String.fromCharCode(...bytes.subarray(i,i+8192));
  return btoa(text);
}
function widgetPoint(el,e) {
  const b=el.getBoundingClientRect();
  return {x:Math.round((e.clientX-b.left)*el.offsetWidth/b.width),y:Math.round((e.clientY-b.top)*el.offsetHeight/b.height)};
}
class WorkbenchView {
  constructor(kind,host,owner) {
    this.kind=kind; this.host=host; this.owner=owner;
    this.id=crypto.randomUUID().replaceAll('-',''); this.nodes=new Map();
    this.surface=document.createElement('div');this.surface.className='native-surface';
    this.surface.tabIndex=0;
    const space=event=>{
      if(state.page!=='calibration'||event.key!==' '||event.repeat) return;
      const el=event.target.closest('[data-native]') || this.surface.firstElementChild;
      if(!el||(!el._space && /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(el.tagName)))return;
      event.preventDefault();
      this.wake({event:{id:el.dataset.native,kind:event.type==='keydown'?'spaceDown':'spaceUp',when:event.timeStamp}});
    };
    this.surface.addEventListener('keydown',space);this.surface.addEventListener('keyup',space);
    this.mainHost=host;this.mainSurface=this.surface;this.mainNodes=this.nodes;
    this.fileVersions=new Map();this.fileTransfers=new Map();this.liveFrames=[];this.inModal=false;
    this.host.replaceChildren(this.surface);
    this.jobs=[];this.running=false;this.dead=false;this.revision='';
    this.usbQueue=[];this.usbSize=0;this.serial={};this.calFolders=new Map();
    this.sendChain=Promise.resolve();this.loadedRounds=new Set();
    this.pageHide=()=>{fetch('/api/view',{method:'POST',keepalive:true,credentials:'same-origin',
      headers:{'Content-Type':'application/json','X-Workbench':'1'},body:JSON.stringify({view:this.id,action:'close',data:{}})}).catch(()=>{});};
    window.addEventListener('pagehide',this.pageHide);
  }
  api(action,data) {
    if (this.dead) return Promise.reject(Error('窗口已关闭。'));
    const reading=action==='upload'||(action==='open' && data.mode==='plot')||data.recordReady;
    const request=this.sendChain.then(()=>api('/api/view',{view:this.id,action,data},reading?120000:15000));
    this.sendChain=request.catch(()=>{});
    return request;
  }
  size() {
    return {width:Math.max(320,Math.round(this.mainHost.clientWidth||window.innerWidth)),
      height:Math.max(240,this.mainHost.clientHeight || window.innerHeight),
      plotWidth:Math.max(240,Math.floor(innerWidth*.96)-38),plotHeight:Math.max(220,Math.floor(innerHeight*.96)-104)};
  }
  async file(handle,path,record,replay=false,firstRow=false) {
    const file=handle?await handle.getFile():null,key=record && JSON.stringify([record,replay,path]);
    const stamp=file && file.size+'/'+file.lastModified;
    while(key && this.fileTransfers.has(key)){
      await this.fileTransfers.get(key);
      if(this.dead)return;
    }
    const cached=key && this.fileVersions.get(key);
    if(key && ((cached??null)===stamp || (firstRow && cached==='first:'+stamp)))return;
    const transfer=(async()=>{
      let content=file;
      if(file && firstRow){
        // The original result preview reads the ADC header and its first sample to align both clocks.
        const bytes=new Uint8Array(await file.slice(0,65536).arrayBuffer());
        const header=bytes.indexOf(10),end=header<0?-1:bytes.indexOf(10,header+1);
        if(end>=0 && end+1<file.size)content=file.slice(0,end+1);
      }
      if(!file){
        await this.api('upload',{file:path,record,replay,missing:true});
      }else for(let offset=0;offset<content.size||offset===0;offset+=262144){
        const bytes=new Uint8Array(await content.slice(offset,offset+262144).arrayBuffer());
        await this.api('upload',{file:path,record,replay,offset,bytes:b64Bytes(bytes),final:offset+bytes.length===content.size});
      }
      if(key)this.fileVersions.set(key,content===file?stamp:'first:'+stamp);
    })();
    if(key)this.fileTransfers.set(key,transfer);
    try{await transfer;}finally{if(key && this.fileTransfers.get(key)===transfer)this.fileTransfers.delete(key);}
  }
  async loadReport(id,name){
    for(const key of new Set([state.projectId,...this.owner.projects.map(p=>p.id),'local'].filter(Boolean))){
      try{
        const round=await (await this.calRoot(key,false)).getDirectoryHandle(id);
        await this.file(await round.getFileHandle(name),[key,id,name]);
        for await(const h of round.values())if(/^segment-\d+\.jsonl$/.test(h.name))await this.file(h,[key,id,h.name]);
        this.wake({openReport:[key,id,name]});return;
      }catch(e){if(!['NotFoundError','NotAllowedError'].includes(e.name))throw e;}
    }
    throw Error('本机归档中没有这份标定报告。');
  }
  async calRoot(key,create) {
    let root;
    if (key==='local') {
      const opfs=await navigator.storage.getDirectory();
      root=await opfs.getDirectoryHandle('tank-calibration-'+this.owner.account,{create:true});
    } else {
      const project=this.owner.projects.find(p=>p.id===key);
      if (!project) throw Error('本机归档项目已变化。');
      root=project.archive;
    }
    return root.getDirectoryHandle('传感器标定',{create});
  }
  async loadCalibration() {
    for (const key of ['local', ...this.owner.projects.map(p=>p.id)]) {
      let root;
      try { root=await this.calRoot(key,false); }
      catch(e){if (['NotFoundError','NotAllowedError'].includes(e.name)) continue; throw e;}
      for await (const round of root.values()) {
        if (round.kind!=='directory'||!/^[a-f0-9]{32}$/.test(round.name)) continue;
        for await (const file of round.values()) {
          if (file.kind==='file' && !file.name.endsWith('.jsonl') && /^(draft\.json|report\.json|segment-\d+\.jsonl|[a-zA-Z_-]+-\d+\.json)$/.test(file.name))
            await this.file(file,[key,round.name,file.name]);
        }
      }
    }
  }
  async persist(part) {
    const [key,id,name]=part.file;
    if (!/^[a-f0-9]{32}$/.test(id) || !/^(draft\.json|report\.json|segment-\d+\.jsonl|[a-zA-Z_-]+-\d+\.json)$/.test(name))
      throw Error('标定归档名称无效。');
    const round=await (await this.calRoot(key,true)).getDirectoryHandle(id,{create:true});
    const file=await round.getFileHandle(name,{create:true});
    const bytes=Uint8Array.from(atob(part.bytes),c=>c.charCodeAt(0)), previous=await file.getFile();
    if (part.offset && previous.size!==part.offset) {
      if(previous.size===part.offset+bytes.length) {
        const saved=new Uint8Array(await previous.slice(part.offset).arrayBuffer());
        if(saved.every((v,i)=>v===bytes[i]))return;
      }
      throw Error('本机标定数据发生变化，请核对目录。');
    }
    const writer=await file.createWritable({keepExistingData:!!part.offset});
    try {if(part.offset) await writer.seek(part.offset); await writer.write(bytes); await writer.close();}
    catch(e) {await writer.abort().catch(()=>{});throw e;}
  }
  async open(){
    const data=configData();syncKey=JSON.stringify(data);
    await this.api('configure',data);
    this.lastSize=this.size();
    await this.display(await this.api('open',{mode:'workbench',...this.lastSize}));
    this.ready=true;this.wake();
  }
  feed(frame){
    const tail=this.liveFrames.at(-1);
    if(tail && !tail.ended && !frame.ended && tail.id===frame.id) {
      Object.assign(tail.documents??={},frame.documents);
      for(const [k,value] of Object.entries(frame.chunks||{})){tail.chunks??={};tail.chunks[k]=(tail.chunks[k]||'')+value;}
      if(frame.signals)tail.signals=frame.signals;
    }else this.liveFrames.push(frame);
    if(!this.feeding){
      this.feeding=true;
      (async()=>{
        while(this.liveFrames.length&&!this.dead)await this.api('live',this.liveFrames.shift());
        this.wake();
      })().catch(e=>{if(!this.dead)notify(e.message,true);}).finally(()=>{this.feeding=false;});
    }
  }
  wake(data) {
    if(this.dead)return;
    if(data) {
      const last=this.jobs.at(-1)?.event;
      if (last && last.id===data.event?.id && last.kind===data.event.kind &&
          ['move','drag','rightdrag','viewport'].includes(last.kind)) this.jobs.pop();
      this.jobs.push(data);
    }
    clearTimeout(this.timer);
    if(this.running)this.woken=true;
    if(this.ready && !this.running) this.timer=setTimeout(()=>this.poll(),0);
  }
  async poll() {
    if(this.running||this.dead)return;
    this.running=true;
    this.woken=false;
    let follow=false;
    try {
      const size=this.size(),data=this.jobs.shift()||{};
      follow=!!data.event;
      if(this.settling){this.settling=false;data.settle=true;}
      if (data.event?.when!==undefined) {data.event.age=Math.round(performance.now()-data.event.when);delete data.event.when;}
      if(this.mainHost.clientWidth>0 && (this.lastSize.width!==size.width||this.lastSize.height!==size.height)) {
        data.size=size;this.lastSize=size;
      }
      if(this.usbSize) {
        const all=new Uint8Array(this.usbSize);let offset=0;
        for(const b of this.usbQueue){all.set(b,offset);offset+=b.length;}
        this.usbQueue=[];this.usbSize=0;this.serial.bytes=b64Bytes(all);
      }
      data.delta=true;data.serial=this.serial;this.serial={};data.revision=this.revision;data.delivered=this.delivered;
      if(this.calWrite)data.writingDelivery=this.writingDelivery;
      const result=await this.api('poll',data);
      if(!this.dead)await this.display(result);
    } catch(e) {if(!this.dead){notify(e.message,true);await this.close();}}
    finally {
      this.running=false;
      this.settling=follow;
      if(!this.dead)this.timer=setTimeout(()=>this.poll(),this.jobs.length||this.woken?0:follow?25:this.port?45:this.owner.operation?180:800);
    }
  }
  async display(msg) {
    if(this.dead)return;
    if(msg.error)notify(msg.error,true);
    if(msg.prompt && window.confirm(msg.prompt.join('\n\n')))this.jobs.unshift({confirm:true});
    if(msg.overlay!==undefined){
      const dialog=$('native-dialog'), overlay=msg.overlay!==null;
      if(overlay && !this.inModal){
        this.host=$('native-overlay');this.surface=document.createElement('div');
        this.surface.className='native-surface';this.nodes=new Map();this.host.replaceChildren(this.surface);
        this.surface.addEventListener('wheel',e=>{
          const target=e.target.closest('[data-native]');
          if(!e.ctrlKey || !this.plotWindow || !target?.closest('.native-scrollport'))return;
          e.preventDefault();e.stopPropagation();
          this.interaction({id:target.dataset.native},'zoom',e.deltaY<0?1:-1,widgetPoint(target,e));
        },{capture:true,passive:false});
        openDialog('native-dialog');
      }else if(!overlay && this.inModal){
        dialog.close();this.host=this.mainHost;this.surface=this.mainSurface;this.nodes=this.mainNodes;
      }
      if(overlay)text('native-title',msg.overlay);
      this.inModal=overlay;
      this.handlesEscape=!!msg.handlesEscape;this.plotWindow=!!msg.plotWindow;
    }
    if(msg.widgets){
      this.scene=new Map(msg.widgets.map(w=>[w.id,w]));
      this.order=msg.widgets.map(w=>w.id);
    }else if(msg.patch && this.scene){
      if(msg.order){
        this.order=msg.order;
        const keep=new Set(msg.order);
        for(const id of this.scene.keys())if(!keep.has(id))this.scene.delete(id);
      }
      for(const row of msg.patch)this.scene.set(row.id,row);
    }
    if(msg.widgets||msg.patch)this.render({...msg,widgets:this.order.map(id=>this.scene.get(id))});

    this.revision=msg.revision;
    if(msg.page && msg.page!==state.page){
      state.page=msg.page;
      if(msg.page==='history')discoverHistory().catch(e=>notify(e.message,true));
      if(msg.page==='calibration' && !this.calLoaded){
        this.calLoaded=true;this.loadCalibration().then(()=>this.wake({refreshCalibration:true}))
          .catch(e=>{this.calLoaded=false;notify(e.message,true);});
      }
    }
    for(const a of msg.actions||[])nativeAction(this,a).catch(e=>{if(!this.dead)notify(e.message,true);});
    for(const item of msg.port||[]) {
      try {
        if(item.kind==='open') {
          if(this.owner.operation?.port || this.owner.nativePort) throw Error('本机串口正在使用。');
          const port=[...this.owner.ports].find(([,p])=>p.id===item.value)?.[0];
          if(!port)throw Error('请先授权本机 USB 串口。');
          await port.open({baudRate:115200,bufferSize:32768});
          this.port=port;this.owner.nativePort=this;
          await port.setSignals({dataTerminalReady:true,requestToSend:false});
          this.reader=port.readable.getReader();this.writer=port.writable.getWriter();this.reading=this.read();
        } else if(item.kind==='write') await this.writer.write(new TextEncoder().encode(item.value));
        else if(item.kind==='close') await this.closePort();
        if(item.seq)this.serial.ack=item.seq;
      } catch(e){this.serial.failure=e.name+' · '+e.message;await this.closePort();notify(e.message,true);}
    }
    if(msg.readRound) {
      const [key,id]=msg.readRound, token=key+'/'+id;
      if(!this.loadedRounds.has(token)) {
        const round=await (await this.calRoot(key,false)).getDirectoryHandle(id);
        for await(const h of round.values())if(h.kind==='file'&&/^segment-\d+\.jsonl$/.test(h.name))await this.file(h,[key,id,h.name]);
        this.loadedRounds.add(token);
      }
    }
    if(msg.files?.length && !this.calWrite && this.delivered!==msg.delivery) {
      this.writingDelivery=msg.delivery;
      this.calWrite=(async()=>{
        for(const part of msg.files)await this.persist(part);
        this.delivered=msg.delivery;this.writeError='';
      })().catch(e=>{
        if(!this.writeError){notify('本机标定文件待写入。'+e.message,true);this.jobs.unshift({disconnect:true});}
        this.writeError=e.message;
      }).finally(()=>{this.calWrite=null;this.wake();});
    }
    if(msg.pump)this.pump=msg.pump;
  }
  async read() {
    try {
      while(this.reader) {
        const {done,value}=await this.reader.read();
        if(done){if(!this.closingPort)throw Error('USB 串口已断开。');break;}
        this.usbQueue.push(value);this.usbSize+=value.length;
        if(this.usbSize>262144)throw Error('串口数据积压。');
      }
    } catch(e){if(!this.closingPort){this.serial.failure=e.name+' · '+e.message;this.wake();if(!this.dead)notify(e.message,true);}}
  }
  async closePort() {
    if(!this.port)return;
    this.closingPort=true;
    await this.reader?.cancel().catch(()=>{});await this.reading;
    this.reader?.releaseLock();this.writer?.releaseLock();
    await this.port.close().catch(()=>{});
    this.port=this.reader=this.writer=null;
    this.usbQueue=[];this.usbSize=0;this.closingPort=false;
    if(this.owner.nativePort===this)this.owner.nativePort=null;
  }
  async close() {
    if(this.dead)return;
    this.dead=true;clearTimeout(this.timer);window.removeEventListener('pagehide',this.pageHide);
    await this.closePort(); await this.calWrite; await this.sendChain;
    await api('/api/view',{view:this.id,action:'close',data:{}}).catch(()=>{});
  }
  interaction(row,kind,value,point={}) {this.wake({event:{id:row.id,kind,value,...point}});}
  updateCatalog(catalog) {
    const select=$('external-choice');
    if(catalog && select && select.options.length===catalog.rows.length){
      for(const [i,option] of [...select.options].entries())if(option.text!==catalog.rows[i].title)option.text=catalog.rows[i].title;
      select.selectedIndex=catalog.current;
    }
    const note=$('external-status'),detail=algorithmDetail(catalog);
    if(note && note.textContent!==detail){note.textContent=detail;note.title=detail;}
    const stop=$('stop'), op=this.owner.operation;
    if(stop && this.scene && !this.inModal){
      const preparing=!!op?.progress && !op.entry && !op.ending;
      stop.disabled=preparing?false:!!this.scene.get(stop.dataset.native)?.disabled;
    }
  }
  create(row) {
    const k=row.kind, portChoice=['port','calibration-port'].includes(row.role), el=document.createElement(
      row.scrollHeight!==undefined?'div':row.menu?'select':/Button|button/.test(k)?'button':k==='TCombobox'?(row.editable?'input':'select'):/Entry|Spinbox|Scale|Scrollbar/.test(k)?'input':
      k==='Text'?'textarea':k==='Canvas'?'canvas':k==='Treeview'?'table':'div');
    el.dataset.native=row.id;el.dataset.kind=k;
    if(row.role){el.dataset.role=row.role;el.id=row.role;}
    if(row.local)el.dataset.local=row.local;
    if(el.tagName==='BUTTON')el.onclick=()=>{
      const op=this.owner.operation;
      if(row.role==='stop' && op?.progress && !op.entry){op.interrupt('已取消本次算法启动。');return;}
      if(row.local)browserAction(row.local);else this.interaction(row,'invoke');
    };
    if(row.press){
      el.onpointerdown=e=>{if(e.button===0){el.setPointerCapture(e.pointerId);this.interaction(row,'down','',{when:e.timeStamp});}};
      el.onpointerup=e=>{if(e.button===0)this.interaction(row,'up');};
      el.onpointercancel=()=>this.interaction(row,'up');
      el.onclick=e=>{if(e.detail===0)this.interaction(row,'invoke');};
    }
    if(el.tagName==='INPUT'||el.tagName==='TEXTAREA'||el.tagName==='SELECT') {
      if(/Scale|Scrollbar/.test(k)){el.type='range';el.step='any';el.min=0;el.max=/Scrollbar/.test(k)?1:255;}
      const change=()=>this.interaction(row,/Scrollbar/.test(k)?'scroll':'value',el.value);
      el.oninput=change;
      if(el.tagName==='SELECT'){
        el.oninput=null;
        el.onchange=()=>{
          if(portChoice && el.value===':choose-port'){
            el.value=el._nativeValue||'';
            chooseWorkbenchPort(this,row.id);
          }else if(row.role==='external-choice'){
            const project=localProject();
            if(!project || loadingAlgorithms.has(project))return;
            this.owner.selectAlgorithm(project,el.selectedIndex).catch(e=>notify(e.message,true));
            render();
          }else if(row.menu)this.interaction(row,'menu',Number(el.value));
          else change();
        };
      }
      el.onfocus=()=>this.interaction(row,'focus');
      el.onkeydown=e=>{if(e.key==='Enter' && el.tagName!=='SELECT'){change();this.interaction(row,'enter');}
        if(e.key==='Escape')this.interaction(row,'escape');};
    }
    const point=e=>widgetPoint(el,e);
    if(row.scrollHeight!==undefined || k==='Treeview') {
      el.tabIndex=0;
      if(k!=='Treeview'){
        el.className='native-scrollport';
        el.append(document.createElement('div'));el.firstChild.className='native-scrollbody';
      }
      el.onscroll=()=>{
        if(!el.isConnected || (el.scrollTop===el._top && el.scrollLeft===el._left))return;
        el._top=el.scrollTop;el._left=el.scrollLeft;
        const view=el._tree;
        const fraction=(pos,max,range)=>max>0 ? pos/max*(1-(range[1]-range[0])) : 0;
        const value=view?fraction(el.scrollTop,el.scrollHeight-el.clientHeight,view[1]):el.scrollTop/el.scrollHeight;
        const left=view?fraction(el.scrollLeft,el.scrollWidth-el.clientWidth,view[0]):0;
        this.wake({event:{id:row.id,kind:'viewport',value,left,seq:el._seq=(el._seq||0)+1}});
      };
    }else if(k==='Canvas') {
      el.onpointerdown=e=>{el.setPointerCapture(e.pointerId);this.interaction(row,e.button===2?'rightdown':'down','',point(e));};
      el.onpointermove=e=>this.interaction(row,e.buttons&1?'drag':e.buttons&2?'rightdrag':'move','',point(e));
      el.onpointerup=e=>this.interaction(row,e.button===2?'rightup':'up','',point(e));el.oncontextmenu=e=>e.preventDefault();
      if(row.double){
        el.onpointerdown=el.onpointerup=null;
        el.ondblclick=e=>this.interaction(row,'double','',point(e));
      }
    }
    if(k==='Canvas' && !el.classList.contains('native-scrollport')){
      el.addEventListener('wheel',e=>{if(e.ctrlKey){e.preventDefault();this.interaction(row,'zoom',e.deltaY<0?1:-1,point(e));}},{passive:false});
    }
    return el;
  }
  restoreScroll(el,row) {
    if((el._seq||0)>row.scrollAck)return;
    const view=row.treeView;
    const offset=(range,max)=>range[1]-range[0]<1 ? Math.round(max*range[0]/(1-range[1]+range[0])) : 0;
    const top=view?offset(view[1],el.scrollHeight-el.clientHeight):row.scrollTop;
    const left=view?offset(view[0],el.scrollWidth-el.clientWidth):0;
    // Tk snaps to scroll increments. Preserve smooth trackpad movement when acknowledging our own position.
    if(el._ack===undefined || el._ack===row.scrollAck || Math.abs(el.scrollTop-top)>20)el.scrollTop=top;
    if(el._ack===undefined || el._ack===row.scrollAck || Math.abs(el.scrollLeft-left)>20)el.scrollLeft=left;
    el._top=el.scrollTop;el._left=el.scrollLeft;el._ack=row.scrollAck;
  }
  render(msg) {
    const still=new Set(), nodes=this.nodes,s=this.surface;
    s.style.height=msg.height+'px';
    s.style.width=msg.width+'px';
    if(this.inModal)$('native-dialog').style.width='min('+ (msg.width+34) +'px, 96vw)';
    s.style.zoom=String(Math.min(1,this.host.clientWidth/Math.max(1,msg.width))||1);
    const scrolling=[];
    for(const [order,row] of msg.widgets.entries()) {
      still.add(row.id);
      const catalog=this.owner.catalogs.get(state.projectId);
      if(row.role==='external-choice' && catalog){
        row.displayValues=catalog.rows.map(r=>r.title);
      }
      let el=nodes.get(row.id);if(!el){el=this.create(row);nodes.set(row.id,el);
        let parent=row.port?nodes.get(row.port).firstElementChild:s;
        if(row.area){
          let group=parent.querySelector(':scope > .native-group[data-area="'+row.area+'"]');
          if(!group){group=document.createElement('div');group.className='native-group';group.dataset.area=row.area;parent.append(group);}
          parent=group;
        }
        parent.append(el);}
      const k=row.kind; if(el._row===JSON.stringify(row) && el._order===order)continue; el._row=JSON.stringify(row);el._order=order;const focus=document.activeElement===el;el._space=!!row.space;
      Object.assign(el.style,{left:row.x+'px',top:row.y+'px',width:row.w+'px',height:row.h+'px',
        backgroundColor:nativeColor(row.background)||'',color:nativeColor(row.foreground)||'',
        zIndex:order,clipPath:'inset('+row.clip.map(n=>n+'px').join(' ')+')',font:nativeFont(row.font)});
      if(row.scrollHeight!==undefined){
        el.firstElementChild.style.height=row.scrollHeight+'px';scrolling.push([el,row]);
      }else if(k==='Canvas') {
        const signature=JSON.stringify(row.items);
        if(el._paint!==signature||el._w!==row.w||el._h!==row.h){
          drawTk(el,row);el._paint=signature;el._w=row.w;el._h=row.h;
        }
      } else if(k==='TNotebook') {
        if(el._tabs!==JSON.stringify([row.tabs,row.current])) {
          el.replaceChildren(...row.tabs.map((name,i)=>{const b=document.createElement('button');b.textContent=name;
            if(row.pages?.[i])b.id='tab-'+row.pages[i];b.setAttribute('role','tab');b.setAttribute('aria-selected',String(row.current===i));b.onclick=()=>this.interaction(row,'tab',i);return b;}));
          el._tabs=JSON.stringify([row.tabs,row.current]);
        }
      } else if(k==='Treeview') {
        el._tree=row.treeView;scrolling.push([el,row]);
        const signature=JSON.stringify([row.rows,row.columns,row.widths]);
        if(el._table!==signature) {
          el.replaceChildren();const h=el.createTHead().insertRow();row.columns.forEach((n,i)=>{
            const cell=h.insertCell();cell.textContent=n;cell.style.minWidth=row.widths[i]+'px';
          });
          const body=el.createTBody();if(row.role==='history')body.id='runs';
          for(const [id,values] of row.rows){const tr=body.insertRow();tr.dataset.item=id;if(row.recordIds)tr.dataset.run=row.recordIds[id];
            values.forEach(v=>tr.insertCell().textContent=v);tr.onclick=()=>{
              if(row.role==='history' && tr.getAttribute('aria-selected')!=='true'){
                this.choosingRow=id;
                const plot=this.surface.querySelector('#plot-record');if(plot)plot.disabled=true;
              }
              this.interaction(row,'row',id);
            };
            tr.ondblclick=()=>this.interaction(row,'openrow',id);
            if(row.role==='history')tr.oncontextmenu=e=>{e.preventDefault();this.interaction(row,'rowmenu',id);};}
          el._table=signature;
        }
        for(const tr of el.tBodies[0].rows)tr.setAttribute('aria-selected',String(row.selection.includes(tr.dataset.item)));
        if(row.role==='history' && (row.selection.includes(this.choosingRow)||!row.rows.some(([id])=>id===this.choosingRow)))
          this.choosingRow=null;
        el.onkeydown=e=>{
          const current=row.rows.findIndex(([id])=>row.selection.includes(id));
          if(e.key==='Enter' && current>=0){
            e.preventDefault();this.interaction(row,'openrow',row.rows[current][0]);
          }else if(['ArrowUp','ArrowDown','Home','End'].includes(e.key) && row.rows.length){
            e.preventDefault();
            const index=e.key==='Home'?0:e.key==='End'?row.rows.length-1:
              Math.max(0,Math.min(row.rows.length-1,current+(e.key==='ArrowDown'?1:-1)));
            el.tBodies[0].rows[index].scrollIntoView({block:'nearest'});
            this.interaction(row,'row',row.rows[index][0]);
          }
        };
      } else if(row.menu) {
        el.replaceChildren(new Option(row.text||'操作',''),...row.menu.map(([i,name,enabled])=>{
          const o=new Option(name,String(i));o.disabled=!enabled;return o;}));
      } else if(el.tagName==='SELECT') {
        const labels=JSON.stringify([row.values,row.displayValues]);
        const portChoice=['port','calibration-port'].includes(row.role);
        if(el._values!==labels){
          el.replaceChildren(...row.values.map((v,i)=>new Option(row.displayValues?.[i]||v,v)));
          if(portChoice && navigator.serial && this.owner.ready){
            const prompt=new Option('请选择串口','');prompt.disabled=true;el.prepend(prompt);
            el.add(new Option('选择本机串口…',':choose-port'));
          }
          el._values=labels;
        }
        el._nativeValue=row.value;
        if(!focus||row.role==='project'||portChoice)el.value=row.value;
      } else if(el.tagName==='INPUT'||el.tagName==='TEXTAREA') {
        if (row.minimum!==undefined) {el.min=row.minimum;el.max=row.maximum;}
        if(row.fraction){el.max=Math.max(0,1-row.fraction[1]+row.fraction[0]);el.value=row.fraction[0];}
        else if(!focus)el.value=row.value??'';
        el.readOnly=row.state==='readonly'; if(k.includes('Scrollbar')&&row.orient==='vertical')el.style.writingMode='vertical-lr';
      } else if(!k.includes('Frame')||row.text) {
        let caption=(row.checked===undefined||k.includes('radio')||k.includes('Radio')?'':row.checked?'☑ ':'☐ ')+(row.text||'');
        if(this.inModal && catalog && k.endsWith('Label'))caption=caption.replace(/本机算法 (\d+)\b/g,
          (token,index)=>catalog.rows[Number(index)-1]?.title||token);
        if(el.textContent!==caption)el.textContent=caption;
      }
      if('disabled' in el)el.disabled=row.disabled ?? (row.state==='disabled');
      if(row.border)el.classList.add('native-bordered');
      if(el.tagName==='BUTTON'&&row.checked!==undefined)el.setAttribute('aria-pressed',String(row.checked));
    }
    for(const [key,el] of nodes)if(!still.has(key)){el.remove();nodes.delete(key);}
    this.updateCatalog(this.owner.catalogs.get(state.projectId));
    const plot=s.querySelector('#plot-record');
    if(plot)plot.disabled=!!this.choosingRow||!!this.scene.get(plot.dataset.native)?.disabled;
    for(const [el,row] of scrolling)this.restoreScroll(el,row);
  }
}
