// Private stdio worker for a trusted, locally installed CatVod-style ES module.
// The parent chooses the module from its registry, never from a TV request.
import { pathToFileURL } from 'node:url'
import { readFileSync } from 'node:fs'

const write = process.stdout.write.bind(process.stdout)
process.stdout.write = () => true
const { method, args, ext } = JSON.parse(readFileSync(0, 'utf8'))
const entry = await import(pathToFileURL(process.argv[2]).href)
const factory = entry.__jsEvalReturn ?? entry.default ?? entry
const provider = typeof factory === 'function' ? await factory() : factory
for (const name of ['home', 'category', 'detail', 'play']) {
  if (typeof provider[name] !== 'function') throw new Error('Missing Spider method')
}
const parse = value => typeof value === 'string' ? JSON.parse(value) : value
async function invoke() {
  if (method === 'check') return { searchable: typeof provider.search === 'function' }
  await provider.init?.(ext)
  switch (method) {
    case 'homeContent': {
      const home = parse(await provider.home(args[0]))
      if (!home.list?.length && typeof provider.homeVod === 'function') {
        const video = parse(await provider.homeVod())
        if (Array.isArray(video?.list)) home.list = video.list
      }
      return home
    }
    case 'categoryContent': return provider.category(...args)
    case 'detailContent': return provider.detail(args[0][0])
    case 'searchContent': return provider.search(...args)
    case 'playerContent': return provider.play(...args)
    default: throw new Error('Unknown operation')
  }
}
const output = JSON.stringify(parse(await invoke()))
if (Buffer.byteLength(output) > 2 * 1024 * 1024) throw new Error('Response too large')
write(output, () => process.exit(0))
