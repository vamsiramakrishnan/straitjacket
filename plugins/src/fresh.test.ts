import { expect, test } from 'claude-code/testing'
import { offerText, requestsToPayBack } from '../hooks/fresh.js'

const BAND = { plugin: 'ctx-harness', component: 'AbovePrompt', surface: 'terminal', props: {} } as const

function usage(tokens: number, { isWarm = true, ttl = '5m', fixed = 25_000 } = {}) {
  return {
    startedAt: 0,
    rateLimits: [],
    context: {
      tokens,
      window: 1_000_000,
      breakdown: {
        categories: [
          { id: 'system_prompt', name: 'System prompt', kind: 'used', tokens: fixed },
          { id: 'messages', name: 'Messages', kind: 'used', tokens: tokens - fixed },
          { id: 'free_space', name: 'Free space', kind: 'free', tokens: 1_000_000 - tokens },
        ],
      },
    },
    promptCache: { isWarm, ttl },
  }
}

function host(on: any, state: { tokens: number; carry?: boolean }) {
  const seen = { loads: [] as any[], toasts: [] as string[] }
  const answer = state.carry === false ? { decision: 'allow' } : { carry: true }
  on('process.run', () => ({ value: { exitCode: 0, stdout: JSON.stringify(answer), stderr: '' } }))
  on('session.usage', () => ({ value: usage(state.tokens) }))
  on('session.start', () => ({ cwd: '/work' }))
  on('session.load', (_: any, e: any) => {
    seen.loads.push(e.messages)
    return { skip: 'a test has no session to swap' }   // the kit accepts an { id } only from Claude Code itself
  })
  on('command.register', () => ({ value: undefined }))
  on('ui.toast', (_: any, e: any) => {
    seen.toasts.push(JSON.stringify(e))
    return { value: undefined }
  })
  on('turn.start', (_: any, e: any) => ({ turnId: e.turnId }))
  on('turn.complete', () => ({ text: 'ok' }))
  return seen
}

async function idleAfterATurn($: any) {
  await $.session.start({ surface: 'terminal', isInteractive: true, cwd: '/work' })
  await $.turn.start({ turnId: 't1', prompt: 'x' })
  await $.turn.complete({ turnId: 't1', reason: 'answer', answer: 'ok' })
}

test('the price of starting over', () => {
  // 12.5 x 27.5K / 112.5K, and 20 x for the one hour cache
  expect(Math.round(requestsToPayBack(usage(140_000))! * 10) / 10).toBe(3.1)
  expect(Math.round(requestsToPayBack(usage(140_000, { ttl: '1h' }))! * 10) / 10).toBe(4.9)
  expect(requestsToPayBack(usage(140_000, { isWarm: false }))).toBe(0)
  expect(requestsToPayBack(usage(60_000))).toBe(null)
  expect(requestsToPayBack({ context: { tokens: 140_000 } })).toBe(null)
  expect(offerText(140_000, 3.1)).toContain('after about 4 requests')
})

test('a long idle session gets the offer, and the button starts a new one', async ($, on) => {
  const seen = host(on, { tokens: 140_000 })
  await idleAfterATurn($)
  const ui = await $.ui.mount(BAND)
  expect(await ui.find({ key: 'fresh' })).toBeDefined()
  expect(seen.loads.length).toBe(0)
  await ui.press({ key: 'fresh' })
  expect(seen.loads).toEqual([[]])
  expect(seen.toasts.join()).toContain('Still in the same session')
})

test('not now hides it until the session has grown by half', async ($, on) => {
  const state = { tokens: 140_000 }
  const seen = host(on, state)
  await idleAfterATurn($)
  const ui = await $.ui.mount(BAND)
  await ui.press({ key: 'later' })
  expect(await ui.find({ key: 'fresh' })).toBe(undefined)
  state.tokens = 200_000
  await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'ok' })
  expect(await ui.find({ key: 'fresh' })).toBe(undefined)
  state.tokens = 215_000
  await $.turn.complete({ turnId: 't3', reason: 'answer', answer: 'ok' })
  expect(await ui.find({ key: 'fresh' })).toBeDefined()
  expect(seen.loads.length).toBe(0)
})

test('no offer in a short session', async ($, on) => {
  host(on, { tokens: 60_000 })
  await idleAfterATurn($)
  expect(await (await $.ui.mount(BAND)).find({ key: 'fresh' })).toBe(undefined)
})

test('no offer, and no new session, when ctx would not carry the conversation', async ($, on) => {
  const seen = host(on, { tokens: 140_000, carry: false })
  await idleAfterATurn($)
  expect(await (await $.ui.mount(BAND)).find({ key: 'fresh' })).toBe(undefined)
  expect(seen.loads.length).toBe(0)
})
