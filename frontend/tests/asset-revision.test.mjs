import { readFile } from 'node:fs/promises'
import assert from 'node:assert/strict'
import test from 'node:test'

test('the entry point and the lazy Home card never request a previous build URL', async () => {
  const asset = name => readFile(new URL(`../../apps/predbat/${name}`, import.meta.url), 'utf8')
  const html = await asset('predbat_ui.html')
  const rev = html.match(/src="\.\/predbat_ui\.js\?v=([0-9a-f]{16})"/)?.[1]
  assert.ok(rev, 'entry script must have a build revision')
  assert.ok(html.includes(`predbat_ui_style.css?v=${rev}`))
  const js = await asset('predbat_ui.js')
  assert.ok(js.includes(`predbat_ui_OverviewPage.js?v=${rev}`))
  assert.doesNotMatch(js, /predbat_ui_OverviewPage\.js["'`]/)
})
