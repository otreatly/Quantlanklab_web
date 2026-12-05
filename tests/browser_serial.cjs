const { chromium } = require('playwright');
const { readFileSync } = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
  const [origin, fixture] = process.argv.slice(2);
  const browser = await chromium.launch({headless:true, executablePath:process.env.WORKBENCH_TEST_BROWSER});
  const context = await browser.newContext({ignoreHTTPSErrors:true});
  await context.addInitScript(({ replies }) => {
    const serial = new EventTarget();
    let controller, calTimer, cal=false;
    let channelZero=false;
    let timer, board;
    const send = line => {if (!board?.readLost) controller.enqueue(new TextEncoder().encode(line + '\r\n'));};
    function loseRead() {
      clearInterval(timer);timer=null;
      board.readLost=true;
      controller.error(new DOMException('USB parity error','ParityError'));
    }
    function frame() {
      board.stamp += 500;
      if(window.cutPrecheck && !board.active && board.stamp===2500){
        --window.cutPrecheck;
        loseRead();
        return;
      }
      const raw = board.active ? replies['PIDGO 3'].split('\r\n').find(s => s.startsWith('QTL5,')) : replies['cal-frame'];
      const fields = raw.split(',');
      fields[1] = board.stamp; fields[2] = board.revision;
      if (board.emptied) fields.splice(19,4,0.01,0.02,0.01,0.02);
      if (board.active) send('PID OUTPUT ' + board.revision + ' 8 8 ' + board.stamp + ' 1 1 1 1 2 2 2 2 10');
      send(fields.join(','));
    }
    function replayControl(line) {
      const [verb,...args] = line.split(' ');
      if (verb === 'BENCHCAP') send(replies.BENCHCAP.trim().replace(' 7 0 0',' ' + board.sequence + ' 0 0'));
      else if (verb === 'INFO') send(replies['CAL-INFO'].trim());
      else if (verb === 'ESTCAP') {
        send('EST CAP 1');
        if (!timer) timer = setInterval(frame,90);
      } else if (verb === 'JHELLO') send('JOINT READY ' + args.join(' '));
      else if (verb === 'PIDCFG') send('PID CONFIGURED ' + (++board.revision) + ' 48.379 48.379 ' + args.slice(1).join(' '));
      else if (verb === 'PIDGO') {
        assertRevision(Number(args[0]));
        board.active = true;
        send('PID STARTED ' + (++board.revision));frame();
      } else if (verb === 'INIT') {
        if (line !== 'INIT EMPTY' || board.active) throw Error('unexpected zero request');
        send('JOINT STOPPED');send('INIT START: empty');
        if(window.rejectZero){send(window.rejectZero);return;}
        if(window.loseAfterInit){setTimeout(loseRead,20);return;}
        board.sequence++; board.emptied = true;
        const bytes=new TextEncoder().encode('INIT OK: L1 L2 L3 L4 zeroed and saved; pumps stopped\r\n');
        controller.enqueue(bytes.slice(0,19));queueMicrotask(()=>controller.enqueue(bytes.slice(19)));
      } else if (verb === 'S') {
        board.active = false; board.revision++;
        send('JOINT STOPPED');frame();
      } else if (verb === 'PIDKEEP') assertRevision(Number(args[0]));
      else if (verb in replies) {if (replies[verb]) send(replies[verb].trim());}
      else throw Error('unexpected board command ' + line);
    }
    function assertRevision(revision) {
      if (revision !== board.revision) throw Error('stale board revision');
    }
    window.writes = [];
    window.portPicks = 0;
    window.dirPicks = [];
    const port = {
      getInfo: () => ({ usbVendorId:0x2341, usbProductId:0x1002 }),
      setSignals: async (signals) => {
        if (!signals.dataTerminalReady || signals.requestToSend !== false) throw Error('unexpected USB control lines');
      },
      open: async (options) => {
        if (options.baudRate !== 115200) throw Error('unexpected baud rate');
        if (window.replayControl){
          window.boardOpens=(window.boardOpens||0)+1;
          board={stamp:1000,revision:1,sequence:7,active:false,emptied:false};
        } else board=undefined;
        port.readable = new ReadableStream({start(c) {controller = c;}});
        port.writable = new WritableStream({write(bytes) {
          const line = new TextDecoder().decode(bytes).trim();
          window.writes.push(line);
          if (window.replayControl) {
            replayControl(line);
            if(line==='INIT EMPTY' && window.delayWrite)return new Promise(resolve=>setTimeout(resolve,1100));
            return;
          }
          if (line==='Z1 EMPTY' && cal) {
            channelZero=true;send('ZERO OK L1 Zero=0.1050000 Gain=1; save pending');send('CAL SAVE OK 8');return;
          }
          if (!(line in replies)) throw Error('unexpected board command ' + line);
          if (line === 'PIDGO 3' && window.dropUsb) {
            setTimeout(() => controller.error(Error('USB unplugged')), 40);
            return;
          }
          if (line==='CALCAP')cal=true;
          if (cal && line==='BENCHCAP' && !calTimer) {
            let i=0;
            calTimer=setInterval(()=>{
              try {i++;const ms=3600+i*20;
                controller.enqueue(new TextEncoder().encode(replies['cal-frame'].replace('3600,',ms+',')+'\r\nADC,'+ms+','+i+',2,0,0,'+Array(12).fill(12000).join(',')+'\r\n'));
              } catch {}
            },20);
          }
          if (replies[line] || (cal && line==='INFO')) {
            let result=replies[cal && line==="INFO" ? "CAL-INFO" : line];
            if (channelZero && line==='INFO')result=result.replace('L1 Zero=0.1 ','L1 Zero=0.105 ');
            if (channelZero && line==='BENCHCAP')result=result.replace(' 7 0 0',' 8 0 0');
            const response = new TextEncoder().encode(result);
            controller.enqueue(response.slice(0, 8));
            controller.enqueue(response.slice(8));
          }
        }});
      },
      close: async () => {clearInterval(calTimer);clearInterval(timer);timer=calTimer=null;cal=false;}
    };
    let initialScan;
    serial.getPorts = async () => localStorage.testPort ? [port] : new Promise(resolve=>{initialScan=resolve;});
    serial.requestPort = async () => {
      window.portPicks++; localStorage.testPort='yes';
      setTimeout(()=>initialScan?.([]),20);
      return port;
    };
    Object.defineProperty(navigator,'serial',{value:serial});
    window.showDirectoryPicker = async ({id}) => {
      window.dirPicks.push(id);
      return (await navigator.storage.getDirectory()).getDirectoryHandle(id,{create:true});
    };
  }, { replies:JSON.parse(readFileSync(fixture,'utf8')) });
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  const errors = [];
  page.on('pageerror', e=> errors.push(e.message));
  const login = async (name,password) => {
    await page.locator('#username').fill(name);
    await page.locator('#password').fill(password);
    await page.locator('#login-button').click();
    await page.locator('#workspace').waitFor();
  };
  const start = async () => {
    await page.locator('#start').click();
    await page.getByRole('button',{name:'沿用已存零点启动',exact:true}).click();
  };
  try {
    await page.goto(origin);
    await login('串口验收','1');
    assert.equal(await page.evaluate(()=>window.portPicks),0);
    await page.locator('#port').selectOption(':choose-port');
    await page.waitForFunction(()=>document.querySelector('#port')?.value.includes('USB-1'));
    assert.equal(await page.evaluate(()=>window.portPicks),1);
    await page.locator('#tab-calibration').click();
    const cal=page.locator('.native-group[data-area=calibration]');
    await cal.getByRole('button',{name:'连接读数',exact:true}).click();
    await page.waitForFunction(()=>document.querySelector('.native-group[data-area=calibration]')?.textContent.includes('2.25 cm'),null,{timeout:18000});
    await cal.getByRole('button',{name:'断开连接',exact:true}).click();
    await page.waitForFunction(()=>!direct.nativePort);
    assert.deepEqual(await page.evaluate(()=>window.writes),['BENCHCAP','PIDCAP','FWINFO','DRAINCAP','PITUNECAP','ESTCAP','CALCAP','INFO','BENCHCAP']);
    await page.locator('#tab-experiment').click();
    await page.getByRole('button',{name:'管理项目',exact:true}).click();
    await page.locator('#new-project').fill('我的本机台架');
    await page.locator('#pick-project').click();
    await page.locator('#pick-archive').click();
    await page.locator('#add-project').click();
    await page.locator('#projects').waitFor({state:'hidden'});
    for (const [i,key] of [...'aBbA'].entries()) await page.locator('#route-' + i).selectOption({index:['A','a','B','b'].indexOf(key)});
    await page.locator('#edit-L2').fill('6');
    await page.locator('#edit-L4').fill('6');
    await page.locator('#edit-duration').fill('0.5');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    await start();
    await page.waitForFunction(()=>direct?.entries.at(-1)?.run.status==='complete' && !direct.operation,{}, {timeout:16000});
    const onDisk = () => page.evaluate(async () => {
      const root = await (await navigator.storage.getDirectory()).getDirectoryHandle('tank-archive');
      const result = [];
      for await (const folder of root.values()) {
        if(['.工作台回收站','传感器标定'].includes(folder.name))continue;
        const get = async (name) => (await (await folder.getFileHandle(name)).getFile()).text();
        const status=JSON.parse(await get('status.json'));
        const optional=async name => {
          try {return await get(name);}
          catch(e){if(status.state==='failed' && e.name==='NotFoundError')return '';throw e;}
        };
        result.push({request:JSON.parse(await get('request.json')), status,
          board:JSON.parse(await optional('board.json')||'null'), csv:await optional('samples.csv')});
      }
      return result;
    });
    assert.equal(await page.evaluate(()=>direct.entries.at(-1).run.saved),false);
    await page.locator('#save-name').fill('自定工况'); await page.locator('#save-confirm').click();
    await page.locator('#save-dialog').waitFor({state:'hidden'});
    const [first] = await onDisk();
    assert.equal(first.status.stop_confirmed,true);
    assert.equal(first.request.port,'USB-1');
    assert.equal(first.request.project,'board-pid');
    assert.equal(first.board.protocol,'QTL5');
    assert.match(first.csv,/L2_cm/);
    assert.match(first.csv,/2\.25/);
    const writes = await page.evaluate(()=>window.writes);
    assert.equal(writes.filter(x=>x==='PIDGO 3').length,1);
    assert.equal(writes.at(-1),'S');
    await page.reload();
    await page.locator('#workspace').waitFor();
    await page.locator('#tab-history').click();
    await page.locator('#runs tr').first().dblclick();
    await page.locator('.native-group[data-area=result] [data-native]').first().waitFor();
    assert.match(await page.evaluate(async()=>JSON.stringify(await direct.history({project_id:direct.entries[0].run.project_id,run_id:direct.entries[0].id}))), /"sampleCount":[1-9]\d*/);
    assert.deepEqual(await page.evaluate(()=>[window.portPicks,window.dirPicks.length]),[0,0]);
    await page.locator('.native-group[data-area=result] canvas').first().waitFor();
    await page.locator('#plot-record').click();
    await page.locator('#native-overlay canvas').first().waitFor();
    await page.locator('#native-overlay').getByRole('button',{name:'全段',exact:true}).click();
    await page.locator('#close-native').click();
    await page.locator('#record-actions').click();await page.locator('#menu-edit').click();
    await page.locator('#save-name').fill('改名后的工况');await page.locator('#save-notes').fill('两箱对照');
    await page.locator('#save-confirm').click();await page.locator('#save-dialog').waitFor({state:'hidden'});
    await page.locator('#runs tr').first().click();
    await page.locator('#record-actions').click();
    page.once('dialog',d=>d.accept());await page.locator('#menu-recycle').click();
    await page.waitForFunction(()=>direct.snapshot().runs.length===0);
    await page.locator('#recycle-bin').click();await page.getByRole('button',{name:'恢复',exact:true}).click();
    await page.waitForFunction(()=>direct.snapshot().runs.length===1);
    await page.locator('#runs tr').first().dblclick();await page.locator('.native-group[data-area=result] [data-native]').first().waitFor();
    assert.equal(await page.evaluate(()=>direct.entries[0].files['工作台标注.json'].notes),'两箱对照');
    await page.locator('#repeat').click();
    await page.locator('#edit-duration').fill('');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    const previousWrites=await page.evaluate(()=>window.writes.length);
    await start();
    await page.waitForFunction(n=>window.writes.slice(n).includes('PIDKEEP 4') && !document.querySelector('#stop').disabled,previousWrites);
    await page.locator('#stop').click();
    await page.waitForFunction(()=>!direct.operation && direct.snapshot().runs.length===2);
    await page.locator('#save-later').click();await page.locator('#save-dialog').waitFor({state:'hidden'});
    const stopped = await onDisk();
    assert.ok(stopped.every(r=>r.status.stop_confirmed && r.status.state==='complete'));
    await page.evaluate(()=> {window.dropUsb=true;});
    await start();
    await page.waitForFunction(()=>direct?.entries.at(-1)?.run.status==='failed' && !direct.operation,{}, {timeout:16000});
    await page.locator('#save-later').click();await page.locator('#save-dialog').waitFor({state:'hidden'});
    const records = await onDisk();
    assert.equal(records.length,3);
    assert.ok(records.some(r=>r.status.state==='failed' && r.status.stop_confirmed===false));
    await page.evaluate(() => {
      window.dropUsb = false;
      const write = FileSystemWritableFileStream.prototype.write;
      FileSystemWritableFileStream.prototype.write = function(value) {
        if (typeof value === 'string' && value.includes('L1_cm') && value.includes('board_ms')) {
          FileSystemWritableFileStream.prototype.write = write;
          return Promise.reject(new Error('test archive write interruption'));
        }
        return write.call(this, value);
      };
    });
    await page.locator('#edit-duration').fill('0.5');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    await start();
    await page.waitForFunction(()=>!direct.operation && direct.snapshot().runs.length===4 && !direct.snapshot().runs[0].saved);
    const draft = await page.evaluate(()=>direct.snapshot().runs[0].id);
    await page.reload();
    await page.locator('#tab-history').click();
    await page.locator('#runs tr').first().dblclick();
    await page.locator('#record-actions').click();await page.locator('#menu-save').click();
    await page.locator('#save-confirm').click();
    await page.waitForFunction(()=>direct.snapshot().runs[0].saved);
    const recovered = (await onDisk()).find(r=>r.request.id===draft);
    assert.match(recovered.csv,/2\.25/);
    await page.locator('#tab-experiment').click();
    await page.locator('#edit-duration').fill('');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    await page.evaluate(async ()=>{
      window.replayControl=true;window.writes=[];
      const project=direct.projects[0],id='a18d368af6fd418490a583b9b11b8745',stamp='2026-12-03T08:00:00+08:00';
      const root=await project.archive.getDirectoryHandle('传感器标定',{create:true});
      const round=await root.getDirectoryHandle(id,{create:true});
      const writer=await (await round.getFileHandle('draft.json',{create:true})).createWritable();
      await writer.write(JSON.stringify({id,project_id:project.id,sensor_id:'验证传感器',channel:'L2',mode:'quick',
        board_id:'0123456789ABCDEF'.repeat(2),created_at:stamp,updated_at:stamp,segments:[],points:[]}));
      await writer.close();
    });
    for (const reset of [false,true]) {
      await page.evaluate(inject=>{
        window.cutPrecheck=Number(inject);window.boardOpens=0;window.delayWrite=inject;
        if(inject){
          const put=direct.put.bind(direct);
          direct.put=async function(store,value){
            if(store==='samples'){
              direct.put=put;
              await new Promise(resolve=>setTimeout(resolve,3400));
            }
            return put(store,value);
          };
        }
      },reset);
      await page.locator('#start').click();await page.getByRole('button',{name:'已排空，调零后启动',exact:true}).click();
      const monitor=page.locator('.native-group[data-area=monitor]');
      await monitor.getByRole('button',{name:reset?'已核实排空并卸压，重新调零':'沿用原零点启动',exact:true}).click({timeout:24000});
      await page.waitForFunction(()=>direct.operation?.entry.files['live.json']?.pump_state==='running');
      const runID=await page.evaluate(()=>direct.operation.entry.id);
      if (!reset) {
        await page.waitForFunction(()=>liveView?.ready && liveView?.pump?.enabled && !document.querySelector('#pump-stop').disabled);
        await page.locator('#pump-stop').click();
        await page.waitForFunction(()=>direct.operation?.entry.files['live.json']?.pump_state==='paused' &&
          /恢复|继续静置/.test(document.querySelector('#pump-stop').textContent));
        const inputs=monitor.locator('input[data-kind="TEntry"]');
        await inputs.nth(1).fill('6');await inputs.nth(3).fill('6');
        await page.waitForFunction(()=>document.querySelector('#pump-stop').textContent.includes('恢复') && !document.querySelector('#pump-stop').disabled);
        const written=await page.evaluate(()=>window.writes.filter(v=>v.startsWith('PIDGO ')).length);
        await page.locator('#pump-stop').click();
        await page.waitForFunction(n=>window.writes.filter(v=>v.startsWith('PIDGO ')).length>n && direct.operation?.entry.files['live.json']?.pump_state==='running',written);
        assert.equal(await page.evaluate(()=>direct.operation.entry.id),runID);
        assert.equal(await page.evaluate(()=>window.writes.includes('INIT EMPTY')),false);
      }
      await page.locator('#stop').click();await page.locator('#save-later').click();
      await page.locator('#save-dialog').waitFor({state:'hidden'});
      const capture=(await onDisk()).find(e=>e.request.id===runID);
      assert.equal(capture.status.stop_confirmed,true);
      assert.equal(capture.board.run_zero.status,reset?'verified':'reused');
      assert.equal(capture.board.run_zero.sequence_after,reset?8:7);
      if(reset){
        assert.ok(capture.board.run_zero.precheck_reconnect.includes('ParityError'));
        assert.deepEqual(await page.evaluate(()=>[window.boardOpens,window.writes.filter(v=>v==='INIT EMPTY').length]),[2,1]);
      }
      assert.equal(capture.board.sensor_calibration.registrations.L2.sensor_id,'验证传感器');
      assert.ok(capture.csv.trim().split('\n').length>3);
    }
    for (const [receipt,detail] of [
      ['INIT FAILED: unstable sampling mask=4','unstable sampling mask=4'],
      ['INIT FAILED: empty window L1=samples L2=drift L3=spread','L1 有效采样不足、L2 前后压力漂移、L3 压力波动过大'],
      ['INIT FAILED: empty window L2=gap','L2 板端有效压力读数中断']
    ]) {
      await page.evaluate(value=>{window.rejectZero=value;window.writes=[];window.boardOpens=0;},receipt);
      await page.locator('#start').click();await page.getByRole('button',{name:'已排空，调零后启动',exact:true}).click();
      await page.getByRole('button',{name:'已核实排空并卸压，重新调零',exact:true}).click({timeout:16000});
      await page.waitForFunction(expected=>!direct.operation && document.querySelector('#save-summary').textContent.includes(expected),detail);
      const rejected=(await onDisk()).find(r=>r.board?.run_zero?.message?.includes(receipt));
      assert.equal(rejected.status.state,'failed');assert.equal(rejected.status.stop_confirmed,true);
      assert.deepEqual(await page.evaluate(()=>[window.boardOpens,window.writes.filter(v=>v==='INIT EMPTY').length,
        window.writes.some(v=>/^(PIDGO|JARM|JOUT)/.test(v))]),[1,1,false]);
      await page.locator('#save-later').click();
    }
    for(const afterInit of [false,true]){
      await page.evaluate(after=>{
        window.rejectZero=false;window.delayWrite=false;window.loseAfterInit=after;
        window.cutPrecheck=after?0:2;window.writes=[];window.boardOpens=0;
      },afterInit);
      await page.locator('#start').click();await page.getByRole('button',{name:'已排空，调零后启动',exact:true}).click();
      if(afterInit)await page.getByRole('button',{name:'已核实排空并卸压，重新调零',exact:true}).click();
      await page.waitForFunction(expected=>!direct.operation && document.querySelector('#save-summary').textContent.includes(expected),
        afterInit?'ParityError':'未发送 INIT EMPTY',{timeout:20000});
      const last=await page.evaluate(()=>direct.snapshot().runs[0]);
      const failed=(await onDisk()).find(r=>r.request.id===last.id);
      assert.equal(failed.status.state,'failed');assert.equal(failed.status.stop_confirmed,false);
      assert.deepEqual(await page.evaluate(()=>[window.boardOpens,window.writes.filter(v=>v==='INIT EMPTY').length,
        window.writes.some(v=>/^(PIDGO|JARM|JOUT)/.test(v))]),afterInit?[1,1,false]:[2,0,false]);
      if(afterInit)assert.ok(await page.evaluate(()=>window.writes.includes('S')));
      await page.locator('#save-later').click();
    }
    // Existing files are added outside the Web index, in both a nested custom archive and green project roots.
    const legacyID='c3709d30d2264c3eafbb2b5441229584';
    await page.evaluate(async ({first,id})=>{
      const project=direct.projects[0], custom=await project.archive.getDirectoryHandle('旧学期',{create:true});
      const folder=await custom.getDirectoryHandle('12-03_11-10-00_旧工况',{create:true});
      const write=async (dir,name,value)=>{
        const f=await (await dir.getFileHandle(name,{create:true})).createWritable();
        await f.write(typeof value==='string'?value:JSON.stringify(value));await f.close();
      };
      await write(folder,'request.json',{...first.request,id,created_at:'2025-12-03T11:10:00+08:00'});
      await write(folder,'status.json',{state:'complete',stop_confirmed:true});
      await write(folder,'samples.csv',first.csv);
      await write(folder,'result.json',{metrics:[],charts:[],note:'历史原件'});
      const analysis=await project.root.getDirectoryHandle('analysis',{create:true});
      const summary=await analysis.getDirectoryHandle('层级汇总',{create:true});
      await write(summary,'summary.json',{usable_test_trials:19,status:'complete'});
      await write(summary,'现场手记.txt','保留现场手记');
      const child=await summary.getDirectoryHandle('采集一',{create:true});
      await write(child,'samples.csv',first.csv);
    },{first,id:legacyID});
    await page.locator('#tab-history').click();
    await page.locator('[data-run="'+legacyID+'"]').dblclick();
    await page.locator('.native-group[data-area=result]').getByText('历史原件',{exact:true}).waitFor();
    assert.ok((await page.evaluate(async id=>(await direct.history({project_id:direct.entries.find(e=>e.id===id).run.project_id,run_id:id})).sampleCount,legacyID))>0);
    const raw=page.locator('#runs tr').filter({hasText:'层级汇总'});
    await raw.dblclick();
    await page.locator('.native-group[data-area=result]').getByRole('button',{name:/打开原文件.*summary.json/}).waitFor();
    await page.locator('#record-actions').click();await page.locator('#menu-edit').click();
    await page.locator('#save-name').fill('验收汇总');await page.locator('#save-notes').fill('十九次');
    await page.locator('#save-confirm').click();await page.locator('#save-dialog').waitFor({state:'hidden'});
    await page.locator('#runs tr').filter({hasText:'验收汇总'}).click();
    await page.locator('#record-actions').click();page.once('dialog',d=>d.accept());await page.locator('#menu-recycle').click();
    await page.waitForFunction(()=>direct.entries.some(e=>e.raw==='summary.json' && e.recycled));
    assert.equal(await page.locator('#runs tr').filter({hasText:'采集一'}).count(),1);
    await page.locator('#recycle-bin').click();await page.getByRole('button',{name:'恢复',exact:true}).click();
    await page.waitForFunction(()=>direct.entries.some(e=>e.raw==='summary.json' && !e.recycled));
    assert.equal(await page.evaluate(async ()=>{
      const e=direct.entries.find(e=>e.raw==='summary.json');
      return (await (await e.folder.getFileHandle('现场手记.txt')).getFile()).text();
    }),'保留现场手记');
    await page.evaluate(()=>{window.replayControl=false;});
    await page.setViewportSize({width:1500,height:1360});
    await page.locator('#tab-calibration').click();
    const fields=cal.locator('input[data-kind="TEntry"]');
    await page.evaluate(()=>{
      const persist=liveView.persist.bind(liveView);
      liveView.persist=async part=>{
        if(liveView.port && !window.slowCalFile){
          window.slowCalFile=true;
          await new Promise(resolve=>setTimeout(resolve,3400));
        }
        await persist(part);
      };
    });
    await fields.nth(0).fill('本通道校零验收');await fields.nth(1).fill('0.2');
    await cal.locator('select').filter({has:page.locator('option',{hasText:'我的本机台架'})}).first().selectOption({label:'我的本机台架'});
    await cal.getByRole('button',{name:'开始本轮记录',exact:true}).click();
    await cal.getByRole('button',{name:'记录起始空箱',exact:true}).click({timeout:24000});
    await cal.getByRole('button',{name:'展开板卡参数与写入',exact:true}).click();
    const zero=cal.getByRole('button',{name:'写入本通道空箱零点…',exact:true});
    await Promise.all([page.waitForEvent('dialog').then(d=>d.dismiss()),zero.click()]);
    assert.equal(await page.evaluate(()=>window.writes.includes('Z1 EMPTY')),false);
    await Promise.all([page.waitForEvent('dialog').then(d=>d.accept()),zero.click()]);
    await page.waitForFunction(()=>window.writes.includes('Z1 EMPTY'),null,{timeout:15000});
    const zeroPersisted=async ()=>page.evaluate(async ()=>{
      const root=await direct.projects[0].archive.getDirectoryHandle('传感器标定');
      for await(const round of root.values()){
        const text=await (await (await round.getFileHandle('draft.json')).getFile()).text();
        if(!text)continue;
        const doc=JSON.parse(text);
        if(doc.sensor_id==='本通道校零验收' && doc.zero_writes?.at(-1)?.after.calibration_sequence===8) return true;
      }
      return false;
    });
    const deadline=Date.now()+20000;
    while(!await zeroPersisted() && Date.now()<deadline)await new Promise(resolve=>setTimeout(resolve,120));
    assert.ok(await zeroPersisted(),'single-channel zero receipt written to the project calibration draft');
    assert.equal(await page.evaluate(()=>window.slowCalFile),true);
    assert.equal(await page.evaluate(()=>window.writes.filter(s=>s==='Z1 EMPTY').length),1);
    await page.locator('#account-button').click();
    await page.locator('#logout').click();
    await login('其他账户','2');
    assert.equal(await page.locator('#project').inputValue(),'');
    await page.locator('#tab-history').click();
    assert.equal(await page.locator('#runs tr').count(),0);
    assert.deepEqual(errors,[]);
    console.log('Browser-direct USB: original calibration, both zero decisions, pump pause/resume and final stop receipts, native plots, save/defer/rename/recycle/restore, persistent files, USB loss and account isolation passed.');
  } catch (error) {
    console.error('Browser errors',errors, 'state',await page.evaluate(()=>({
      writes:window.writes, runs:direct?.snapshot().runs, detail:document.querySelector('#feedback')?.textContent
    })));
    console.error((await page.locator('body').innerText()).slice(0,2000));
    throw error;
  } finally { await browser.close(); }
})().catch(e=>{ console.error(e); process.exitCode=1; });
