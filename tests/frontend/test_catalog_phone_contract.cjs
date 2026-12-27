'use strict';
// Browser upload handlers call the real transfer manager. No Kodi account or network.
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const path=require('node:path');
const readline=require('node:readline');
const {boot,calls,response,find}=require('./catalog_test_dom.cjs');
const repo=path.resolve(process.env.BOBBI_FRONTEND_REPO||path.join(__dirname,'../..'));

async function waitUntil(predicate) {
  const deadline=Date.now()+5000;
  while(!predicate()) {
    assert.ok(Date.now()<deadline,'Actual browser/phone exchange did not complete');
    await new Promise(done=>setTimeout(done,5));
  }
}

async function backend(scope) {
  const defaultPy=process.platform==='win32'?'python':'python3';
  const child=spawn(process.env.BOBBI_TEST_PYTHON||defaultPy,['-u',path.join(__dirname,'phone_management_bridge.py'),
    repo,scope],{stdio:['pipe','pipe','pipe']});
  const pending=new Map();let sequence=0,errors='',readyResolve,readyReject;
  const ready=new Promise((resolve,reject)=>{readyResolve=resolve;readyReject=reject;});
  const exit=new Promise(resolve=>child.once('exit',resolve));
  child.stderr.on('data',data=>errors+=String(data));
  child.on('error',error=>{readyReject(error);for(const waiter of pending.values())waiter.reject(error);});
  child.on('exit',code=>{
    const error=new Error('Phone bridge ended ('+code+'): '+errors);
    readyReject(error);for(const waiter of pending.values())waiter.reject(error);
  });
  readline.createInterface({input:child.stdout}).on('line',line=>{
    const message=JSON.parse(line);
    if(message.ready){readyResolve(message);return;}
    const waiter=pending.get(message.id);
    if(waiter){pending.delete(message.id);waiter.resolve(message.result);}
  });
  const initial=await ready;
  const request=(op,body={})=>new Promise((resolve,reject)=>{
    const id=++sequence;pending.set(id,{resolve,reject});child.stdin.write(JSON.stringify({id,op,...body})+'\n');
  });
  let cookie='';
  return {request,code:initial.pairing_code,
    async fetch(url,body,options) {
      const result=await request('handle',{path:url,body,headers:{...options.headers,Cookie:cookie}});
      if(result.cookie)cookie=result.cookie.split(';')[0];
      return response(result.value,result.status);
    },
    async close(){await request('close');child.stdin.end();assert.equal(await exit,0,errors);}
  };
}

async function transfer(scope) {
  const server=await backend(scope);
  const data=scope==='source_import'
    ? JSON.stringify({sites:[{key:'test',name:'Test',type:3,api:'csp_Custom'}],padding:' '.repeat(9120)})
    : '1\n00:00:01,000 --> 00:00:04,000\n测试字幕\n\n';
  const filename=scope==='source_import'?'sites.json':'内测字幕.srt';
  const payload=new TextEncoder().encode(data);
  const ui=await boot({hash:'#'+server.code,transport:server.fetch});
  await waitUntil(()=>ui.element('rows').children.length>0);
  const card=ui.element('rows').children[0];
  const input=card.children.find(c=>c.tag==='label').children[0];
  input.files=[{name:filename,size:payload.length,arrayBuffer:async()=>payload.buffer}];
  const send=find(card,scope==='source_import'?'发送到电视':'上传并应用字幕');
  return {ui,server,send};
}

for (const scope of ['subtitle_upload','source_import']) {
  test('real paired '+scope+' transfer preserves UTF-8 and creates no account registry', async()=>{
    const {ui,server,send}=await transfer(scope);
    try {
      await send.fire();
      assert.equal(calls(ui,scope+'_chunk').length,scope==='source_import'?3:1);
      assert.equal(calls(ui,scope+'_commit').length,1);
      assert.deepEqual(await server.request('state'),{
        source:scope==='source_import',subtitle:scope==='subtitle_upload',partial:false,registries:0
      });
      assert.doesNotMatch(ui.text('rows')+ui.text('status'),/private-key|csp_Custom/);
      if(scope==='source_import'){
        await find(ui.element('rows'),'撤回上传').fire();
        assert.equal((await server.request('state')).source,false);
      }
      await ui.click('revoke');
      assert.ok(ui.element('workspace').classList.contains('hidden'));
    } finally { await server.close(); }
  });

  test('revoke '+scope+' through a real profile change before upload',async()=>{
    const {ui,server,send}=await transfer(scope);
    try {
      await server.request('switch');
      await send.fire();
      assert.equal(calls(ui,scope+'_chunk').length,0);
      assert.ok(ui.element('workspace').classList.contains('hidden'));
      assert.equal((await server.request('state')).partial,false);
    } finally {await server.close();}
  });
}
