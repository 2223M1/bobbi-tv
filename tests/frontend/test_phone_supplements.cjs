const {test}=require('node:test');
const assert=require('node:assert/strict');
const {boot,calls,flush,response}=require('./catalog_test_dom.cjs');

for(const scope of ['source_import','subtitle_upload']){
  test(scope+' cannot restore a review or switch grants during a locale refresh',async()=>{
    const old={csrf:'expired',scopes:['catalog_read'],supplement:{title:'private-label'}};
    const ui=await boot({handlers:{
      '/manage/api/pair':()=>response({csrf:'current',scopes:[scope],locale:'zh-CN'}),
      '/manage/api/session':()=>response(old),
      [scope+'_status']:()=>response({state:'idle',supplement:old.supplement})
    }});
    assert.doesNotMatch(ui.text('rows'),/private-label/);
    ui.visibility(false);
    await flush();
    assert.ok(ui.element('workspace').classList.contains('hidden'));
    assert.equal(ui.text('rows'),'');
    assert.equal(ui.has('editorRows'),false);
    for(const name of ['catalog_query','catalog_item','catalog_preview','catalog_apply']){
      assert.equal(calls(ui,name).length,0);
    }
  });
}
