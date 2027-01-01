// A fake opencode 2.4.5 plugin context around the rendered tokenReaper plugin. One JSON step per stdin line, one JSON
// reply per stdout line. argv: plugin.mjs, location directory, version, comma list of ctx APIs to leave out.
import { createInterface } from "node:readline"
import { pathToFileURL } from "node:url"

const [file, directory, version, without = ""] = process.argv.slice(2)
const hooks = {}
const synthetics = []
const queue = []
let wake
const events = async function* () {
  for (;;) {
    while (queue.length) yield queue.shift()
    await new Promise((r) => (wake = r))
  }
}
const hook = (ns) => async (name, fn) => { hooks[ns + "." + name] = fn }
const ctx = {
  app: { name: "opencode", version },
  location: { directory },
  tool: { hook: hook("tool") },
  session: { hook: hook("session"), synthetic: async (m) => { synthetics.push(m) } },
  event: { subscribe: () => events() },
}
for (const path of without.split(",").filter(Boolean)) {
  const [a, b] = path.split(".")
  delete ctx[a][b]
}
const plugin = (await import(pathToFileURL(file).href)).default
await plugin.setup(ctx)
const out = (x) => process.stdout.write(JSON.stringify(x) + "\n")
out({ id: plugin.id, hooks: Object.keys(hooks).sort() })

for await (const line of createInterface({ input: process.stdin })) {
  const step = JSON.parse(line)
  const t = Date.now()
  let error
  try {
    if (step.hook) await hooks[step.hook]?.(step.event)
    if (step.emit) {
      const n = synthetics.length
      queue.push(step.emit)
      wake?.()
      while (synthetics.length === n && Date.now() - t < step.wait) await new Promise((r) => setTimeout(r, 20))
    }
  } catch (e) {
    error = e.message
  }
  out({ event: step.event, error, synthetics: synthetics.splice(0), ms: Date.now() - t })
}
process.exit(0)
