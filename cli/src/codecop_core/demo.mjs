// Use the caller's existing Playwright browser. Never inject code or frames into the app.
import { readFile, writeFile } from 'node:fs/promises'

// Playwright locator boxes use viewport CSS pixels, even on high-DPI displays.
export async function screenshot(page, { path, component, element, rule, caption, mask = [], side, of }) {
  if (!path?.endsWith('.png') || !component?.trim() || !caption?.trim() ||
      !(Number.isInteger(rule) && rule > 0 || typeof rule === 'string' && /^C[1-9]\d*$/.test(rule)))
    throw Error('Provide a PNG path, component, caption and a 1-based rule number or C id')
  if (element.page() !== page || mask.some(locator => locator.page() !== page))
    throw Error('The marked element and masks must belong to the captured page')

  async function measure() {
    return Promise.all([element, ...mask].map(async locator => {
      if (!await locator.isVisible()) throw Error('The marked element and each mask must be visible')
      const box = await locator.boundingBox({ timeout: 3000 })
      if (!box) throw Error('The marked element or a mask disappeared')
      return box
    }))
  }

  for (let attempt = 0; attempt < 2; attempt++) {
    await element.scrollIntoViewIfNeeded({ timeout: 3000 })
    const before = await measure()
    const png = await page.screenshot({ type: 'png', scale: 'css', mask })
    const after = await measure()
    if (before.some((box, i) => Object.keys(box).some(k => box[k] !== after[i][k]))) continue
    const { x, y, width, height } = before[0]
    const left = Math.max(0, Math.floor(x)), top = Math.max(0, Math.floor(y))
    const right = Math.min(png.readUInt32BE(16), Math.ceil(x + width))
    const bottom = Math.min(png.readUInt32BE(20), Math.ceil(y + height))
    if (right <= left || bottom <= top) break
    if (png.length > 2097152) throw Error('Screenshot exceeds 2 MiB. Use a smaller viewport.')
    const box = [left, top, right - left, bottom - top]
    await writeFile(path, png, { flag: 'wx' })
    return { path, component, shows: caption, side, of, marks: [{ box, change: rule, says: caption }] }
  }
  throw Error('Wait for the marked element to be visible and stable before capturing it')
}

async function encode({ frames, end, moduleURL }) {
  const { GIFEncoder, quantize, applyPalette } = await import(moduleURL)
  const gif = GIFEncoder()
  const canvas = document.createElement('canvas')
  const ctx = canvas.getContext('2d', { willReadFrequently: true })
  for (const [i, frame] of frames.entries()) {
    const image = new Image()
    image.src = 'data:image/jpeg;base64,' + frame.jpeg
    await image.decode()
    if (!i) {
      canvas.width = image.width
      canvas.height = image.height
    }
    const { width, height } = canvas
    ctx.drawImage(image, 0, 0, width, height)
    const pixels = ctx.getImageData(0, 0, width, height).data
    const palette = quantize(pixels, 160)
    const delay = (frames[i + 1]?.at ?? end) - frame.at
    gif.writeFrame(applyPalette(pixels, palette), width, height, { palette, delay })
    if (gif.bytesView().length >= 2097152) return null
  }
  gif.finish()
  const reader = new FileReader()
  return new Promise((resolve, reject) => {
    reader.onload = () => resolve(reader.result.split(',')[1])
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(new Blob([gif.bytesView()]))
  })
}

function skip(reason) {
  console.warn('CodeCop demo skipped: ' + reason + '. Keep the screenshots.')
  return null
}

export async function start(page) {
  const browser = page.context().browser()
  const frames = []
  const started = performance.now()
  try {
    if (!browser || !page.screencast?.start) throw Error('needs Playwright 1.59+')
    await page.screencast.start({
      size: { width: 720, height: 540 },
      onFrame({ data }) {
        const ms = performance.now() - started
        if (ms >= 15000) return
        // Keep the last frame in each interval, including the settled state after a click.
        const at = Math.floor(ms / 150) * 150
        if (frames.at(-1)?.at === at) frames.pop()
        frames.push({ at, jpeg: data.toString('base64') })
      }
    })
  } catch (error) {
    skip(error.message)
    return async () => null
  }
  // Older clients ignore style and would show action titles. Detect support on the
  // actual page and turn annotations back off before returning control to the caller.
  let actions
  if (page.screencast.showActions) {
    let styled = false
    actions = await page.screencast.showActions({
      duration: 250, cursor: 'none',
      get style() {
        styled = true
        return {
          title: 'display: none',
          point: 'width: 18px; height: 18px; background: #ffab21; border: 3px solid white; border-radius: 50%',
          highlight: 'outline: 3px solid #ffab21; outline-offset: 2px'
        }
      }
    }).catch(() => null)
    if (actions && !styled) {
      await actions.dispose().catch(() => {})
      actions = null
    }
  }
  return async function stop(path) {
    let worker
    try {
      // A successful DOM assertion can precede paint. Allow one sampling interval for delivery.
      const elapsed = performance.now() - started
      await actions?.dispose().catch(() => {})
      if (elapsed < 15000) await new Promise(resolve => setTimeout(resolve, Math.min(150, 15000 - elapsed)))
      await page.screencast.stop()
      if (frames.length < 2 || elapsed > 15000) return skip('needs 2+ frames within 15 seconds')
      const end = Math.min(15000, Math.max(Math.round(elapsed), frames.at(-1).at + 600))
      const source = await readFile(new URL('./vendor/gifenc.mjs', import.meta.url))
      worker = await browser.newPage({ offline: true })
      const moduleURL = 'data:text/javascript;base64,' + source.toString('base64')
      const gif = await worker.evaluate(encode, { frames, end, moduleURL })
      if (!gif) return skip('over 2 MiB')
      await writeFile(path, Buffer.from(gif, 'base64'), { flag: 'wx' })
      return path
    } catch (error) {
      return skip(error.message)
    } finally {
      frames.length = 0
      await worker?.close().catch(() => {})
    }
  }
}

// Save only the roles and geometry of the named controls, never a page tree or its text.
export async function verifyUI(page, { point, path, targets, act, settle }) {
  const entries = Object.entries(targets)
  if (!/^[A-Z][1-9]\d*$/.test(point) || !path.endsWith('.json') || !entries.length ||
      entries.some(([name, locator]) => !/^[a-z][a-z0-9_]*$/.test(name) || locator.page() !== page))
    throw Error('Provide a reviewer point, JSON path and named locators on the same page')
  if (entries.some(([, locator]) => !locator.ariaSnapshotJSON)) throw Error('UI proof needs Playwright 1.63+')
  if (typeof act !== 'function' || typeof settle !== 'function') throw Error('Provide act and settle callbacks')
  async function observe() {
    return Object.fromEntries(await Promise.all(entries.map(async ([name, locator]) => {
      if (!await locator.isVisible()) return [name, null]
      const nodes = await locator.ariaSnapshotJSON({ boxes: true, timeout: 3000 })
      const { role, box } = nodes[0] ?? {}
      if (nodes.length !== 1 || !role || !box || !await locator.isVisible())
        throw Error('Use one stable accessible control for ' + name)
      return [name, { role, box: [box.x, box.y, box.width, box.height] }]
    })))
  }
  const before = await observe()
  await act()
  await settle()
  const after = await observe()
  // The caller waits for the actual transition. Sample again to catch delayed dismissal.
  const start = performance.now()
  await new Promise(resolve => setTimeout(resolve, 510))
  const confirmed = await observe()
  const elapsedMs = Math.round(performance.now() - start)
  await writeFile(path, JSON.stringify({ point, before, after, confirmed, elapsedMs }), { flag: 'wx' })
  return path
}
