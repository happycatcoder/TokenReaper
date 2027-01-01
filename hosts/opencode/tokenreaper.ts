// tokenReaper for opencode 2.x (rendered by `reaper on`; placeholders are filled at install). Thin: it forwards events
// to the local daemon and applies the answers; every rule lives in harness/adapters/opencode.py. Fails open: a dead or
// slow daemon leaves opencode unchanged. No npm imports. The socket goes to 127.0.0.1 directly, so no proxy setting
// can move it. Kept free of type annotations so plain node can run it in tests.
import { spawn } from "node:child_process"
import { connect } from "node:net"

const PORT = Number(new URL("{{URL}}").port)
const PATH = new URL("{{URL}}").pathname
const TOKEN = "{{TOKEN}}" // posts hook events, nothing else
const PROOF = "\r\nX-Reaper-Answer: {{PROOF}}\r\n" // an answer without it came from another process on the port
const PY = "{{PY}}"
const REPO = "{{REPO}}"
const HOME = "{{HHOME}}"
const WAIT = 2000
const STOP_WAIT = 115000 // the daemon runs the session's check before it answers
// a hung daemon or another program on the port: one unanswered request, then every hook skips for this long
const STALL_FOR = 300000
const PROBE_WAIT = 800 // an empty event: the daemon answers it at once unless it hangs
const NOTHING = {} // what post() gives for no proven answer: the same object each time, so it can be told apart
let stalledUntil = 0

function post(body, wait) {
  return new Promise((resolve, reject) => {
    const data = Buffer.from(JSON.stringify(body))
    const chunks = []
    const sock = connect(PORT, "127.0.0.1")
    const timer = setTimeout(() => {
      sock.destroy()
      resolve(NOTHING)
    }, wait)
    sock.on("connect", () => {
      sock.write("POST " + PATH + " HTTP/1.0\r\nHost: 127.0.0.1:" + PORT + "\r\nX-TokenReaper-Token: " + TOKEN +
        "\r\nContent-Type: application/json\r\nContent-Length: " + data.length + "\r\nConnection: close\r\n\r\n")
      sock.write(data)
    })
    sock.on("data", (c) => chunks.push(c))
    sock.on("error", (e) => {
      clearTimeout(timer)
      reject(e)
    })
    sock.on("close", () => {
      clearTimeout(timer)
      const text = Buffer.concat(chunks).toString("utf8")
      try {
        const end = text.indexOf("\r\n\r\n")
        const ok = /^HTTP\/1\.\d 200 /.test(text) && text.slice(0, end + 2).includes(PROOF)
        if (ok) revived = 0 // it answered: its next failure is a new one
        resolve(ok ? JSON.parse(text.slice(end + 4)) : NOTHING)
      } catch {
        resolve(NOTHING)
      }
    })
  })
}

// a tool's environment can hold secrets: it never leaves opencode
const noEnv = (input) => (input && typeof input === "object" ? { ...input, env: undefined } : input)

let revived = 0
function revive() {
  if (Date.now() - revived < 30000) return
  revived = Date.now()
  try {
    const child = spawn(PY, ["-P", "-m", "harness.daemon", "start"], {
      env: { ...process.env, PYTHONPATH: REPO, HARNESS_HOME: HOME }, stdio: "ignore", detached: true,
    })
    child.on("error", () => {})
    child.unref()
  } catch {}
}

const textOf = (content) => (content ?? []).filter((c) => c.type === "text").map((c) => c.text).join("\n")

// the text of a tool result as the model gets it, or null when it holds something else (an image)
function resultText(r) {
  if (r?.type === "text" && typeof r.value === "string") return r.value
  if (r?.type === "json") return JSON.stringify(r.value)
  if (r?.type === "content" && Array.isArray(r.value) && r.value.every((c) => c.type === "text")) return textOf(r.value)
  return null
}

export default {
  id: "tokenreaper",
  async setup(ctx) {
    const version = String(ctx.app?.version ?? "")
    const cwd = ctx.location?.directory ?? process.cwd()
    const features = [
      typeof ctx.tool?.hook === "function" && "tool",
      typeof ctx.session?.hook === "function" && "context",
      typeof ctx.event?.subscribe === "function" && typeof ctx.session?.synthetic === "function" && "gate",
    ].filter(Boolean)
    const mine = new Set() // sessions of this location: the event stream may carry others
    const send = async (event, data, wait = WAIT) => {
      try {
        if (Date.now() < stalledUntil) return {}
        const dead = async () => {
          if ((await post({}, PROBE_WAIT)) !== NOTHING) return false
          stalledUntil = Date.now() + STALL_FOR
          return true
        }
        if (wait > WAIT && (await dead())) return {} // before the long wait, an empty event must be answered
        const got = await post({ event, version, features, cwd, ...data }, wait)
        if (got === NOTHING) await dead() // once more, empty: a merely slow answer switches nothing off
        return got ?? {}
      } catch {
        revive()
        return {}
      }
    }
    const seen = async (sessionID) => {
      if (mine.has(sessionID)) return
      mine.add(sessionID)
      await send("start", { sessionID })
    }
    revive() // a no-op when the daemon already runs

    if (features.includes("tool")) {
      await ctx.tool.hook("execute.before", async (e) => {
        await seen(e.sessionID)
        const a = await send("tool_before", { sessionID: e.sessionID, tool: e.tool, id: e.id, input: noEnv(e.input) })
        if (typeof a.deny === "string") throw new Error(a.deny) // the one intended throw: opencode blocks the call
      })
      await ctx.tool.hook("execute.after", async (e) => {
        try {
          const r = e.result
          const done = e.status === "completed"
          const text = done ? textOf(r?.content) || (typeof r?.output?.output === "string" ? r.output.output : "")
            : String(e.error?.message ?? e.error ?? "")
          const a = await send("tool_after", {
            sessionID: e.sessionID, tool: e.tool, id: e.id, input: noEnv(e.input), status: e.status, text,
          })
          if (!done || !r) return
          if (typeof a.result === "string") {
            r.content = [{ type: "text", text: a.result }, ...(r.content ?? []).filter((c) => c.type !== "text")]
            if (typeof r.output?.output === "string") r.output.output = a.result
          }
          if (typeof a.note === "string") r.content = [...(r.content ?? []), { type: "text", text: a.note }]
        } catch {}
      })
    }

    if (features.includes("context")) {
      try {
        await ctx.session.hook("compaction", async (e) => {
          await seen(e.sessionID)
          await send("compaction", { sessionID: e.sessionID })
        })
      } catch {}

      await ctx.session.hook("context", async (e) => {
        try {
          await seen(e.sessionID)
          const parts = []
          let prompt
          for (const m of e.messages ?? []) {
            if (!Array.isArray(m.content)) continue
            if (m.role === "user") prompt = textOf(m.content.filter((c) => !c.synthetic)) || prompt
            for (const c of m.content) {
              const t = c.type === "tool-result" ? resultText(c.result) : null
              if (t !== null) parts.push({ c, n: t.length, head: t.split("\n", 1)[0].slice(0, 80) })
            }
          }
          const a = await send("context", {
            sessionID: e.sessionID, prompt, results: parts.map((p) => ({ id: p.c.id, n: p.n, head: p.head })),
          })
          for (const p of parts) {
            const value = a.mask?.[p.c.id]
            if (typeof value === "string") p.c.result = { type: "text", value }
          }
        } catch {}
      })
    }

    if (features.includes("gate")) {
      const on = async (ev) => {
        try {
          const sessionID = ev.data?.sessionID
          if (!mine.has(sessionID)) return
          if (ev.type === "session.deleted") {
            mine.delete(sessionID)
            await send("end", { sessionID })
            return
          }
          const a = await send("stop", { sessionID, id: ev.id }, STOP_WAIT)
          if (typeof a.synthetic?.text === "string") {
            await ctx.session.synthetic({ sessionID, id: a.synthetic.id, text: a.synthetic.text, resume: true })
          }
        } catch {}
      }
      // not awaited: setup must return, and one session's slow check must not hold another's events
      ;(async () => {
        try {
          const types = ["session.execution.succeeded", "session.deleted"]
          for await (const ev of ctx.event.subscribe({ types })) on(ev)
        } catch {}
      })()
    }
  },
}
