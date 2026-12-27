'use strict';
// Execute the shipped browser script, not a copied lifecycle implementation.
// A minimal DOM and deterministic transport/clock exercise its real event handlers.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const flush=()=>new Promise(setImmediate);
class Element {
  constructor(tag) {
    this.tag=tag;this.children=[];this.listeners={};this.value='';this.textContent='';this.disabled=false;
    const classes=new Set();
    this.classList={add:name=>classes.add(name),remove:name=>classes.delete(name),contains:name=>classes.has(name),
      toggle(name,force){const selected=force===undefined?!classes.has(name):!!force;selected?classes.add(name):classes.delete(name);}};
  }
  append(...children){this.children.push(...children);}
  insertBefore(text,input){
    assert.equal(this.children[0],input);
    this.labelNode=text;
    Object.defineProperty(this,'textContent',{get:()=>text.nodeValue});
  }
  replaceChildren(...children){this.children=[...children];}
  addEventListener(type,handler){this.listeners[type]=handler;}
  setAttribute(name,value){this[name]=value;}
  async fire(type='click') {
    if(type==='click'&&this.disabled)return;
    assert.equal(typeof this.listeners[type],'function',this.tag+' has no '+type+' handler');
    return this.listeners[type]({target:this,preventDefault(){},stopPropagation(){}});
  }
}
function text(root){return [root.textContent,...root.children.map(text)].join('\n');}
function find(root,label){if(root.textContent===label)return root;for(const child of root.children){const result=find(child,label);if(result)return result;}return null;}
function response(value,status=200){return {ok:status>=200&&status<300,status,json:async()=>value};}
function deferred(){let resolve;const promise=new Promise(done=>resolve=done);return {promise,resolve};}
async function boot(overrides={}) {
  const filename=overrides.filename||path.resolve(__dirname,'../../addons/plugin.video.bobbi/resources/web/manage.js');
  const source=fs.readFileSync(filename,'utf8');
  const ids=new Map(),requests=[],timers=new Map();let timerId=0,now=100000;
  const element=id=>{if(!ids.has(id))ids.set(id,new Element(id));return ids.get(id);};
  element('workspace').classList.add('hidden');
  const api={element,requests,handlers:{},now:()=>now,
    async tick(ms){now+=ms;const pending=[...timers.entries()].filter(([key,timer])=>timer.due<=now);pending.forEach(([key,timer])=>{timers.delete(key);timer.fn();});await flush();},
    async expire(){await api.tick(15001);},
    advance(ms){now+=ms;},text:id=>text(element(id)),
    click:id=>element(id).fire(), has:id=>ids.has(id)};
  Object.assign(api,overrides);
  const document={documentElement:{},createTextNode:value=>({nodeValue:value}),getElementById:element,createElement:tag=>new Element(tag),hidden:false,listeners:{},addEventListener(name,handler){this.listeners[name]=handler;}};
  api.visibility=hidden=>{document.hidden=hidden;document.listeners.visibilitychange();};
  const context={document,btoa,crypto:webcrypto,AbortController,TextEncoder,
    setTimeout(fn,ms){const key=++timerId;timers.set(key,{fn,due:now+ms});return key;},clearTimeout:key=>timers.delete(key),
    Date:{now:()=>now},location:{hash:api.hash===undefined?'#pair-example':api.hash,pathname:'/manage'},history:{replaceState(){}},confirm:()=>true,
    fetch:async(url,options)=>{
      const body=JSON.parse(options.body), action=body.action||url;
      requests.push({url,body,options});
      if(api.transport)return api.transport(url,body,options);
      if(api.handlers[action])return api.handlers[action](body,options);
      if(url==='/manage/api/revoke')return response({revoked:true});
      return response({error:'ACTION_FORBIDDEN'},403);
    }};
  vm.runInNewContext(source,context,{filename});await flush();return api;
}
function calls(api,action){return api.requests.filter(request=>request.body.action===action);}

module.exports={boot,calls,deferred,find,flush,response,text};
