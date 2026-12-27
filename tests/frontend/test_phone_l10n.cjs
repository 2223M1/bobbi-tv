'use strict';
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const { boot, calls, find, flush, response, text } = require('./catalog_test_dom.cjs');

const ROOT = path.resolve(__dirname, '../..');

function loadPoSessionPayload(kodiLocale) {
  const py = process.env.BOBBI_TEST_PYTHON || 'python';
  const script = [
    'import json, sys',
    `sys.path.insert(0, ${JSON.stringify(path.join(ROOT, 'addons/plugin.video.bobbi'))})`,
    `sys.path.insert(0, ${JSON.stringify(path.join(ROOT, 'addons/script.module.bobbi.platform/lib'))})`,
    'import types',
    'xbmc = types.ModuleType("xbmc")',
    `xbmc.getInfoLabel = lambda key: ${JSON.stringify(kodiLocale)} if key == "System.Language" else ""`,
    'sys.modules["xbmc"] = xbmc',
    'from lib.services.phone_l10n import session_locale_payload',
    'print(json.dumps(session_locale_payload()))',
  ].join('; ');
  const out = execFileSync(py, ['-c', script], { encoding: 'utf8' });
  return JSON.parse(out.trim());
}

test('manage.html and manage.js never use unsafe HTML string sinks', () => {
  const html = fs.readFileSync(path.join(ROOT, 'addons/plugin.video.bobbi/resources/web/manage.html'), 'utf8');
  const js = fs.readFileSync(path.join(ROOT, 'addons/plugin.video.bobbi/resources/web/manage.js'), 'utf8');
  const sinkWord = 'inner' + 'HTML';
  const outerWord = 'outer' + 'HTML';
  assert.equal(html.includes(sinkWord), false);
  assert.equal(js.includes(sinkWord), false);
  assert.equal(js.includes(outerWord), false);
  assert.equal(fs.existsSync(path.join(ROOT, 'addons/plugin.video.bobbi/resources/web/upload.html')), false);
});

for (const [scope, title, english] of [
    ['source_import', '发送到电视', 'Send to TV'],
    ['subtitle_upload', '上传并应用字幕', 'Upload & Apply Subtitle']]) {
  test('TV locale switches preserve the pending file and original grant for '+scope, async()=>{
    const zh=loadPoSessionPayload('resource.language.zh_cn');
    const en=loadPoSessionPayload('resource.language.en_gb');
    const grant={csrf:'original',scopes:[scope]};
    let current=zh;
    const state=scope+'_status';
    const ui=await boot({handlers:{
      '/manage/api/pair':()=>response({...grant,...current}),
      '/manage/api/session':()=>response({...grant,...current}),
      [state]:()=>response({state:'idle'})
    }});
    const root=ui.element('rows');
    assert.ok(find(root,title));
    const input=root.children[0].children.find(c=>c.tag==='label').children[0];
    const file={name:'unchanged'};
    input.files=[file];
    for(const locale of [en,zh]){
      current=locale;
      ui.visibility(true);
      ui.visibility(false);
      await flush();
      assert.ok(find(root,locale===zh ? title : english),text(root));
      assert.equal(input.files[0],file);
      assert.equal(calls(ui,state).length,1);
      assert.ok(ui.requests.slice(1).every(r=>r.options.headers['X-Bobbi-CSRF']==='original'));
    }
  });
}
