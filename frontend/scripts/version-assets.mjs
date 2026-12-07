// Keep the flat filenames required by the add-on updater. Version browser
// requests, including Vite's lazy imports and preloads, as one coherent build.
import { createHash } from 'node:crypto'
import { readdir, readFile, writeFile } from 'node:fs/promises'

const directory = new URL('../../apps/predbat/', import.meta.url)
const names = (await readdir(directory)).filter(name => /^predbat_ui(?:_[\w.-]+)?\.(?:html|js|css|woff2|svg|png|webp)$/.test(name)).sort()
const known = new Set(names)
const ref = /\b(predbat_ui(?:_[\w.-]+)?\.(?:js|css|woff2|svg|png|webp))(?:\?v=[0-9a-f]{16})?(?=["'`)\s])/g
const hash = createHash('sha256')
const text = new Map()
for (const name of names) {
  let bytes = await readFile(new URL(name, directory))
  if (/\.(?:js|css|html)$/.test(name)) {
    const raw = bytes.toString().replace(ref, (match, file) => known.has(file) ? file : match)
    text.set(name, raw)
    bytes = Buffer.from(raw)
  }
  hash.update(`${name}\0${bytes.length}\0`).update(bytes)
}
const revision = hash.digest('hex').slice(0, 16)
for (const [name, raw] of text) {
  await writeFile(new URL(name, directory), raw.replace(ref, (match, file) => known.has(file) ? `${file}?v=${revision}` : match))
}
