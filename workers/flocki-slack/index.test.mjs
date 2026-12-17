import {test} from 'node:test'
import assert from 'node:assert/strict'
import worker,{sign} from './index.mjs'
const secret='x'.repeat(32)
const ts=String(Math.floor(Date.now()/1000))
const body=JSON.stringify({type:'event_callback',event:{type:'message',user:'U',text:'ok',thread_ts:'1'}})
const env={ENABLED:'true',SLACK_SECRET:secret,PRODUCER_KEY:'p'.repeat(32)}
function post(path,body,headers,send){
 return worker.fetch(new Request('https://slack.flocki.cloud/'+path,{method:'POST',body,headers}),{...env,JOBS:{send}})
}
test('rejects unsigned and expired callbacks before enqueue',async()=>{
 for(const time of [ts,'1000000000']){
 const r=await post('events',body,{'x-slack-request-timestamp':time,'x-slack-signature':'v0='+await sign(secret,'v0:'+time+':tampered')},assert.fail)
 assert.equal(r.status,401)
 }
})
test('acknowledges only accepted Slack events',async()=>{
 const h={'x-slack-request-timestamp':ts,'x-slack-signature':'v0='+await sign(secret,'v0:'+ts+':'+body)}
 assert.equal((await post('events',body,h,()=>{throw Error('quota')})).status,503)
 assert.equal((await post('events',body,h,m=>assert.equal(m.text,'ok'))).status,200)
})
test('authenticated delayed job',async()=>{
 const data=JSON.stringify({id:'a'.repeat(32),delay:600})
 const result=await post('enqueue',data,{'x-time':ts,'x-mac':await sign(env.PRODUCER_KEY,ts+':'+data)},(_,opts)=>assert.equal(opts.delaySeconds,600))
 assert.equal(result.status,200)
})
