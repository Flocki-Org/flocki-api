import {test} from 'node:test'
import assert from 'node:assert/strict'
import worker,{sign} from './index.mjs'
const secret='x'.repeat(32)
const ts=String(Math.floor(Date.now()/1000))
const body=JSON.stringify({type:'event_callback',event:{type:'message',user:'U',text:'ok',thread_ts:'1'}})
const env={ENABLED:'true',SLACK_SECRET:secret}
function post(path,body,headers,send){
 return worker.fetch(new Request('https://slack.flocki.cloud'+path,{method:'POST',body,headers}),{...env,JOBS:{send}})
}
test('rejects unsigned and expired callbacks before enqueue',async()=>{
 for(const time of [ts,'1000000000']){
 const r=await post('/flocki-slack/v1/events',body,{'x-slack-request-timestamp':time,'x-slack-signature':'v0='+await sign(secret,'v0:'+time+':tampered')},assert.fail)
 assert.equal(r.status,401)
 }
})
test('acknowledges only accepted Slack events',async()=>{
 const h={'x-slack-request-timestamp':ts,'x-slack-signature':'v0='+await sign(secret,'v0:'+ts+':'+body)}
 assert.equal((await post('/flocki-slack/v1/events',body,h,()=>{throw Error('quota')})).status,503)
 assert.equal((await post('/flocki-slack/v1/events',body,h,m=>assert.equal(m.text,'ok'))).status,200)
})
test('outgoing enqueue has been removed',async()=>{
 const data=JSON.stringify({id:'a'.repeat(32),delay:600})
 const producerKey='p'.repeat(32)
 const result=await post('/flocki-slack/v1/enqueue',data,
  {'x-time':ts,'x-mac':await sign(producerKey,ts+':'+data)},assert.fail)
 assert.equal(result.status,404)
})

test('legacy and out-of-namespace paths cannot enqueue even with valid signatures',async()=>{
 const headers={'x-slack-request-timestamp':ts,'x-slack-signature':'v0='+await sign(secret,'v0:'+ts+':'+body)}
 for(const path of ['/events','/actions','/enqueue','/flocki-slack/v1/events/','/flocki-slack/v1/other']){
  assert.equal((await post(path,body,headers,assert.fail)).status,404)
 }
})
test('Slack can verify the namespaced events URL without creating a job',async()=>{
 const challenge=JSON.stringify({type:'url_verification',challenge:'demo-verification'})
 const headers={'x-slack-request-timestamp':ts,'x-slack-signature':'v0='+await sign(secret,'v0:'+ts+':'+challenge)}
 const response=await post('/flocki-slack/v1/events',challenge,headers,assert.fail)
 assert.equal(response.status,200)
 assert.deepEqual(await response.json(),{challenge:'demo-verification'})
})
test('namespaced actions route verifies the signed form and enqueues a supported action',async()=>{
 const payload={type:'block_actions',actions:[{action_id:'complete',value:'demo'}],team:{id:'T'},user:{id:'U'},channel:{id:'C'},message:{ts:'1'}}
 const form=new URLSearchParams({payload:JSON.stringify(payload)}).toString()
 const headers={'x-slack-request-timestamp':ts,'x-slack-signature':'v0='+await sign(secret,'v0:'+ts+':'+form)}
 const response=await post('/flocki-slack/v1/actions',form,headers,
  job=>assert.deepEqual(job,{team:'T',user:'U',channel:'C',ts:'1',button:'demo'}))
 assert.equal(response.status,200)
})

test('queue uses private gateway binding and only acknowledges 2xx callbacks',async()=>{
 const fake={...env,CONSUMER_KEY:'c'.repeat(32)}
 const msg={team:'T1',user:'U1',channel:'C1',ts:'1',button:'demo'}
 const body=JSON.stringify(msg)
 for(const [status,delay] of [[200,null],[302,30],[401,30],[503,45]]){
  const calls=[]
  let requests=0
  const gateway={fetch:async request=>{
   requests++
   assert.equal(request.url,'https://flocki-gateway.internal/integrations/slack/deliver')
   assert.equal(request.method,'POST')
   assert.equal(request.redirect,'manual')
   assert.equal(await request.text(),body)
   assert.equal(request.headers.get('x-mac'),await sign(fake.CONSUMER_KEY,request.headers.get('x-time')+':'+body))
   assert.equal(request.headers.get('X-Flocki-Gateway-Secret'),null)
   const headers=status===302?{location:'https://redirect.example.test/'}:status===503?{'retry-after':'45'}:{}
   return new Response(null,{status,headers})
  }}
  await worker.queue({messages:[{body:msg,ack:()=>calls.push('ack'),retry:options=>calls.push(options.delaySeconds)}]},{...fake,GATEWAY:gateway})
  assert.deepEqual(calls,delay===null?['ack']:[delay])
  assert.equal(requests,1)
 }
})
