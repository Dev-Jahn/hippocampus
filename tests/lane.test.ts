import { expect, mock, test } from 'claude-code/testing'

import { FALLBACK_MODEL, doneText, headerLabel, isDispatchCommand, laneLabel, lostText, parseItem, relayLabel, shellWords } from '../hooks/lane'
import LABELS from './relay_labels'

const RELAY = 'relay-1'
const HEX = 'd' + 'a'.repeat(32)
const COMMAND = 'hippo dispatch --kind impl --scope "parser fix" -m gpt-6-luna "Fix the parser."'
const OUTPUT = '/tmp/tasks/b1.output'
const RECORD = `/work/.hippo/lanes/${HEX}.json`
const FINAL = `lane ${HEX} exited rc=0 after 2m10s · 2 cmds · parser fix\nreport: /work/.hippo/lanes/${HEX}.out\nraw log: /work/.hippo/lanes/${HEX}.log\n`

// What the wrapper writes to <id>.events.jsonl (LaneItems, cli/hippo_cli.py).
const ITEMS = [
  { k: 'said', text: 'I will read the parser first.' },
  { k: 'exec', n: 1, cmd: 'sed -n 1,80p src/parser.py', cwd: '/work' },
  { k: 'exec', n: 2, cmd: 'pytest -q', cwd: '/work' },
  { k: 'done', n: 1, rc: 0, ms: 3, out: 'def parse(x):\n    return x', lines: 2 },
  { k: 'done', n: 2, rc: 1, ms: 812, out: 'F.. 1 failed', lines: 1 },
  { k: 'said', text: 'One test fails; fixing it.' },
  { k: 'end', status: 'exited', rc: 0 },
].map((i) => JSON.stringify(i) + '\n')

type Chunk = { kind: string; index?: number; text?: string; id?: string; name?: string; json?: string }

// The relay's one Bash call of a step, run as the engine runs it: through the module's hooks.
async function runBash($: any, step: { chunks: Chunk[] }, agentId = RELAY) {
  const tool = step.chunks.filter((c) => c.kind === 'tool').at(-1)!
  const input = JSON.parse(step.chunks.filter((c) => c.kind === 'input').at(-1)!.json!)
  expect(tool.name).toBe('Bash')
  await $.tool.call({ tool: 'Bash', tool_use_id: tool.id, agentId, ...input } as never)
  return input
}

// What `$.state` keeps of the relays (types/index.d.ts), by agent id: `hippo.relays`, held here
// as the host holds it, so a test reads it (`kept`) and starts from what a copy of the module
// before a reload wrote (`reloaded`) — a relay this copy has never heard of.
type Relays = Record<string, any>
function sessionState(on: any) {
  let held: { shape: string; value: Relays } | undefined
  const state = { version: 0, reads: 0 }
  on('state.get', () => (state.reads++, { value: { value: held, version: state.version } }))
  on('state.set', ($: unknown, e: { value: typeof held; ifVersion?: number }) => {
    const isSet = e.ifVersion === undefined || e.ifVersion === state.version
    if (isSet) [held, state.version] = [e.value, state.version + 1]
    return { value: { isSet, version: state.version } }
  })
  return Object.assign(state, {
    kept: (): Relays => held?.value ?? {},
    reloaded: (relays: Relays) => { [held, state.version] = [{ shape: 'relays-1', value: relays }, state.version + 1] },
  })
}
const FOLLOWING = { command: COMMAND, description: 'parser fix', phase: 'follow', out: OUTPUT, id: `dispatch:${HEX}` }

async function readStep($: any, index: number, agentId = RELAY, model = 'claude-sonnet') {
  const chunks: Chunk[] = []
  const stream = $.turn.step({ turnId: 'turn-1', index, model, messageCount: 1, agentId })
  let r = await stream.next()
  for (; r.done !== true; r = await stream.next()) chunks.push(r.value)
  return { chunks, result: r.value }
}

// Claude Code, as far as one relay needs it: the model (counted — it must never be asked; `models`
// is what each request named, `spawned` the model each spawn asked for), the
// Bash tool (answering with the next text of `bash`), and the lane's files.
// `world`: more of the record (`rec`), the agents `$.agent.list()` names, a `tail` that fails.
function host(on: any, bash: string[], served: { lines: number; read?: number }, record = RECORD,
  world: { rec?: Record<string, unknown>; listed?: string[]; noTail?: boolean } = {}) {
  const asked = Object.assign(sessionState(on), { model: 0, bash: 0, models: [] as string[], spawned: [] as (string | undefined)[] })
  on('agent.list', () => ({ value: (world.listed ?? []).map((id) => ({ id })) }))
  on('session.start', () => ({ cwd: '/work' }))
  on('tool.register', () => ({ value: { tool: 'mcp__hippo__codex' } }))
  on('agent.spawn', ($: unknown, e: { model?: string }) => {
    asked.spawned.push(e.model)
    return { model: e.model ?? 'claude-haiku', agentId: RELAY }
  })
  on('turn.step', async function* ($: unknown, e: { turnId: string; index: number; model: string }) {
    asked.model++
    asked.models.push(e.model)
    yield { kind: 'text', index: 0, text: 'model' }
    return { turnId: e.turnId, index: e.index, answer: 'model', toolUses: [], stopReason: 'end_turn', usage: null }
  })
  on('tool.call', ($: unknown, e: { tool: string }) => {
    if (e.tool === 'Bash') asked.bash++
    const text = bash.shift() ?? ''
    return { result: { stdout: text, stderr: '' }, text, isError: /^Exit code /.test(text) }
  })
  on('session.cwd', () => ({ value: '/work' }))
  on('env.get', ($: unknown, e: { name: string }) => ({ value: e.name === 'HIPPO_DIR' && record ? '/work/.hippo' : undefined }))
  on('fs.stat', ($: unknown, e: { path: string }) => {
    if (e.path === '/work/.hippo' && record) return { value: { kind: 'dir' } }
    if (e.path === record) return { value: { kind: 'file' } }
    return { deny: `ENOENT: ${e.path}` }
  })
  on('fs.exists', ($: unknown, e: { path: string }) => ({ value: e.path === record }))
  on('fs.read', ($: unknown, e: { path: string }) => {
    if (e.path === record) return { value: JSON.stringify({ id: HEX, pid: 4242, scope: 'parser fix', ...world.rec }) }
    // What a rebuilt relay reads at once: the lane's items so far.
    if (record && e.path === record.replace('.json', '.events.jsonl')) return { value: ITEMS.slice(0, served.read ?? served.lines).join('') }
    // Codex's displayed output can mention a different dispatch after the real grep result.
    if (e.path === `/work/session/subagents/agent-${RELAY}.jsonl`) {
      return { value: `dispatch:${HEX}\ndispatch:d${'b'.repeat(32)}\n` }
    }
    return { deny: `ENOENT: ${e.path}` }
  })
  on('process.run', ($: unknown, e: { argv: string[] }) => ({ value: { exitCode: 0, stdout: e.argv[0] === 'tail' ? ITEMS.slice(served.lines).join('') : '', stderr: '' } }))
  on('process.spawn', async function* ($: unknown, e: { argv: string[] }) {
    // `tail -n +K -F <id>.events.jsonl`: the lines from K on, as the wrapper has written them.
    if (world.noTail) throw new Error('tail: cannot run')
    const from = Number(e.argv[2]!.slice(1)) - 1
    const lines = ITEMS.slice(from, served.lines)
    if (lines.length) yield { stream: 'stdout', text: lines.join('') }
    return { value: { code: 0, signal: null } }
  })
  on('ui.log', () => ({ value: undefined }))
  return asked
}

test('the item grammar the mod reads is the wrapper’s, line by line', () => {
  expect(parseItem(ITEMS[1]!)).toEqual({ k: 'exec', n: 1, cmd: 'sed -n 1,80p src/parser.py', cwd: '/work' })
  expect(parseItem('{"k": "exe')).toEqual({ k: 'unreadable' })
  expect(doneText({ k: 'done', n: 2, rc: 1, ms: 812, out: 'F.. 1 failed\n', lines: 1 })).toBe('Exit code 1\nF.. 1 failed')
  expect(doneText({ k: 'done', n: 1, rc: 0, ms: 3, out: '', lines: 1 })).toBe('(No output)')
  expect(isDispatchCommand('  hippo dispatch --batch m.yaml')).toBe(true)
  expect(isDispatchCommand('Please run hippo dispatch --batch m.yaml')).toBe(false)
})

test('a relay is labelled by its lane: what the command says, and nothing it does not', () => {
  expect(relayLabel('codex', 'gpt-6-sol', 'high')).toBe('hippo[gpt-6-sol:high]')
  expect(relayLabel('codex', 'gpt-6-sol')).toBe('hippo[gpt-6-sol]')
  expect(relayLabel('agy', '', 'high')).toBe('hippo[agy]')
  // The cases the wrapper's side is held to as well (tests/test_batch_faces.py).
  expect(LABELS.length).toBeGreaterThan(8)
  for (const { command, label } of LABELS) expect([command, laneLabel(command)]).toEqual([command, label])

  // What a shell computes is there and unread: a brief never splits into flags, a computed
  // model or effort is left out, and words stop at text that follows no rule here.
  expect(shellWords(`a 'b c' "d \\"e\\" $f" g\\ h "$(cat "x y" 'z)' $(echo ")"))" i'j'"k" \`l m\` \${n:-o p}`))
    .toEqual(['a', 'b c', null, 'g h', null, 'ijk', null, null])
  expect(shellWords(`-m x "$(cat <<'EOF'\n-m y\nEOF\n)" -m z`)).toEqual(['-m', 'x'])
  expect(shellWords(`-m x "open -m y`)).toEqual(['-m', 'x'])
  const lane = 'hippo dispatch --kind impl --scope s'
  expect(laneLabel(`${lane} -m gpt-6-sol -c model_reasoning_effort=high -C "$PWD/wt" "$(cat .hippo/briefs/a.md "b -m gpt-9.md")"`)).toBe('hippo[gpt-6-sol:high]')
  expect(laneLabel(`${lane} -m gpt-6-sol -c model_reasoning_effort=high "$(cat <<'EOF'\nUse -m gpt-9 (never).\nEOF\n)"`)).toBe('hippo[gpt-6-sol:high]')
  expect(laneLabel(`${lane} -m "$MODEL" -c model_reasoning_effort=high go`)).toBe('hippo[codex]')
  expect(laneLabel(`${lane} -m gpt-6-sol -c model_reasoning_effort=$EFFORT go`)).toBe('hippo[gpt-6-sol]')
  expect(laneLabel(`${lane} -m gpt-6-sol -c model_reasoning_effort=high -c "$MORE" go`)).toBe('hippo[gpt-6-sol]')
  expect(laneLabel(`${lane} --executor agy --model "$(pick)" --effort high -p go`)).toBe('hippo[agy]')
  expect(laneLabel(`${lane} --executor "$EX" -m gpt-6-sol go`)).toBe('hippo[lane]')
  expect(laneLabel(`${lane} --executor claude -m gpt-6-sol go`)).toBe('hippo[lane]')
  // A resume takes what it omits from its lane's record, which the command does not hold.
  expect(laneLabel('hippo dispatch -- resume 0199-abcd "go on"')).toBe('hippo[codex]')

  // A batch command names no model: the whole batch is one row; an entry keeps the label its
  // Workflow script gave it.
  expect(laneLabel('hippo dispatch --batch m.yaml')).toBe('hippo[batch]')
  expect(laneLabel("hippo dispatch --batch '/w/m 1.yaml' --entry e1", 'hippo[gpt-6-luna:low]')).toBe('hippo[gpt-6-luna:low]')
  expect(laneLabel('hippo dispatch --batch m.yaml --entry e1')).toBe('hippo[entry]')
  expect(laneLabel('hippo dispatch --batch m.yaml --entry e1', 'haiku')).toBe('hippo[entry]')
  expect(laneLabel(`hippo dispatch --watch ${HEX} --for 60`)).toBe('hippo[watch]')
  expect(laneLabel(`${lane} -- -m gpt-6-sol --batch 'is the brief'`)).toBe('hippo[gpt-6-sol]')

  expect(headerLabel('hippo[gpt-6-sol:high] with low effort')).toBe('hippo(gpt-6-sol:high)')
  expect(headerLabel('hippo[batch]')).toBe('hippo(batch)')
})

test('a relay is spawned under its lane’s label; a prompt to be refused, and any other agent, as it came', async ($, on) => {
  const asked = host(on, [], { lines: 0 })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  const spawn = (prompt: string, more: Record<string, unknown> = {}) =>
    $.agent.spawn({ prompt, description: 'd', subagentType: 'hippo:lane', ...more } as never)
  expect((await spawn(`${COMMAND.replace('-m gpt-6-luna', '-m gpt-6-luna -c model_reasoning_effort=high')}`)).model).toBe('hippo[gpt-6-luna:high]')
  await spawn(COMMAND, { model: 'sonnet' })
  await spawn('hippo dispatch --batch /w/m.yaml --entry e1', { model: 'hippo[gpt-6-sol:low]' })
  await spawn('hippo dispatch --batch /w/m.yaml')
  await spawn('Please launch the parser lane.')
  await spawn(`cd /work && ${COMMAND}`, { model: 'hippo[gpt-6-sol:low]' })
  await $.agent.spawn({ prompt: COMMAND, description: 'd', subagentType: 'general-purpose' } as never)
  expect(asked.spawned).toEqual(['hippo[gpt-6-luna:high]', 'hippo[gpt-6-luna]', 'hippo[gpt-6-sol:low]', 'hippo[batch]',
    undefined, 'hippo[gpt-6-sol:low]', undefined])
})

test('every step handed to the model goes out on lane.md’s model, from whichever copy hands it', async ($, on) => {
  const LABEL = 'hippo[gpt-6-luna]'
  const asked = host(on, [
    `Command running in background. Output is being written to: ${OUTPUT}. You will be notified.`,
    `dispatch:${HEX}`,
  ], { lines: 0 }, '')
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  expect((await $.agent.spawn({ prompt: COMMAND, subagentType: 'hippo:lane' } as never)).model).toBe(LABEL)
  await runBash($, await readStep($, 0, RELAY, LABEL))
  await runBash($, await readStep($, 1, RELAY, LABEL))
  // No lane record: handed over at this step — and every step after it is the model's too.
  for (const index of [2, 3, 4]) expect((await readStep($, index, RELAY, LABEL)).result.answer).toBe('model')
  // A relay a copy before a reload handed over: this copy holds nothing of it but its label.
  for (const index of [7, 8]) await readStep($, index, 'handed-over-before-a-reload', LABEL)
  expect(asked.models).toEqual([FALLBACK_MODEL, FALLBACK_MODEL, FALLBACK_MODEL, FALLBACK_MODEL, FALLBACK_MODEL])
  // Any other agent's request goes on as it came.
  await readStep($, 0, 'some-other-agent', 'claude-sonnet')
  expect(asked.models.at(-1)).toBe('claude-sonnet')
  expect(FALLBACK_MODEL).toBe('haiku') // agents/lane.md's `model:`
})

test('the header of a relay’s transcript names the lane, and no Claude model', async ($, on) => {
  const header = (model: string) => ({
    plugin: 'hippo',
    component: 'Welcome',
    surface: 'terminal',
    viewport: { columns: 120, rows: 40 },
    props: { version: '2.1.337', model, plan: 'Claude Max', cwd: '/work', agent: null, isLive: true },
  }) as const
  // What the engine would draw: reached only where the mod passes a header on.
  let passed = 0
  on('ui.render', { component: 'Welcome' }, ($, e, next) => {
    passed++
    return next(e)
  })
  let ui = await $.ui.mount(header('hippo[gpt-6-sol:high] with low effort') as never)
  expect(await ui.find({ type: 'Text', text: 'hippo(gpt-6-sol:high)' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '/work' })).toBeDefined()
  await ui.unmount()
  expect(passed).toBe(0)
  // Main's header, and every agent's that is no relay, is the engine's.
  ui = await $.ui.mount(header('Sonnet 5.5 with high effort') as never)
  await ui.unmount()
  expect(passed).toBeGreaterThan(0)
})

test('a hippo:lane relay asks no model: launch, id, codex rows, final lines', async ($, on) => {
  const bash: string[] = []
  const served = { lines: 3 }
  const asked = host(on, bash, served)
  mock.clock(on, { now: Date.parse('2026-10-02T02:00:15Z') })
  on('session.info', () => ({ value: { transcriptPath: '/work/session.jsonl' } }))
  let panel: string | undefined
  on('ui.render', { component: 'AgentRow' }, ($, e, next) => {
    panel = e.props.body
    return next(e)
  })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  await $.agent.spawn({ prompt: COMMAND, description: 'parser fix', subagentType: 'hippo:lane' } as never)

  // 1. The command verbatim, in the background, with the longest deadline the host allows.
  let step = await readStep($, 0)
  bash.push(`Command running in background with ID: b1. Output is being written to: ${OUTPUT}. You will be notified.`)
  expect(await runBash($, step)).toEqual({ command: COMMAND, description: 'parser fix', run_in_background: true, timeout: 2147483647 })

  // 2. The id, read off the output file by lane.md's own grep.
  step = await readStep($, 1)
  bash.push(`dispatch:${HEX}`)
  expect((await runBash($, step)).command).toBe(`grep -m1 -oE '(batch:b|dispatch:d)[0-9a-f]{32}' '${OUTPUT}'`)
  expect(asked.kept()).toEqual({ [RELAY]: { command: COMMAND, description: 'parser fix', phase: 'grep', out: OUTPUT } })

  // 3. codex's message as text, its two commands (started together) as two rows of one step.
  step = await readStep($, 2)
  expect(step.chunks.filter((c) => c.kind === 'text').map((c) => c.text)).toEqual(['I will read the parser first.'])
  const rows = step.chunks.filter((c) => c.kind === 'tool')
  expect(rows.map((c) => c.name)).toEqual(['mcp__hippo__codex', 'mcp__hippo__codex'])
  const inputs = step.chunks.filter((c) => c.kind === 'input').map((c) => JSON.parse(c.json!))
  expect(inputs.map((i) => i.command)).toEqual(['sed -n 1,80p src/parser.py', 'pytest -q'])
  expect(step.result.stopReason).toBe('tool_use')
  // What a reload would leave of this relay: the one thing its lane's files do not hold.
  expect(asked.kept()).toEqual({ [RELAY]: FOLLOWING })
  const ui = await $.ui.mount({ plugin: 'hippo', component: 'AgentRow', surface: 'terminal',
    props: { id: RELAY, type: 'hippo:lane', cwd: '/work', tokenSamples: [] } as never })
  expect(panel).toMatch(/^codex · parser fix · /)
  await ui.unmount()

  // Each row's result is codex's output; a failed command reads as Bash's would.
  served.lines = ITEMS.length
  const first = await $.tool.call({ tool: 'mcp__hippo__codex', agentId: RELAY, ...inputs[0] } as never)
  expect(first.result).toBe('def parse(x):\n    return x')
  const second = await $.tool.call({ tool: 'mcp__hippo__codex', agentId: RELAY, ...inputs[1] } as never)
  expect(second.result).toBe('Exit code 1\nF.. 1 failed')

  // 4. The lane is over: its last message, then lane.md's own final call.
  step = await readStep($, 3)
  expect(step.chunks.filter((c) => c.kind === 'text').map((c) => c.text)).toEqual(['One test fails; fixing it.'])
  bash.push(FINAL)
  expect((await runBash($, step)).command).toBe(`hippo dispatch --watch ${HEX} --for 150`)

  // 5. Its output is the reply, verbatim.
  step = await readStep($, 4)
  expect(step.result.answer).toBe(FINAL)
  expect(step.result.stopReason).toBe('end_turn')
  expect(asked).toMatchObject({ model: 0, bash: 3 })
  expect(asked.kept()).toEqual({}) // a relay that replied leaves nothing behind
})

test('a relay whose module was reloaded mid-lane answers the wake itself, to the final lines', async ($, on) => {
  const bash: string[] = []
  // The lane wrote three items before the reload and the rest after it.
  const served = { lines: ITEMS.length, read: 3 }
  const asked = host(on, bash, served)
  on('session.info', () => ({ value: { transcriptPath: '/work/none.jsonl' } }))
  let panel: string | undefined
  on('ui.render', { component: 'AgentRow' }, ($, e, next) => {
    panel = e.props.body
    return next(e)
  })
  mock.clock(on, { now: Date.parse('2026-10-02T02:00:15Z') })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  const WOKEN = 'relay-reloaded'
  asked.reloaded({ [WOKEN]: FOLLOWING })

  // The row finds the lane with no id in this copy and none in a transcript.
  const ui = await $.ui.mount({ plugin: 'hippo', component: 'AgentRow', surface: 'terminal',
    props: { id: WOKEN, type: 'hippo:lane', cwd: '/work', tokenSamples: [] } as never })
  expect(panel).toMatch(/^codex · parser fix · /)
  await ui.unmount()

  // A codex row that was open across the reload still gets its result.
  const row = await $.tool.call({ tool: 'mcp__hippo__codex', agentId: WOKEN, command: 'pytest -q', item: 2 } as never)
  expect(row.result).toBe('Exit code 1\nF.. 1 failed')

  // The wake (a `<task-notification>`, whatever the message): no prompt check, no model — what
  // codex wrote since, then the final watch.
  let step = await readStep($, 0, WOKEN)
  expect(step.chunks.filter((c) => c.kind === 'text').map((c) => c.text)).toEqual(['One test fails; fixing it.'])
  bash.push(`Exit code 3\nlane ${HEX} running`)
  expect((await runBash($, step, WOKEN)).command).toBe(`hippo dispatch --watch ${HEX} --for 150`)
  step = await readStep($, 1, WOKEN)
  bash.push(FINAL)
  await runBash($, step, WOKEN)
  step = await readStep($, 2, WOKEN)
  expect(step.result.answer).toBe(FINAL)
  expect(asked).toMatchObject({ model: 0, bash: 2 })
  expect(asked.kept()).toEqual({})
})

test('a reloaded relay goes on from its phase: one launch ever, the grep or the watch again', async ($, on) => {
  const bash: string[] = []
  const asked = host(on, bash, { lines: ITEMS.length })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  const base = { command: COMMAND, description: 'parser fix' }
  asked.reloaded({
    unlaunched: { ...base, phase: 'launch' },
    wake: { command: '<task-notification>\n<task-id>b1</task-id>', description: '', phase: 'launch' },
    grepping: { ...base, phase: 'grep', out: OUTPUT },
    watching: { ...base, phase: 'watch', out: OUTPUT, id: `dispatch:${HEX}` },
  })

  // Nothing ran before the reload: the launch, and it is kept as out before the call is.
  let step = await readStep($, 0, 'unlaunched')
  expect((asked.kept()).unlaunched.phase).toBe('id')
  bash.push(`Command running in background with ID: b1. Output is being written to: ${OUTPUT}. You will be notified.`)
  expect((await runBash($, step, 'unlaunched')).command).toBe(COMMAND)
  expect((asked.kept()).unlaunched).toEqual({ ...base, phase: 'id', out: OUTPUT })

  // The prompt check is the first step's alone, reload or not.
  step = await readStep($, 0, 'wake')
  expect(step.result.answer).toMatch(/^The hippo:lane prompt must be the command alone.*"<task-notification>"/)

  // The grep's result went to the copy before: the grep again, then the lane.
  step = await readStep($, 0, 'grepping')
  bash.push(`dispatch:${HEX}`)
  expect((await runBash($, step, 'grepping')).command).toMatch(/^grep -m1 /)
  step = await readStep($, 1, 'grepping')
  expect((await runBash($, step, 'grepping')).command).toBe(`hippo dispatch --watch ${HEX} --for 150`)

  // So with a watch: an ended lane prints its final lines each time.
  step = await readStep($, 0, 'watching')
  bash.push(FINAL)
  await runBash($, step, 'watching')
  expect((await readStep($, 1, 'watching')).result.answer).toBe(FINAL)
  expect(asked.model).toBe(0)
  expect(Object.keys(asked.kept()).sort()).toEqual(['grepping', 'unlaunched'])
})

test('a reloaded relay that cannot go on says so once, with the id and the watch command', async ($, on) => {
  const asked = host(on, [], { lines: 0 }, '')
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  asked.reloaded({
    'no-record': FOLLOWING,
    'no-output': { command: COMMAND, description: 'parser fix', phase: 'id' },
  })
  let step = await readStep($, 0, 'no-record')
  expect(step.result.answer).toBe(`The hippo:lane relay lost track of its lane: no lane record was found. The relay stopped nothing, so the lane may still be running. Its id is dispatch:${HEX}: \`hippo dispatch --watch ${HEX} --for 0\` prints where it stands.`)
  expect(step.result.stopReason).toBe('end_turn')
  expect(step.result.toolUses).toEqual([])
  step = await readStep($, 0, 'no-output')
  expect(step.result.answer).toBe(lostText({}, 'the launch named no output file'))
  expect(step.result.answer).toMatch(/No dispatch id was read\.$/)
  expect(asked).toMatchObject({ model: 0, bash: 0 })
  expect(asked.kept()).toEqual({})
  // Nothing is kept of them: a later message is the agent's model's.
  await readStep($, 1, 'no-record')
  expect(asked.model).toBe(1)
})

test('past the id the model is never asked: a lane that cannot be followed is watched, a failed watch reported', async ($, on) => {
  const bash = [
    `Command running in background. Output is being written to: ${OUTPUT}. You will be notified.`,
    `dispatch:${HEX}`,
    'Exit code 2\ndispatch --watch: no lane record',
  ]
  const asked = host(on, bash, { lines: 0 }, RECORD, { noTail: true })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  await $.agent.spawn({ prompt: COMMAND, description: 'parser fix', subagentType: 'hippo:lane' } as never)
  await runBash($, await readStep($, 0))
  await runBash($, await readStep($, 1))
  let step = await readStep($, 2)
  expect((await runBash($, step)).command).toBe(`hippo dispatch --watch ${HEX} --for 150`)
  expect((asked.kept())[RELAY].phase).toBe('watch')
  step = await readStep($, 3)
  expect(step.result.answer).toBe(lostText({ id: `dispatch:${HEX}` }, 'its `--watch` call failed', 'Exit code 2\ndispatch --watch: no lane record'))
  expect(asked).toMatchObject({ model: 0, bash: 3 })
  expect(asked.kept()).toEqual({})
})

test('kept relays are pruned once their agent is gone and their lane is over', async ($, on) => {
  const world = { rec: {} as Record<string, unknown>, listed: ['listed'] }
  const asked = host(on, [], { lines: 0 }, RECORD, world)
  const relays = { listed: FOLLOWING, unlisted: FOLLOWING, 'no-id': { command: COMMAND, description: '', phase: 'id' } }
  asked.reloaded(relays)
  // A Workflow's agents are in no list: a running lane keeps its relay.
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  expect(asked.kept()).toEqual(relays)
  world.rec = { ended: '2026-10-02T02:02:10Z', status: 'exited' }
  await $.agent.spawn({ prompt: COMMAND, description: 'next lane', subagentType: 'hippo:lane' } as never)
  expect(Object.keys(asked.kept()).sort()).toEqual(['listed', 'no-id', RELAY])
})

test('the relay hands the conversation to the model when there is no lane record', async ($, on) => {
  const asked = host(on, [
    `Command running in background. Output is being written to: ${OUTPUT}. You will be notified.`,
    `dispatch:${HEX}`,
  ], { lines: 0 }, '')
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  await $.agent.spawn({ prompt: COMMAND, subagentType: 'hippo:lane' } as never)
  await runBash($, await readStep($, 0))
  await runBash($, await readStep($, 1))
  expect((await readStep($, 2)).result.answer).toBe('model')
  expect(asked.model).toBe(1)
  expect(asked.kept()).toEqual({}) // the model's from here on, through a reload too
})

test('a hippo:lane relay refuses a non-command prompt on its first step', async ($, on) => {
  const asked = host(on, [], { lines: 0 })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  const instruction = 'Run exactly this command and nothing else; append no arguments:'
  const prompts = [
    [`${instruction}\n\ncd /Users/…/project && hippo dispatch --kind research --scope "…" …`, instruction],
    ['Please launch the parser lane.', 'Please launch the parser lane.'],
    [`cd /work && ${COMMAND}`, `cd /work && ${COMMAND}`],
    [`HIPPO_DIR=/work/.hippo ${COMMAND}`, `HIPPO_DIR=/work/.hippo ${COMMAND}`],
    ['```bash\n' + COMMAND + '\n```', '```bash'],
    ['\r\n' + instruction, ''],
    ['', ''],
  ]
  for (const [prompt, firstLine] of prompts) {
    await $.agent.spawn({ prompt, description: 'parser fix', subagentType: 'hippo:lane' } as never)
    const step = await readStep($, 0)
    const refusal = `The hippo:lane prompt must be the command alone, beginning with \`hippo dispatch\`. The first line received was ${JSON.stringify(firstLine)}. Use \`-C <dir>\` for the lane's working directory.`
    expect(asked).toMatchObject({ model: 0, bash: 0 })
    expect(step.chunks).toEqual([
      { kind: 'text', index: 0, text: refusal },
      { kind: 'stop', stopReason: 'end_turn', usage: null },
    ])
    expect(step.result.answer).toBe(refusal)
    expect(step.result.stopReason).toBe('end_turn')
    expect(step.result.toolUses).toEqual([])
  }
})

test('the mod leaves other agents to the model and denies stray codex row calls', async ($, on) => {
  const asked = host(on, [], { lines: 0 })
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  // Its first step asks `$.state` whether a reload left a relay under that id; later ones nothing.
  const reads = asked.reads
  for (const index of [0, 1, 2]) await readStep($, index, 'some-other-agent')
  expect(asked.model).toBe(3)
  expect(asked.reads - reads).toBe(1)
  const denied = await $.tool.call({ tool: 'mcp__hippo__codex', command: 'ls', item: 0 } as never)
  expect(denied.deny).toMatch(/nothing ran/)
})

test('a codex row is drawn as its native twin: Bash for a command, Update for a patch', async ($, on) => {
  const row = (input: Record<string, unknown>) => ({
    plugin: 'hippo',
    component: 'ToolUse',
    requestId: 'toolu_x',
    surface: 'terminal',
    viewport: { columns: 120, rows: 40 },
    props: { tool_use_id: 'toolu_x', tool: 'mcp__hippo__codex', input, isRunning: false, isErrored: false, isInterrupted: false },
  }) as const
  let ui = await $.ui.mount(row({ command: "cat > f <<'EOF'\nprint(1)\nprint(2)\nEOF", item: 3 }) as never)
  expect(await ui.find({ type: 'Text', text: 'Bash' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: "(cat > f <<'EOF'\nprint(1) …)" })).toBeDefined()
  await ui.unmount()
  ui = await $.ui.mount(row({ patch: 'parser.py', item: 8 }) as never)
  expect(await ui.find({ type: 'Text', text: 'Update' })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: '(parser.py)' })).toBeDefined()
})
