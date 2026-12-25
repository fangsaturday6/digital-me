// 安装 playwright 并准备 Chrome 后执行 node tests/test_workbuddy_ui.cjs。所有请求都在浏览器内模拟。
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');

async function check(page) {
  let engine = 'codex', state = 'missing', reject = true, posts = [], errors = [];
  page.on('pageerror', err => { errors = [...errors, err.message]; });
  await page.route('**/*', route => {
    const req = route.request(), url = new URL(req.url()).pathname;
    if (url === '/') return route.fulfill({path: path.join(__dirname, '../core/webui/index.html')});
    if (req.method() === 'POST') {
      const body = req.postDataJSON();
      posts = [...posts, [url, body]];
      if (url === '/api/engine') {
        if (reject) return route.fulfill({json: {ok: false, error: '请先登录 WorkBuddy'}});
        engine = body.engine;
      }
      return route.fulfill({json: {ok: true}});
    }
    if (url === '/api/engine') return route.fulfill({json: {
      engine, base_url: '', states: {claude: 'ok', api: 'out', codex: 'ok', workbuddy: state}
    }});
    return route.fulfill({json: {}});
  });

  const workbuddy = page.getByRole('radio', {name: 'WorkBuddy'});
  const setup = page.locator('#engine-workbuddy-setup');
  const test = page.locator('#engine-test');
  const pick = ['/api/engine', {engine: 'workbuddy'}];
  const probe = ['/api/engine/test', {}];
  await page.goto('https://me.invalid/#settings/engine');
  await test.waitFor();
  assert.equal(await workbuddy.count(), 1);
  for (const [status, label] of [['missing', '安装'], ['out', '登录']]) {
    state = status;
    await page.evaluate(() => window.dispatchEvent(new Event('focus')));
    await setup.getByText(label).waitFor();
    assert.equal(await workbuddy.isEnabled(), false);
    await Promise.all([page.waitForResponse('**/api/engine/setup'), setup.click()]);
    assert.deepEqual(posts.at(-1), ['/api/engine/setup', {engine: 'workbuddy'}]);
  }

  state = 'unknown';
  await page.reload();
  await page.getByText('待验证').waitFor();
  assert.equal(await setup.innerText(), '登录');
  await workbuddy.click();
  await page.getByText('请先登录 WorkBuddy').waitFor();
  assert.equal(await page.locator('#engine-codex').isChecked(), true);
  assert.deepEqual(posts.slice(2), [pick]);

  reject = false;
  await workbuddy.click();
  await page.locator('.set-row:has(#engine-workbuddy) #engine-test').waitFor();
  assert.equal(await workbuddy.isChecked(), true);
  assert.deepEqual(posts.slice(2), [pick, pick]);
  state = 'ok';
  await test.click();
  await setup.waitFor({state: 'detached'});
  assert.deepEqual(posts.slice(2), [pick, pick, probe]);
  await page.locator('#engine-codex').click();
  await page.locator('.set-row:has(#engine-codex) #engine-test').waitFor();
  assert.deepEqual(posts.slice(4), [probe, ['/api/engine', {engine: 'codex'}], probe]);
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch({channel: 'chrome'});
  try {
    for (const width of [1200, 375]) {
      const page = await browser.newPage({viewport: {width, height: 800}});
      page.setDefaultTimeout(4000);
      await check(page);
      await page.close();
      console.log('WorkBuddy UI OK', width);
    }
  } finally { await browser.close(); }
})();
