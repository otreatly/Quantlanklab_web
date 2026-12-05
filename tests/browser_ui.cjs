const { chromium } = require('playwright');
const { readFileSync, appendFileSync, writeFileSync } = require('node:fs');
const {dirname, join} = require('node:path');
const assert = require('node:assert/strict');
(async () => {
  const b = await chromium.launch({
    executablePath: process.env.WORKBENCH_TEST_BROWSER || undefined,
    headless: true
  });
  const context = await b.newContext({
    viewport: { width: 1180, height: 790 },
    ignoreHTTPSErrors: true,
    locale: 'zh-CN'
  });
  const page = await context.newPage();
  page.setDefaultTimeout(9000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  page.on('console', (msg) => {
    if (msg.type() === 'error' && !msg.text().includes('Failed to load resource')) errors.push(msg.text());
  });
  const origin = process.argv[2],
    baseline = JSON.parse(readFileSync(process.argv[3], 'utf8'));
  try {
    await page.goto(origin);
    await page.locator('#username').fill('界面验收');
    await page.locator('#password').fill('1');
    await page.locator('#login-button').click();
    await page.locator('#workspace').waitFor();
    await page.locator('#start').waitFor();
    const header=()=>page.locator('#native-workbench [role=tab]').allTextContents();
    const tabs=(await header()).map(n=>n.replace(/\s+\d+$/,'').trim());
    assert.deepEqual(tabs,baseline.tabs);
    assert.deepEqual(await page.locator('#route-0 option').allTextContents(),baseline.routes);
    assert.deepEqual(await page.locator('#stages thead td').allTextContents(),baseline.stages);
    assert.deepEqual(await page.locator('[data-kind=TRadiobutton]').allTextContents(),baseline.modes);
    await page.waitForFunction(()=>document.querySelector('#monitor').getBoundingClientRect().x>
      document.querySelector('#configuration').getBoundingClientRect().x);
    const initial=await page.evaluate(()=>liveView.id);
    await page.locator('#tab-history').click();await page.locator('#history').waitFor();
    assert.deepEqual(await page.locator('#history thead td').allTextContents(),baseline.history);
    await page.locator('#tab-calibration').click();
    await page.locator('.native-group[data-area=calibration] [data-kind=TRadiobutton]').first().waitFor();
    assert.deepEqual(await page.locator('.native-group[data-area=calibration] [data-kind=TRadiobutton]').evaluateAll(
      rows=>rows.map(r=>r.textContent.split('\n')[0])),baseline.sensors);
    await page.locator('#tab-experiment').click();await page.locator('#start').waitFor();
    assert.equal(await page.evaluate(()=>liveView.id),initial);
    await page.locator('#account-button').click();
    await page.locator('#current-password').fill('1');
    await page.locator('#account-name').fill('乙');
    await page.locator('#new-password').fill('乙');
    await page.locator('#repeat-password').fill('乙');
    await page.locator('#account-save').click();
    await page.locator('#account').waitFor({ state: 'hidden' });
    await page.getByRole('button',{name:'管理项目',exact:true}).click();
    assert.equal(await page.locator('a[download], #device').count(), 0);
    await page.locator('#pick-project').waitFor();
    await page.locator('#projects [data-close]').click();
    await page.getByRole('button',{name:'外部算法',exact:true}).click();
    await page.waitForFunction(()=>document.querySelector('#external-choice')?.selectedOptions[0]?.textContent==='工作台接口示例');
    assert.ok(await page.locator('#simulate').isDisabled());
    await page.getByRole('button',{name:'算法接入指南',exact:true}).click();
    await page.locator('#guide-tabs [aria-current="page"]').waitFor();
    assert.equal(await page.locator('#guide-tabs [aria-current="page"]').innerText(), '项目算法接入');
    await page.locator('#guide-page a').filter({hasText:'查看完整 Python 模板'}).first().click();
    await page.locator('#guide-copy').waitFor();
    assert.match(await page.locator('#guide-page pre').innerText(), /def step\(model, observation, state\)/);
    await context.grantPermissions(['clipboard-read','clipboard-write'],{origin});
    await page.locator('#guide-copy').click();
    assert.match(await page.evaluate(()=>navigator.clipboard.readText()), /def step\(model, observation, state\)/);
    await page.locator('#guide-back').click();
    await page.locator('#guide-tabs button').filter({hasText:'快速使用'}).click();
    assert.equal(await page.locator('#guide-tabs [aria-current="page"]').innerText(), '快速使用');
    appendFileSync(process.argv[4], '\n## 同一窗口自动同步验收\n', 'utf8');
    await page.waitForFunction(()=>document.querySelector('#guide-page').textContent.includes('同一窗口自动同步验收'));
    await page.locator('#help [data-close]').click();
    // These are independent files in the disposable portable installation prepared by check_browser.py.
    const fixture = join(dirname(process.argv[4]),'program','quadtank');
    function edit(name, before, after) {
      const file = join(fixture,name), src = readFileSync(file,'utf8');
      assert.ok(src.includes(before),before);
      writeFileSync(file,src.replace(before,after),'utf8');
    }
    edit('desktop_config.py','model.grid(row=4,','model.grid(row=5,');
    edit('desktop_config.py','modes.grid(row=5,','modes.grid(row=4,');
    edit('desktop.py','width < max(970,','width < max(1640,');
    edit('desktop.py','class Desktop:', 'class ProjectTab(ttk.Frame):\n    def __init__(self,up):\n        super().__init__(up)\n        label=ttk.Label(self,text="等待")\n        label.pack()\n        ttk.Button(self,text="源按钮",command=lambda:label.configure(text="原版回调已执行")).pack()\n\nclass Desktop:');
    edit('desktop.py','text="沿用已存零点启动"','text="使用已存零点启动"');
    edit('desktop.py','        self.notebook.bind("<<NotebookTabChanged>>"',
      '        self.notebook.insert(0, self.calibration)\n        self.notebook.add(ProjectTab(self.notebook),text="源页签")\n        self.notebook.bind("<<NotebookTabChanged>>"');
    edit('live_plots.py','return (*levels, error, pumps, *adc)',
      'return (*levels, error, pumps, *adc, LivePlot(self.body, "新增液位曲线", "cm", tank_signals("levels", (0, 1)), level=True))');
    edit('desktop_config.py','        self.refresh()\n        self.refresh_ports(check=False)','        self.refresh()\n        self.refresh_ports(check=False)\n        self.source_label=ttk.Label(frame,text="等待源按钮")\n        self.source_label.grid(row=13,column=0)\n        ttk.Button(frame,text="本次新增配置按钮",command=self.source_action).grid(row=14,column=0)');
    edit('desktop_config.py','    def select_mode(self):','    def source_action(self):\n        from .source_callback import message\n        self.source_label.configure(text=message())\n\n    def select_mode(self):');
    writeFileSync(join(fixture,'source_callback.py'),'def message():\n    return "绿色版配置回调已执行"\n');
    edit('desktop.py','        self.notebook = ttk.Notebook(outer)','        ttk.Button(heading,text="原版标题栏操作",command=lambda:self.form.source_action()).pack(side="right")\n        self.notebook = ttk.Notebook(outer)');
    const expectLayout=async()=>{
      await page.getByRole('button',{name:'原版标题栏操作',exact:true}).waitFor({timeout:20000});
      assert.equal(await page.evaluate(()=>document.querySelector('[role=tab]').id),'tab-calibration');
      await page.locator('#tab-experiment').click();
      await page.getByRole('button',{name:'本次新增配置按钮',exact:true}).click();
      await page.getByText('绿色版配置回调已执行',{exact:true}).waitFor();
      assert.ok((await page.locator('#monitor').boundingBox()).y>(await page.locator('#configuration').boundingBox()).y);
    };
    await expectLayout();
    await page.getByRole('tab',{name:'源页签'}).click();
    await page.getByRole('button',{name:'源按钮',exact:true}).click();
    await page.getByText('原版回调已执行',{exact:true}).waitFor();
    await page.reload();await expectLayout();
    await page.getByRole('button',{name:'直接控制泵',exact:true}).click();
    await page.locator('#manual-panel').waitFor();
    assert.equal(await page.locator('#stage-group').count(),0);
    assert.equal(await page.locator('#start').isDisabled(),true);
    await page.getByRole('button',{name:'板载自整定 PI',exact:true}).click();
    await page.getByRole('button',{name:'+ 目标段',exact:true}).click();
    await page.waitForFunction(()=>document.querySelectorAll('#stages tbody tr').length===2);
    await page.getByRole('button',{name:'删除',exact:true}).click();
    await page.waitForFunction(()=>document.querySelectorAll('#stages tbody tr').length===1);
    await page.setViewportSize({ width: 390, height: 844 });
    for (const tab of ['experiment', 'history', 'calibration']) {
      await page.locator('#tab-' + tab).click();
      assert.ok(
        await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
        'overflow ' + tab
      );
    }
    // A real wire change restricts device work, including on a fresh authenticated page.
    edit('board_pid.py','QTL5 = ','QTL5 = ["changed_wire_field"] + ');
    await page.waitForFunction(()=>document.querySelector('#source-notice').textContent.includes('设备接口已更新'));
    await page.reload();
    await page.locator('#workspace').waitFor();
    await page.locator('#port').waitFor();
    await page.locator('#tab-history').click();await page.locator('#history').waitFor();
    edit('board_pid.py','QTL5 = ["changed_wire_field"] + ','QTL5 = ');
    await page.waitForFunction(()=>document.querySelector('#source-notice').hidden);
    await page.locator('#account-button').click();
    await page.locator('#logout').click();
    await page.locator('#login-view').waitFor();
    await page.locator('#username').fill('乙');
    await page.locator('#password').fill('乙');
    await page.locator('#login-button').click();
    await page.locator('#workspace').waitFor();
    assert.deepEqual(errors, []);
    console.log(
      'Browser: desktop tabs, keyboard-accessible dialogs, credential change, project controls and narrow viewport passed.'
    );
  } catch (e) {
    console.error('Browser errors:', errors);
    console.error((await page.locator('body').innerText()).slice(0, 2600));
    throw e;
  } finally {
    await b.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
