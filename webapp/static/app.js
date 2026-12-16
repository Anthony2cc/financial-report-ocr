'use strict';
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const scopes={auto:'自动识别',consolidated:'合并口径',single:'母公司/单体口径',parent:'母公司',standalone:'单体',individual:'母公司/单体口径',unknown:'口径待确认'};
const kinds={balance_sheet:'资产负债表',income_statement:'利润表',cash_flow:'现金流量表',equity_changes:'所有者权益变动表',cash_flow_supplement:'现金流量表补充资料'};
function readableScope(value){const text=String(value??'');if(scopes[text])return scopes[text];const parts=text.split(/[/:]/).filter(Boolean);const scope=scopes[parts[0]]||'口径待确认';const kind=kinds[parts[1]];return kind?`${scope} · ${kind}`:text&&/^[a-z0-9_/-]+$/i.test(text)?'口径待确认':(text||'口径待确认')}
function readableKind(value){const text=String(value??'');return kinds[text]||(/^[a-z0-9_/-]+$/i.test(text)?'报表':(text||'报表'))}
const active=new Set(['staged','queued','ocr','reconciling','exporting']);
const state={session:null,jobs:[],files:[],detail:null,scope:null,sourcePage:null,drafts:new Map(),subjectDrafts:new Map(),meta:new Map(),reset:new Set(),resetSubjects:new Set(),resetMeta:new Set(),foldShowAll:new Set(),reason:'',polling:false,submitting:false,pageCursor:null,pageHistory:[],nextCursor:null,counts:null,statusFilter:'all',listRequest:0,detailRequest:0,conflict:false,clearing:false,clearSubmitting:false,clearChecked:false,clearRequest:0,clearStatus:null,uploading:false,starting:false,retrying:false,configInvalid:false,logFollow:true,logScrollTop:0};
let toastTimer;
function toast(message){$('#toast').textContent=message;$('#toast').classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('#toast').classList.remove('show'),5500)}
function fmt(v){if(v==null||v==='')return '—';const [i,f]=String(v).split('.');return i.replace(/\B(?=(\d{3})+(?!\d))/g,',')+(f===undefined?'':'.'+f)}
function dateTime(v){return new Date(v).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'})}
function badge(job){return `<span class="badge ${esc(job.state)}">${esc(job.status_label)}</span>`}
async function api(url,options={}){const headers={...options.headers};if(options.method&&options.method!=='GET')headers['X-CSRF-Token']=state.session.csrf_token;const r=await fetch(url,{...options,headers});if(!r.ok){let error;try{error=await r.json()}catch{error={detail:`请求失败 (${r.status})`}}const msg=Array.isArray(error.detail)?error.detail.map(x=>x.msg).join('；'):error.detail;throw new Error(msg||'请求未完成')}return r.json()}
function post(url,data){return api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)})}
function brand(){const mode=state.session.offline?'离线':state.session.ocr_cache_disabled?'重新识别（跳过缓存）':`${state.session.ocr_concurrency} 路并行`;const detail=state.session.offline?'离线模式':state.session.ocr_cache_disabled?'MinerU 识别服务：重新识别（跳过缓存）':'支持多份报告同时识别，识别完成后依次自动配平并生成 Excel';return `<header class="appbar"><a class="brand" href="/"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span><span class="brandname">财报OCR</span></a><div class="stats" id="stats" role="group" aria-label="任务统计"></div><div class="brand-tools"><span class="service-state" title="${detail}"><i class="dot"></i>${mode}</span><button id="configure-ocr-api" type="button" class="quiet-button">MinerU 设置</button></div></header>`}
function apiConfigDialog(){return `<dialog class="api-config-dialog" id="mineru-config-dialog" aria-labelledby="mineru-config-title"><div class="api-config-header"><h2 id="mineru-config-title">MinerU 识别接口设置</h2><button class="subtle api-config-close" id="close-mineru-config" type="button" aria-label="关闭">×</button></div><div class="api-config-body"><form id="mineru-key-form"><div class="api-key-row"><label for="mineru-api-key">MinerU API Key<input id="mineru-api-key" type="password" autocomplete="new-password" spellcheck="false" placeholder="粘贴 MinerU API Key" required></label><button class="primary" id="save-mineru-api-key" type="submit">保存</button></div></form><p class="api-config-status" id="mineru-api-status" role="status" aria-live="polite">正在读取 MinerU API Key 配置…</p><ol class="api-config-steps"><li>注册 MinerU（<a href="https://sso.openxlab.org.cn/mineru-register" target="_blank" rel="noopener noreferrer">前往注册</a>）。</li><li>到 <a href="https://mineru.net/apiManage/token" target="_blank" rel="noopener noreferrer">API 管理</a>，点击页面右侧“创建 Token”申请 API Key，再复制粘贴到上面的框里。</li><li>点保存。</li></ol><form id="mineru-callback-form" class="callback-config"><h3>结果回调通知</h3><label>MinerU 用户 UID<input id="mineru-uid" autocomplete="off" placeholder="在 MinerU 个人中心查看"></label><label>此服务的公网地址<input id="mineru-public-url" type="url" autocomplete="off" placeholder="https://您的域名"></label><p class="muted">地址必须转发到当前这套程序。本机运行需有自己的公网隧道。填齐后，新任务通过回调接收结果；旧任务保持原接收方式。</p><button id="save-mineru-callback" type="submit">保存回调配置</button><p id="mineru-callback-status" role="status" aria-live="polite"></p></form></div></dialog>`}
function rangeGroup(id,title){return `<section class="range-group" id="${id}-group"><div class="range-title"><span id="${id}-title">${title}</span><label class="check"><input type="checkbox" id="${id}-none">无${id==='parent'?'母公司':''}补充资料</label></div><div class="range-grid"><label>四大主表<input data-range="${id}" data-kind="main" aria-label="${title}四大主表页码" aria-describedby="page-preview" placeholder="例如 5-12" maxlength="2000" autocomplete="off"></label><label>现金流量表补充资料<input data-range="${id}" data-kind="cash_flow_supplement" aria-label="${title}补充资料页码" aria-describedby="page-preview" placeholder="留空自动识别" maxlength="2000" autocomplete="off"></label></div></section>`}
function configForm(){return `<div class="run-options"><div class="config-heading"><strong>识别设置</strong><span>默认自动识别</span></div><div class="scope-setup"><label>主报表口径<select id="primary-scope"><option value="auto">自动识别</option><option value="consolidated">合并口径</option><option value="single">母公司/单体口径</option></select></label><label class="check parent-toggle" id="parent-toggle-label"><input type="checkbox" id="include-parent">同时识别母公司报表</label><details class="hint-details"><summary>页码填写说明</summary><p>同一页（同一物理页）可同时填入“四大主表”和“现金流量表补充资料”两栏。不填写主表页码时，会识别整本 PDF。手填范围使用原 PDF 物理页码，例如 5-12；补充资料在另一页时可单独指定。页码范围内的审计正文会自动纳入。</p></details></div><div class="range-heading"><span>指定页码范围</span><span>可留空自动识别</span></div>${rangeGroup('primary','当前口径')}${rangeGroup('parent','母公司')}<p class="page-preview help" id="page-preview" role="status" aria-live="polite"></p></div>`}
function bindMineruCallback(){
 const uid=$('#mineru-uid'),url=$('#mineru-public-url'),save=$('#save-mineru-callback'),status=$('#mineru-callback-status');
 const apply=config=>{uid.value=config.uid;url.value=config.public_url;uid.disabled=config.uid_managed_by_env;url.disabled=config.url_managed_by_env;status.textContent=config.enabled?'回调配置已启用。请确保公网地址可达；丢失通知时会低频查询兜底。':'尚未启用回调：填齐 UID 和公网地址后保存；当前使用轮询。'};
 $('#mineru-callback-form').addEventListener('submit',async event=>{event.preventDefault();save.disabled=true;try{apply(await post('/api/config/mineru/callback',{uid:uid.value,public_url:url.value}));status.classList.remove('error')}catch(error){status.textContent=error.message;status.classList.add('error')}finally{save.disabled=false}});
 api('/api/config/mineru/callback').then(apply).catch(error=>{status.textContent=error.message;status.classList.add('error')});
}
function bindMineruConfig(){bindMineruCallback();const dialog=$('#mineru-config-dialog'),input=$('#mineru-api-key'),save=$('#save-mineru-api-key'),status=$('#mineru-api-status');let managedByEnv=false;const setStatus=(text,error=false)=>{status.textContent=text;status.classList.toggle('error',error)};const applyConfig=(config,message='')=>{managedByEnv=!!config.managed_by_env;input.disabled=managedByEnv;save.disabled=managedByEnv;setStatus(message||(managedByEnv?'MinerU API Key 由服务器环境变量管理，网页无法覆盖。':config.configured?'MinerU API Key 已配置；出于安全不会显示已保存的密钥。':'尚未配置 MinerU API Key。'))};$('#configure-ocr-api').addEventListener('click',()=>{dialog.showModal();input.focus()});$('#close-mineru-config').addEventListener('click',()=>dialog.close());dialog.addEventListener('click',event=>{if(event.target===dialog)dialog.close()});$('#mineru-key-form').addEventListener('submit',async event=>{event.preventDefault();if(managedByEnv)return;save.disabled=true;save.textContent='保存中…';setStatus('正在保存 API Key…');try{const config=await post('/api/config/mineru',{api_key:input.value});input.value='';applyConfig(config,'保存成功，后续提交的新任务将使用此 API Key。')}catch(error){setStatus(error.message,true)}finally{save.textContent='保存';save.disabled=managedByEnv}});api('/api/config/mineru').then(config=>applyConfig(config)).catch(error=>setStatus(error.message,true))}
function primaryScope(value){return ['single','parent','individual','standalone'].includes(value)?'single':['auto','consolidated'].includes(value)?value:'auto'}
function configScopeKeys(scope){return primaryScope(scope)==='single'?[...new Set([scope,'single','parent','individual','standalone'])]:[primaryScope(scope)]}
function previousMainPages(initial,scope,legacy=true){
 const keys=legacy?configScopeKeys(scope):[scope];
 for(const key of keys)if(initial.main_pages?.[key]!=null)return String(initial.main_pages[key]);
 for(const key of keys){const values=Object.entries(initial.pages?.[key]||{}).filter(([kind,value])=>kind!=='cash_flow_supplement'&&String(value??'').trim()).map(([,value])=>String(value).trim());if(values.length)return [...new Set(values)].join(',')}
 return '';
}
function previousSupplementPages(initial,scope,legacy=true){for(const key of legacy?configScopeKeys(scope):[scope])if(initial.pages?.[key]?.cash_flow_supplement!=null)return String(initial.pages[key].cash_flow_supplement);return ''}
function bindConfig(initial={}){
 initial=initial||{};const selected=primaryScope(initial.primary_scope);
 $('#primary-scope').value=selected;$('#include-parent').checked=!!initial.include_parent;
 $('#primary-none').checked=!!(initial.no_primary_supplement||(initial.primary_scope==='parent'&&initial.no_parent_supplement));
 $('#parent-none').checked=!!initial.no_parent_supplement;
 let parentSupplementChosen=Object.prototype.hasOwnProperty.call(initial,'no_parent_supplement')||!!previousSupplementPages(initial,'parent',false).trim();
 for(const el of $$('[data-range]')){const isPrimary=el.dataset.range==='primary',scope=isPrimary?(initial.primary_scope||selected):'parent';el.value=el.dataset.kind==='main'?previousMainPages(initial,scope,isPrimary):previousSupplementPages(initial,scope,isPrimary)}
 const update=()=>{
  const scope=$('#primary-scope').value,showParent=scope==='consolidated'&&$('#include-parent').checked;
  if(showParent&&!parentSupplementChosen){$('#parent-none').checked=true;parentSupplementChosen=true}
  $('#primary-title').textContent=scopes[scope];$('#parent-toggle-label').hidden=scope!=='consolidated';$('#parent-group').hidden=!showParent;
  $('#primary-group .range-title label.check').hidden=false;
  for(const el of $$('[data-range]'))el.disabled=(el.dataset.range==='parent'&&!showParent)||(el.dataset.kind==='cash_flow_supplement'&&$(`#${el.dataset.range}-none`).checked);
  updatePagePreview();
 };
 for(const id of ['primary-scope','include-parent','primary-none','parent-none'])$('#'+id).addEventListener('change',()=>{if(id==='parent-none')parentSupplementChosen=true;update()});
 for(const el of $$('[data-range]'))el.addEventListener('input',updatePagePreview);
 update();
}
function configFromInputs(){
 const scope=primaryScope($('#primary-scope').value),config={primary_scope:scope,include_parent:scope==='consolidated'&&$('#include-parent').checked,no_primary_supplement:$('#primary-none').checked,no_parent_supplement:$('#parent-none').checked,pages:{},main_pages:{}};
 for(const el of $$('[data-range]')){const key=el.dataset.range==='primary'?scope:'parent';if(el.dataset.range==='parent'&&!config.include_parent)continue;const value=el.disabled?'':el.value.trim();if(el.dataset.kind==='main')config.main_pages[key]=value;else(config.pages[key]??={})[el.dataset.kind]=value}
 return config;
}
// Keep ranges as intervals: even a very large selector must never allocate one
// array entry per page. The grammar mirrors pdf_processor._parse_pages.
function parsePageRanges(value){
 const text=String(value??'').trim();if(!text)return [];
 if(text.length>2000)throw new Error('页码范围过长，请合并连续页码后填写');
 const ranges=[];
 for(const part of text.split(/[,，;；]/).map(s=>s.trim()).filter(Boolean)){
  const match=part.match(/^(\d+)(?:\s*[-~～:]\s*(\d+))?$/);
  if(!match)throw new Error(`无法识别物理页码范围“${part}”，请填写正整数页码或范围（如 7-11、用逗号分隔）`);
  const first=Number(match[1]),last=Number(match[2]||match[1]);
  if(!Number.isSafeInteger(first)||!Number.isSafeInteger(last)||first<1||last<1)throw new Error('物理页码必须是有效的正整数');
  if(first>last)throw new Error(`起始页不能大于结束页：“${part}”`);
  ranges.push([first,last]);
 }
 if(!ranges.length)throw new Error('请填写有效的物理页码，不能只有分隔符');
 return ranges;
}
function mergePageRanges(ranges){
 const merged=[];
 for(const [first,last] of [...ranges].sort((a,b)=>a[0]-b[0]||a[1]-b[1])){const previous=merged[merged.length-1];if(previous&&first<=previous[1]+1)previous[1]=Math.max(previous[1],last);else merged.push([first,last])}
 return merged;
}
function pageSelectionPreview(config){
 const main=[],supplement=[],invalid=[];let autoSupplement=false;
 const selected=[config.primary_scope,...(config.primary_scope==='consolidated'&&config.include_parent?['parent']:[])];
 for(const scope of selected){
  const noSupplement=scope==='parent'?config.no_parent_supplement:config.no_primary_supplement;
  for(const kind of ['main','cash_flow_supplement']){
   if(kind==='cash_flow_supplement'&&noSupplement)continue;
   const value=kind==='main'?config.main_pages?.[scope]:config.pages?.[scope]?.cash_flow_supplement;
   if(kind==='cash_flow_supplement'&&!String(value??'').trim())autoSupplement=true;
   try{(kind==='main'?main:supplement).push(...parsePageRanges(value))}catch(error){invalid.push({scope,kind,message:`${readableScope(scope)}${kind==='main'?'四大主表':'补充资料'}：${error.message}`})}
  }
 }
 if(invalid.length)return {valid:false,text:invalid.map(x=>x.message).join('；'),invalid};
 if(!main.length)return {valid:true,text:'当前策略：未指定主表页码，将提交整本 PDF 由 MinerU 自动识别全部报表。',invalid};
 const first=Math.min(...main.map(range=>range[0]));
 const ranges=mergePageRanges([...main,...supplement,...(first>1?[[1,first-1]]:[])]);
 const count=ranges.reduce((n,[start,end])=>n+(end-start+1),0);
 if(!Number.isSafeInteger(count))return {valid:false,text:'页码范围过大，请核对原 PDF 物理页码。',invalid};
 const pages=ranges.map(([start,end])=>start===end?String(start):`${start}-${end}`).join('、');
 const audit=first>1?`，已自动包含主表前第 ${first===2?'1':`1-${first-1}`} 页审计正文`:'';
 return {valid:true,text:`预计传入 MinerU 的 PDF 切片：第 ${pages} 页（共 ${count} 页${audit}）${autoSupplement?'；补充资料留空，原生文本自动定位可能追加补充资料页，最终页数以识别记录为准。':''}`,ranges,count,invalid};
}
function updatePagePreview(){
 const config=configFromInputs(),preview=pageSelectionPreview(config);state.configInvalid=!preview.valid;
 const box=$('#page-preview');if(box){box.textContent=preview.text;box.classList.toggle('error',!preview.valid)}
 for(const el of $$('[data-range]')){const scope=el.dataset.range==='primary'?config.primary_scope:'parent';const error=preview.invalid.find(x=>x.scope===scope&&x.kind===el.dataset.kind);el.setAttribute?.('aria-invalid',String(!!error));el.setCustomValidity?.(error?.message||'')}
 const retry=$('#retry');if(retry)retry.disabled=!preview.valid||state.submitting;
 renderClearState();return preview;
}
function readConfig(){const config=configFromInputs(),preview=pageSelectionPreview(config);if(!preview.valid)throw new Error(preview.text);return config}
function missingTablesHTML(d){if((!d.needs_page_input&&!d.needs_scope_confirmation)||active.has(d.job.state))return '';const missing=Object.entries(d.missing_tables||{}).map(([scope,items])=>`${readableScope(scope)}：${items.filter(kind=>kind!=='cash_flow_supplement').map(readableKind).join('、')}`).filter(text=>!text.endsWith('：'));const heading=d.needs_scope_confirmation?'报表识别不完整':'请补填四大主表页码';const missingNote=missing.length?`尚未完整识别：${missing.map(esc).join('；')}。`:'';return `<section class="notice missing-tables" role="status"><strong>${heading}</strong><p>${missingNote}请对照原 PDF，在下方填写四大主表的页码范围后重新识别；系统会按原文标题自动判定合并/母公司口径。</p><a class="button" id="fill-main-pages" href="#retry-config">填写页码</a></section>`}
function home(){
 document.title='财报OCR';
 $('#app').innerHTML=`<main class="app-shell home-shell">${brand()}${apiConfigDialog()}<div class="home-layout"><section class="queue-workspace" aria-label="任务队列"><header class="queue-header"><label class="search-wrap"><span aria-hidden="true">⌕</span><input class="search" id="search" placeholder="搜索报告" aria-label="搜索报告"></label><div class="queue-actions"><button class="primary" id="start-queue" type="button">开始待处理任务</button><button class="retry-failed" id="retry-failed" type="button" disabled title="当前没有失败任务">重新提交</button><button class="danger-outline" id="clear-queue" type="button">清除队列</button></div></header><div id="queue-clear-status" class="queue-clear-status" role="status" aria-live="polite" hidden></div><div id="job-list"></div><div class="toolbar-actions pagination" id="job-pagination" hidden></div></section><aside class="task-composer" aria-labelledby="composer-title"><header class="composer-heading"><span class="composer-mark" aria-hidden="true">＋</span><div><h2 id="composer-title">添加报告</h2><p>选择 PDF，再按需指定识别范围。</p></div></header><form id="upload-form"><div class="composer-body"><div><label class="dropzone" id="dropzone" for="pdf-files"><span class="dropicon" aria-hidden="true">↥</span><strong>拖放 PDF 到这里</strong><span class="muted">或选择本机文件 · 可一次添加多份</span><span class="button browse-button">选择 PDF</span><span class="file-limit">${state.session.max_upload_mb ? `单个文件不超过 ${state.session.max_upload_mb} MB` : '单个文件大小不受本地限制'}</span></label><input class="sr-only" id="pdf-files" type="file" accept="application/pdf,.pdf" multiple><ul class="file-list" id="file-list"></ul></div>${configForm()}</div><footer class="composer-footer"><button class="primary upload-create-button" id="upload-submit" type="submit" disabled>加入待开始队列</button></footer></form></aside></div><p class="footer-note">原始报告与校准记录分别保留 · 导出金额统一为元 · 时间为北京时间</p></main>`;
 bindConfig();bindMineruConfig();
 const setFiles=files=>{state.files=[...files];$('#file-list').innerHTML=state.files.map(f=>`<li>${esc(f.name)}<small>${(f.size/1024/1024).toFixed(2)} MB</small></li>`).join('');$('#upload-submit').disabled=!state.files.length||state.clearing||!state.clearChecked||state.uploading||state.configInvalid};
 $('#pdf-files').addEventListener('change',e=>setFiles(e.target.files));
 const zone=$('#dropzone');
 for(const event of ['dragenter','dragover'])zone.addEventListener(event,e=>{e.preventDefault();zone.classList.add('drag')});
 zone.addEventListener('dragleave',()=>zone.classList.remove('drag'));
 zone.addEventListener('drop',e=>{e.preventDefault();zone.classList.remove('drag');if(!state.clearing&&!state.uploading&&state.clearChecked)setFiles(e.dataTransfer.files)});
 $('#upload-form').addEventListener('submit',async e=>{e.preventDefault();if(state.clearing||state.uploading||!state.clearChecked)return;state.uploading=true;renderClearState();const button=$('#upload-submit');button.disabled=true;button.textContent='正在上传…';try{const form=new FormData();state.files.forEach(f=>form.append('files',f));form.append('config',JSON.stringify(readConfig()));const jobs=await api('/api/jobs',{method:'POST',body:form});toast(`${jobs.length} 个任务已加入待开始队列`);setFiles([]);$('#pdf-files').value='';state.pageCursor=null;state.pageHistory=[];await loadJobs()}catch(error){toast(error.message)}finally{state.uploading=false;button.textContent='加入待开始队列';renderClearState()}});
 let searchTimer;
 $('#search').addEventListener('input',()=>{clearTimeout(searchTimer);state.pageCursor=null;state.pageHistory=[];searchTimer=setTimeout(()=>loadJobs().catch(e=>toast(e.message)),250)});
 $('#stats').addEventListener('click',event=>{const button=event.target.closest('[data-status-filter]');if(!button||button.dataset.statusFilter===state.statusFilter)return;state.statusFilter=button.dataset.statusFilter;state.pageCursor=null;state.pageHistory=[];loadJobs().catch(error=>toast(error.message))});
 $('#start-queue').addEventListener('click',startQueue);$('#retry-failed').addEventListener('click',retryFailed);$('#clear-queue').addEventListener('click',clearQueue);
 renderClearState();pollClearStatus().then(refreshed=>{if(!state.clearing&&!refreshed)return loadJobs()}).catch(error=>toast(error.message));
}
function renderClearState(){
 const busy=state.clearing||state.clearSubmitting;
 const start=$('#start-queue');if(start){const count=Number(state.counts?.staged||0);start.disabled=busy||state.uploading||state.starting||!count;start.title=count?`开始 ${count} 个待处理任务`:'当前没有待开始任务'}
 const retry=$('#retry-failed');if(retry){const count=Number(state.counts?.failed||0);retry.disabled=busy||state.retrying||!count;retry.textContent=count?`重新提交 (${count})`:'重新提交';retry.title=count?`重新提交 ${count} 个失败任务`:'当前没有失败任务'}
 const clear=$('#clear-queue');if(clear){clear.disabled=busy||state.starting||state.uploading||!state.clearChecked;clear.textContent=busy?'正在清理…':'清除队列'}
 const upload=$('#upload-submit');if(upload)upload.disabled=busy||state.uploading||!state.clearChecked||!state.files.length||state.configInvalid;
 const files=$('#pdf-files');if(files)files.disabled=busy||state.uploading||!state.clearChecked;
 const search=$('#search');if(search)search.disabled=busy;
 for(const el of $$('#job-pagination button'))el.disabled=busy||el.disabled;
 const zone=$('#dropzone');if(zone)zone.setAttribute('aria-disabled',String(busy||state.uploading||!state.clearChecked));
 const banner=$('#queue-clear-status');if(!banner)return;
 const result=state.clearStatus;banner.hidden=!result||result.status==='idle';banner.classList.toggle('failed',result?.status==='failed');
 if(!result)return;
 if(busy){banner.textContent=result.message||'正在停止当前任务并清理全部任务及文件，请稍候…';return}
 const count=Number.isInteger(result.deleted_count)?result.deleted_count:0;
 if(result.status==='complete'){banner.textContent=`已清除 ${count} 个任务及其上传 PDF、OCR、修复记录和 XLS 文件。`;return}
 if(result.status==='failed'){
  const errors=(result.errors||[]).map(error=>typeof error==='string'?error:error.message||'部分文件未能清理').filter(Boolean);
  const remaining=Number.isInteger(result.remaining_count)?`，剩余 ${result.remaining_count} 个任务`:'';
  banner.textContent=`清理未全部完成：已清除 ${count} 个任务${remaining}。${errors.join('；')||result.message||'请检查剩余任务后重试清除。'}`;
 }
}
function applyClearStatus(result){
 if(!result||!['idle','clearing','complete','failed'].includes(result.status))throw new Error('清理状态无效，请稍后重试');
 const wasClearing=state.clearing;
 const changedOperation=Boolean(result.operation_id&&result.operation_id!==state.clearStatus?.operation_id);
 const finished=(result.status==='complete'||result.status==='failed')&&(wasClearing||changedOperation);
 if(result.status==='clearing'&&!wasClearing)++state.listRequest;
 state.clearStatus=result;state.clearChecked=true;state.clearing=result.status==='clearing';
 if(finished){++state.listRequest;state.pageCursor=null;state.pageHistory=[];state.nextCursor=null;if($('#search'))$('#search').value=''}
 renderClearState();return finished;
}
async function pollClearStatus(){
 if(state.clearSubmitting)return false;
 const request=++state.clearRequest;const result=await api('/api/jobs/clear');
 if(request!==state.clearRequest)return false;
 const finished=applyClearStatus(result);
 if(finished){await loadJobs();return true}return false;
}
async function clearQueue(){
 if(state.clearing||state.clearSubmitting||state.starting||state.uploading||!state.clearChecked)return;
 if(!window.confirm('清除全部任务（包括已完成任务）？运行中的任务会先停止，随后删除全部任务记录、上传 PDF、OCR 结果、修复记录和 XLS 文件。此操作无法撤销。'))return;
 ++state.clearRequest;++state.listRequest;state.clearSubmitting=true;state.clearing=true;
 state.clearStatus={status:'clearing'};renderClearState();
 try{const result=await post('/api/jobs/clear',{});state.clearSubmitting=false;const finished=applyClearStatus(result);if(finished)try{await loadJobs()}catch(listError){toast('清理状态已确认，任务列表刷新失败：'+listError.message)}}
 catch(error){state.clearSubmitting=false;state.clearStatus={status:'clearing',message:'清理请求状态尚未确认，正在重新核查。'+error.message};renderClearState();try{await pollClearStatus()}catch(checkError){toast(checkError.message)}}
}
async function startQueue(){
 if(state.clearing||state.clearSubmitting||state.uploading||state.starting||!state.clearChecked)return;
 state.starting=true;renderClearState();
 try{const result=await post('/api/jobs/start',{});if(result.started_count){toast(`已开始 ${result.started_count} 个任务`);await loadJobs()}else toast('当前没有待开始任务')}
 catch(error){toast(error.message)}finally{state.starting=false;renderClearState()}
}
async function loadJobs(){if(state.clearing||state.clearSubmitting)return;const request=++state.listRequest;const params=new URLSearchParams({limit:'50',q:$('#search')?.value||'',status:state.statusFilter});if(state.pageCursor)params.set('cursor',state.pageCursor);const page=await api('/api/jobs/page?'+params);if(request!==state.listRequest||state.clearing||state.clearSubmitting)return;state.jobs=page.jobs;state.counts=page.counts;state.nextCursor=page.next_cursor;renderClearState();if($('#job-list')){renderJobs();renderPagination()}}
function renderPagination(){const el=$('#job-pagination');if(!el)return;el.hidden=!state.pageHistory.length&&!state.nextCursor;if(el.hidden){el.innerHTML='';return}el.innerHTML=`<span class="help">第 ${state.pageHistory.length+1} 页 · 本页 ${state.jobs.length} 个任务</span><button id="jobs-prev" ${state.pageHistory.length?'':'disabled'}>上一页</button><button id="jobs-next" ${state.nextCursor?'':'disabled'}>下一页</button>`;$('#jobs-prev').onclick=()=>{state.pageCursor=state.pageHistory.pop()||null;$('#jobs-prev').disabled=true;$('#jobs-next').disabled=true;loadJobs().catch(e=>{toast(e.message);renderPagination()})};$('#jobs-next').onclick=()=>{state.pageHistory.push(state.pageCursor);state.pageCursor=state.nextCursor;$('#jobs-prev').disabled=true;$('#jobs-next').disabled=true;loadJobs().catch(e=>{toast(e.message);renderPagination()})}}
function configuredPageSummary(config={}){const scopes=[config.primary_scope||'auto',...(config.primary_scope==='consolidated'&&config.include_parent?['parent']:[])];const main=[],supplement=[];for(const scope of scopes){const mainValue=config.main_pages?.[scope];if(String(mainValue??'').trim())main.push(String(mainValue).trim());const supplementValue=config.pages?.[scope]?.cash_flow_supplement;if(String(supplementValue??'').trim())supplement.push(String(supplementValue).trim())}const parts=[];if(main.length)parts.push(...new Set(main));if(supplement.length)parts.push(`补充资料 ${[...new Set(supplement)].join('、')}`);return parts.length?`已设页码：${parts.join('、')}`:'整本 PDF 自动识别'}
function jobNote(j){return j.state==='staged'?configuredPageSummary(j.config?.ui||{}):j.state==='queued'?`已开始 · 队列第 ${j.queue_position||'—'} 位`:active.has(j.state)?j.progress:j.summary?.equation_count?`${j.summary.validation_period==='current'?'报告期':'历史结果'} ${j.summary.status_counts?.balanced||0} / ${j.summary.equation_count} 条勾稽已平`:j.error?.message||''}
function renderJobStats(){const counts=state.counts||{};const stats=[['all','全部任务',counts.total||0],['active','处理中',counts.active||0],['staged','待开始',counts.staged||0],['review','待复核',counts.review||0]];if(counts.failed>0)stats.push(['failed','失败',counts.failed]);$('#stats').innerHTML=stats.map(([status,label,count])=>`<button class="stat ${state.statusFilter===status?'active':''}" type="button" data-status-filter="${status}" aria-pressed="${state.statusFilter===status}"><b>${count}</b><span>${label}</span></button>`).join('')}
function renderJobs(){const all=state.jobs;renderJobStats();const query=$('#search').value.toLowerCase();const jobs=all;$('#job-list').innerHTML=jobs.length?`<div class="table-wrap"><table class="tasks"><thead><tr><th>报告</th><th>处理状态</th><th>口径</th><th>加入时间</th><th>操作</th></tr></thead><tbody>${jobs.map(j=>{const note=esc(jobNote(j));return `<tr><td class="report-cell" data-label="报告"><div class="task-title-line"><span class="report-symbol" aria-hidden="true">▤</span><a class="task-name" href="/jobs/${j.id}" title="${esc(j.filename)} · 任务 ${j.id}">${esc(j.filename)}</a></div></td><td class="status-cell" data-label="处理状态"><div class="task-status">${badge(j)}<span class="task-note" title="${note}">${note}</span></div></td><td class="task-scopes" data-label="报表口径">${j.scopes.map(s=>scopes[s]?.replace('口径','')).join(' / ')||'待识别'}</td><td class="created-cell mono" data-label="加入时间">${dateTime(j.created_at)}</td><td class="actions-cell" data-label="操作"><div class="actions">${j.state==='failed'?retryButton(j):downloadButton(j)}${detailButton(j)}</div></td></tr>`}).join('')}</tbody></table></div>`:`<div class="empty"><span class="empty-mark" aria-hidden="true">⌁</span><b>${query?'没有找到匹配的报告':'任务队列还是空的'}</b><span>${query?'检查报告名称或任务编号。':'从右侧添加 PDF；确认页码范围后，再手动启动队列。'}</span></div>`;for(const button of $$('[data-retry-job]'))button.addEventListener('click',()=>retryJob(button.dataset.retryJob,button));renderClearState();}
const jobId=location.pathname.match(/^\/jobs\/([a-f0-9]{32})$/)?.[1];
function dirty(){return state.drafts.size+state.subjectDrafts.size+state.meta.size+state.reset.size+state.resetSubjects.size+state.resetMeta.size}
function sourceURL(page=1){return `/api/jobs/${jobId}/source.pdf#page=${page||1}`}
function sourcePreviewHTML(d,tables){const page=state.sourcePage||tables.map(entry=>(entry.t||entry).pages?.[0]).find(value=>Number.isInteger(Number(value))&&Number(value)>0)||null;return `<details class="source-preview" id="source-preview"><summary><span class="accordion-title">原 PDF 预览</span><span class="accordion-meta" id="source-page-label">${page?`第 ${esc(page)} 页`:'页码待确认'}</span></summary><div class="source-frame-wrap"><iframe id="source-frame" src="about:blank" data-src="${page?esc(sourceURL(page)):''}" title="原 PDF 页面预览" loading="lazy"></iframe><p class="source-hint">点击上方待核实问题或表格单元格，可自动跳转到对应 PDF 页码。</p></div></details>`}
function syncSourcePage(page){const value=Number(page);state.sourcePage=Number.isSafeInteger(value)&&value>0?value:null;const url=state.sourcePage?sourceURL(state.sourcePage):'';const label=$('#source-page-label');if(label)label.textContent=state.sourcePage?`第 ${state.sourcePage} 页`:'页码待确认';const link=$('#view-source');if(link)link.href=url||`/api/jobs/${jobId}/source.pdf`;const frame=$('#source-frame');if(frame){frame.dataset.src=url;if(!url&&frame.getAttribute('src')!=='about:blank')frame.src='about:blank';else if(url&&$('#source-preview')?.open&&frame.getAttribute('src')!==url)frame.src=url}}
function canDownload(job){return job.state==='balanced'&&job.download_available===true}
function retryButton(job){return `<button class="button retry-row" type="button" data-retry-job="${job.id}" ${state.retrying?'disabled':''}>↻ 重新提交</button>`}
// One download component: the list row and the detail toolbar render the same
// markup and inherit the same .download-button metrics.
function downloadButton(job,id){const enabled=canDownload(job);return `<a${id?` id="${id}"`:''} class="button download-button${enabled?'':' disabled'}" ${enabled?`href="/api/jobs/${job.id}/download"`:'aria-disabled="true" tabindex="-1"'}>↓ 下载结果</a>`}
function detailButton(job){return `<a class="button detail-button" href="/jobs/${job.id}">详情 / 校准 →</a>`}
async function retryJob(id,button){if(state.retrying||state.clearing||state.clearSubmitting)return;const job=state.jobs.find(item=>item.id===id);if(!job)return;state.retrying=true;if(button){button.disabled=true;button.textContent='提交中…'}renderClearState();try{await post(`/api/jobs/${id}/retry`,{base_revision:job.requested_revision??job.revision,config:null});toast(`${job.filename} 已重新提交`);await loadJobs()}catch(error){toast(error.message);if(button){button.disabled=false;button.textContent='↻ 重新提交'}}finally{state.retrying=false;renderClearState()}}
async function retryFailed(){if(state.retrying||state.clearing||state.clearSubmitting||!Number(state.counts?.failed||0))return;state.retrying=true;renderClearState();try{const result=await post('/api/jobs/retry-failed',{});toast(result.retried_count?`已重新提交 ${result.retried_count} 个失败任务`:'当前没有可重新提交的失败任务');state.pageCursor=null;state.pageHistory=[];await loadJobs()}catch(error){toast(error.message)}finally{state.retrying=false;renderClearState()}}
function issueMessage(issue){return issue.message||issue.description||issue.reason||'请核对报表适配问题'}
function errorDisplay(error){const code=String(error?.code||'');const titles={MinerUError:'识别服务连接异常',SSLError:'识别服务连接异常',ProxyError:'识别服务连接异常',ConnectionError:'识别服务连接异常',Timeout:'识别服务连接超时',TimeoutError:'识别服务连接超时',STRUCTURE_REJECTED:'报表识别未完成',AttributeError:'处理异常'};const title=titles[code]||(/^[A-Z][A-Za-z]*(?:Error|Exception)$/.test(code)||/^[A-Z][A-Z0-9_]+$/.test(code)?'处理异常':code||'处理未完成');const raw=String(error?.message||'');const cleaned=raw.replace(/\b[A-Za-z_]*(?:Error|Exception)\b\s*[:：]?\s*/g,'').trim();const message=/[\u3400-\u9fff]/.test(cleaned)?cleaned:'系统未能完成这份报告，请查看处理记录或重新提交。';return {title,message}}
function issueScope(issue){return issue.scope||issue.metadata?.scope}
function issueKind(issue){return issue.kind||issue.metadata?.kind}
function issueIdentity(value){if(Array.isArray(value))return '['+value.map(issueIdentity).join(',')+']';if(value&&typeof value==='object')return '{'+Object.keys(value).sort().map(key=>JSON.stringify(key)+':'+issueIdentity(value[key])).join(',')+'}';return JSON.stringify(value)}
function blockingIssues(d){return [...(d.export_warnings||[]).filter(x=>x.severity==='blocking'),...(d.structural_blockers||[]).filter(x=>!x.severity||x.severity==='blocking'),...(d.recognition_warnings||[]).filter(x=>x.severity==='blocking')]}
function unifiedDiagnostics(d){
 const blockers=blockingIssues(d),blockerKeys=new Set(blockers.map(issueIdentity)),seen=new Set(),entries=[];
 for(const issue of [...(d.diagnostics||[]),...blockers]){const key=issueIdentity(issue);if(seen.has(key))continue;seen.add(key);entries.push({issue,structural:blockerKeys.has(key)||String(issue.rule_id||'').startsWith('input.')})}
 return entries;
}
function scopeStatusText(d,entries){
 const raw=d.export_scopes;
 const statuses=Array.isArray(raw)?raw.filter(Boolean).map(x=>typeof x==='string'?{scope:x}:x):raw&&typeof raw==='object'?Object.entries(raw).map(([scope,value])=>typeof value==='string'?{scope,status:value}:{...value,scope}):[];
 const names={balanced:'已配平',ready:'可导出',exported:'已导出',blocked:'待确认',review:'待确认',failed:'未通过',partial:'部分完成',pending:'待处理',skipped:'未导出'};
 const listed=[...new Set([...(d.scopes||[]),...statuses.map(x=>x.scope),...entries.map(x=>issueScope(x.issue))].filter(Boolean))];
 return listed.map(scope=>{const status=statuses.find(x=>x.scope===scope);const blocked=entries.some(x=>issueScope(x.issue)===scope);const label=blocked?'待确认':status?(status.status_label||names[status.status||status.state]||(status.ready===true?'可导出':'待确认')):d.job?.state==='balanced'?'已配平':'待确认';return `${readableScope(scope)}：${label}`}).join('；');
}
function reviewStatusHTML(d){const summary=d.summary||{},entries=unifiedDiagnostics(d);if(entries.length)return `<a class="review-status-callout blocked" href="#diagnostics"><strong>${entries.length} 项待确认</strong><span>完成定位与核对后才能开放下载</span><b>查看问题 ↓</b></a>`;if(d.job.state==='balanced'&&summary.all_balanced&&summary.validation_period==='current'&&!d.requires_revalidation)return `<div class="review-status-callout passed" role="status"><strong>报告期 ${esc(summary.equation_count||0)} 条勾稽关系已配平</strong><span>全部报表口径通过当前期间校验</span></div>`;if(active.has(d.job.state))return '';return `<a class="review-status-callout pending" href="#diagnostics"><strong>${d.requires_revalidation?'需要重新校验':'尚未完成配平'}</strong><span>下载将在报告期校验通过后开放</span><b>查看状态 ↓</b></a>`}
function diagnosticsHTML(d){
 const summary=d.summary||{},entries=unifiedDiagnostics(d),arithmetic=entries.filter(x=>!x.structural).length,structural=entries.length-arithmetic;
 const stale=d.requires_revalidation||(summary.equation_count&&summary.validation_period!=='current');
 const staleNote=stale?'此结果使用历史校验范围，请重新识别并按仅报告期规则生成。':'';
 const status=scopeStatusText(d,entries);
 if(!entries.length&&d.job.state==='balanced'&&summary.all_balanced&&summary.validation_period==='current'&&!stale)return `<div class="success-banner" id="diagnostics"><div><strong>报告期 ${esc(summary.equation_count||0)} 条勾稽关系已配平</strong><span class="muted">${canDownload(d.job)?'最新结果已生成并校验。':'正在准备下载结果。'}${status?' '+esc(status):''}</span></div></div>`;
 if(!entries.length)return (d.tables||[]).length||stale?`<div class="notice" id="diagnostics">${esc(staleNote||'尚未完成配平，请查看处理状态或导出说明。')}${status?`<div class="help">${esc(status)}</div>`:''}</div>`:'';
 const heading=!arithmetic&&structural?(summary.all_balanced?`表内金额已配平，还需核对 ${structural} 项导出科目`:`还有 ${structural} 项报表结构或导出科目待核对`):structural?`${arithmetic} 项金额勾稽未平，另有 ${structural} 项导出科目待核对`:`有 ${arithmetic} 项金额勾稽未配平`;
 return `<section class="diagnostic-panel" id="diagnostics"><div class="diagnostic-header"><div><h2>${heading}</h2>${status?`<p class="diagnostic-scope-status help">${esc(status)}</p>`:''}<span class="help">点击下方问题可直接定位到对应表格行或单元格；全部通过后才会开放下载。</span>${staleNote?`<p class="help">${esc(staleNote)}</p>`:''}</div><span class="badge review">待确认</span></div><div class="diag-list">${entries.map(({issue:x,structural:isStructural},i)=>{
  const message=issueMessage(x),prefix=[readableScope(issueScope(x)),readableKind(issueKind(x))].filter(label=>label&&!message.slice(0,80).includes(label)&&label!=='口径待确认'&&label!=='报表').join(' · ');
  const subject=x.subject||x.metadata?.subject;
  const math=!isStructural&&['expected_value','actual_value','diff_amount'].some(key=>x[key]!=null)?`<span class="diag-math"><span>计算值 <b class="mono">${esc(fmt(x.expected_value))}</b></span><span>实际值 <b class="mono">${esc(fmt(x.actual_value))}</b></span><span>差额 <b class="mono">${esc(fmt(x.diff_amount))}</b> 元</span></span>`:'';
  const causes=(x.probable_causes||[]).map(v=>typeof v==='string'?v:v.message||v.description||'').filter(Boolean).join('；');
  const candidates=(x.intersection_candidates||[]).map(c=>{const cell=findCell(c.cell_id)?.cell;return `${findCell(c.cell_id)?.row.subject||'金额'} = ${c.candidate_value}${cell?.unit?'（'+cell.unit+'）':''}${c.conflicting_values?'，存在冲突需核对':''}`}).join('；');
  return `<button type="button" class="diagnostic-item" data-diagnostic="${i}"><span class="diag-title"><span class="diag-number">${i+1}</span>${prefix?esc(prefix)+' · ':''}${esc(issueMessage(x))}</span>${subject&&!issueMessage(x).includes(subject)?`<span class="diag-cause">科目：${esc(subject)}</span>`:''}${math}<span class="diag-cause">${x.source_reference_discrepancy?'原表已校对差异 · ':''}${esc(causes)}${candidates?`；空白／横线候选（未自动填入）：${esc(candidates)}`:''}</span><span class="diag-locate">定位到表格</span></button>`;
 }).join('')}</div></section>`;
}
function validationDependenciesHTML(d){
 const items=[];
 for(const table of d.validation_dependencies||[])for(const row of table.rows||[])for(const cell of Object.values(row.cells||{}))items.push({table,row,cell});
 if(!items.length)return '';
 return `<details class="repair-log" id="validation-dependencies"><summary><span class="accordion-title">参与本期期初核对的上期期末金额</span><span class="accordion-meta">${items.length} 处</span></summary><p class="help">仅列出仍参与本期公式的上期金额；可在此修正金额并重新校验。</p><div class="log-items">${items.map(({table,row,cell})=>{
  const context=[readableScope(table.scope),readableKind(table.kind)||table.title,table.period?`比较期 ${table.period}`:'比较期',row.subject,cell.column_label].filter(Boolean).join(' · ');
  const hint=`原 PDF 第 ${cell.page||'—'} 页 · 原 OCR：${cell.raw_text||'空白'} · 有效值：${cell.value??'未披露'}（${cell.unit}）`;
  const value=state.drafts.get(cell.id)??cell.value??'';
  const editor=cell.editable?`<input class="amount" data-cell="${esc(cell.id)}" aria-label="${esc(context)}" title="${esc(hint)}" value="${esc(value)}" placeholder="${cell.missing_reason==='dash'?'—':cell.missing_reason==='unparseable'?'待核实':'未披露'}" inputmode="decimal" ${active.has(d.job.state)?'disabled':''}>`:`<span class="amount-static">${cell.value!=null?esc(fmt(cell.value)):(cell.missing_reason==='dash'?'—':'')}</span>`;
  return `<div class="log-item"><button type="button" class="subtle" data-dependency-locate="${esc(cell.id)}">定位该金额 ↗</button><div>${esc(context)}${cell.page?` · 原 PDF 第 ${esc(cell.page)} 页`:''}</div><div>${editor}</div></div>`;
 }).join('')}</div></details>`;
}
function repairHTML(d){
 const logs=d.repair_logs||[],subjects=d.subject_repair_logs||[],automatic=logs.filter(x=>x.repair_type!=='source_verified');
 const names={dual_rule_intersection:'交叉勾稽自动修复',glyph_confusion:'易混数字自动修复',digit_transposition:'数字位置互换',source_verified:'原文校正'};
 return `<details class="repair-log"><summary><span class="accordion-title">自动修复记录</span><span class="accordion-meta">金额 ${new Set(automatic.map(x=>x.cell_id)).size} · 科目 ${new Set(subjects.map(x=>x.row_id)).size}${logs.length>automatic.length?' · 人工 '+(logs.length-automatic.length):''}</span></summary><div class="log-items">${subjects.map((x,i)=>`<div class="log-item"><button class="subtle" data-subject-repair="${i}">自动科目校正 · 定位科目</button><div>${esc(x.original_subject)} → ${esc(x.subject)}</div><div class="muted">${esc(x.reason||'')}${x.scope?' · '+esc(readableScope(x.scope)):''}${(x.pages||[]).length?' · 原 PDF 第 '+esc(pageRange(x.pages))+' 页':''}</div></div>`).join('')}${logs.map((x,i)=>`<div class="log-item"><button class="subtle" data-repair="${i}">${esc(names[x.repair_type]||'金额修复')} · 定位单元格 ↗</button><div class="mono">${esc(x.original_raw_text)} → ${esc(x.repaired_value)}${x.unit?'（'+esc(x.unit)+'）':''}</div><div class="muted">${esc((x.rule_names||[]).join('；')||x.source_review?.reason||x.review_basis||'')} · 原 PDF 第 ${esc(x.source?.original_pdf_page_no||'—')} 页</div></div>`).join('')}${logs.length||subjects.length?'':'本次没有自动修改。'}</div></details>`;
}
function warningHTML(d){const blockers=new Set(blockingIssues(d));const seen=new Set();const warnings=[...(d.structural_blockers||[]),...(d.recognition_warnings||[]),...(d.export_warnings||[])].filter(x=>{const key=issueIdentity(x);if(blockers.has(x)||seen.has(key))return false;seen.add(key);return true});return warnings.length?`<details class="repair-log"><summary><span class="accordion-title">其他识别与导出说明</span><span class="accordion-meta">${warnings.length} 条</span></summary><div class="log-items">${warnings.map(w=>`<div class="log-item">${esc(issueMessage(w))}${w.subject?' · '+esc(w.subject):''}${w.value!=null?` 金额 ${esc(w.value)}`:''}${issueScope(w)?' · '+esc(readableScope(issueScope(w))):''}</div>`).join('')}</div></details>`:''}
function retainedTablesHTML(d){
 const tables=d.retained_tables||[];
 if(!tables.length)return '';
 return `<details class="repair-log"><summary><span class="accordion-title">附注与其他表格</span><span class="accordion-meta">${tables.length} 张</span></summary><p class="help">以下表格来自附注或非主表区域，不参与勾稽校验与 Excel 导出，仅供核对参考。</p>${tables.map(table=>{
  const page=table.source?.original_pdf_page_no;
  return `<details class="log-item"><summary>${esc(table.title||'未分类表格')} · ${page?'原 PDF 第 '+page+' 页':'页码待确认'}</summary><p class="help">${esc(table.reason)}</p>${page?`<a href="${sourceURL(page)}" target="_blank" rel="noopener">查看原文 ↗</a>`:''}<div class="table-wrap"><table class="financial"><tbody>${table.rows.map(row=>`<tr>${row.map(cell=>`<td>${esc(cell)}</td>`).join('')}</tr>`).join('')}</tbody></table></div></details>`;
 }).join('')}</details>`;
}
function indexes(d){
 const suspects=new Map(),repairs=new Map(),subjectRepairs=new Map(),subjectSuspects=new Map();
 for(const {issue:x} of unifiedDiagnostics(d)){
  const hint=issueMessage(x)+(x.diff_amount!=null?`；差额 ${fmt(x.diff_amount)} 元`:'');
  for(const id of x.suspect_cells||[])suspects.set(id,[...(suspects.get(id)||[]),hint]);
  for(const match of matchingIssueRows(x,d))for(const id of match.row.subject_ids||[])subjectSuspects.set(id,[...(subjectSuspects.get(id)||[]),hint]);
 }
 for(const x of d.repair_logs||[])repairs.set(x.cell_id,[...(repairs.get(x.cell_id)||[]),x]);
 for(const x of d.subject_repair_logs||[])subjectRepairs.set(x.row_id,[...(subjectRepairs.get(x.row_id)||[]),x]);
 return {suspects,repairs,subjectRepairs,subjectSuspects};
}
function pageRange(pages){const values=[...new Set(pages||[])].sort((a,b)=>a-b);if(!values.length)return '';const parts=[];for(let i=0;i<values.length;i++){let j=i;while(j+1<values.length&&values[j+1]===values[j]+1)j++;parts.push(j>i?`${values[i]}-${values[j]}`:String(values[i]));i=j}return parts.join('、')}
function headerHTML(table,hasNote){const depth=(table.header_rows||[]).length||1;const rows=table.header_rows?.length?table.header_rows:[table.columns.map(c=>({label:c.label,span:1}))];return `<thead>${rows.map((cells,i)=>`<tr>${i===0?`<th class="subject-head" rowspan="${depth}">项目</th>${hasNote?`<th class="note-head" rowspan="${depth}">附注</th>`:''}`:''}${cells.map(cell=>`<th class="amount-head" colspan="${cell.span||1}"${cell.rowspan?` rowspan="${cell.rowspan}"`:''}>${esc(cell.label)}</th>`).join('')}</tr>`).join('')}</thead>`}
function cellHTML(c,row,col,table,ix,d){
 if(!c)return '<td class="static-cell"></td>';
 const logs=ix.repairs.get(c.id)||[];
 const hints=[`原 PDF 第 ${c.page||'—'} 页 · 单位：${c.unit}`,`原 OCR：${c.raw_text||'空白'}`,`有效值：${c.value??'未披露'}（${c.unit}）`,...(ix.suspects.get(c.id)||[]),...logs.map(l=>`${l.original_raw_text} → ${l.repaired_value}；${(l.rule_names||[]).join('；')||l.source_review?.reason||l.review_basis||''}`)].join('\n');
 const cls=[logs.length?'repaired':'',(d.manual_cells||[]).includes(c.id)?'manual':'',state.drafts.has(c.id)||state.reset.has(c.id)?'edited':'',ix.suspects.has(c.id)?'suspect':'',c.editable?'':'readonly',c.period_role==='prior'?'prior-cell':''].filter(Boolean).join(' ');
 const label=esc(table.title+' '+row.subject+' '+col.label);
 const body=c.editable
  ?`<input class="amount" data-cell="${esc(c.id)}" aria-label="${label}" title="${esc(hints)}" value="${esc(state.drafts.get(c.id)??c.value??'')}" placeholder="${c.missing_reason==='dash'?'—':c.missing_reason==='unparseable'?'待核实':'未披露'}" inputmode="decimal" ${active.has(d.job.state)?'disabled':''}>`
  :`<span class="amount-static">${c.value!=null?esc(fmt(c.value)):(c.missing_reason==='dash'?'—':'')}</span>`;
 return `<td><div class="cell-box ${cls}" data-cell-view="${esc(c.id)}" tabindex="-1" title="${esc(hints)}">${body}${c.page?`<a class="cell-page" href="${sourceURL(c.page)}" target="_blank" rel="noopener" aria-label="查看原 PDF 第 ${c.page} 页">↗</a>`:''}</div></td>`;
}
function foldToggle(table,d){if(!(table.fold_count>10))return '';const showAll=state.foldShowAll.has(table.id);return `<button type="button" class="subtle fold-toggle" data-fold-table="${esc(table.id)}" ${active.has(d.job.state)?'disabled':''}>${showAll?`折叠 ${table.fold_count} 行空值科目`:`显示全部原表行（已折叠 ${table.fold_count} 行空值科目）`}</button>`}
function rowViewKey(table,row,index){return JSON.stringify([table.id,row.id??index])}
function subjectError(value){if(/[\p{C}\p{Zl}\p{Zp}]/u.test(value))return '科目须为单行文字，不能包含控制字符';if(!value.trim())return '科目不能为空';if([...value].length>200)return '科目最多填写 200 个字符';return ''}
function subjectHTML(row,index,table,ix,d){
 const ids=[...new Set(row.subject_ids||[])],editable=row.subject_editable===true&&row.type!=='section'&&!table.readonly_subjects&&ids.length>0;
 const drafted=ids.find(id=>state.subjectDrafts.has(id)),value=drafted===undefined?row.subject:state.subjectDrafts.get(drafted);
 const edited=ids.some(id=>state.subjectDrafts.has(id)||state.resetSubjects.has(id));
 const logs=ids.flatMap(id=>ix.subjectRepairs?.get(id)||[]);
 const suspects=[...new Set([...ids.flatMap(id=>ix.subjectSuspects?.get(id)||[]),...Object.values(row.cells||{}).flatMap(cell=>ix.suspects.get(cell.id)||[])])];
 const saved=ids.some(id=>(d.manual_subjects||[]).includes(id));
 const error=editable?subjectError(value||''):'';
 const classes=['subject-box',logs.length?'repaired':'',saved?'manual':'',edited?'edited':'',suspects.length?'suspect':'',error?'invalid':''].filter(Boolean).join(' ');
 const hint=[editable?'对照原 PDF 修改科目；与金额一起重校验保存':'',...suspects,...logs.map(log=>`${log.original_subject} → ${log.subject}；${log.reason||''}`),error].filter(Boolean).join('\n');
 return `<td class="subject"><div class="${classes}" data-row-view="${esc(rowViewKey(table,row,index))}" data-subject-ids="${esc(JSON.stringify(ids))}" tabindex="-1" title="${esc(hint)}">${editable?`<input class="subject-input" data-subject="${esc(ids[0])}" value="${esc(value)}" maxlength="200" aria-label="${esc(table.title+' 科目 '+row.subject)}" aria-invalid="${!!error}" ${active.has(d.job.state)?'disabled':''}>`:`<span class="subject-static">${esc(value)}</span>`}<span class="subject-error" ${error?'':'hidden'}>${esc(error)}</span></div></td>`;
}
function tableGridHTML(table,ix,d){
 const hasNote=table.rows.some(row=>row.note);const showAll=state.foldShowAll.has(table.id);
 return `<div class="table-wrap"><table class="financial${table.equity?' equity-matrix':''}">${headerHTML(table,hasNote)}<tbody>${table.rows.map((row,index)=>{const hidden=Boolean(table.fold_default&&!showAll&&row.folded);return `<tr class="${row.type==='section'?'section':''}${row.folded?' folded-row':''}" ${hidden?'hidden':''}>${subjectHTML(row,index,table,ix,d)}${hasNote?`<td class="note">${esc(row.note||'')}</td>`:''}${table.columns.map(col=>cellHTML(row.cells[col.id],row,col,table,ix,d)).join('')}</tr>`}).join('')}</tbody></table></div>`;
}
function tableHTML(table,index,ix,d){
 const rows=table.sections?table.sections.reduce((n,section)=>n+section.rows.length,0):table.rows.length;
 const unit=table.unit&&table.unit!=='unknown'?` · 金额单位：${esc(table.unit)}`:'';
 const pages=pageRange(table.pages);
 const meta=`${esc(readableScope(table.scope))}${table.period?` · 报告期 ${esc(table.period)}`:''}${unit}${pages?` · 原 PDF 第 ${esc(pages)} 页`:''}`;
 const header=`<div class="panel-head"><div><h2>${esc(table.title)}${table.subtype!=='main'&&!table.sections?' · '+esc(table.subtype_label):''}</h2><span class="sheet-meta">${meta}</span></div><span class="badge queued">${rows} 行</span></div>`;
 if(table.sections)return `<section class="panel sheet" id="sheet-${index}">${header}${table.sections.map(section=>`<div class="supplement-section"><div class="panel-head"><h3>${esc(section.subtype_label)}</h3><span class="sheet-meta">${esc(readableScope(section.scope))}${section.unit&&section.unit!=='unknown'?` · 金额单位：${esc(section.unit)}`:''}</span></div>${tableGridHTML(section,ix,d)}${foldToggle(section,d)}</div>`).join('')}</section>`;
 return `<section class="panel sheet" id="sheet-${index}">${header}${tableGridHTML(table,ix,d)}${foldToggle(table,d)}</section>`;
}
function basicHTML(d){return `<section class="panel sheet"><div class="panel-head"><div><h2>报表基本信息</h2><span class="help">保留完整报告文号；审计日期使用 yyyy-mm-dd。</span></div></div><div class="basic-form">${[['audit_date','审计日期'],['audit_report_number','审计报告编号']].map(([field,label])=>{const evidence=d.basic_info[field+'_evidence'];const page=state.meta.get(field)?.original_pdf_page_no||evidence?.source?.original_pdf_page_no||'';return `<label>${label}<input data-meta="${field}" ${field==='audit_date'?'type="date"':''} value="${esc(state.meta.get(field)?.value??d.basic_info[field]??'')}" ${active.has(d.job.state)?'disabled':''}><small>${evidence?'来源：原 PDF 第 '+page+' 页':'未提取，请对照原 PDF 填写'}</small></label><label>原 PDF 物理页码（可选）<input data-meta-page="${field}" type="number" min="1" max="${d.page_count}" value="${page}"><a href="${sourceURL(page)}" target="_blank" rel="noopener">查看该页原文 ↗</a></label>`}).join('')}</div></section>`}
function draftSummary(){const amount=state.drafts.size+state.reset.size,subject=state.subjectDrafts.size+state.resetSubjects.size,meta=state.meta.size+state.resetMeta.size;if(!dirty())return '点击表格中的科目名或金额可直接修改；改完点右上角“保存并重校验”。';const parts=[];if(amount)parts.push(`${amount} 处金额`);if(subject)parts.push(`${subject} 处科目名称`);if(meta)parts.push(`${meta} 处基本信息`);return `已修改 ${dirty()} 处（${parts.join('，')}），点击右上角“保存并重校验”生效。`}
function draftBar(){const changed=dirty()>0;return `<div class="editing-bar ${changed?'is-dirty':'is-clean'}" id="editing-bar"><span class="help" id="draft-summary">${esc(draftSummary())}</span><button id="discard" class="quiet-button" ${changed?'':'hidden'}>撤销未提交修改</button></div>`}
function savedReviewHTML(d){
 const cells=d.manual_cells||[],subjects=d.manual_subjects||[],metadata=d.manual_metadata||[];
 if(!cells.length&&!subjects.length&&!metadata.length)return '';
 const cellItems=cells.map(id=>{const match=findCell(id);const label=match?`${readableScope(match.table.scope)} · ${match.row.subject}`:'已保存金额';return `<div class="log-item">${esc(label)}<button class="subtle" data-reset-cell="${esc(id)}">${state.reset.has(id)?'取消撤回':'撤回此格修改'}</button></div>`}).join('');
 const subjectItems=subjects.map(id=>{const match=findSubject(id);return `<div class="log-item">科目：${esc(match?.row.subject||'已保存科目')}<button class="subtle" data-reset-subject="${esc(id)}">${state.resetSubjects.has(id)?'取消撤回':'撤回科目修改'}</button></div>`}).join('');
 const metadataItems=metadata.map(field=>`<div class="log-item">${field==='audit_date'?'审计日期':'审计文号'} <button class="subtle" data-reset-meta="${esc(field)}">${state.resetMeta.has(field)?'取消撤回':'撤回修改'}</button></div>`).join('');
 return `<details class="repair-log"><summary><span class="accordion-title">已保存的人工修改</span><span class="accordion-meta">${cells.length+subjects.length+metadata.length} 处</span></summary><p class="help">撤回后从原始识别结果重新运行修复；历史版本与修改证据保留。</p>${cellItems}${subjectItems}${metadataItems}</details>`;
}
const MAX_VISIBLE_LOG_EVENTS=500;
function logTime(value){const date=new Date(value);return Number.isNaN(date.getTime())?'—':date.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'})}
function taskLogHTML(job=state.detail?.job){const running=active.has(job?.state);return `<details class="task-log" ${running?'open':''}><summary class="task-log-summary"><span class="accordion-title">处理日志</span><span class="accordion-meta" id="task-log-count">${running?'处理中 · ':''}${Math.min(state.detail?.events?.length||0,MAX_VISIBLE_LOG_EVENTS)} 条</span></summary><div class="task-log-content"><div class="task-log-header"><h3>北京时间 · ${running?'自动更新':'处理记录已保留'}</h3><button type="button" class="quiet-button" id="task-log-follow" aria-pressed="${state.logFollow}">${state.logFollow?'跟随最新':'跟随最新日志'}</button></div><span class="task-log-current" id="task-log-current" role="status" aria-live="polite"></span><div id="task-log-scroll" class="task-log-scroll" role="log" aria-label="任务处理日志" aria-live="off" tabindex="0"><ol id="task-log-lines" class="task-log-lines"></ol></div></div></details>`}
function taskLogEventHTML(event){return `<li data-log-seq="${esc(event.seq)}"><time datetime="${esc(event.created_at)}">${esc(logTime(event.created_at))}</time><span class="task-log-version">V${esc(event.revision)}</span><span class="task-log-message">${esc(event.message)}</span></li>`}
function rememberTaskLog(){const box=$('#task-log-scroll');if(box)state.logScrollTop=box.scrollTop}
function updateTaskLog(job=state.detail?.job,restoreTop=null){
 const box=$('#task-log-scroll'),list=$('#task-log-lines');if(!box||!list)return;
 const events=(state.detail?.events||[]).slice(-MAX_VISIBLE_LOG_EVENTS);
 const previousTop=restoreTop??box.scrollTop;
 // Keep existing nodes while appending so selecting text or reading older
 // messages is not interrupted by a progress poll.
 const wanted=new Set(events.map(event=>String(event.seq)));
 const oldRows=[...list.children];
 const anchor=!state.logFollow&&restoreTop===null?oldRows.find(row=>wanted.has(row.dataset.logSeq)):null;
 const anchorTop=anchor?anchor.getBoundingClientRect().top-box.getBoundingClientRect().top:null;
 for(const row of [...list.children])if(!wanted.has(row.dataset.logSeq))row.remove();
 const existing=new Set([...list.children].map(row=>row.dataset.logSeq));
 const additions=events.filter(event=>!existing.has(String(event.seq)));
 if(additions.length)list.insertAdjacentHTML('beforeend',additions.map(taskLogEventHTML).join(''));
 const current=$('#task-log-current');if(current&&job){const text=job.progress||job.status_label||'等待处理';if(current.textContent!==text)current.textContent=text}
 const count=$('#task-log-count');if(count)count.textContent=`${active.has(job?.state)?'处理中 · ':''}${events.length} 条`;
 const follow=$('#task-log-follow');if(follow){follow.textContent=state.logFollow?'正在跟随最新':'跟随最新日志';follow.setAttribute('aria-pressed',String(state.logFollow))}
 // Preserve the same content position when the 500-row limit removes older
 // rows, including wrapped messages and browsers with native scroll anchoring.
 if(state.logFollow)box.scrollTop=box.scrollHeight;
 else if(anchor)box.scrollTop+=anchor.getBoundingClientRect().top-box.getBoundingClientRect().top-anchorTop;
 else box.scrollTop=restoreTop===null&&oldRows.length?0:previousTop;
 state.logScrollTop=box.scrollTop;
}
function bindTaskLog(){
 const box=$('#task-log-scroll');if(!box)return;
 updateTaskLog(state.detail?.job,state.logScrollTop);
 box.addEventListener('scroll',()=>{state.logScrollTop=box.scrollTop;state.logFollow=box.scrollHeight-box.clientHeight-box.scrollTop<24;const follow=$('#task-log-follow');if(follow){follow.textContent=state.logFollow?'正在跟随最新':'跟随最新日志';follow.setAttribute('aria-pressed',String(state.logFollow))}},{passive:true});
 $('#task-log-follow')?.addEventListener('click',()=>{state.logFollow=!state.logFollow;updateTaskLog()});
}
function updateDetailProgress(job){
 const meta=$('#detail-job-meta');if(meta)meta.textContent=`${job.id.slice(0,12)} · 版本 ${job.revision||'—'}${active.has(job.state)?' · '+job.progress:''}`;
 const progress=$('#processing-progress');if(progress)progress.textContent=job.progress+'。可返回列表继续添加任务，当前处理会在后台继续。';
}
function mergeTaskEvents(latest){
 const events=new Map((state.detail.events||[]).map(event=>[event.seq,event]));
 for(const event of latest.events||[])events.set(event.seq,event);
 state.detail.events=[...events.values()].sort((a,b)=>a.seq-b.seq).slice(-MAX_VISIBLE_LOG_EVENTS);
 state.detail.event_cursor=latest.event_cursor;
 updateTaskLog(latest.job);
}
function renderDetail(){rememberTaskLog();const d=state.detail,j=d.job;state.scope=state.scope||d.scopes?.[0]||'basic';if(!['basic',...(d.scopes||[])].includes(state.scope))state.scope=d.scopes?.[0]||'basic';const ix=indexes(d),issueCount=unifiedDiagnostics(d).length;document.title=j.filename+' · 财报OCR';const tables=d.tables.map((t,i)=>({t,i})).filter(({t})=>t.scope===state.scope);const displayError=j.error?errorDisplay(j.error):null;$('#app').innerHTML=`<header class="appbar detail-appbar"><a class="brand" href="/"><span class="brand-mark" aria-hidden="true"><i></i><i></i><i></i></span><span class="brandname">财报OCR</span></a><div class="report-identity"><a class="back-link" href="/">全部报告</a><span class="identity-rule" aria-hidden="true"></span><div class="report-identity-text"><h1 title="${esc(j.filename)}">${esc(j.filename)}</h1><span id="detail-job-meta" class="mono">任务 ${j.id.slice(0,12)} · 版本 ${j.revision||'—'}${active.has(j.state)?' · '+esc(j.progress):''}</span></div>${badge(j)}</div><div class="toolbar-actions report-actions"><span id="dirty-count" class="toolbar-dirty" ${dirty()?'':'hidden'}>${dirty()?dirty()+' 处待提交':''}</span><a class="button quiet-button" id="view-source" href="${sourceURL(state.sourcePage||1)}" target="_blank" rel="noopener">原文 PDF</a>${d.initial_markdown_available?`<a class="button quiet-button" id="view-initial-markdown" title="查看 MinerU 原始识别文本" href="/api/jobs/${jobId}/source.md/preview" target="_blank" rel="noopener">OCR 原文</a>`:''}<button id="back-top" class="quiet-button" type="button">${issueCount?`查看问题 (${issueCount})`:'校验结果'}</button><button id="revalidate" class="primary" ${active.has(j.state)||!d.tables.length||state.submitting||state.conflict?'disabled':''}>${dirty()?'保存并重校验':'重新校验'}</button>${downloadButton(j,'download-main')}</div></header><main class="review-layout"><aside class="report-rail" aria-label="报表目录"><div class="rail-block"><span class="rail-label">报告口径</span><div class="scope-list">${[...(d.scopes||[]),'basic'].map(s=>`<button class="scope-button ${state.scope===s?'active':''}" data-scope="${esc(s)}" aria-pressed="${state.scope===s}">${scopes[s]||'报表基本信息'}</button>`).join('')}</div></div><div class="rail-block report-index"><span class="rail-label">报表目录</span>${tables.length?`<nav class="sheet-nav" aria-label="当前口径的报表">${tables.map(({t,i})=>`<a href="#sheet-${i}"><span class="nav-mark" aria-hidden="true"></span><span>${esc(t.title)}${t.subtype!=='main'&&!t.sections?`<small>${esc(t.subtype_label)}</small>`:''}</span></a>`).join('')}</nav>`:`<p class="rail-empty">${state.scope==='basic'?'基本信息在右侧校核。':'当前口径暂无已识别报表。'}</p>`}</div><div class="rail-status"><span class="rail-label">任务状态</span>${badge(j)}<span class="rail-revision">第 ${j.revision||1} 版</span></div></aside><section class="review-main" aria-label="报表校核画布">${displayError?`<div class="errorbox"><strong>${esc(displayError.title)}</strong> · ${esc(displayError.message)}</div>`:''}${j.state==='staged'?`<section class="processing staged-waiting"><h2>任务已加入待开始队列</h2><span class="help">返回任务列表并点击“开始待处理任务”后，才会启动 PDF 处理。</span></section>`:active.has(j.state)?`<section class="processing"><h2>${esc(j.status_label)}</h2><span class="help" id="processing-progress">${esc(j.progress)}。可返回任务列表继续添加报告。</span><div class="progress-track"></div></section>`:''}${missingTablesHTML(d)}${reviewStatusHTML(d)}${d.tables.length?draftBar():''}<div class="sheet-context"><div><span class="rail-label">当前查看</span><strong>${scopes[state.scope]||'报表基本信息'}</strong></div><div class="legend"><span><i class="swatch"></i>待核实</span><span><i class="swatch repaired"></i>系统修复</span><span><i class="swatch edited"></i>已编辑</span></div></div>${state.scope==='basic'&&d.tables.length?basicHTML(d):tables.length?tables.map(({t,i})=>tableHTML(t,i,ix,d)).join(''):`<div class="empty report-empty"><span class="empty-mark" aria-hidden="true">⌁</span><b>${active.has(j.state)?'正在整理报表结构':'尚无可显示的报表'}</b><span>${active.has(j.state)?'识别完成后，报表会显示在这里。':'请查看右侧待确认事项，或对照原 PDF 调整页码后重新识别。'}</span></div>`}<p class="footer-note">金额输入沿用源报表单位；导出统一为元。原 PDF、页码与校准版本均保留。</p></section><aside class="review-inspector" aria-label="校验与原文证据"><div class="inspector-heading"><div><span class="rail-label">证据与校验</span><h2>复核面板</h2></div><span class="inspector-mark" aria-hidden="true">⌖</span></div>${diagnosticsHTML(d)}${sourcePreviewHTML(d,tables)}${validationDependenciesHTML(d)}${taskLogHTML(j)}${d.tables.length?repairHTML(d):''}${warningHTML(d)}${retainedTablesHTML(d)}${savedReviewHTML(d)}${!active.has(j.state)?`<details class="repair-log retry-panel" id="retry-config" ${d.needs_page_input||d.needs_scope_confirmation?'open':''}><summary><span class="accordion-title">重新识别与页码</span><span class="accordion-meta">${d.page_count?esc(d.page_count)+' 页':''}</span></summary><p class="help">重新识别会创建新版本；旧版本与修改记录会保留。</p><div class="panel-body">${configForm()}<button class="primary" id="retry">加入重新识别队列</button></div></details>`:''}</aside></main>`;
 const brandLink=$('.detail-appbar .brand');if(brandLink){brandLink.setAttribute('aria-label','财报OCR');brandLink.querySelector('.brandname').textContent='财报OCR'}
 bindDetail();bindTaskLog();if($('#primary-scope'))bindConfig(j.config?.ui);if(state.submitting)freezeReviewControls();}
function bindDetail(){
 $('#fill-main-pages')?.addEventListener('click',()=>{const panel=$('#retry-config');if(panel){panel.open=true;panel.scrollIntoView({behavior:'smooth',block:'start'});$('[data-range="primary"][data-kind="main"]')?.focus()}});
 for(const b of $$('[data-scope]'))b.addEventListener('click',()=>{state.scope=b.dataset.scope;renderDetail()});
 const sourcePreview=$('#source-preview');sourcePreview?.addEventListener('toggle',()=>{if(sourcePreview.open){const frame=$('#source-frame');if(frame?.dataset.src)frame.src=frame.dataset.src}});$('#back-top').addEventListener('click',()=>($('#diagnostics')||$('.review-main')).scrollIntoView({behavior:'smooth',block:'start'}));
 for(const b of $$('[data-fold-table]'))b.addEventListener('click',()=>{const id=b.dataset.foldTable,y=window.scrollY;state.foldShowAll.has(id)?state.foldShowAll.delete(id):state.foldShowAll.add(id);renderDetail();window.scrollTo(0,y)});
 for(const el of $$('[data-cell]')){
  el.addEventListener('input',()=>{const id=el.dataset.cell,original=String(findCell(id)?.cell.value??'');if(el.value===original)state.drafts.delete(id);else state.drafts.set(id,el.value);state.reset.delete(id);el.parentElement.classList.toggle('edited',state.drafts.has(id));draftChanged()});
  el.addEventListener('focus',()=>syncSourcePage(findCell(el.dataset.cell)?.cell.page));
 }
 const subjectRows=new Map();for(const table of presentationTables())for(const row of table.rows||[])for(const id of row.subject_ids||[])if(!subjectRows.has(id))subjectRows.set(id,{table,row});
 for(const el of $$('[data-subject]')){
  el.addEventListener('input',()=>{
   const match=subjectRows.get(el.dataset.subject);if(!match)return;
   const value=el.value,ids=match.row.subject_ids||[];
   for(const id of ids){if(value===match.row.subject)state.subjectDrafts.delete(id);else state.subjectDrafts.set(id,value);state.resetSubjects.delete(id)}
   // A source row can appear in more than one presentation section. Keep its
   // visible editors aligned without rebuilding the table (or losing focus).
   for(const input of $$('[data-subject]'))if((subjectRows.get(input.dataset.subject)?.row.subject_ids||[]).some(id=>ids.includes(id))){input.value=value;const error=subjectError(value);input.setCustomValidity?.(error);input.setAttribute?.('aria-invalid',String(!!error));input.parentElement.classList.toggle('edited',ids.some(id=>state.subjectDrafts.has(id)));input.parentElement.classList.toggle('invalid',!!error);const message=input.parentElement.querySelector?.('.subject-error');if(message){message.textContent=error;message.hidden=!error}}
   draftChanged();
  });
  el.addEventListener('focus',()=>{const match=subjectRows.get(el.dataset.subject);syncSourcePage(Object.values(match?.row.cells||{})[0]?.page||match?.table.pages?.[0])});
 }
 for(const el of $$('[data-meta],[data-meta-page]'))el.addEventListener('input',()=>{const field=el.dataset.meta||el.dataset.metaPage,value=$(`[data-meta="${field}"]`).value,page=Number($(`[data-meta-page="${field}"]`).value)||null,old=state.detail.basic_info[field]||'';if(value===old)state.meta.delete(field);else state.meta.set(field,{field,value,original_pdf_page_no:page});state.resetMeta.delete(field);draftChanged()});
 $('#discard')?.addEventListener('click',()=>{clearDrafts();renderDetail();toast('未提交修改已撤销')});
 for(const b of $$('[data-diagnostic]'))b.addEventListener('click',()=>{const issue=unifiedDiagnostics(state.detail)[Number(b.dataset.diagnostic)]?.issue;if(issue)locate(issue.suspect_cells||[],issue)});
 for(const b of $$('[data-dependency-locate]'))b.addEventListener('click',()=>locate([b.dataset.dependencyLocate]));
 for(const b of $$('[data-repair]'))b.addEventListener('click',()=>locate([state.detail.repair_logs[Number(b.dataset.repair)].cell_id]));
 for(const b of $$('[data-subject-repair]'))b.addEventListener('click',()=>{const issue=state.detail.subject_repair_logs[Number(b.dataset.subjectRepair)];if(issue)locate([],issue)});
 for(const b of $$('[data-reset-cell]'))b.addEventListener('click',()=>{const id=b.dataset.resetCell;state.reset.has(id)?state.reset.delete(id):state.reset.add(id);state.drafts.delete(id);renderDetail()});
 for(const b of $$('[data-reset-subject]'))b.addEventListener('click',()=>{const ids=findSubject(b.dataset.resetSubject)?.row.subject_ids||[b.dataset.resetSubject],cancel=state.resetSubjects.has(b.dataset.resetSubject);for(const id of ids){if((state.detail.manual_subjects||[]).includes(id))cancel?state.resetSubjects.delete(id):state.resetSubjects.add(id);state.subjectDrafts.delete(id)}renderDetail()});
 for(const b of $$('[data-reset-meta]'))b.addEventListener('click',()=>{const field=b.dataset.resetMeta;state.resetMeta.has(field)?state.resetMeta.delete(field):state.resetMeta.add(field);state.meta.delete(field);renderDetail()});
 $('#revalidate').addEventListener('click',revalidate);
 $('#retry')?.addEventListener('click',async()=>{if(dirty()){toast('请先提交或撤销当前修改');return}try{await post(`/api/jobs/${jobId}/retry`,{base_revision:state.detail.job.requested_revision,config:readConfig()});await refreshDetail(true);toast('重新识别任务已加入队列')}catch(e){toast(e.message)}});
}
function presentationTables(d=state.detail){
 const result=[...(d?.validation_dependencies||[])];
 for(const root of d?.tables||[]){
  const visit=(table,parent)=>{const shown={...table,id:table.id||parent.id,title:table.title||parent.title,scope:table.scope||parent.scope,kind:table.kind||parent.kind};if(table.sections)for(const section of table.sections)visit(section,shown);else result.push(shown)};
  visit(root,root);
 }
 return result;
}
function findCell(id,d=state.detail){for(const table of presentationTables(d))for(const row of table.rows||[])for(const cell of Object.values(row.cells||{}))if(cell.id===id)return {table,row,cell};return null}
function findSubject(id,d=state.detail){for(const table of presentationTables(d))for(const row of table.rows||[])if((row.subject_ids||[]).includes(id))return {table,row};return null}
function matchingIssueRows(issue,d=state.detail){
 const ids=new Set([...(issue.subject_ids||[]),...(issue.row_ids||[]),issue.row_id,issue.metadata?.row_id].filter(Boolean));
 const cells=new Set(issue.suspect_cells||[]),subject=issue.subject||issue.metadata?.subject,scope=issueScope(issue),kind=issueKind(issue),matches=[];
 for(const table of presentationTables(d))for(const [index,row] of (table.rows||[]).entries()){
  const direct=(row.subject_ids||[]).some(id=>ids.has(id))||ids.has(row.id)||Object.values(row.cells||{}).some(cell=>cells.has(cell.id)&&!cell.validation_dependency);
  if(direct||(subject&&row.subject===subject&&(!scope||table.scope===scope)&&(!kind||table.kind===kind)))matches.push({table,row,index});
 }
 return matches;
}
function revealTarget(node){
 for(let parent=node;parent;parent=parent.parentElement){if(parent.tagName==='DETAILS')parent.open=true;if(parent.tagName==='TR')parent.hidden=false}
 node.classList.add('target');
}
function locate(ids,issue={}){
 let matches=ids.map(id=>findCell(id)).filter(Boolean);
 if(!matches.length)matches=matchingIssueRows(issue);
 if(!matches.length){const scope=issueScope(issue),kind=issueKind(issue);const table=presentationTables().find(t=>(!scope||t.scope===scope)&&(!kind||t.kind===kind));if(table?.rows?.length&&(scope||kind))matches=[{table,row:table.rows[0],index:0}]}
 if(!matches.length){toast('此问题暂无对应的表格行，请打开原 PDF 核对');return}
 const firstMatch=matches[0];state.scope=firstMatch.table.scope;state.sourcePage=firstMatch.cell?.page||firstMatch.table.pages?.[0]||state.sourcePage;
 for(const match of matches)state.foldShowAll.add(match.table.id);
 renderDetail();
 const cells=$$('[data-cell],[data-cell-view]').filter(el=>ids.includes(el.dataset.cell||el.dataset.cellView));
 const rowKeys=new Set(matches.map(match=>rowViewKey(match.table,match.row,match.index??match.table.rows.indexOf(match.row))));
 const rows=$$('[data-row-view]').filter(el=>rowKeys.has(el.dataset.rowView));
 const targets=cells.length?cells:rows;targets.forEach(revealTarget);
 const first=targets[0];if(first){first.scrollIntoView({behavior:'smooth',block:'center',inline:'center'});(first.matches('input')?first:first.querySelector('input')||first).focus({preventScroll:true});syncSourcePage(firstMatch.cell?.page||firstMatch.table.pages?.[0]||issue.pages?.[0])}
}
function clearDrafts(){state.drafts.clear();state.subjectDrafts.clear();state.meta.clear();state.reset.clear();state.resetSubjects.clear();state.resetMeta.clear()}
function draftChanged(){const n=dirty(),count=$('#dirty-count');if(count){count.textContent=n?`${n} 处待提交`:'';count.hidden=!n}const button=$('#revalidate');if(button)button.textContent=n?'保存并重校验':'重新校验';const summary=$('#draft-summary');if(summary)summary.textContent=draftSummary();const bar=$('#editing-bar');if(bar){bar.classList.toggle('is-dirty',n>0);bar.classList.toggle('is-clean',!n)}const discard=$('#discard');if(discard)discard.hidden=!n}
function freezeReviewControls(){for(const el of $$('[data-cell],[data-subject],[data-meta],[data-meta-page],[data-reset-cell],[data-reset-subject],[data-reset-meta],[data-fold-table],#discard,#retry,#revalidate'))el.disabled=true}
function submittedReview(){return {base_revision:state.detail.job.requested_revision,edits:[...state.drafts].map(([cell_id,value])=>({cell_id,value})),subject_overrides:[...state.subjectDrafts].map(([row_id,value])=>({row_id,value})),metadata:[...state.meta.values()].map(value=>({...value})),reset_cells:[...state.reset],reset_subjects:[...state.resetSubjects],reset_metadata:[...state.resetMeta]}}
function clearSubmittedReview(sent){for(const edit of sent.edits)if(state.drafts.get(edit.cell_id)===edit.value)state.drafts.delete(edit.cell_id);for(const edit of sent.subject_overrides||[])if(state.subjectDrafts.get(edit.row_id)===edit.value)state.subjectDrafts.delete(edit.row_id);for(const edit of sent.metadata)if(JSON.stringify(state.meta.get(edit.field))===JSON.stringify(edit))state.meta.delete(edit.field);for(const id of sent.reset_cells)state.reset.delete(id);for(const id of sent.reset_subjects||[])state.resetSubjects.delete(id);for(const field of sent.reset_metadata)state.resetMeta.delete(field)}
async function revalidate(){
 if(state.submitting)return;if(state.conflict){toast('任务版本已更新，请保留修改并刷新核对');return;}
 for(const [row_id,value] of state.subjectDrafts){const error=subjectError(value);if(error){toast(error);locate([],{row_id});return}}
 const sent=submittedReview();state.submitting=true;++state.detailRequest;freezeReviewControls();
 try{await post(`/api/jobs/${jobId}/revalidate`,sent);clearSubmittedReview(sent);
  if(dirty()){state.conflict=true;toast('重校验已提交；提交期间新增的修改已保留，请刷新核对新版本后再提交');return}
  await refreshDetail(true);toast('重校验已加入队列；通过后自动生成 XLS，未通过不会开放下载');
 }catch(e){toast(e.message)}finally{state.submitting=false;renderDetail()}
}
async function refreshDetail(force=false){
 const request=++state.detailRequest;
 if(!state.detail||force){const full=await api(`/api/jobs/${jobId}`);if(request!==state.detailRequest)return;state.detail=full;state.conflict=false;renderDetail();return}
 const latest=await api(`/api/jobs/${jobId}/state?after_event=${state.detail.event_cursor||0}`);
 if(request!==state.detailRequest)return;
 mergeTaskEvents(latest);
 const changed=latest.content_version!==state.detail.content_version;
 const revisionChanged=latest.job.revision!==state.detail.job.revision||latest.job.requested_revision!==state.detail.job.requested_revision;
 if(dirty()&&(changed||revisionChanged)){if(!state.conflict)toast('任务版本已更新，请保留修改并刷新核对');state.conflict=true;$('#revalidate').disabled=true;return}
 if(changed){const full=await api(`/api/jobs/${jobId}`);if(request!==state.detailRequest)return;if(dirty()){if(!state.conflict)toast('任务版本已更新，请保留修改并刷新核对');state.conflict=true;$('#revalidate').disabled=true;return}state.detail=full;state.conflict=false;renderDetail();return}
 state.conflict=false;
 const repaint=revisionChanged||latest.job.state!==state.detail.job.state;
 state.detail.job=latest.job;
 if(repaint)renderDetail();else updateDetailProgress(latest.job);
}
async function tick(){if(state.polling||state.submitting||document.hidden)return;state.polling=true;try{if(jobId)await refreshDetail();else{const refreshed=await pollClearStatus();if(!state.clearing&&!refreshed)await loadJobs()}}catch(e){toast(e.message)}finally{state.polling=false}}
window.addEventListener('beforeunload',e=>{if(dirty()){e.preventDefault();e.returnValue=''}});
(async()=>{try{state.session=await api('/api/session');if(jobId)await refreshDetail(true);else home();setInterval(tick,2200)}catch(e){$('#app').innerHTML=`<div class="shell"><div class="errorbox">${esc(e.message)}</div><a href="/">返回工作台</a></div>`}})();

function groupFourMainStatements(){
 const nav=$('.sheet-nav');if(!nav)return;
 const mainKinds=new Set(['balance_sheet','income_statement','cash_flow','equity_changes']);
 const sheets=$$('.sheet');
 const main=sheets.filter(el=>mainKinds.has(state.detail.tables[Number(el.id.slice(6))]?.kind));
 if(!main.length)return;
 const group=document.createElement('section');group.className='main-statement-group';group.id='four-main-statements';
 group.innerHTML='<div class="main-statement-heading"><h2>四大主表</h2><span>资产负债表 · 利润表 · 现金流量表 · 所有者权益变动表</span></div>';
 main[0].before(group);main.forEach(el=>group.append(el));
 const links=[...nav.querySelectorAll('a')];nav.innerHTML='';
 const groupLink=document.createElement('a');groupLink.href='#four-main-statements';groupLink.textContent='四大主表';nav.append(groupLink);
 const mainIds=new Set(main.map(el=>'#'+el.id));
 links.filter(link=>!mainIds.has(link.getAttribute('href'))).forEach(link=>nav.append(link));
}
