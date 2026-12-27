'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {boot,calls,response}=require('./catalog_test_dom.cjs');

test('a server history record cannot enter the file transfer UI',async()=>{
  const rows=[{id:'a'.repeat(64),name:'hidden.mkv',position:42,duration:100,start_only:true}];
  const ui=await boot({handlers:{
    '/manage/api/pair':()=>response({csrf:'test', scopes:['subtitle_upload'], items:rows}),
    subtitle_upload_status:()=>response({state:'idle', items:rows})
  }});
  await ui.click('refresh');
  assert.equal(ui.has('historyTab'),false);
  assert.doesNotMatch(ui.text('rows'),/hidden.mkv|0:42/);
  for(const name of ['catalog_history','pan_prepare_history_play','playback_command']){
    assert.equal(calls(ui,name).length,0);
  }
});
