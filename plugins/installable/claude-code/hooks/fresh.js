// Offers "Start fresh": a new session that opens with what was said in this one.
//
// Every request re-reads the whole conversation, mostly files and command output
// that are no longer needed. When starting over is cheaper within a few requests,
// a band above the prompt says so. Nothing happens until the user presses it or
// types /fresh. ctx's own SessionEnd and SessionStart hooks carry the requests and
// closing replies over (ctx.carry); if they would not, there is no offer.

/** What ctx carries over at most, in tokens. */
export const CARRIED = 2500
/** Below this many tokens to shed there is little to save. */
export const MIN_SHED = 60_000
/** Offer only when a new session has paid for itself within this many requests. */
export const MAX_REQUESTS = 5
/** Price of writing a token to the cache over reading it back. tests/test_host_plugins.py checks it against ctx's price table. */
export const WRITE_OVER_READ = { '5m': 12.5, '1h': 20 }
/** After "Not now", ask again once the session has grown by this factor. */
export const ASK_AGAIN = 1.5

/** Requests until a new session is cheaper; 0 when the cache is cold, null when it never is. */
export function requestsToPayBack(usage) {
  const total = usage?.context?.tokens
  const rows = usage?.context?.breakdown?.categories
  if (!total || !Array.isArray(rows)) return null
  const fixed = rows.filter((r) => r.kind === 'used' && r.id !== 'messages').reduce((n, r) => n + r.tokens, 0)
  const start = fixed + CARRIED
  const shed = total - start
  if (!fixed || shed < MIN_SHED) return null
  const cache = usage.promptCache
  if (cache && !cache.isWarm) return 0
  return ((WRITE_OVER_READ[cache?.ttl] ?? WRITE_OVER_READ['1h']) * start) / shed
}

export function offerText(tokens, requests) {
  const size = `${Math.round(tokens / 1000)}K tokens`
  const why =
    requests < 1
      ? `This session is ${size} and its cache has expired, so the next request pays for all of it again.`
      : `This session is ${size}, sent again with every request. A new one is cheaper after about ${Math.ceil(requests)} requests.`
  return `${why} It would keep what was said, not the files read.`
}

let ready = false
let busy = false
let offer = null
let quietBelow = 0

/** Would ctx carry the conversation over here? An older or missing ctx answers something else. */
async function carries($) {
  try {
    const run = await $.process.run(['sh', `${$.plugin.root}/scripts/ctx.sh`, 'hook', 'claude-code', 'carry-ready'], {
      stdin: '{}',
      timeoutMs: 10_000,
    })
    return run.exitCode === 0 && JSON.parse(run.stdout).carry === true
  } catch {
    return false
  }
}

async function look($) {
  let next = null
  try {
    const usage = ready && !busy ? await $.session.usage({ breakdown: 'summary' }) : null
    const requests = usage ? requestsToPayBack(usage) : null
    const tokens = usage?.context?.tokens ?? 0
    if (requests !== null && requests <= MAX_REQUESTS && tokens >= quietBelow) next = { tokens, requests }
  } catch {
    next = null
  }
  if (next || offer) {
    offer = next
    $.ui.invalidate('ui.render')
  }
}

async function startFresh($) {
  if (!(await carries($))) {
    $.ui.toast('ctx would not carry the conversation over here, so nothing was changed. /clear starts empty.')
    return
  }
  try {
    const done = await $.session.load({ messages: [] })
    if (done.skip) $.ui.toast(`Still in the same session: ${done.skip}`)
    else {
      offer = null
      quietBelow = 0
    }
  } catch {
    $.ui.toast('Could not start a new session just now. Try again when Claude is idle.')
  }
  $.ui.invalidate('ui.render')
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    const out = await next(e)
    ready = e.isInteractive && e.surface === 'terminal' && (await carries($))
    if (ready) {
      try {
        await $.command.register({ name: 'fresh', description: 'Start a new session that keeps what was said in this one (ctx)' })
      } catch {
        // Another plugin or the user has a /fresh; the button still works.
      }
    }
    return out
  })
  on('command.run', { command: 'fresh' }, ($) => {
    // The conversation cannot be swapped while this command still holds it.
    $.clock.after(50, () => startFresh($))
    return {}
  })
  on('turn.start', ($, e, next) => {
    if (!e.agentId) {
      busy = true
      if (offer) $.ui.invalidate('ui.render')
      offer = null
    }
    return next(e)
  })
  on('turn.complete', async ($, e, next) => {
    const out = await next(e)
    if (!e.agentId) {
      busy = false
      await look($)
    }
    return out
  })
  on('session.measure', async ($, e, next) => {
    const out = await next(e)
    await look($)
    return out
  })
  on('ui.render', { component: 'AbovePrompt' }, ($, e, next) => {
    if (!offer || e.surface !== 'terminal') return next(e)
    const { Box, Text, Button } = $.ui.resolve(e)
    return Box({
      flexDirection: 'column',
      children: [
        Text({ children: [offerText(offer.tokens, offer.requests)] }),
        Box({
          flexDirection: 'row',
          columnGap: 2,
          children: [
            Button({ key: 'fresh', label: 'Start fresh', onPress: () => startFresh($) }),
            Button({
              key: 'later',
              label: 'Not now',
              onPress: () => {
                quietBelow = offer ? offer.tokens * ASK_AGAIN : quietBelow
                offer = null
                $.ui.invalidate('ui.render')
              },
            }),
            Text({ dimColor: true, children: ['or type /fresh'] }),
          ],
        }),
      ],
    })
  })
}
