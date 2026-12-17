import {test} from 'node:test'
import assert from 'node:assert/strict'
import worker,{sign} from './index.mjs'
const secret='x'.repeat(32)
const ts=String(Math.floor(Date.now()/1000))
const body=JSON.stringify({type:'event_callback',event:{type:'message',user:'U',text:'ok',thread_ts:'1'}})
const env={ENABLED:'true',SLACK_SECRET:secret,PRODUCER_KEY:'p'.repeat(32)}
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
test('authenticated delayed job',async()=>{
 const data=JSON.stringify({id:'a'.repeat(32),delay:600})
 const result=await post('/flocki-slack/v1/enqueue',data,{'x-time':ts,'x-mac':await sign(env.PRODUCER_KEY,ts+':'+data)},(_,opts)=>assert.equal(opts.delaySeconds,600))
 assert.equal(result.status,200)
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
