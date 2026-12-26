const test = require('node:test');
const assert = require('node:assert/strict');
const {boot, calls, response, find} = require('./catalog_test_dom.cjs');

test('an expired Stremio grant cannot revive the old browser controls', async () => {
  const ui = await boot({hash:'', handlers:{
    '/manage/api/session':()=>response({csrf:'old', scopes:['stremio_addons']}),
  }});
  assert.match(ui.text('status'), /重新授权/);
  assert.ok(ui.element('workspace').classList.contains('hidden'));
  assert.equal(calls(ui,'catalog_query').length,0);
  assert.equal(ui.requests.some(r=>r.body.action?.startsWith('stremio_')), false);
  assert.doesNotMatch(ui.text('rows'), /Stremio|Manifest/);
});

test('the file-only grant rejects old address files and posts no source text', async () => {
  const ui = await boot({handlers:{
    '/manage/api/pair':()=>response({csrf:'upload', scopes:['source_import']}),
    source_import_status:()=>response({state:'idle'}),
  }});
  for(const id of ['libraryTabs','pageNavigation','filters','batch'])assert.ok(ui.element(id).classList.contains('hidden'));
  const card=ui.element('rows').children[0];
  const labels=card.children.filter(c=>c.tag==='label');
  assert.equal(labels.length,1);
  const input=labels[0].children[0];
  assert.equal(input.type,'file');
  const send=find(card,'发送到电视');
  await send.fire();
  assert.match(ui.text('status'), /粘贴地址/);
  input.files=[{name:'tvbox.url',size:100,arrayBuffer:()=>assert.fail('old link payload was read')}];
  await send.fire();
  assert.equal(calls(ui,'source_import_begin').length,0);
  assert.equal(calls(ui,'source_import_chunk').length,0);
});
