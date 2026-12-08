const { chromium } = require('playwright-core');
const assert = require('node:assert/strict');

async function main() {
  const base = process.env.N2D_QA_URL;
  const output = process.env.N2D_QA_OUTPUT;
  const browser = await chromium.launch({
    executablePath: process.env.N2D_QA_CHROMIUM,
    headless: true,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
    const errors = [];
    const external = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('request', request => {
      if (/^https?:/.test(request.url()) && new URL(request.url()).origin !== new URL(base).origin)
        external.push(request.url());
    });

    await page.goto(base + '/radar?source=local&period=all');
    const event = page.locator('[data-radar-event="e_a"]');
    assert.match(await event.innerText(), /WorldNewsAPI/);
    assert.match(await event.innerText(), /GDELT GKG/);
    await event.locator('summary').click();
    assert.match(await event.innerText(), /报道媒体/);
    assert.equal(await event.locator('a[href="/articles/a?revision=1"]').count(), 1);
    assert.equal(await page.locator('header a[href="/graphs"]').count(), 0);
    assert.equal(await page.locator('[data-radar-network], [data-country-chart]').count(), 0);
    await page.screenshot({path: output + '/sources.png', fullPage: true});

    const responseFor = (path, method) => page.waitForResponse(response =>
      new URL(response.url()).pathname === path && response.request().method() === method);
    const rooted = responseFor('/api/graphs', 'GET');
    await event.locator('[data-event-graph]').click();
    const snapshot = await (await rooted).json();
    assert.equal(new URL(page.url()).searchParams.get('center'), 'e_a');
    assert.equal(await page.locator('#graph-scope').inputValue(), 'organized');
    assert.equal(snapshot.backend, 'falkordb', JSON.stringify(snapshot.reason));
    assert(snapshot.nodes.some(node => node.id === 'Event:e_a'));
    assert(snapshot.edges.some(edge => edge.kind === 'HAS_SOURCE' && edge.source === 'Event:e_a'));
    await page.locator('#graph-nodes button').first().waitFor();
    await page.locator('#graph-limit').selectOption('5000');
    const larger = responseFor('/api/graphs', 'GET');
    await page.locator('.graph-options button[type="submit"]').click();
    const largeSnapshot = await (await larger).json();
    assert.equal(largeSnapshot.node_limit, 5000);
    assert(largeSnapshot.nodes.some(node => node.id === 'Event:e_a'));
    const personEvidence = new URL('/api/graphs', base);
    personEvidence.search = new URLSearchParams({
      scope: 'organized', period: 'all', center: 'e_a', entity: 'Donald Trump', relation: 'people',
    });
    const personResponse = await page.request.get(personEvidence.href);
    assert(personResponse.ok());
    const person = await personResponse.json();
    assert(person.nodes.some(node => node.id === 'Referent:person:donald-trump'));
    for (const kind of ['HAS_SOURCE', 'DESCRIBES', 'HAS_ARGUMENT', 'REFERS_TO']) {
      assert(person.edges.some(edge => edge.kind === kind), kind);
    }

    await page.locator('#graph-question').fill('查看事件的来源报道');
    const result = responseFor('/api/graphs/query', 'POST');
    await page.locator('#graph-query-submit').click();
    const answer = await result;
    assert.equal(answer.status(), 200, await answer.text());
    await page.locator('#graph-query-preview').waitFor();
    const preview = page.locator('#graph-query-preview');
    if (!await preview.evaluate(element => element.open)) await preview.locator('summary').click();
    assert.match(await page.locator('#graph-query-cypher').innerText(), /HAS_SOURCE/);
    const filteredRows = page.locator('#graph-nodes button.graph-explorer-node');
    await filteredRows.first().click();
    assert((await page.locator('#graph-detail').innerText()).trim().length > 0);
    await page.screenshot({path: output + '/relations.png', fullPage: true});
    await page.locator('[data-radar-view="list"]').click();
    await page.locator('[data-radar-event="e_a"]').waitFor();
    assert.equal(new URL(page.url()).searchParams.get('period'), 'all');

    const legacy = await page.request.get(base + '/api/radar/view?period=all&channel=conflict');
    assert(legacy.ok());
    const series = await legacy.json();
    assert.equal(series.total, 2);
    assert.equal(series.countries.links.length, 2);
    await page.goto(base + '/radar?source=local&period=all&view=countries&channel=conflict');
    assert.equal(new URL(page.url()).searchParams.get('view'), 'graph');
    assert.equal(new URL(page.url()).searchParams.get('channel'), 'conflict');
    await page.locator('#graph-explorer').waitFor();
    await page.goto(base + '/graphs');
    assert.equal(await page.locator('#graph-scope').inputValue(), 'global');
    await page.goto(base + '/events/e_a');
    await page.locator('[data-event-graph]').click();
    assert.equal(new URL(page.url()).searchParams.get('center'), 'e_a');

    await page.goto(base + '/knowledge/browser');
    await page.locator('#browser-url').fill('http://ai03.example:13000');
    await page.getByRole('button', {name: '保存地址', exact: true}).click();
    await page.waitForFunction(() => document.getElementById('browser-message').textContent === '地址已保存。');
    assert.equal(await page.locator('#browser-open').getAttribute('href'), 'http://ai03.example:13000');

    await page.setViewportSize({width: 390, height: 844});
    for (const path of ['/radar?source=local&period=all', '/radar?source=local&view=graph&period=all', '/knowledge/browser']) {
      await page.goto(base + path);
      if (path.includes('view=graph')) await page.locator('#graph-nodes button').first().waitFor();
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 3), false, path);
    }
    await page.screenshot({path: output + '/mobile.png', fullPage: true});
    assert.deepEqual(errors, []);
    assert.deepEqual(external, []);
    console.log(JSON.stringify({ok:true, checks:['mixed sources','pinned revisions','filtered graph','event center',
      '5000-node budget','natural language query','Cypher preview','old bookmarks','mobile layout']}));
  } finally {
    await browser.close();
  }
}

main().catch(error => {console.error(error); process.exitCode = 1;});
