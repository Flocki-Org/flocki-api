const encoder = new TextEncoder()
const eventPath = '/flocki-slack/v1/events'
const actionPath = '/flocki-slack/v1/actions'
const enqueuePath = '/flocki-slack/v1/enqueue'
const reply = status => new Response(null, {status})
async function key(secret) {
  if (!secret || secret.length < 32) throw Error('Missing signing key')
  return crypto.subtle.importKey('raw',encoder.encode(secret),{name:'HMAC',hash:'SHA-256'},false,['sign','verify'])
}
export async function sign(secret, value) {
  const bytes = await crypto.subtle.sign('HMAC',await key(secret),encoder.encode(value))
  return Array.from(new Uint8Array(bytes), b=>b.toString(16).padStart(2,'0')).join('')
}
async function valid(secret, value, hex) {
  if (!/^[a-f0-9]{64}$/.test(hex)) return false
  return crypto.subtle.verify('HMAC',await key(secret),Uint8Array.from(hex.match(/../g), x=>parseInt(x,16)),encoder.encode(value))
}
export default {
  async fetch(req, env) {
    const url = new URL(req.url)
    if (url.hostname !== 'slack.flocki.cloud' || req.method !== 'POST' ||
        ![eventPath, actionPath, enqueuePath].includes(url.pathname)) return reply(404)
    if (env.ENABLED !== 'true') return reply(503)
    const job = url.pathname === enqueuePath
    const ts = req.headers.get(job?'x-time':'x-slack-request-timestamp')
    const sig = req.headers.get(job?'x-mac':'x-slack-signature') || ''
    if (!/^\d{10}$/.test(ts) || Math.abs(Date.now()/1000-Number(ts))>300) return reply(401)
    if (+req.headers.get('content-length')>60000) return reply(413)
    const raw = await req.text()
    if (encoder.encode(raw).length>60000) return reply(413)
    const ok = job ? await valid(env.PRODUCER_KEY,ts+':'+raw,sig)
      : sig.startsWith('v0=') && await valid(env.SLACK_SECRET,'v0:'+ts+':'+raw,sig.slice(3))
    if (!ok) return reply(401)
    let data
    try {
      data = JSON.parse(url.pathname===actionPath?new URLSearchParams(raw).get('payload'):raw)
    } catch {return reply(400)}
    let message
    if (job) {
      if (!/^[a-f0-9]{32}$/.test(data.id)) return reply(400)
      message = {id:data.id}
    } else if (data.type==='url_verification') {
      return Response.json({challenge:data.challenge})
    } else if (data.type==='block_actions') {
      const action=data.actions?.[0]
      if (action?.action_id!=='complete') return reply(200)
      message={team:data.team.id,user:data.user.id,channel:data.channel.id,ts:data.message.ts,button:action.value}
    } else {
      const e=data.event
      if (e?.type!=='message'||!e.thread_ts||e.bot_id||e.subtype||!e.text||!e.user) return reply(200)
      message={team:data.team_id,user:e.user,channel:e.channel,ts:e.thread_ts,event:data.event_id,text:e.text}
    }
    try {
      await env.JOBS.send(message,{delaySeconds:job && data.delay===600 ? 600 : 0})
      return reply(200)
    } catch {return reply(503)}
  },
  async queue(batch,env) {
    for (const m of batch.messages) {
      if (env.ENABLED !== 'true') {m.retry({delaySeconds:300});continue}
      const body=JSON.stringify(m.body)
      const ts=String(Math.floor(Date.now()/1000))
      try {
        // Never forward signed headers to a redirect target. A 3xx remains a failed delivery.
        const res=await fetch(env.API_ORIGIN+'/integrations/slack/deliver',{
          method:'POST',redirect:'manual',body,
          headers:{'content-type':'application/json','x-time':ts,'x-mac':await sign(env.CONSUMER_KEY,ts+':'+body)}
        })
        if (res.ok) m.ack()
        else m.retry({delaySeconds:Math.max(30,Number(res.headers.get('retry-after'))||0)})
      } catch {m.retry({delaySeconds:60})}
    }
  }
}
