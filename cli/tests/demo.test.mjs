// With Playwright and Chromium installed: node --test cli/tests/demo.test.mjs
import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { screenshot, start, verifyUI } from '../src/codecop_core/demo.mjs'

const { chromium } = createRequire(import.meta.url)('playwright')

test('scrolled CSS pixels, masking and rule links survive a highlighted recording', async t => {
  const folder = await mkdtemp(join(tmpdir(), 'codecop-shot-'))
  t.after(() => rm(folder, { recursive: true, force: true }))
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH })
  t.after(() => browser.close())
  const page = await browser.newPage({ offline: true, viewport: { width: 480, height: 320 }, deviceScaleFactor: 2 })
  await page.setContent(`<style>body{margin:0;height:1800px}button{position:absolute;top:900px;left:60px;width:130px;height:40px}span{position:fixed;top:0;left:0}</style>
    <button onclick="this.textContent='Saved'">Save</button><span>Example name</span>`)
  const element = page.getByRole('button')
  const options = { element, component: 'Feedback', caption: 'Feedback saved', rule: 2,
    path: join(folder, 'saved.png'), side: 'after', of: 'Save feedback' }
  const stop = await start(page)
  await element.click()
  const screen = await screenshot(page, { ...options, mask: [page.locator('span')] })
  const gif = await stop(join(folder, 'flow.gif'))
  assert.ok(gif)
  assert.equal((await readFile(gif)).subarray(0, 6).toString(), 'GIF89a')
  assert.equal(await element.innerText(), 'Saved')
  const scroll = await page.evaluate(() => scrollY)
  assert.ok(scroll > 0)
  assert.deepEqual(screen.marks, [{ box: [60, 900 - scroll, 130, 40], change: 2, says: options.caption }])
  assert.equal(screen.side, options.side)
  assert.equal(screen.of, options.of)
  const image = await readFile(screen.path)
  assert.equal(image.readUInt32BE(16), 480)
  assert.equal(image.readUInt32BE(20), 320)
  const pixel = await page.evaluate(async b64 => {
    const img = new Image()
    img.src = 'data:image/png;base64,' + b64
    await img.decode()
    const ctx = document.createElement('canvas').getContext('2d')
    ctx.drawImage(img, 0, 0)
    return [...ctx.getImageData(2, 2, 1, 1).data]
  }, image.toString('base64'))
  assert.deepEqual(pixel, [255, 0, 255, 255])
  const path = join(folder, 'missing.png')
  await assert.rejects(screenshot(page, { ...options, path, mask: [page.locator('missing')] }))
  await assert.rejects(readFile(path), { code: 'ENOENT' })
  await assert.rejects(screenshot(page, options), { code: 'EEXIST' })
})

test('highlights hide titles and legacy clients disable them before input', async () => {
  let active = null, legacy = false
  const page = {
    context: () => ({ browser: () => ({}) }),
    screencast: {
      async start() {},
      async stop() {},
      async showActions(options) {
        active = legacy ? {} : options.style
        return { async dispose() { active = null } }
      }
    }
  }
  const stop = await start(page)
  assert.ok(active.point && active.highlight)
  assert.equal(active.title, 'display: none')
  await stop()
  assert.equal(active, null)
  legacy = true
  const old = await start(page)
  assert.equal(active, null)
  await old()
})

test('Escape proof catches a panel closing late and omits private text', async t => {
  const folder = await mkdtemp(join(tmpdir(), 'codecop-state-'))
  t.after(() => rm(folder, { recursive: true, force: true }))
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH })
  t.after(() => browser.close())
  const page = await browser.newPage({ offline: true })
  for (const broken of [true, false]) {
    await page.setContent(`<aside aria-label="Private name"><dialog open>Private text</dialog><button>Edit</button></aside>
      <script>document.onkeydown = event => {
        if (event.key !== 'Escape') return
        document.querySelector('dialog').close()
        if (${broken}) setTimeout(() => document.querySelector('aside').remove(), 250)
      }</script>`)
    const dialog = page.getByRole('dialog')
    const path = await verifyUI(page, {
      path: join(folder, broken ? 'broken.json' : 'working.json'), point: 'S1',
      targets: { dialog, panel: page.getByRole('complementary') },
      act: () => page.keyboard.press('Escape'), settle: () => dialog.waitFor({ state: 'hidden' })
    })
    const raw = await readFile(path, 'utf8')
    assert.ok(!raw.includes('Private'))
    const result = JSON.parse(raw)
    assert.equal(result.before.dialog.role, 'dialog')
    assert.equal(result.after.dialog, null)
    assert.equal(result.after.panel.role, 'complementary')
    assert.equal(!!result.confirmed.panel, !broken)
    assert.ok(result.elapsedMs >= 500)
  }
})
