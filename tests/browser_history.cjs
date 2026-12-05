const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');

(async () => {
  const [origin, fixture, referenceFile] = process.argv.slice(2);
  const browser = await chromium.launch({headless:true, executablePath:process.env.WORKBENCH_TEST_BROWSER});
  const page = await browser.newPage({ignoreHTTPSErrors:true, viewport:{width:850,height:620}});
  page.setDefaultTimeout(15000);
  const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  const events=[];
  page.on('response',async response=>{
    if(!response.url().endsWith('/api/view'))return;
    const call=response.request().postDataJSON();
    if(!['open','poll'].includes(call?.action))return;
    try{
      const r=await response.json();
      if(call.data.event || call.data.recordReady || call.action==='open' || r.actions?.length)
        events.push([call.action,call.data.event,call.data.recordReady,call.data.mode,call.data.id,r.actions,r.error,
          (r.patch||r.widgets||[]).filter(w=>w.role==='plot-record').map(w=>[w.id,w.disabled])]);
    }catch{}
  });
  await page.addInitScript(()=>{
    Object.defineProperty(navigator,'serial',{value:undefined});
    window.showDirectoryPicker=async ({id})=>(await navigator.storage.getDirectory()).getDirectoryHandle(id,{create:true});
    const handle=FileSystemHandle.prototype,dir=FileSystemDirectoryHandle.prototype;
    const query=handle.queryPermission,request=handle.requestPermission,read=dir.getFileHandle;
    const locked=h=>localStorage.historyTestPermission==='prompt' && ['tank-archive','旧回放'].includes(h.name);
    handle.queryPermission=function(options){return locked(this)?Promise.resolve('prompt'):query.call(this,options);};
    handle.requestPermission=function(options){
      if(!locked(this))return request.call(this,options);
      if(!navigator.userActivation.isActive || options.mode!=='read')throw Error('归档授权需要用户操作和只读权限');
      localStorage.historyTestPermission='granted';return Promise.resolve('granted');
    };
    dir.getFileHandle=function(...args){
      if(locked(this))throw new DOMException('读取权限需要恢复','NotAllowedError');
      return read.apply(this,args);
    };
  });
  const overlay=page.locator('#native-overlay');
  const closePlot=async()=>{
    await page.locator('#close-native').click();await page.locator('#native-dialog').waitFor({state:'hidden'});
  };
  const fraction=()=>overlay.locator('input[data-kind=TEntry]').evaluateAll(entries=>entries.slice(0,2).map(el=>Number(el.value)));
  try {
    await page.goto(origin);await page.locator('#username').fill('串口验收');await page.locator('#password').fill('1');
    await page.locator('#login-button').click();await page.locator('#start').waitFor();
    const header=page.locator('#tab-experiment'), scroll=page.locator('#native-workbench .native-scrollport').first();
    const before=await header.boundingBox();
    await scroll.hover({position:{x:40,y:140}});await page.mouse.wheel(0,580);
    await page.waitForFunction(()=>document.querySelector('.native-scrollport')?.scrollTop>100);
    assert.equal((await header.boundingBox()).y,before.y);
    assert.equal(await page.evaluate(()=>scrollY),0);
    await page.getByRole('button',{name:'管理项目',exact:true}).click();await page.locator('#new-project').fill('历史验收');
    await page.locator('#pick-project').click();await page.locator('#pick-archive').click();await page.locator('#add-project').click();
    await page.locator('#projects').waitFor({state:'hidden'});
    const original=fixture?JSON.parse(readFileSync(fixture,'utf8')):null;
    const id=await page.evaluate(async files=>{
      const p=direct.projects[0], bucket=await p.archive.getDirectoryHandle('自选归档',{create:true});
      const write=async(dir,n,data)=>{
        const w=await (await dir.getFileHandle(n,{create:true})).createWritable();
        await w.write(data);await w.close();
      };
      const run=await bucket.getDirectoryHandle('已有采集',{create:true});
      if(!files){
        const req={id:'25747f5091b4493a91ca4ba9e107e041',project:'board-pid',project_label:'四水箱',scenario_label:'原运行',algorithm_label:'板载 PI',source:'uno-r4',created_at:'2026-10-01T08:00:00'};
        const rows=12000;
        files={'request.json':JSON.stringify(req),'status.json':'{"state":"complete"}',
          'result.json':JSON.stringify({metrics:[],charts:['下箱液位','上箱液位','双泵'].map(title=>({title,unit:'cm',series:['观测'],points:[[0,2],[1,3]],steps:[]}))}),
          'samples.csv':'board_ms,L1_cm,L2_cm,L3_cm,L4_cm,pwm_A,pwm_B\n'+Array.from({length:rows},(_,i)=>[1000+i*20,1,2+Math.sin(i/150),3,4,30,40].join(',')).join('\n'),
          'adc.csv':'board_ms,L1_adc1,L2_adc1,L3_adc1,L4_adc1\n'+Array.from({length:rows},(_,i)=>[1000+i*20,1200+i%10,2200,3200,4200].join(',')).join('\n')};
      }
      for(const [key,data] of Object.entries(files))await write(run,key,data);
      const old=await bucket.getDirectoryHandle('旧回放',{create:true});
      await write(old,'request.json',JSON.stringify({id:'d4c1cfe71eea4aa1b5ab806ea78d578b',project:'replay',kind:'csv',project_label:'历史验收',
        scenario_label:'旧回放',algorithm_label:'回放',created_at:'2026-09-01T08:00:00',source:'archive',replay:{observe:['test_level']}}));
      await write(old,'status.json','{"state":"complete"}');
      await write(old,'result.json','{"metrics":[],"charts":[]}');
      await write(old,'data.csv','t_s,test_level\n0,2\n1.25,4\n3,1\n');
      const imported=await bucket.getDirectoryHandle('外部源回放',{create:true});
      await write(imported,'request.json',JSON.stringify({id:'fd565be3ec92459493ad6044a8d32bf1',project:'replay',kind:'csv',project_label:'历史验收',
        scenario_label:'外部源回放',algorithm_label:'回放',created_at:'2026-08-01T08:00:00',source:'archive',workspace:{path:'C:\\实验'},
        record_path:'C:\\实验\\历史数据\\测量.csv',replay:{time_column:'ms',time_scale:.001,observe:['测量值']}}));
      await write(imported,'status.json','{"state":"complete"}');
      const originals=await p.root.getDirectoryHandle('历史数据',{create:true});
      await write(originals,'测量.csv','ms,测量值\n1000,5\n2000,3\n5500,6\n');
      for(let i=0;i<22;i++){
        const report=await bucket.getDirectoryHandle('分析记录'+i,{create:true});
        await write(report,'summary.json','{"status":"complete","usable_test_trials":2}');
      }
      return JSON.parse(files['request.json']).id;
    },original);
    await page.locator('#tab-history').click();
    await page.waitForFunction(()=>document.querySelectorAll('#runs tr').length>=25);
    const table=page.locator('#history'),tableHeader=await table.locator('thead').boundingBox();
    await table.hover({position:{x:130,y:100}});await page.mouse.wheel(0,260);
    await page.waitForFunction(()=>document.querySelector('#history').scrollTop>40);
    assert.equal((await table.locator('thead').boundingBox()).y,tableHeader.y);
    const row=page.locator('[data-run="'+id+'"]');
    await row.click();await page.locator('#plot-record').click();
    await overlay.getByRole('tab',{name:'原始 ADC',exact:true}).waitFor();
    if(referenceFile){
      const reference=JSON.parse(readFileSync(referenceFile,'utf8'));
      assert.deepEqual(await fraction(),reference.range);
      assert.deepEqual(await overlay.getByRole('tab').allTextContents(),reference.tabs.map(t=>t.title));
      for(const tab of reference.tabs){
        await overlay.getByRole('tab',{name:tab.title,exact:true}).click();
        await page.waitForFunction(expected=>{
          const names=[...document.querySelectorAll('#native-overlay button[data-kind=Checkbutton]')].map(b=>
            [b.textContent.replace(/^[☑☐] /u,''),b.getAttribute('aria-pressed')==='true']);
          return JSON.stringify(names)===JSON.stringify(expected);
        },tab.traces,{timeout:15000});
      }
      await overlay.getByRole('tab',{name:reference.tabs[0].title,exact:true}).click();
      await page.waitForFunction(()=>document.querySelector('#native-overlay [role=tab]')?.getAttribute('aria-selected')==='true');
      console.log('Desktop parity',reference.tabs.map(t=>[t.title,t.traces.length]),'range seconds',reference.range);
    }
    const dataChart=overlay.locator('.native-scrollport canvas').first();
    const box=await dataChart.boundingBox();assert.ok(box.width>400 && box.height>120);
    // The Tk renderer and browser must both paint an actual line over multiple timestamps.
    await page.waitForFunction(()=>[...document.querySelectorAll('#native-overlay .native-scrollport canvas')].some(el=>{
      const lines=JSON.parse(el._paint||'[]').filter(i=>i.type==='line' && i.xy.length>6);
      if(!lines.length)return false;
      const {data}=el.getContext('2d').getImageData(0,0,el.width,el.height);
      for(let i=0;i<data.length;i+=4)if(data[i+3]>200 && Math.max(data[i],data[i+1],data[i+2])-Math.min(data[i],data[i+1],data[i+2])>50)return true;
      return false;
    }));
    const full=await fraction();assert.ok(full[1]>full[0]);
    const pos={x:Math.round(box.width*.55),y:Math.round(box.height*.77)};
    await dataChart.hover({position:pos});await overlay.getByText(/^光标 [\d.]+ s$/).first().waitFor();
    await dataChart.click({position:pos});await overlay.getByText(/^固定 [\d.]+ s$/).first().waitFor();
    await page.keyboard.press('Escape');await overlay.getByText(/^末次采样 [\d.]+ s$/).first().waitFor();
    await page.keyboard.down('Control');await page.mouse.wheel(0,-140);await page.keyboard.up('Control');
    await page.waitForFunction(([a,b])=>{
      const v=[...document.querySelectorAll('#native-overlay input[data-kind=TEntry]')].map(e=>+e.value);
      return v[1]-v[0]<(b-a)*.9;
    },full);
    const zoom=await fraction();
    await page.mouse.down({button:'right'});await page.mouse.move(box.x+pos.x+36,box.y+pos.y,{steps:4});await page.mouse.up({button:'right'});
    await page.waitForFunction(a=>Math.abs(Number(document.querySelector('#native-overlay input[data-kind=TEntry]').value)-a)>0.001,zoom[0]);
    await overlay.getByRole('button',{name:'全段',exact:true}).click();
    await page.waitForFunction(([a,b])=>{const e=document.querySelectorAll('#native-overlay input[data-kind=TEntry]');return +e[0].value===a && +e[1].value===b;},full);
    await page.mouse.move(box.x+pos.x,box.y+pos.y);await page.mouse.down();
    await page.mouse.move(box.x+pos.x+70,box.y+pos.y,{steps:5});await page.mouse.up();
    await page.waitForFunction(b=>+document.querySelectorAll('#native-overlay input[data-kind=TEntry]')[1].value<b,full[1]);
    await overlay.getByRole('tab',{name:'原始 ADC',exact:true}).click();
    await overlay.getByText(/L4 原始读数/).first().waitFor();
    const plotPort=overlay.locator('.native-scrollport').first();
    await plotPort.hover({position:{x:90,y:80}});await page.mouse.wheel(0,410);
    await page.waitForFunction(()=>document.querySelector('#native-overlay .native-scrollport')?.scrollTop>60);
    await closePlot();
    await row.dblclick();
    const result=page.locator('.native-group[data-area=result]');
    await result.locator('canvas').first().waitFor();
    const details=page.locator('#native-workbench .native-scrollport').filter({has:result.locator('canvas').first()});
    await details.hover({position:{x:120,y:80}});await page.mouse.wheel(0,360);
    await page.waitForFunction(()=>[...document.querySelectorAll('#native-workbench .native-scrollport')].some(el=>el.scrollTop>60));
    await result.locator('canvas').first().dblclick();await overlay.getByRole('tab',{name:'原始 ADC',exact:true}).waitFor();await closePlot();
    await page.getByRole('button',{name:/返回.*列表/}).click();
    await page.locator('[data-run="d4c1cfe71eea4aa1b5ab806ea78d578b"]').click();await page.locator('#plot-record').click();
    await overlay.getByRole('button',{name:'test_level',exact:false}).waitFor();
    assert.deepEqual(await fraction(),[0,3]);await closePlot();
    await page.locator('[data-run="fd565be3ec92459493ad6044a8d32bf1"]').click();await page.locator('#plot-record').click();
    await overlay.getByRole('button',{name:/测量值/}).waitFor();assert.deepEqual(await fraction(),[0,4.5]);await closePlot();
    await page.evaluate(()=>{localStorage.historyTestPermission='prompt';});await page.reload();
    await page.locator('#tab-history').click();await page.locator('[data-run="d4c1cfe71eea4aa1b5ab806ea78d578b"]').click();
    await page.locator('#history-permission').click();
    await page.locator('#plot-record').click();await overlay.getByRole('button',{name:/test_level/}).waitFor();
    assert.deepEqual(await fraction(),[0,3]);assert.equal(await page.evaluate(()=>localStorage.historyTestPermission),'granted');
    assert.deepEqual(errors,[]);
    console.log('History: pane scrolling, local nested archive, narrow selection, double-click, painted ADC and liquid traces, zoom/pan/reset, archive CSV, project CSV and renewed read permission passed.');
  }catch(e){
    console.error('History browser',await page.locator('#feedback').textContent(),await page.locator('#native-title').textContent(),
      await page.evaluate(()=>({list:!!document.querySelector('#runs'),selected:document.querySelector('#runs tr[aria-selected=true]')?.dataset.run,
        plotDisabled:document.querySelector('#plot-record')?.disabled,open:document.querySelector('#native-dialog').open,
        overlay:document.querySelector('#native-overlay')?.textContent?.slice(0,230),result:document.querySelector('.native-group[data-area=result]')?.textContent?.slice(0,230),
        canvases:document.querySelectorAll('.native-group[data-area=result] canvas').length})),errors,JSON.stringify(events.slice(-22)));
    throw e;
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
