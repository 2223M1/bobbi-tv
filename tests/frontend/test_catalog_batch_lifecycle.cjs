const {test}=require('node:test');
const assert=require('node:assert/strict');
const {boot,calls,deferred,flush,response,find}=require('./catalog_test_dom.cjs');

for(const scopes of [[],['catalog_read'],['catalog_review','catalog_tasks'],
                      ['catalog_read','source_import'],['source_import','subtitle_upload']]) {
  test('reject stale or mixed permissions '+JSON.stringify(scopes),async()=>{
    for(const hash of ['', '#example']){
      const grant=()=>response({scopes,csrf:'retired'});
      const ui=await boot({hash, handlers:{'/manage/api/pair':grant,'/manage/api/session':grant}});
      assert.equal(ui.requests.length,1);
      assert.ok(ui.element('workspace').classList.contains('hidden'));
      assert.equal(ui.text('rows'),'');
    }
  });
}

async function begin() {
  const pending=deferred();
  const ui=await boot({handlers:{
    '/manage/api/pair':()=>response({csrf:'test',scopes:['source_import']}),
    source_import_status:()=>response({state:'idle'}),
    source_import_begin:({params})=>response({upload_id:params.upload_id,offset:0}),
    source_import_chunk:()=>pending.promise,
  }});
  const card=ui.element('rows').children[0];
  const input=card.children.find(c=>c.tag==='label').children[0];
  input.files=[{name:'shared.json',size:6000,arrayBuffer:async()=>new Uint8Array(6000).buffer}];
  const send=find(card,'发送到电视');
  const run=send.fire();
  await flush();
  assert.equal(calls(ui,'source_import_chunk').length,1);
  return {ui,pending,send,run};
}

for (const stop of ['timeout','revoke','expired']) {
  test('a late chunk after '+stop+' cannot continue, replay or commit',async()=>{
    const {ui,pending,send,run}=await begin();
    await send.fire();
    await ui.click('refresh');
    assert.equal(calls(ui,'source_import_begin').length,1);
    if(stop==='timeout')await ui.expire();
    if(stop==='revoke')await ui.click('revoke');
    pending.resolve(stop==='expired'?response({error:'SESSION_EXPIRED'},401):response({offset:4096}));
    await run;
    assert.equal(calls(ui,'source_import_chunk').length,1);
    assert.equal(calls(ui,'source_import_commit').length,0);
    assert.equal(ui.element('workspace').classList.contains('hidden'),stop!=='timeout');
  });
}
