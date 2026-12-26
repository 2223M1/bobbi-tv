const test = require('node:test');
const assert = require('node:assert/strict');
const {boot, calls, response} = require('./catalog_test_dom.cjs');

test('a refreshed old session cannot replay or offer browser playback controls', async () => {
  const stale = {
    csrf: 'test-csrf', scopes: ['catalog_read', 'playback_read', 'playback_control'],
    playback_operations: [{status: 'unknown', command: {action:'user_stop', command_id:'b'.repeat(32)}}]
  };
  for (const hash of ['#example', '']) {
    const ui = await boot({hash, handlers:{
      '/manage/api/pair':()=>response(stale), '/manage/api/session':()=>response(stale),
    }});
    await ui.click('refresh');
    assert.ok(calls(ui, 'catalog_query').length);
    assert.equal(ui.requests.some(r=>r.body.action?.startsWith('playback_')), false);
    assert.doesNotMatch(ui.text('rows'), /user_stop|b{32}|正在播放/);
  }
});
