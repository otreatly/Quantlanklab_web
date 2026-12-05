const {chromium} = require('playwright');
const {readFileSync} = require('node:fs');
const assert = require('node:assert/strict');
(async () => {
  const [origin, fixture] = process.argv.slice(2);
  const browser = await chromium.launch({headless:true,executablePath:process.env.WORKBENCH_TEST_BROWSER});
  const context = await browser.newContext({ignoreHTTPSErrors:true});
  const page = await context.newPage(), errors = [], network = [];
  page.on('pageerror',e => errors.push(e.message));
  page.on('request',r => network.push(r.url() + ' ' + (r.postData() || '')));
  page.on('websocket',ws => ws.on('framesent',f => network.push(String(f.payload))));
  const source = [
    'import numpy as np','from 配置 import PWM','from pathlib import Path',
    "assert Path.cwd().name == 'project'","print('LOCAL_IMPORT_LOG')",
    "ALGORITHM = {'variants':{'other':'另一模式','lab':'本机闭环验证'},'observes':['L2_cm']}",
    "def initialize(model):","    print('CLIENT_ONLY_PRINT')","    return {'calls': 0}",
    'def step(model, observation, state):',"    state['calls'] += 1",
    "    return {'pump_a_pwm': int(np.array(PWM)), 'pump_b_pwm': PWM+1}",''].join('\n');
  await context.addInitScript(({replies, source}) => {
    if (window !== top) return;
    const serial = new EventTarget(); let input, granted = false;
    window.writes = [];
    const port = {getInfo:()=>({usbVendorId:0x2341,usbProductId:0x1002}),setSignals:async()=>{},close:async()=>{},
      open: async () => {
        port.readable = new ReadableStream({start(c){input=c;}});
        port.writable = new WritableStream({write(bytes){
          const line = new TextDecoder().decode(bytes).trim();window.writes.push(line);
          if (!(line in replies)) throw Error('Unexpected board command: ' + line);
          if (replies[line]) input.enqueue(new TextEncoder().encode(replies[line]));
        }});
      }};
    serial.getPorts = async () => granted ? [port] : [];
    serial.requestPort = async () => {granted=true;return port;};
    Object.defineProperty(navigator,'serial',{value:serial});
    window.showDirectoryPicker = async ({id}) => {
      const folder = await (await navigator.storage.getDirectory()).getDirectoryHandle(id,{create:true});
      if (id === 'tank-project') {
        await writeLocalFile(folder,'配置.py','PWM = 2\n# LOCAL_MODULE_SENTINEL\n');
        const dir=await folder.getDirectoryHandle('controllers',{create:true});
        await writeLocalFile(dir,'错误接口.py','async def step(model, observation, state): pass\n');
        await writeLocalFile(dir,'缺失依赖.py','import missing_project_package\ndef step(m,o,s): return {}\n');
        await writeLocalFile(dir,'慢导入.py','while True: pass\ndef step(m,o,s): return {}\n');
      }
      return folder;
    };
    window.showOpenFilePicker = async () => {
      const folder = await (await navigator.storage.getDirectory()).getDirectoryHandle('用户算法',{create:true});
      await writeLocalFile(folder,'我的控制.py',source);
      return [await folder.getFileHandle('我的控制.py')];
    };
  },{replies:JSON.parse(readFileSync(fixture,'utf8')), source});
  try {
    await page.goto(origin);await page.locator('#username').fill('串口验收');await page.locator('#password').fill('1');
    await page.locator('#login-button').click();await page.getByRole('button',{name:'管理项目',exact:true}).click();
    await page.locator('#new-project').fill('本机 Python 项目');await page.locator('#pick-project').click();
    await page.locator('#pick-archive').click();await page.locator('#add-project').click();
    await page.locator('#projects').waitFor({state:'hidden'});
    await page.evaluate(()=>{
      const original=FileSystemDirectoryHandle.prototype.getDirectoryHandle;
      FileSystemDirectoryHandle.prototype.getDirectoryHandle=async function(name,...args){
        if(name==='controllers' && this.name==='tank-project' && !window.releaseScan){
          await new Promise(resolve=>window.releaseScan=resolve);
        }
        return original.call(this,name,...args);
      };
    });
    await page.getByRole('button',{name:'外部算法',exact:true}).click();
    await page.waitForFunction(()=>typeof window.releaseScan==='function');
    await page.locator('[data-local=external-file]').click();
    const picker=page.locator('#external-choice');
    await page.waitForFunction(()=>document.querySelector('#external-choice').selectedOptions[0]?.textContent==='另一模式 · 我的控制.py');
    await page.evaluate(()=>window.releaseScan());
    await picker.selectOption({label:'本机闭环验证 · 我的控制.py'});
    const detail=page.locator('#external-status');
    await page.waitForFunction(()=>document.querySelector('#external-status').textContent.includes('观测  L2_cm'));
    for(const width of [540,1280]){
      await page.setViewportSize({width,height:760});
      await detail.scrollIntoViewIfNeeded();
      assert.ok(await detail.evaluate(e=>e.scrollHeight<=e.clientHeight+2 && e.clientWidth>0));
      assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    }
    for (const [i,k] of [...'aBbA'].entries()) await page.locator('#route-'+i).selectOption({index:['A','a','B','b'].indexOf(k)});
    await page.locator('#edit-L2').fill('6');await page.locator('#edit-L4').fill('6');
    await page.locator('#edit-duration').fill('0.5');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    await page.locator('#simulate').click();
    const complete = async n => {
      await page.waitForFunction(n=>direct?.entries.length===n && !direct.operation, n, {timeout:40000});
      await page.locator('#save-confirm').click();await page.locator('#save-dialog').waitFor({state:'hidden'});
    };
    const readLast = () => page.evaluate(async () => {
      const e=direct.entries.at(-1);
      const read=async name=>(await (await e.folder.getFileHandle(name)).getFile()).text();
      const texts={};
      for await(const [name,handle] of e.folder) if(handle.kind==='file') texts[name]=await read(name);
      return {run:e.run,texts};
    });
    await complete(1);
    let record=await readLast();
    assert.equal(record.run.status,'complete',JSON.stringify(record.run));
    assert.deepEqual(await page.evaluate(()=>window.writes),[]);
    assert.equal(record.texts['controller_source.py'],source);
    assert.match(record.texts['algorithm.log'],/CLIENT_ONLY_PRINT/);
    assert.match(record.texts['algorithm.log'],/LOCAL_IMPORT_LOG/);
    assert.match(record.texts['control.csv'],/simulated,0,1,0,2,3,2,3/);
    assert.equal(JSON.parse(record.texts['request.json']).project,'controller-sim');
    assert.equal(JSON.parse(record.texts['model.json']).variant,'lab');
    await page.locator('#port').selectOption(':choose-port');await page.locator('#start').click();await page.getByRole('button',{name:'沿用已存零点启动',exact:true}).click();
    await complete(2);
    record=await readLast();
    assert.equal(record.run.status,'complete',JSON.stringify(record.run));
    assert.equal(record.run.stop_confirmed,true);
    assert.match(record.texts['control.csv'],/applied,0,3,4000,2,3,2,3,4010/);
    assert.match(record.texts['raw.log'],/JOINT STOPPED/);
    assert.equal(JSON.parse(record.texts['request.json']).project,'board-external');
    assert.equal(JSON.parse(record.texts['board.json']).run_zero.status,'reused');
    await page.getByRole('button',{name:'+ 静置段',exact:true}).click();
    await page.locator('#edit-duration').fill('0.5');
    await page.getByRole('button',{name:'保存方案',exact:true}).click();
    await page.locator('#simulate').click();
    await complete(3);
    record=await readLast();
    assert.equal(record.run.status,'complete',JSON.stringify(record.run));
    assert.match(record.texts['stages.csv'],/2,500,rest/);
    await page.locator('#remove-stage').click();
    await page.evaluate(async () => {
      const file=direct.projects[0].chosen;
      const stream=await file.createWritable();
      await stream.write("def step(model, observation, state):\n    return {'pump_a_pwm': 1.5, 'pump_b_pwm': 0}\n");
      await stream.close();
    });
    await page.locator('#simulate').click();
    await page.waitForFunction(()=>document.querySelector('#feedback').textContent.includes('已修改'));
    assert.equal(await page.evaluate(()=>direct.entries.length),3);
    await page.locator('[data-local=external-refresh]').click();
    await page.waitForFunction(()=>document.querySelector('#external-choice').selectedOptions[0]?.textContent==='我的控制 · 我的控制.py');
    await page.locator('#start').click();await page.getByRole('button',{name:'沿用已存零点启动',exact:true}).click();
    await complete(4);
    record=await readLast();
    assert.equal(record.run.status,'failed');
    assert.equal(record.run.stop_confirmed,true);
    assert.match(record.texts['algorithm.log'],/整数/);
    assert.equal(await page.evaluate(()=>window.writes.filter(v=>v.startsWith('JOUT')).length),1);
    await picker.selectOption({label:'错误接口.py（待修复）'});
    await page.waitForFunction(()=>document.querySelector('#simulate').disabled && document.querySelector('#external-status').textContent.includes('同步函数'));
    await picker.selectOption({label:'缺失依赖 · 缺失依赖.py'});
    const writeCount=await page.evaluate(()=>window.writes.length);
    await page.locator('#simulate').click();
    await page.waitForFunction(()=>!direct.operation && document.querySelector('#feedback').textContent.includes('missing_project_package'));
    assert.equal(await page.evaluate(()=>window.writes.length),writeCount);
    assert.equal(await page.evaluate(()=>direct.entries.length),4);
    await picker.selectOption({label:'慢导入 · 慢导入.py'});
    await page.locator('#simulate').click();
    await page.waitForFunction(()=>document.querySelector('#external-status').textContent.includes('正在导入'));
    await page.locator('#stop').click();
    await page.waitForFunction(()=>!direct.operation && document.querySelector('#feedback').textContent.includes('已取消'));
    assert.equal(await page.evaluate(()=>window.writes.length),writeCount);
    await picker.selectOption({label:'工作台接口示例'});
    await page.locator('#simulate').click();
    await complete(5);
    record=await readLast();
    assert.equal(record.run.status,'complete',JSON.stringify(record.run));
    assert.match(record.texts['controller_source.py'],/def limit_pwm/);
    assert.match(record.texts['control.csv'],/simulated,0,1,0,0,0,0,0/);
    assert.ok(network.every(line=>!line.includes('CLIENT_ONLY_PRINT') && !line.includes('LOCAL_MODULE_SENTINEL') && !line.includes('我的控制.py')));
    assert.deepEqual(errors,[]);
    console.log('Browser-local Python: scan/picker race, responsive details, variants, project imports and offline NumPy, simulation, serial replay, bad signatures, changed source, dependency failure, cancellation during import and template recovery passed.');
  } catch (e) {
    console.error('Local Python check',await page.evaluate(()=>({writes:window.writes, errors:document.querySelector('#external-status')?.textContent,
      feedback:document.querySelector('#feedback')?.textContent,runs:direct?.entries.map(e=>e.run)})),errors);
    throw e;
  } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
