/* No bearer in storage, no arbitrary runtime RPC and no markup injection from filenames. */
(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  let activeLocale = 'zh-CN', uiStrings = {};
  const liveUpdaters = [];
  function fmt(template, ...args) {
    if (!args.length) return String(template);
    let idx = 0;
    return String(template).replace(/%[sd]/g, () => String(args[idx++] ?? ''));
  }
  function t(code, fallbackZh, ...args) {
    const raw = (uiStrings && Object.prototype.hasOwnProperty.call(uiStrings, String(code))) ? uiStrings[String(code)] : fallbackZh;
    return fmt(raw, ...args);
  }
  function isEn() { return activeLocale === 'en-GB'; }
  function bi(zhText, enText, ...args) { return fmt(isEn() ? enText : zhText, ...args); }
  function bindText(el, getter) {
    const fn = () => { el.textContent = getter(); };
    fn(); liveUpdaters.push(fn); return el;
  }
  let clearImportAddresses = null;
  function clearLiveUpdaters() {
    liveUpdaters.length = 0;
    clearImportAddresses?.();
    clearImportAddresses = null;
  }
  if(typeof window!=='undefined')window.addEventListener('pagehide',()=>clearImportAddresses?.());
  const REQUEST_MS = 15000, MAX_BODY = 8192;
  const requests = new Set();
  let csrf = '', scope = '', busy = null, pollTimer = null;
  let authClosed = false, authGeneration = 0, viewGeneration = 0;
  let statusSpec = () => t(91302, '正在连接电视…'), statusIsError = false;
  function node(tag, text, className) {
    const value = document.createElement(tag);
    if (text !== undefined) value.textContent = String(text);
    if (className) value.className = className;
    return value;
  }
  function status(textOrFn, error=false) {
    statusSpec = typeof textOrFn === 'function' ? textOrFn : () => String(textOrFn);
    statusIsError = error;
    byId('status').textContent = statusSpec();
    byId('status').classList.toggle('error', error);
  }
  function renderStaticChrome() {
    document.documentElement.lang = activeLocale;
    byId('refresh').textContent = t(91311, '刷新');
    byId('revoke').textContent = t(91312, '结束授权');
    byId('pageFooter').textContent=bi('关闭电视上的二维码会结束手机授权。','Closing the QR window on TV ends phone access.');
    if(scope === 'subtitle_upload') {
      document.title=byId('pageTitle').textContent=bi('波比 TV · 上传字幕','Bobbi TV · Upload subtitles');
      byId('pageIntro').textContent=bi('字幕仅用于电视上所选的片源。','The subtitle is for the selected source on TV only.');
    } else if(scope === 'source_import') {
      document.title=byId('pageTitle').textContent=bi('波比 TV · 添加来源','Bobbi TV · Add source');
      byId('pageIntro').textContent=bi('在电视上核对文件。粘贴地址请用 Kodi 遥控器键盘。','Review the file on TV. Paste links with the Kodi remote keyboard.');
    }
  }
  function applyLocale(session) {
    activeLocale = session.locale === 'en-GB' ? 'en-GB' : 'zh-CN';
    uiStrings = session.ui_strings || {};
    renderStaticChrome();
    liveUpdaters.forEach(fn => fn());
    status(statusSpec, statusIsError);
  }
  async function syncLocale() {
    if (authClosed || !csrf) return false;
    const generation = authGeneration;
    try {
      const session = await post('/manage/api/session', {});
      if (authClosed || generation !== authGeneration) return false;
      if (session.csrf !== csrf || session.scopes?.length !== 1 || session.scopes[0] !== scope) {
        closeAuthorization();
        status(()=>t(91378,'授权已失效或账号已变化，请在电视重新开启并扫码。'), true);
        return false;
      }
      applyLocale(session);
    } catch (error) {
      return false;
    }
  }
  function id() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,'0')).join('');
  }
  function failure(code, message) {const error=new Error(message);error.code=code;return error;}
  function utf8Size(text) {return encodeURIComponent(text).replace(/%[0-9A-F]{2}|[^%]/g,'x').length;}
  function sha256Hex(bytes) {
    const K=[0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
      0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
      0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
      0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
      0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
      0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
      0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
      0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
    let h0=0x6a09e667,h1=0xbb67ae85,h2=0x3c6ef372,h3=0xa54ff53a,h4=0x510e527f,h5=0x9b05688c,h6=0x1f83d9ab,h7=0x5be0cd19;
    const len=bytes.length, bitHi=Math.floor((len*8)/0x100000000), bitLo=(len*8)>>>0;
    const padLen=((len+9+63)&~63), buf=new Uint8Array(padLen), dv=new DataView(buf.buffer);
    buf.set(bytes);buf[len]=0x80;dv.setUint32(padLen-8,bitHi,false);dv.setUint32(padLen-4,bitLo,false);
    const w=new Uint32Array(64), rotr=(x,n)=>(x>>>n)|(x<<(32-n));
    for(let i=0;i<padLen;i+=64) {
      for(let j=0;j<16;j++)w[j]=dv.getUint32(i+j*4,false);
      for(let j=16;j<64;j++) {
        const s0=rotr(w[j-15],7)^rotr(w[j-15],18)^(w[j-15]>>>3);
        const s1=rotr(w[j-2],17)^rotr(w[j-2],19)^(w[j-2]>>>10);
        w[j]=(w[j-16]+s0+w[j-7]+s1)>>>0;
      }
      let a=h0,b=h1,c=h2,d=h3,e=h4,f=h5,g=h6,h=h7;
      for(let j=0;j<64;j++) {
        const S1=rotr(e,6)^rotr(e,11)^rotr(e,25), ch=(e&f)^((~e)&g), t1=(h+S1+ch+K[j]+w[j])>>>0;
        const S0=rotr(a,2)^rotr(a,13)^rotr(a,22), maj=(a&b)^(a&c)^(b&c), t2=(S0+maj)>>>0;
        h=g;g=f;f=e;e=(d+t1)>>>0;d=c;c=b;b=a;a=(t1+t2)>>>0;
      }
      h0=(h0+a)>>>0;h1=(h1+b)>>>0;h2=(h2+c)>>>0;h3=(h3+d)>>>0;h4=(h4+e)>>>0;h5=(h5+f)>>>0;h6=(h6+g)>>>0;h7=(h7+h)>>>0;
    }
    return [h0,h1,h2,h3,h4,h5,h6,h7].map(v=>v.toString(16).padStart(8,'0')).join('');
  }
  function bytesToBase64(slice) {
    // The server limits each fragment to 4096 bytes.
    return btoa(String.fromCharCode(...slice));
  }

  function controls() {
    byId('refresh').disabled = Boolean(busy) || authClosed;
    byId('revoke').disabled = authClosed;
  }
  function closeAuthorization() {
    authGeneration++;
    authClosed = true;
    csrf = '';
    busy = null;
    clearLiveUpdaters();
    clearTimeout(pollTimer);
    requests.forEach(request => request.abort());
    byId('workspace').classList.add('hidden');
    byId('rows').replaceChildren();
    controls();
  }
  async function post(path, body, options={}) {
    const generation=authGeneration;
    if (authClosed && !options.control) throw failure('STALE',t(91375,'授权已结束。'));
    const encoded=JSON.stringify(body);
    if (utf8Size(encoded)>MAX_BODY) throw failure('REQUEST_TOO_LARGE',t(91376,'完整请求超过 8192 字节，请减少条目。'));
    const controller=new AbortController();
    requests.add(controller);
    let timedOut=false, timer;
    const canceled=new Promise((resolve,reject)=>{
      controller.signal.addEventListener('abort',()=>reject(failure(timedOut?'TIMEOUT':'STALE',
        timedOut?t(91377,'请求超时，尚未取得结果。'):t(91375,'授权已结束。'))),{once:true});
      timer=setTimeout(()=>{timedOut=true;controller.abort();},REQUEST_MS);
    });
    try {
      const result=await Promise.race([canceled,(async()=>{
        const response=await fetch(path,{method:'POST',credentials:'same-origin',cache:'no-store',signal:controller.signal,
          headers:{'Content-Type':'application/json','X-Bobbi-CSRF':options.token===undefined?csrf:options.token},body:encoded});
        return {response,value:await response.json()};
      })()]);
      if (generation!==authGeneration) throw failure('STALE',t(91375,'授权已结束。'));
      const {response,value}=result;
      if (!response.ok) {
        if (response.status===401) {
          closeAuthorization();status(()=>t(91378,'授权已失效或账号已变化，请在电视重新开启并扫码。'),true);
          throw failure('STALE',bi('授权已失效或账号已变化。','Session expired or account changed.'));
        }
        if (body.action?.startsWith('source_import_')) {
          if(value.error==='INVALID_IMPORT_ADDRESS')throw failure(value.error,bi('请检查服务地址。使用 HTTPS 或局域网 IP，AList 地址不带查询参数。','Check the service URLs. Use HTTPS or a LAN IP and omit query parameters from the AList URL.'));
          if(value.error==='IMPORT_REVIEW_IN_PROGRESS')throw failure(value.error,bi('电视正在核对。请先完成核对或撤回上传。','Finish reviewing on TV or withdraw the upload first.'));
          if(value.error==='IMPORT_ALREADY_REVIEWED')throw failure(value.error,bi('电视已完成核对，请查看保存结果。','Review is complete. Check the TV result.'));
          throw failure(value.error,bi('上传状态已改变，请刷新并重试。','The upload status changed. Refresh and try again.'));
        }
        throw failure(value.error||String(response.status),t(91381,'操作未确认，请刷新状态后重试（%s）。',value.error||response.status));
      }
      return value;
    } catch(error) {
      if (generation!==authGeneration) throw failure('STALE',t(91375,'授权已结束。'));
      throw error;
    } finally {clearTimeout(timer);requests.delete(controller);}
  }
  const rpc = (action,params={}) => post('/manage/api',{action,params});
  function button(textOrFn, action) {
    const result = typeof textOrFn === 'function' ? bindText(node('button'), textOrFn) : node('button', textOrFn);
    result.addEventListener('click',() => guarded(action));
    return result;
  }
  async function guarded(action) {
    if (busy || authClosed) return;
    const lease={generation:authGeneration};busy=lease;controls();
    try { await action(); }
    catch(error) { if (lease.generation===authGeneration && error.code!=='STALE') status(error.message || t(91382,'连接中断，结果未确认。请重新读取状态。'),true); }
    finally { if(busy===lease)busy=null;controls(); }
  }
  function bindLabel(label, input, title) {
    const text = document.createTextNode(title());
    label.insertBefore(text, input);
    liveUpdaters.push(() => { text.nodeValue = title(); });
  }
  function field(card, title) {
    const label = node('label'), input = node('input');
    input.type = 'password';
    input.maxLength = 2048;
    input.autocomplete = 'off';
    input.inputMode = 'url';
    input.spellcheck = false;
    input.autocapitalize = 'none';
    label.append(input);
    bindLabel(label, input, title);
    card.append(label);
    return input;
  }
  function canReviewImport(diag) {
    return Boolean(diag?.ok&&(diag.personal_catalog||diag.can_save||diag.pending_count||diag.alist_needs_server||diag.missing_base_count||diag.collection_count));
  }
  function renderImportDiagnosis(box, diag) {
    box.replaceChildren();
    if(!diag)return;
    const card=node('article',undefined,'card');
    if(diag.personal_catalog) {
      card.append(bindText(node('h3'),()=>bi('个人片库','Personal catalog')));
      card.append(bindText(node('p'),()=>diag.ok
        ?bi('已读取 %d 个条目。在电视选择“核对上传”。保留配对窗口，可在此查看保存结果。','Read %d entries. Choose Review upload on TV. Keep pairing open to see the result here.',diag.titles)
        :bi('无法导入此片库。请核对表头、直链和格式后重试。','Could not import this catalog. Check column headings, media links and file format.')));
      box.append(card);return;
    }
    const c=diag.counts||{}, p=diag.protocols||{};
    if(!diag.ok) {
      card.append(bindText(node('h3'),()=>bi('无法导入此配置','Cannot import this configuration')));
      card.append(bindText(node('p'),()=>{
        if(diag.error_code==='T4_URL')return bi('请检查原配置网址。远程地址需使用 HTTPS，家中设备可用局域网 IP。','Check the original URL. Use HTTPS for remote sites or a local IP on your network.');
        if(diag.error_code==='T4_DUPLICATE')return bi('配置中有重复的站点标识。请修正后重新发送。','The file has duplicate site IDs. Correct them and send it again.');
        return bi('请选择包含站点列表的 TVBox JSON 文件。','Choose a TVBox JSON file containing a list of sites.');
      }));
      box.append(card);return;
    }
    if(diag.collection_count)card.append(bindText(node('h3'),()=>bi('在电视选择一个订阅 · 共 %d 个','Choose a subscription on TV · %d available',diag.collection_count)));
    else card.append(bindText(node('h3'),()=>diag.ready_count
      ?bi('%d 个站点可直接导入','%d sites ready to import',diag.ready_count)
      :bi('没有可直接导入的站点','No sites ready to import')));
    if(diag.ready_count)card.append(bindText(node('p'),()=>[
      ['T4',p.t4],['AList',p.alist],[bi('采集站','CMS'),p.cms],['App',p.app],['XBPQ',p.xbpq],['T3',p.spider]
    ].filter(([,count])=>count).map(([name,count])=>name+' × '+count).join(' · ')));
    if(diag.missing_base_count)card.append(bindText(node('p'),()=>bi(
      '%d 个站点使用相对地址。可在上方填入原配置的完整网址后重新发送，也可在电视补充。',
      '%d sites use relative paths. Enter the original config URL above and resend, or enter it on TV.',diag.missing_base_count)));
    if(diag.alist_needs_server)card.append(bindText(node('p'),()=>bi(
      '%d 个目录需要 AList / OpenList 地址。可在电视上确认或填写。','%d folders need an AList / OpenList URL. Confirm or enter it on TV.',diag.alist_needs_server)));
    if(diag.pending_count)card.append(bindText(node('p'),()=>bi(
      '%d 个站点尚需扩展。请连接已配置这些站点的 T3 服务，或跳过这些站点。订阅网址不能代替服务地址。',
      '%d sites need an extension. Connect a matching T3 service or skip these sites. A subscription URL cannot serve as a T3 service.',diag.pending_count)));
    if(diag.alist_needs_server||diag.pending_count)card.append(bindText(node('p',undefined,'muted'),()=>bi(
      '如需补充地址，可展开上方“高级选项”后重新发送。','To supply URLs from your phone, open Advanced above and send again.')));
    if(c.lives)card.append(bindText(node('p',undefined,'muted'),()=>bi('本次不导入 %d 个直播入口。','This import skips %d live entries.',c.lives)));
    if(canReviewImport(diag))card.append(bindText(node('p'),()=>bi('在电视选择“核对上传”。保存前可在这里撤回。','Choose Review upload on TV. You can withdraw here before saving.')));
    else card.append(bindText(node('p'),()=>bi('请检查站点地址或选择其他配置。','Check the site addresses or choose another configuration.')));
    box.append(card);
  }
  async function loadSourceImport() {
    const page=viewGeneration, cur=await rpc('source_import_status',{});
    if(page!==viewGeneration)return;
    const uploadCard=node('section',undefined,'card');
    uploadCard.append(bindText(node('h2'),()=>bi('上传片库或订阅文件','Upload a library or subscription file')));
    const fileLabel=node('label'), fileInput=node('input');
    fileInput.type='file';fileInput.accept='.json,.xlsx,.txt,.png,application/json,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
    fileLabel.append(fileInput);bindLabel(fileLabel,fileInput,()=>bi('选择文件 · 最大 2 MB','Choose a file · Up to 2 MB'));uploadCard.append(fileLabel);
    const removeFile=button(()=>bi('移除文件','Remove file'),async()=>{fileInput.value='';removeFile.hidden=true;});
    removeFile.hidden=true;
    fileInput.addEventListener('change',()=>{removeFile.hidden=!fileInput.files?.length;});
    uploadCard.append(removeFile);
    const services=node('details');
    services.append(bindText(node('summary'),()=>bi('高级选项','Advanced')),
      bindText(node('p',undefined,'muted'),()=>bi('订阅文件使用相对路径时，在这里补全原网址。Excel 首行填“片名、直链”，可加“编号、年份”。','For relative paths in a subscription file, supply its original URL here. Excel columns are title and url, optionally id and year.')));
    const original=field(services,()=>bi('文件的原订阅网址','Original subscription URL for a file'));
    const alistInput=field(services,()=>bi('AList / OpenList 替换地址','AList / OpenList replacement URL'));
    const bridgeInput=field(services,()=>bi('T3 服务地址（支持 /api/sites，请勿填订阅网址）','T3 service URL (supports /api/sites, not a subscription URL)'));
    uploadCard.append(services);
    const clearFields=()=>{original.value='';alistInput.value='';bridgeInput.value='';};
    clearImportAddresses=clearFields;
    const progressText=node('small'), resultBox=node('div'), actions=node('div',undefined,'row');
    let activeUploadId=cur.upload_id||null;
    const finished={saved:()=>bi('已保存到电视。','Saved on TV.'),unchanged:()=>bi('电视已有相同片库，无需更改。','The TV already has this catalog.'),
      declined:()=>bi('电视未保存这次更改。','These changes were not saved on TV.'),failed:()=>bi('电视未能保存，请在电视查看原因。','Could not save. Check the TV for details.'),
      withdrawn:()=>bi('已撤回，电视未保存。','Withdrawn. Nothing was saved on TV.')};
    function paintReview(receipt) {
      if(page!==viewGeneration||!activeUploadId||receipt.upload_id!==activeUploadId)return false;
      if(Object.prototype.hasOwnProperty.call(finished,receipt.state)) {
        withdraw.disabled=true;receiptActions(false);resultBox.replaceChildren();progressText.textContent='';status(finished[receipt.state]);return true;
      }
      if(receipt.state==='reviewing')progressText.textContent=bi('电视正在核对，可在保存前撤回。','Being reviewed on TV. You can withdraw before saving.');
      return false;
    }
    async function readReview(){const receipt=await rpc('source_import_status',{});return paintReview(receipt);}
    function pollReview(uid,until) {
      clearTimeout(pollTimer);
      pollTimer=setTimeout(async()=>{
        if(authClosed||page!==viewGeneration||uid!==activeUploadId||Date.now()>until)return;
        try {
          if(!busy&&!document.hidden&&await readReview())return;
          if(!authClosed&&page===viewGeneration&&uid===activeUploadId)pollReview(uid,until);
        } catch(_) { /* The TV may have closed pairing. Manual refresh remains available. */ }
      },2000);
    }
    const withdraw=button(()=>t(91480,'撤回上传'),async()=>{
      if(!activeUploadId)return;
      clearFields();
      await rpc('source_import_cancel',{upload_id:activeUploadId});
      activeUploadId=null;withdraw.disabled=true;receiptActions(false);resultBox.replaceChildren();progressText.textContent='';
      status(finished.withdrawn);
    });
    withdraw.disabled=!activeUploadId;
    const send=button(()=>t(91479,'发送到电视'),async()=>{
      const chosen=fileInput.files&&fileInput.files[0];
      if(!chosen)throw new Error(bi('请选择文件。粘贴地址请在电视上选择“粘贴地址或分享码”。','Choose a file. To paste a link, choose Paste a link or code on TV.'));
      if(!/\.(json|xlsx|txt|png)$/i.test(chosen.name))throw new Error(bi('请选择 JSON、Excel、TXT 或 PNG 配置文件。','Choose a JSON, Excel, TXT or PNG file.'));
      if(chosen.size<1||chosen.size>2097152)throw new Error(bi('文件大小须在 1 B 到 2 MB 之间。','File size must be between 1 B and 2 MB.'));
      const rawBuf=new Uint8Array(await chosen.arrayBuffer());
      const digest=sha256Hex(rawBuf);
      progressText.textContent=bi('正在准备发送…','Preparing to send…');
      const began=await rpc('source_import_begin',{
        upload_id:id(),
        file_name:chosen.name.slice(-128),
        total_bytes:rawBuf.length,
        sha256:digest,
        base_url:original.value.trim(),
        ...(alistInput.value.trim()?{alist_url:alistInput.value.trim()}:{}),
        ...(bridgeInput.value.trim()?{bridge_url:bridgeInput.value.trim()}:{})
      });
      const uploadId=began.upload_id;activeUploadId=uploadId;
      withdraw.disabled=false;receiptActions(true);resultBox.replaceChildren();
      if(!Number.isSafeInteger(began.offset)||began.offset<0||began.offset>rawBuf.length)throw new Error(bi('电视返回了无效的上传位置。','Invalid upload position returned by TV.'));
      const CHUNK=4096;
      for(let pos=began.offset;pos<rawBuf.length;pos+=CHUNK) {
        if(authClosed||page!==viewGeneration)return;
        const slice=rawBuf.subarray(pos,Math.min(pos+CHUNK,rawBuf.length));
        await rpc('source_import_chunk',{upload_id:uploadId,offset:pos,data_b64:bytesToBase64(slice)});
        progressText.textContent=bi('正在发送 %d%','Sending %d%',Math.floor(100*Math.min(pos+CHUNK,rawBuf.length)/rawBuf.length));
      }
      const committed=await rpc('source_import_commit',{upload_id:uploadId});
      clearFields();
      progressText.textContent=bi('文件已送达。','File delivered.');
      renderImportDiagnosis(resultBox,committed.diagnosis);
      status(()=>canReviewImport(committed.diagnosis)?bi('已送达，等待电视核对。','Delivered. Review on TV.'):bi('电视片库未更改。','TV library unchanged.'));
      if(canReviewImport(committed.diagnosis))pollReview(uploadId,Date.now()+180000);
    });
    send.classList.add('primary');
    const checkResult=button(()=>bi('查看电视结果','Check TV result'),async()=>{
      const receipt=await rpc('source_import_status',{});
      if(!paintReview(receipt)&&receipt.state!=='reviewing')progressText.textContent=canReviewImport(receipt.diagnosis)
        ?bi('已送达，等待电视核对。','Delivered. Review on TV.'):bi('当前没有保存回执。','No save result yet.');
    });
    function receiptActions(visible) {
      checkResult.classList.toggle('hidden',!visible);
      withdraw.classList.toggle('hidden',!visible);
    }
    receiptActions(!!activeUploadId);
    actions.append(checkResult,withdraw);
    uploadCard.append(progressText,send,actions);
    if(cur.state==='committed'&&cur.diagnosis) {
      progressText.textContent=bi('文件已送达。','File delivered.');
      renderImportDiagnosis(resultBox,cur.diagnosis);
    }
    byId('rows').replaceChildren(uploadCard,resultBox);
    status('');
    if(!paintReview(cur)&&(cur.state==='reviewing'||canReviewImport(cur.diagnosis)))pollReview(activeUploadId,Date.now()+180000);
  }
  async function loadSubtitleUpload() {
    const page=viewGeneration, cur=await rpc('subtitle_upload_status',{});
    if(page!==viewGeneration)return;
    const card=node('section',undefined,'card');
    card.append(bindText(node('h2'),()=>t(91481,'上传外挂字幕（仅绑定当前所选片源）')),
      bindText(node('p',undefined,'muted'),()=>bi('支持 .srt / .ass / .ssa / .sub / .vtt / .txt（最大 2 MB），保留中文文件名与 UTF-8 / BOM。关闭电视二维码或切换片源立即撤销。','Supports .srt / .ass / .ssa / .sub / .vtt / .txt (max 2 MB), preserving UTF-8/BOM and filenames. Revoked when QR closes or source changes.')));
    if(cur.title)card.append(bindText(node('p'),()=>bi('当前绑定片源：%s','Bound source: %s',cur.title)));
    const fileLabel=node('label',bi('选择本地字幕文件','Select local subtitle file')), fileInput=node('input');
    fileInput.type='file';fileInput.accept='.srt,.ass,.ssa,.sub,.vtt,.txt';
    fileLabel.append(fileInput);bindLabel(fileLabel,fileInput,()=>bi('选择本地字幕文件','Select local subtitle file'));card.append(fileLabel);
    const pending=()=>bi('已有字幕等待电视接收，请在电视上确认。','A subtitle is pending. Check the TV.');
    let handoff=cur.state==='committed',received=handoff?cur.file_name:null;
    const progressText=bindText(node('small'),()=>handoff
      ?(received?bi('字幕已接收：%s','Subtitle received: %s',received):pending())
      :bi('尚未选择字幕文件。','No subtitle file selected yet.'));
    const actions=node('div',undefined,'row');
    let activeSubUploadId=cur.upload_id||null;
    let upload=null;
    const open=()=>!authClosed&&page===viewGeneration;
    const cancelButton=bindText(node('button'),()=>t(91483,'取消上传'));
    const stopped=()=>bi('已取消字幕上传。','Subtitle upload cancelled.');
    const refresh=()=>bi('已停止发送。电视状态未确认，请刷新后核对。','Sending stopped. Refresh to check the TV state.');
    async function withdraw(uploadId) {
      const result=await rpc('subtitle_upload_cancel',{upload_id:uploadId});
      if(!open())return;
      if(result.cancelled!==true||result.state!=='idle')throw new Error(refresh());
      activeSubUploadId=null;progressText.textContent=stopped();status(stopped);
    }
    cancelButton.addEventListener('click',()=>{
      if(!open())return;
      if(upload){
        if(upload.committing||upload.cancelRequested)return;
        upload.cancelRequested=true;cancelButton.disabled=true;
        const message=()=>bi('正在取消，等待当前步骤结束…','Cancelling after the current step…');
        progressText.textContent=message();status(message);
        return;
      }
      return guarded(async()=>{
        if(activeSubUploadId)await withdraw(activeSubUploadId);
        else progressText.textContent=bi('当前无进行中的字幕上传。','No active subtitle upload.');
      });
    });
    const sendButton=button(()=>t(91482,'上传并应用字幕'),async()=>{
      if(!open())return;
      const chosen=fileInput.files&&fileInput.files[0];
      if(!chosen)throw new Error(bi('请先选择一份字幕文件。','Select a subtitle file first.'));
      if(chosen.size<1||chosen.size>2097152)throw new Error(bi('字幕大小须在 1 B 到 2 MB 之间。','Subtitle size must be between 1 B and 2 MB.'));
      const current={cancelRequested:false,committing:false};upload=current;
      try {
        const rawBuf=new Uint8Array(await chosen.arrayBuffer());
        if(!open())return;
        if(current.cancelRequested){progressText.textContent=stopped();status(stopped);return;}
        const digest=sha256Hex(rawBuf), uploadId=id();
        activeSubUploadId=null;
        progressText.textContent=bi('正在初始化字幕上传（共 %d 字节）…','Initializing subtitle upload (%d bytes)…',rawBuf.length);
        const began=await rpc('subtitle_upload_begin',{
          upload_id:uploadId,
          file_name:(chosen.name||'subtitle.srt').slice(0,180),
          total_bytes:rawBuf.length,
          sha256:digest,
          target_id:cur.target_id||undefined
        });
        if(!open())return;
        if(began.state!=='receiving'||began.upload_id!==uploadId||began.target_id!==cur.target_id)throw new Error(refresh());
        activeSubUploadId=uploadId;
        const CHUNK=4096;
        for(let pos=0;pos<rawBuf.length&&!current.cancelRequested;pos+=CHUNK) {
          const slice=rawBuf.subarray(pos,Math.min(pos+CHUNK,rawBuf.length));
          await rpc('subtitle_upload_chunk',{upload_id:uploadId,offset:pos,data_b64:bytesToBase64(slice)});
          if(!open())return;
          if(!current.cancelRequested)progressText.textContent=bi('已上传 %d / %d 字节…','Uploaded %d / %d bytes…',Math.min(pos+CHUNK,rawBuf.length),rawBuf.length);
        }
        if(current.cancelRequested){await withdraw(uploadId);return;}
        current.committing=true;cancelButton.disabled=true;activeSubUploadId=null;
        progressText.textContent=bi('已送出应用请求，等待电视确认。','Apply request sent; waiting for TV confirmation.');
        const committed=await rpc('subtitle_upload_commit',{upload_id:uploadId});
        if(!open())return;
        if(committed.state!=='committed'||committed.committed!==true||committed.target_id!==cur.target_id)throw new Error(refresh());
        handoff=true;received=committed.file_name||chosen.name;
        progressText.textContent=bi('字幕已接收：%s','Subtitle received: %s',received);
        status(()=>bi('字幕上传完成，请在电视上确认播放和字幕。','Subtitle uploaded. Check playback and subtitles on the TV.'));
      } catch(error) {
        if(!open())return;
        if(error.code==='SUBTITLE_PENDING'){
          handoff=true;activeSubUploadId=null;
          progressText.textContent=pending();status(pending);return;
        }
        if(!current.cancelRequested&&!current.committing)throw error;
        activeSubUploadId=null;progressText.textContent=refresh();status(refresh,true);
      } finally {
        upload=null;setHandoffControls();
      }
    });
    function setHandoffControls(){
      fileInput.disabled=sendButton.disabled=cancelButton.disabled=handoff;
    }
    setHandoffControls();
    actions.append(sendButton,cancelButton);
    card.append(progressText,actions);
    byId('rows').replaceChildren(card);
    status(handoff?pending:()=>bi('手机配对字幕上传已就绪。','Paired subtitle upload ready.'));
  }

  async function load() {
    clearTimeout(pollTimer);
    viewGeneration++;
    clearLiveUpdaters();
    status(()=>t(91484,'正在读取电视上的当前状态…'));
    if (scope === 'source_import') await loadSourceImport();
    else if (scope === 'subtitle_upload') await loadSubtitleUpload();
  }
  byId('refresh').addEventListener('click', () => guarded(load));
  byId('revoke').addEventListener('click',async()=>{
    if(authClosed)return;
    const token=csrf;closeAuthorization();byId('revoke').disabled=true;
    status(()=>bi('本页已停止操作；正在请求电视结束授权。已发提交不会因关闭页面而撤回。','Stopped local actions; requesting session end on TV. Sent edits are not undone.'));
    try {
      const value=await post('/manage/api/revoke',{}, {control:true,token});
      status(()=>value.revoked===true?t(91499,'电视已确认授权结束，后台任务保持原状态。'):bi('本页已停止操作，电视端撤销尚未确认。请关闭电视二维码窗口。','Local session stopped; TV revocation unconfirmed. Close the TV QR window.'),value.revoked!==true);
    } catch(error) {status(()=>bi('本页已停止操作，电视端撤销尚未确认。请关闭电视二维码窗口或等待授权到期。','Local session stopped; close the TV QR window or wait for expiry.'),true);}
  });
  document.addEventListener('visibilitychange',()=>{
    if(!document.hidden && csrf)syncLocale();
  });
  controls();
  guarded(async()=>{
    const code=location.hash.slice(1);
    history.replaceState(null,'',location.pathname);
    const session=await post(code?'/manage/api/pair':'/manage/api/session',code?{code}:{});
    csrf = session.csrf;
    scope = Array.isArray(session.scopes) && session.scopes.length === 1 ? session.scopes[0] : '';
    applyLocale(session);
    if(!csrf || !['source_import', 'subtitle_upload'].includes(scope)) {
      closeAuthorization();
      status(()=>bi('请在电视上重新授权。粘贴地址或控制播放请使用 Kodi 遥控器。','Pair again on TV. Use a Kodi remote for pasting links and controlling playback.'),true);
      return;
    }
    byId('workspace').classList.remove('hidden');await load();
  });
})();
