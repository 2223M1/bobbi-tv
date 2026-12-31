'use strict';
const assert=require('node:assert/strict');
const {test}=require('node:test');
const {boot,calls,deferred,find,flush,response}=require('./catalog_test_dom.cjs');
const target='a'.repeat(32);
async function scene(extra={}){
  const ui=await boot({handlers:{
    '/manage/api/pair':()=>response({csrf:'test',scopes:['subtitle_upload'],catalog_kind:'subtitle_upload'}),
    subtitle_upload_status:()=>response({state:'idle',target_id:target,title:'Film'}),
    subtitle_upload_begin:body=>response({state:'receiving',target_id:target,upload_id:body.params.upload_id,offset:0}),
    subtitle_upload_chunk:body=>response({state:'receiving',target_id:target,upload_id:body.params.upload_id,offset:body.params.offset+4096}),
    subtitle_upload_cancel:()=>response({state:'idle',target_id:target,cancelled:true}),
    subtitle_upload_commit:()=>response({state:'committed',committed:true,target_id:target,file_name:'demo.srt'}),
    ...extra,
  }});
  const rows=ui.element('rows');
  const file=find(rows,'选择本地字幕文件').children[0];
  const upload=find(rows,'上传并应用字幕');
  const cancel=find(rows,'取消上传');
  const bytes=new Uint8Array(8193);
  file.files=[{name:'demo.srt',size:bytes.length,arrayBuffer:async()=>bytes.buffer}];
  return {ui,file,upload,cancel};
}

test('Cancel while first chunk is in flight stops the remaining chunks and withdraws exactly the original upload',async()=>{
  const chunk=deferred();
  const {ui,upload,cancel}=await scene({subtitle_upload_chunk:()=>chunk.promise});
  const sending=upload.fire();await flush();
  assert.equal(calls(ui,'subtitle_upload_chunk').length,1);
  await cancel.fire();await cancel.fire();
  assert.equal(calls(ui,'subtitle_upload_cancel').length,0);
  chunk.resolve(response({state:'receiving'}));await sending;
  const started=calls(ui,'subtitle_upload_begin')[0].body.params.upload_id;
  assert.equal(calls(ui,'subtitle_upload_chunk').length,1);
  assert.equal(calls(ui,'subtitle_upload_commit').length,0);
  assert.deepEqual(calls(ui,'subtitle_upload_cancel').map(row=>row.body.params),[{upload_id:started}]);
  assert.match(ui.text('status'),/已取消字幕上传/);
});

test('Cancel during local file read sends no begin, chunks, commit, or cancel to TV',async()=>{
  const reading=deferred();
  const {ui,file,upload,cancel}=await scene();
  file.files=[{name:'demo.srt',size:4,arrayBuffer:()=>reading.promise}];
  const sending=upload.fire();await flush();await cancel.fire();
  reading.resolve(new Uint8Array(4).buffer);await sending;
  for(const action of ['begin','chunk','commit','cancel'])assert.equal(calls(ui,'subtitle_upload_'+action).length,0);
  assert.match(ui.text('status'),/已取消/);
});

test('Once the commit request is in flight the cancel button cannot report a false withdrawal',async()=>{
  const pending=deferred(),{ui,upload,cancel}=await scene({subtitle_upload_commit:()=>pending.promise});
  const sending=upload.fire();await flush();assert.equal(calls(ui,'subtitle_upload_commit').length,1);
  assert.equal(cancel.disabled,true);
  assert.match(ui.text('rows'),/正在加载字幕/);
  await cancel.fire();assert.equal(calls(ui,'subtitle_upload_cancel').length,0);
  pending.resolve(response({state:'committed',committed:true,target_id:target,file_name:'demo.srt'}));await sending;
  assert.match(ui.text('status'),/字幕已上传/);
  assert.ok(upload.disabled && cancel.disabled);
});

test('A second tab cannot replace the subtitle waiting on the TV, even after reopening',async()=>{
  for(const fresh of [true,false]){
    const {ui,upload,cancel,file}=await scene(fresh
      ?{subtitle_upload_status:()=>response({state:'committed',target_id:target,file_name:'first.srt'})}
      :{subtitle_upload_begin:()=>response({error:'SUBTITLE_PENDING'},409)});
    await upload.fire();await cancel.fire();await upload.fire();
    assert.match(ui.text('status'),/电视正在接收字幕/);
    assert.ok(upload.disabled && cancel.disabled && file.disabled);
    assert.equal(calls(ui,'subtitle_upload_begin').length,fresh?0:1);
    for(const op of ['chunk','commit','cancel'])assert.equal(calls(ui,'subtitle_upload_'+op).length,0);
  }
});

test('A receipt for another target never confirms this upload or promises playback',async()=>{
  const {ui,upload}=await scene({subtitle_upload_commit:()=>response({
    state:'committed',committed:true,target_id:'b'.repeat(32),file_name:'other.srt'})});
  await upload.fire();
  assert.match(ui.text('status'),/已停止上传，请刷新查看结果/);
  assert.doesNotMatch(ui.text('rows'),/other.srt|正在自动/);
});

test('A missing reply to begin never sends cancel for an unconfirmed ID or commits',async()=>{
  const begin=deferred(),{ui,upload,cancel}=await scene({subtitle_upload_begin:()=>begin.promise});
  const sending=upload.fire();await flush();await cancel.fire();await ui.expire();await sending;
  for(const action of ['chunk','commit','cancel'])assert.equal(calls(ui,'subtitle_upload_'+action).length,0);
  assert.match(ui.text('status'),/刷新/);
});
