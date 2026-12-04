import { atom, read, update } from 'claude-code'
import type { EngineInterface as Engine, Register, TurnStepChunk, TurnStepInput, TurnStepResult } from 'claude-code'

import type { HippoLaneRelay } from '../types'
import { alive, findHippoFrom, registerLaneRow } from './lane_row'

// The hippo:lane relay without a model (Claude Code mods; DESIGN §3.6 "The lane agent").
//
// agents/lane.md is the Haiku fallback: it launches one `hippo dispatch …` command in the background,
// greps the lane's id, loops `hippo dispatch --watch <id>` and replies with its final lines. This
// module answers that agent's model requests itself, so the relay makes none, and draws the
// lane's codex items as the agent's own transcript: each command codex runs is a tool row (input
// the command, result its output), each message codex writes is assistant text. Opening the agent
// from the agent selector shows what codex is doing.
//
// The relay's Bash calls stay real and stay lane.md's: the background launch (so x on the row
// still stops the lane and the wrapper's kill trap records it), the id grep (so the status line
// finds the lane in the transcript) and the final `--watch` (whose output is the reply,
// verbatim). The codex rows are calls to `mcp__hippo__codex`, a tool this module registers and
// answers from `.hippo/lanes/<id>.events.jsonl` (the wrapper's reading of codex's log, LaneItems
// in cli/hippo_cli.py), drawn as `Bash(<command>)` / `Update(<files>)`. The tool displays what
// codex runs. A whole batch (`batch:<id>`) shows its progress line once a minute.
//
// A prompt that fails the dispatch-command check gets a refusal on the first step.
//
// A reload of the plugin (`/reload-plugins`, a version swap, a saved file under `--plugin-dir`)
// starts this module's variables over while the relays' agents live on. What a relay cannot read
// back from its lane's files — command, phase, output file, id — is therefore kept in `$.state`
// (types/index.d.ts), which a reload leaves, and a step for an agent this copy does not hold
// rebuilds the relay from it and goes on from its phase. Whatever message started that step (a
// `<task-notification>`, anything) is a wake of a relay that has not replied — never a new prompt.
//
// The agent's model takes over only while the transcript holds nothing but lane.md's own steps
// 1–2, in a relay that was never rebuilt: the launch did not go to the background, its output
// shows no id, or the project has no lane record. Past that point the model is never asked: an
// error while following the lane falls back to the plain `--watch` loop, here in code, and a
// relay that cannot go on at all ends its turn with one fixed reply naming the id and the
// `--watch` command main can run. Without mods (Codex host, --safe-mode, disableAllHooks,
// Claude Code's hooks-module rollout switched off), lane.md supplies the check and the whole
// relay.

const AGENT = 'hippo:lane'
const TOOL = 'codex'
const TOOL_NAME = 'mcp__hippo__codex' // the plugin is `hippo`
const LAUNCH_TIMEOUT = 2147483647 // lane.md step 1: the host clamps it to its longest deadline
const WATCH_FOR = 150 // seconds per watch: the host moves a foreground call to the background at 180s
const WATCH_TIMEOUT = 170000
const BATCH_WATCH_FOR = 60 // seconds per batch progress row
const ID_WAIT_SECONDS = 60 // how long the launch may take to print its id
const LIVENESS_EVERY = 5 // seconds between record checks while codex is quiet
const ID_RE = /(batch:b|dispatch:d)[0-9a-f]{32}/
const OUTPUT_RE = /Output is being written to: (\S+?)\.?(?:\s|$)/

type Item =
  | { k: 'exec'; n: number; cmd: string; cwd?: string }
  | { k: 'done'; n: number | null; rc: number | null; ms: number; out: string; lines: number }
  | { k: 'said' | 'thinking' | 'patch'; text: string }
  | { k: 'end'; status: string; rc: number | null }
  | { k: 'unreadable' }

// A relay: what `$.state` keeps of it (HippoLaneRelay), and what this copy of the module reads
// off the lane's files or holds for one step.
type Relay = HippoLaneRelay & {
  record?: string // .hippo/lanes/<id>.json
  items: Item[] // <id>.events.jsonl, by line
  dones: Map<number, Item & { k: 'done' }>
  shown: number // items[0, shown) are drawn
  over: boolean // the wrapper is done: its `end` item, or its record says so
  last?: { text: string; isError: boolean } // the result of the relay's Bash call that is out
  resumed: boolean // rebuilt from `$.state` after a reload: its transcript is no longer lane.md's
}

const relays = new Map<string, Relay>() // this copy's; a reload empties it
const resuming = new Map<string, Promise<Relay | undefined>>()
const others = new Set<string>() // agents found to be no relay: their steps cost no state read

// The relays that have not replied yet, by agent id, as `$.state` keeps them through a reload.
// Change the tag when HippoLaneRelay's fields change: a value kept under another reads as none.
// (hooks/lane_row.ts names the same value: the engine has each file spell its own.)
const KEPT = atom({ plugin: 'hippo', key: 'relays' } as const, {}, { shape: 'relays-1' })

const keep = ($: Engine, agentId: string, { command, description, cwd, phase, out, id }: Relay) =>
  update($, KEPT, (all) => ({
    ...all,
    [agentId]: { command, description, phase, ...(cwd ? { cwd } : {}), ...(out ? { out } : {}), ...(id ? { id } : {}) },
  }))

// The relay is over for this module: replied, refused, or handed to the agent's model.
async function forget($: Engine, agentId: string) {
  relays.delete(agentId)
  await update($, KEPT, ({ [agentId]: _, ...rest }) => rest)
}

/** The agent's relay: this copy's, else the one `$.state` kept through a reload, rebuilt. */
function relayOf($: Engine, agentId: string): Promise<Relay | undefined> {
  const held = relays.get(agentId)
  if (held) return Promise.resolve(held)
  let pending = resuming.get(agentId)
  if (!pending) {
    pending = resume($, agentId).finally(() => resuming.delete(agentId))
    resuming.set(agentId, pending)
  }
  return pending
}

async function resume($: Engine, agentId: string): Promise<Relay | undefined> {
  const kept = (await read($, KEPT))[agentId]
  if (!kept) return undefined
  const relay: Relay = { ...newRelay(kept.command, kept.description, kept.cwd), ...kept, resumed: true }
  relays.set(agentId, relay)
  $.ui.log(`hippo: lane relay ${agentId} rebuilt after a reload, in phase ${relay.phase}${relay.id ? ` (${relay.id})` : ''}`, { to: 'debug' })
  return relay
}

// Kept relays whose agent is gone and whose lane is over go; `$.agent.list()` names no Workflow
// agent, so an agent missing from it is not enough.
async function prune($: Engine) {
  try {
    const all = await read($, KEPT)
    if (!Object.keys(all).length) return
    const listed = new Set((await $.agent.list()).map((a) => a.id))
    const gone: string[] = []
    for (const [agentId, kept] of Object.entries(all)) {
      if (relays.has(agentId) || listed.has(agentId) || !kept.id) continue
      const record = await findRecord($, kept.id, kept.cwd ?? await $.session.cwd())
      if (record && (await wrapperDone($, record))) gone.push(agentId)
    }
    if (gone.length) await update($, KEPT, (now) => Object.fromEntries(Object.entries(now).filter(([agentId]) => !gone.includes(agentId))))
  } catch (err) {
    $.ui.log(`hippo: kept lane relays not pruned (${err})`, { to: 'debug' })
  }
}

export function isDispatchCommand(prompt: string): boolean {
  return /^hippo dispatch\s/.test(prompt.trim())
}

export function parseItem(line: string): Item {
  try {
    const item = JSON.parse(line)
    return item && typeof item.k === 'string' ? item : { k: 'unreadable' }
  } catch {
    return { k: 'unreadable' }
  }
}

/** What Bash would have shown for the command: its output, `Exit code N` first on a failure. */
export function doneText(done: Item & { k: 'done' }): string {
  const out = done.out.trimEnd() || '(No output)'
  return done.rc ? `Exit code ${done.rc}\n${out}` : out
}

function newRelay(command: string, description: string, cwd?: string): Relay {
  return { command, description, cwd, phase: 'launch', items: [], dones: new Map(), shown: 0, over: false, resumed: false }
}

function quote(s: string): string {
  return `'${s.replaceAll("'", `'\\''`)}'`
}

// One step's response, streamed as the engine expects a model's.
function answered(e: TurnStepInput, text: string, toolUses: TurnStepResult['toolUses']): TurnStepResult {
  return {
    turnId: e.turnId,
    index: e.index,
    answer: text,
    toolUses,
    stopReason: toolUses.length ? 'tool_use' : 'end_turn',
    usage: null,
  } as const
}

async function* reply(e: TurnStepInput, text: string) {
  yield { kind: 'text', index: 0, text } as const
  yield { kind: 'stop', stopReason: 'end_turn', usage: null } as const
  return answered(e, text, [])
}

// A row's id is its place — turn, step, block — so a rebuilt relay never repeats one.
const rowId = (e: TurnStepInput, block: number) => `toolu_hippo_lane_${e.turnId.replace(/[^A-Za-z0-9_-]/g, '').slice(-12)}_${e.index}_${block}`

// The step ends on one Bash call of the relay's own; its result is `relay.last` at the next step.
async function* bash(e: TurnStepInput, relay: Relay, block: number, text: string, input: Record<string, unknown>) {
  relay.last = undefined
  yield { kind: 'tool', index: block, id: rowId(e, block), name: 'Bash' } as const
  yield { kind: 'input', index: block, json: JSON.stringify(input) } as const
  yield { kind: 'stop', stopReason: 'tool_use', usage: null } as const
  return answered(e, text, [{ name: 'Bash', input }])
}

const hex = (id: string) => id.slice(id.indexOf(':') + 1)

/** The one reply of a relay that cannot go on: what is known, and how main collects the lane. */
export function lostText(relay: Pick<HippoLaneRelay, 'id' | 'out'>, why: string, printed = ''): string {
  const where = relay.id
    ? `Its id is ${relay.id}: \`hippo dispatch --watch ${hex(relay.id)} --for 0\` prints where it stands.`
    : relay.out
      ? `No dispatch id was read; the launch's output is in ${relay.out}.`
      : 'No dispatch id was read.'
  return `The hippo:lane relay lost track of its lane: ${why}. The relay stopped nothing, so the lane may still be running. ${where}${printed.trim() ? `\n\n${printed.trim()}` : ''}`
}

async function* lost($: Engine, e: TurnStepInput, relay: Relay, why: string, printed?: string) {
  await forget($, e.agentId!).catch((err) => $.ui.log(`hippo: lost lane relay ${e.agentId} still kept (${err})`, { to: 'debug' }))
  return yield* reply(e, lostText(relay, why, printed))
}

const watchCall = (relay: Relay) => ({
  command: `hippo dispatch --watch ${hex(relay.id!)} --for ${relay.id!.startsWith('batch:') ? BATCH_WATCH_FOR : WATCH_FOR}`,
  description: relay.id!.startsWith('batch:') ? 'Watch the codex batch' : 'Collect the lane\'s final lines',
  timeout: WATCH_TIMEOUT,
})

// Use the same project state as the panel row, including when the agent is in a worktree.
async function findRecord($: Engine, id: string, cwd: string): Promise<string | undefined> {
  const hippo = await findHippoFrom($, cwd)
  if (!hippo) return undefined
  const path = `${hippo}/lanes/${hex(id)}.json`
  if (await $.fs.exists(path)) return path
}

// Finds the lane's record. A rebuilt relay also reads what the lane has written so far and
// draws from there on: the rows before the reload are in the transcript, or are skipped.
async function locate($: Engine, relay: Relay): Promise<boolean> {
  if (relay.record) return true
  const record = await findRecord($, relay.id!, relay.cwd ?? await $.session.cwd())
  if (!record) return false
  if (relay.resumed) {
    const written = await $.fs.read(record.replace(/\.json$/, '.events.jsonl')).catch(() => '')
    written.split('\n').slice(0, -1).forEach((text, line) => take(relay, line, text))
    relay.shown = relay.items.length
  }
  relay.record = record
  return true
}

// The wrapper is done when its record says so, or when it is gone (`hippo dispatch --watch`'s
// watch_state: `ended`, else a live pid, else a recorded status).
async function wrapperDone($: Engine, record: string): Promise<boolean> {
  let rec
  try {
    rec = JSON.parse(await $.fs.read(record))
  } catch {
    return false // mid-replace: the next check reads it
  }
  return !!rec.ended || !(await alive($, rec.pid))
}

function take(relay: Relay, line: number, text: string) {
  if (relay.items[line]) return
  const item = parseItem(text)
  relay.items[line] = item
  if (item.k === 'done' && item.n != null) relay.dones.set(item.n, item)
  if (item.k === 'end') relay.over = true
}

const TICK = Symbol('tick')

// Reads the lane's items from where this relay has read to, until `enough()` or the wrapper is
// done. Every wait here is a `$` call — a `tail -F` piece or a `sleep` — so none of it is the
// hook's own time. Readers that overlap (two codex rows at once) each read the same lines and
// keep the first copy of each.
async function follow($: Engine, relay: Relay, enough: () => boolean, signal: AbortSignal) {
  const path = relay.record!.replace(/\.json$/, '.events.jsonl')
  const pause = () => $.process.run(['sleep', String(LIVENESS_EVERY)]).then((): typeof TICK => TICK)
  let tick = pause()
  while (!enough() && !signal.aborted) {
    let line = relay.items.length
    const tail = $.process.spawn({ argv: ['tail', '-n', `+${line + 1}`, '-F', path] })[Symbol.asyncIterator]()
    let piece = tail.next()
    let buf = ''
    let done = false
    try {
      while (!enough() && !signal.aborted) {
        const got = await Promise.race([piece, tick])
        if (got === TICK) {
          tick = pause()
          if ((done = await wrapperDone($, relay.record!))) break
          continue
        }
        if (got.done) {
          // Tail exited: give a missing file time to appear before starting a new reader.
          await tick
          done = await wrapperDone($, relay.record!)
          tick = pause()
          break
        }
        if (got.value.stream === 'stdout') {
          buf += got.value.text
          for (let nl = buf.indexOf('\n'); nl >= 0; nl = buf.indexOf('\n')) {
            take(relay, line++, buf.slice(0, nl))
            buf = buf.slice(nl + 1)
          }
        }
        piece = tail.next()
      }
    } finally {
      await tail.return({ code: null, signal: null })
    }
    if (done) {
      // The wrapper is done: what it wrote after the last piece read is read whole, once.
      const rest = await $.process.run(['tail', '-n', `+${relay.items.length + 1}`, path])
      for (const text of rest.stdout.split('\n').slice(0, -1)) take(relay, relay.items.length, text)
      relay.over = true
    }
  }
}

// One step of a relay that follows its lane: codex's messages stream as text while it works;
// the step ends on its next command(s) — one tool row each — or, once the lane is over, on the
// final `--watch`.
async function* step($: Engine, e: TurnStepInput, relay: Relay, signal: AbortSignal) {
  let block = -1
  let text = ''
  for (;;) {
    await follow($, relay, () => relay.shown < relay.items.length || relay.over, signal)
    if (signal.aborted) throw new Error('stopped')
    while (relay.shown < relay.items.length) {
      const item = relay.items[relay.shown]!
      if (item.k === 'said' || item.k === 'thinking') {
        relay.shown++
        block++
        if (item.k === 'said') text += (text ? '\n\n' : '') + item.text
        yield { kind: item.k === 'said' ? 'text' : 'thinking', index: block, text: item.text } as const
        continue
      }
      if (item.k === 'exec' || item.k === 'patch') {
        // Commands codex started together are rows of one step, as parallel tool calls are.
        const uses: { name: string; input: Record<string, unknown> }[] = []
        for (; relay.shown < relay.items.length; relay.shown++) {
          const it = relay.items[relay.shown]!
          if (it.k === 'done' || it.k === 'unreadable') continue
          if (it.k !== 'exec' && it.k !== 'patch') break
          const input = it.k === 'exec'
            ? { command: it.cmd, ...(it.cwd ? { cwd: it.cwd } : {}), item: relay.shown }
            : { patch: patchFiles(it.text), item: relay.shown }
          block++
          yield { kind: 'tool', index: block, id: rowId(e, block), name: TOOL_NAME } as const
          yield { kind: 'input', index: block, json: JSON.stringify(input) } as const
          uses.push({ name: TOOL_NAME, input })
        }
        yield { kind: 'stop', stopReason: 'tool_use', usage: null } as const
        return answered(e, text, uses)
      }
      relay.shown++ // `done` (its row answers it), `end`, an unreadable line
    }
    if (relay.over) {
      relay.phase = 'watch'
      await keep($, e.agentId!, relay)
      return yield* bash(e, relay, block + 1, text, watchCall(relay))
    }
  }
}

// A command as a Bash row shows it: its first two lines, the rest elided.
export function shortCommand(command: string): string {
  const lines = command.split('\n')
  return lines.length > 2 ? `${lines.slice(0, 2).join('\n')} …` : command
}

function patchFiles(text: string): string {
  const files = text.split('\n').filter((l) => l.startsWith('/'))
  const names = files.map((f) => f.slice(f.lastIndexOf('/') + 1))
  return names.length ? names.join(', ') : 'patch'
}

// One step of a relay, by its phase. `undefined` hands the agent to its model: only from lane.md's
// own steps 1–2, in a relay that was never rebuilt.
async function* drive($: Engine, e: TurnStepInput, relay: Relay, signal: AbortSignal): AsyncGenerator<TurnStepChunk, TurnStepResult | undefined> {
  const agentId = e.agentId!
  if (relay.phase === 'launch') {
    if (!isDispatchCommand(relay.command)) {
      await forget($, agentId)
      const firstLine = relay.command.split(/\r\n?|\n/, 1)[0]
      return yield* reply(e, `The hippo:lane prompt must be the command alone, beginning with \`hippo dispatch\`. The first line received was ${JSON.stringify(firstLine)}. Use \`-C <dir>\` for the lane's working directory.`)
    }
    relay.phase = 'id'
    await keep($, agentId, relay) // kept before the call is out: a rebuilt relay never launches twice
    return yield* bash(e, relay, 0, '', {
      command: relay.command,
      description: relay.description || 'Run the codex lane',
      run_in_background: true,
      timeout: LAUNCH_TIMEOUT,
    })
  }
  const grep = () => bash(e, relay, 0, '', {
    command: `grep -m1 -oE '${ID_RE.source}' ${quote(relay.out!)}`,
    description: 'Find the lane id',
  })
  if (relay.phase === 'id') {
    // Not in the background: lane.md has the rest. Rebuilt, the launch's result may have gone to
    // the copy before this one.
    if (!relay.out) return relay.resumed ? yield* lost($, e, relay, 'the launch named no output file') : undefined
    // The launch prints its id within a second or two; the grep then reads it the first time.
    await $.process.run(['sh', '-c', `i=0; while [ $i -lt ${ID_WAIT_SECONDS * 5} ]; do grep -qE '${ID_RE.source}' "$1" && exit 0; i=$((i+1)); sleep 0.2; done; exit 1`, 'sh', relay.out], {
      timeoutMs: (ID_WAIT_SECONDS + 10) * 1000,
    })
    relay.phase = 'grep'
    await keep($, agentId, relay)
    return yield* grep()
  }
  if (relay.phase === 'grep') {
    if (!relay.last) return yield* grep() // rebuilt while the grep was out: once more
    const id = ID_RE.exec(relay.last.text)?.[0]
    if (!id) return relay.resumed ? yield* lost($, e, relay, 'the launch printed no dispatch id') : undefined
    relay.id = id
    // No `.hippo/`: lane.md waits on the command itself.
    if (!(await locate($, relay))) return relay.resumed ? yield* lost($, e, relay, 'no lane record was found') : undefined
    relay.phase = id.startsWith('batch:') ? 'watch' : 'follow'
    await keep($, agentId, relay)
  }
  if (relay.phase === 'follow') {
    if (!(await locate($, relay))) return yield* lost($, e, relay, 'no lane record was found')
    return yield* step($, e, relay, signal)
  }
  // watch. No result here: the call went out in a copy before this one, so it goes out again —
  // a lane that has ended prints its final lines each time. Exit 3: the window passed with the
  // lane (or batch) still running — the same call again.
  const last = relay.last
  if (!last || /^Exit code 3\b/.test(last.text)) return yield* bash(e, relay, 0, '', watchCall(relay))
  if (last.isError) return yield* lost($, e, relay, 'its `--watch` call failed', last.text)
  await forget($, agentId) // done: a later message to this agent is its model's
  return yield* reply(e, last.text)
}

export const register: Register = (on) => {
  // The relay knows its id from the grep. Displayed Codex output may mention other dispatches.
  registerLaneRow(on, (agentId) => relays.get(agentId)?.id)

  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await $.tool.register({
      name: TOOL,
      description:
        'One command a codex lane ran, with its output, drawn inside a hippo:lane relay. It runs nothing; never call it.',
      inputSchema: {
        type: 'object',
        properties: {
          command: { type: 'string' },
          cwd: { type: 'string' },
          patch: { type: 'string' },
          item: { type: 'integer' },
        },
        required: ['item'],
      },
      isDeferred: true,
    })
    await prune($)
    return started
  })

  on('agent.spawn', { subagentType: AGENT }, async ($, e, next) => {
    const started = await next(e)
    if (started.agentId) {
      const relay = newRelay(e.prompt, e.description ?? '', e.cwd)
      relays.set(started.agentId, relay)
      others.delete(started.agentId)
      await keep($, started.agentId, relay)
      await prune($)
    }
    return started
  })

  // Only a subagent's requests reach this hook (the matcher is checked before the plugin is
  // entered: main's never do); of those, only a hippo:lane relay's are answered. Any other
  // agent's first step here costs one `$.state.get`, its later ones nothing.
  on('turn.step', { agentId: /./ }, async function* ($, e, next) {
    const agentId = e.agentId!
    const relay = others.has(agentId) ? undefined : await relayOf($, agentId)
    if (!relay) {
      others.add(agentId)
      return yield* next(e)
    }
    let yielded = false
    try {
      const it = drive($, e, relay, next.signal)
      for (let r = await it.next(); ; r = await it.next()) {
        if (r.done) {
          if (r.value) return r.value
          break
        }
        yielded = true
        yield r.value
      }
    } catch (err) {
      // Stopped (x on the row, Esc, a reload under it): the step ends here and no model is asked
      // for anything. The relay stays kept: a later wake finds the lane's end and replies with it.
      if (next.signal.aborted) return answered(e, '', [])
      $.ui.log(`hippo: lane relay ${agentId} failed in phase ${relay.phase} (${err})`, { to: 'debug' })
      if (relay.phase === 'follow') {
        // The lane's items cannot be drawn: lane.md's plain watch loop, still here in code. With
        // half a response out, the watch call ends it.
        relay.phase = 'watch'
        await keep($, agentId, relay)
        return yield* bash(e, relay, 99, '', watchCall(relay))
      }
      if (yielded) throw err
      if (relay.resumed || relay.phase === 'watch') return yield* lost($, e, relay, `the relay failed (${err})`)
    }
    // Only lane.md's own steps 1–2 are in the transcript: its model carries on from there.
    await forget($, agentId)
    others.add(agentId)
    return yield* next(e)
  })

  // The relay's own Bash calls (launch, grep, watch) carry this module's ids, so they alone reach
  // this hook: each result is what the relay's next step reads. (`$.session.messages` would
  // copy the whole transcript per step, and serves no Workflow agent's.) The launch's result
  // names the output file, which is kept: the id is read from it, whichever copy does the reading.
  on('tool.call', { tool: 'Bash', tool_use_id: /^toolu_hippo_lane_/ }, async ($, e, next) => {
    const result = await next(e)
    const relay = e.agentId ? await relayOf($, e.agentId) : undefined
    if (!relay) return result
    relay.last = { text: result.deny ?? result.text ?? '', isError: !!(result.deny || result.isError) }
    const out = relay.phase === 'id' && !relay.out ? OUTPUT_RE.exec(relay.last.text)?.[1] : undefined
    if (out) {
      relay.out = out
      await keep($, e.agentId!, relay)
    }
    return result
  })

  on('tool.call', { tool: TOOL_NAME }, async ($, e, next) => {
    const relay = e.agentId ? await relayOf($, e.agentId) : undefined
    if (relay?.id) await locate($, relay)
    const item = relay?.items[(e as { item?: number }).item ?? -1]
    if (!relay?.record || !item) return { deny: 'This tool only draws a codex lane inside a hippo:lane relay; nothing ran.' }
    if (item.k === 'patch') return { result: item.text }
    if (item.k !== 'exec') return { deny: 'No codex command at that item.' }
    await follow($, relay, () => relay.dones.has(item.n) || relay.over, next.signal)
    const done = relay.dones.get(item.n)
    if (!done) return { result: 'No result: the lane ended before codex printed one.' }
    return done.rc ? { isError: true, result: doneText(done) } : { result: doneText(done) }
  })

  // A codex row is drawn as its native twin: a command as `⏺ Bash(<command>)`, a patch as
  // `⏺ Update(<files>)`, the bullet coloured as the engine colours it. Only the drawing changes;
  // the transcript keeps the mcp__hippo__codex call. (Rewriting the props' `tool` to `Bash`
  // keeps the generic `name(key: "value")` row; this tree is the one way to the native look.)
  on('ui.render', { component: 'ToolUse', props: { tool: TOOL_NAME } }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const { command, patch } = e.props.input as { command?: string; patch?: string }
    const bullet = e.props.isErrored ? 'error' : e.props.isRunning ? 'inactive' : 'success'
    return Box({
      flexDirection: 'row',
      children: [
        Text({ color: bullet, children: ['⏺ '] }),
        Text({ bold: true, children: [patch === undefined ? 'Bash' : 'Update'] }),
        Text({ children: [`(${patch ?? shortCommand(command ?? '')})`] }),
      ],
    })
  })
}
