'use strict';
// TriWords v1.2: no AI keys in the browser. All writes require a signed login cookie.
const state={tab:'today',lang:'all',date:'',selected:0,revealed:false,readingRevealed:false,studyComplete:false,words:[],stats:null,q:'',bookmarked:false,page:0,libraryStatus:'active',libraryMode:'all',librarySort:'newest',libraryEditing:false,selectedWordIds:new Set(),selectedPendingIds:new Set(),bulkMode:'focus',reviewLoading:false,reviewWaitingForSync:false,reviewBatchSize:50,focusPercent:80,graduationNotice:null,speed:Number(localStorage.getItem('speechSpeed')||'0.88'),editId:null,bulkResult:null,bulkJob:null,bulkGenerationCount:50};
// In-memory GET cache: avoid repeated network trips when switching tabs.
const pageCache=new Map();
let dashboardCache=null;
let dashboardInflight=null;
let reloadSequence=0;
let cacheEpoch=0;
const CACHE_MS=30000;
// v0.2.3: optimistic card advance with a durable, idempotent review outbox.
// Network writes are serialized in the background; a reload restores unsent ratings.
const REVIEW_OUTBOX_KEY='triwords.review-outbox.v1';
const ratedTodayByDate=new Map();
const ratedReviewSession=new Set();
let loggedIn=false;
let reviewFlushing=false;
let reviewSyncError='';
function loadReviewOutbox(){
 try{
   const raw=JSON.parse(localStorage.getItem(REVIEW_OUTBOX_KEY)||'[]');
   return Array.isArray(raw)?raw.filter(item=>item && typeof item.word_id==='string' &&
      ['again','hard','good','easy'].includes(item.rating) &&
      typeof item.request_id==='string' && item.request_id.length>0).slice(0,500):[];
 }catch{return []}
}
let reviewOutbox=loadReviewOutbox();
// Suppress unsent ratings from the due list after a browser reload.
for(const item of reviewOutbox)ratedReviewSession.add(item.word_id);
function persistReviewOutbox(){
 try{localStorage.setItem(REVIEW_OUTBOX_KEY,JSON.stringify(reviewOutbox));return true}
 catch{return false}
}
function todayRated(){
 if(!ratedTodayByDate.has(state.date))ratedTodayByDate.set(state.date,new Set());
 return ratedTodayByDate.get(state.date);
}
function updateReviewSyncStatus(){
 const panel=$('sync-panel');if(!panel)return;
 panel.hidden=!reviewOutbox.length;
 if(!reviewOutbox.length)return;
 $('sync-message').textContent=reviewSyncError
   ?`${reviewOutbox.length} 筆評分尚未同步：${reviewSyncError}。資料已暫存在這個裝置。`
   :`正在背景儲存 ${reviewOutbox.length} 筆評分，可繼續學習。`;
 $('retry-review-sync').hidden=!reviewSyncError;
}
async function flushReviewOutbox(){
 if(reviewFlushing||!reviewOutbox.length||!loggedIn)return;
 reviewFlushing=true;
 reviewSyncError='';updateReviewSyncStatus();
 try{
   while(reviewOutbox.length && loggedIn){
     // Keep request_id unchanged across network failures / browser reloads.
     const entry=reviewOutbox[0];
     try{const result=await api('/api/review',{method:'POST',body:JSON.stringify(entry)});
       if(result.graduated){
         state.graduationNotice={id:result.word_id,term:result.term};
         if(state.stats)state.stats={...state.stats,graduation_pending_count:(state.stats.graduation_pending_count||0)+1};
         toast(`「${result.term}」已由重點轉為一般複習；可選擇加入已認識字庫。`);
         if(['today','review','library'].includes(state.tab))render();
       }
     }catch(err){reviewSyncError=err.message||'連線失敗';break}
     reviewOutbox.shift();persistReviewOutbox();updateReviewSyncStatus();
   }
 }finally{reviewFlushing=false;updateReviewSyncStatus();if(state.reviewWaitingForSync && !reviewOutbox.length && state.tab==='review')void fetchMoreReviews()}
}
function enqueueRating(w,rating){
 const entry={word_id:w.id,rating,source:state.tab==='review'?'review':'today',request_id:crypto.randomUUID()};
 reviewOutbox.push(entry);
 if(!persistReviewOutbox()){
   reviewOutbox.pop();
   toast('無法儲存待同步評分。請檢查瀏覽器是否允許本機儲存，暫時未提交評分。');
   return false;
 }
 updateReviewSyncStatus();
 return true;
}
function rateAndAdvance(rating){
 const w=state.words[state.selected];
 if(!w || !['today','review'].includes(state.tab))return;
 // Persist locally BEFORE changing cards; never claim the server has saved yet.
 if(!enqueueRating(w,rating))return;
 ratedReviewSession.add(w.id); // Hide just-rated cards from a concurrently reloaded due list.
 invalidateReadCache();
 ++reloadSequence; // An older GET must not restore the card just rated.
 if(state.tab==='review'){
   ratedReviewSession.add(w.id);
   state.words=state.words.filter(item=>item.id!==w.id);
   state.selected=Math.min(state.selected,Math.max(0,state.words.length-1));
   if(state.stats && typeof state.stats.due_reviews==='number'){
     const category=w.review_mode==='focus'?'focus_due':'normal_due';
     state.stats={...state.stats,due_reviews:Math.max(0,state.stats.due_reviews-1),[category]:Math.max(0,(state.stats[category]||0)-1),review_done_today:(state.stats.review_done_today||0)+1};
   }
 }else{
   const rated=todayRated();rated.add(w.id);
   let next=state.words.findIndex((item,i)=>i>state.selected && !rated.has(item.id));
   if(next<0)next=state.words.findIndex(item=>!rated.has(item.id));
   if(next<0)state.studyComplete=true;
   else state.selected=next;
 }
 state.revealed=false;state.readingRevealed=false;
 render();                 // Synchronous: display the next word immediately.
 void flushReviewOutbox(); // Do NOT await Vercel / Turso here.
 if(state.tab==='review' && !state.words.length)void fetchMoreReviews();
}

window.addEventListener('online',()=>{void flushReviewOutbox()});
document.addEventListener('visibilitychange',()=>{
 if(!document.hidden)void flushReviewOutbox();
});
function invalidateReadCache(){cacheEpoch++;pageCache.clear();dashboardCache=null;dashboardInflight=null;}
const $=id=>document.getElementById(id);
const esc=v=>String(v??'').replace(/[&<>"']/g,s=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[s]));
const langNames={en:'English',ja:'日本語',es:'Español'};
const speechCodes={en:'en-US',ja:'ja-JP',es:'es-ES'};
let noticeTimeout;
function toast(message){const n=$('notice');n.textContent=message;n.hidden=false;clearTimeout(noticeTimeout);noticeTimeout=setTimeout(()=>n.hidden=true,8000)}
async function api(url,options={}){
 let response;try{response=await fetch(url,{...options,credentials:'same-origin',headers:{'Content-Type':'application/json',...(options.headers||{})}})}
 catch{throw new Error('無法連接伺服器，請檢查網絡。')}
 let body={};try{body=await response.json()}catch{}
 if(response.status===401){showLogin();throw new Error(body.detail||'登入已過期')}
 if(!response.ok){const detail=body.detail;throw new Error(typeof detail==='string'?detail:(detail?.message||`伺服器錯誤 ${response.status}`))}
 // After adding, editing, reviewing, bookmarking or generating vocabulary,
 // do not keep showing any previously cached pages or counters.
 if(options.method && options.method.toUpperCase()!=='GET')invalidateReadCache();
 return body;
}
function showLogin(){loggedIn=false;$('shell').hidden=true;$('login').hidden=false;$('password').value=''}
function showApp(){loggedIn=true;$('login').hidden=true;$('shell').hidden=false;updateReviewSyncStatus()}
async function init(){try{const me=await api('/api/me');state.date=me.today;$('date-label').textContent=me.today;showApp();void flushReviewOutbox();await reload()}catch(err){showLogin();if(!String(err.message).includes('請先登入'))toast(err.message)}}
$('login-form').addEventListener('submit',async e=>{e.preventDefault();const btn=e.target.querySelector('button');btn.disabled=true;try{await api('/api/login',{method:'POST',body:JSON.stringify({password:$('password').value})});await init()}catch(err){alert(err.message)}finally{btn.disabled=false}});
function filters(){return `<div class="lang-tabs">${[['all','全部'],['en','英語'],['ja','日語'],['es','西班牙語']].map(([key,label])=>`<button type="button" class="chip ${state.lang===key?'selected':''}" data-lang="${key}">${label}</button>`).join('')}</div>`}
function heading(title,sub,right=''){return `<div class="page-heading"><div><h1>${esc(title)}</h1><p class="small muted">${esc(sub)}</p></div>${right}</div>`}
function summary(){
 const s=state.stats||{new_words:0,focus_due:0,normal_due:0,sleeping:0,pending:0,graduation_pending_count:0};
 const figures=[['今日新詞',s.new_words],['重點待複習',s.focus_due],['一般待複習',s.normal_due],['休眠詞彙',s.sleeping],['待 AI 補全',s.pending],['待確認畢業',s.graduation_pending_count]];
 return `<div class="stats v11-flat-stats" aria-label="詞彙統計">${figures.map(([label,value])=>`<div class="stat"><strong>${Number(value||0)}</strong><span>${label}</span></div>`).join('')}</div><button class="v11-text-link" data-view-graduates="1">查看待確認畢業詞彙 →</button>`;
}
function reviewCompactSummary(){
 const s=state.stats||{};
 return `<div class="v11-review-info"><span>重點待複習 <strong>${Number(s.focus_due||0)}</strong></span><span>一般待複習 <strong>${Number(s.normal_due||0)}</strong></span><span>今日已完成 <strong>${Number(s.review_done_today||0)}</strong></span><details class="v11-review-rules"><summary>規則說明</summary><p>每次最多載入50個到期詞彙，按設定比例安排重點與一般詞；完成一批並同步後自動載入下一批，不設每日上限。</p><p>休眠詞及待 AI 補全詞不列入複習。完整數據可在「今日」查看。</p></details></div>`;
}
function modeLabel(w){if(w.status==='deleted')return '已刪除';return w.status==='active'?({focus:'重點',normal:'一般',sleep:'休眠'}[w.review_mode||'normal']||'一般'):w.status==='known'?'已認識':'待補全'}
function graduationBadge(w){return w.graduation_pending&&w.status==='active'?'<span class="tag graduation-tag">建議畢業</span>':''}
function graduationActions(w){if(!w.graduation_pending||w.status!=='active')return '';return `<div class="graduation-actions"><span class="small muted">已自動轉入一般複習，是否加入已認識字庫？</span><button class="primary" data-graduation="known" data-graduation-id="${esc(w.id)}">加入已認識</button><button class="outline" data-graduation="keep" data-graduation-id="${esc(w.id)}">保留一般複習</button></div>`}
function graduationNotice(){const n=state.graduationNotice;if(!n)return '';return `<section class="graduation-notice"><div class="line-between"><div><strong>建議畢業：${esc(n.term)}</strong><p class="small muted">已自動轉為一般複習；請決定是否退出後續複習。</p></div><span class="tag graduation-tag">建議畢業</span></div><div class="graduation-actions"><button class="primary" data-graduation="known" data-graduation-id="${esc(n.id)}">加入已認識</button><button class="outline" data-graduation="keep" data-graduation-id="${esc(n.id)}">保留一般複習</button><button class="secondary" data-dismiss-graduation="1">稍後決定</button></div></section>`}
function score(w,showMode=true){if(w.status==='deleted')return '<p class="small muted">已移至回收區，不再進入複習；可選取還原。</p>';if(w.status==='pending')return '<p class="small muted">待補全，尚未進入複習</p>';if(w.status==='known')return '<p class="mastery-label">✓ 已認識 · 不再排程複習</p>';return `${showMode?`<div class="small muted">複習模式：${modeLabel(w)}${w.review_mode==='sleep'?'（到期日照常推進）':''}</div>`:''}<div class="mastery-line"><span>熟習指數</span><strong>${Number(w.mastery_percent||0)}%</strong></div><div class="mastery-track"><div class="mastery-fill" style="width:${Math.min(100,Math.max(0,Number(w.mastery_percent||0)))}%"></div></div>${w.due_date?`<p class="small muted">下次複習：${esc(w.due_date)}</p>`:''}`}
function card(w){
 const mastery=Math.min(100,Math.max(0,Number(w.mastery_percent||0)));
 const filled=Math.floor(mastery/20);
 const memoryBars=Array.from({length:5},(_,i)=>`<i class="${i<filled?'is-filled':''}"></i>`).join('');
 return `<section class="card flashcard v11-flashcard">
 <div class="v11-card-top"><div class="v11-memory-bars" aria-hidden="true">${memoryBars}</div><div class="v121-card-top-actions"><div class="v11-card-score">熟習指數 <strong>${mastery}%</strong></div><button type="button" class="v121-card-bookmark ${w.bookmarked?'is-bookmarked':''}" data-bookmark="${esc(w.id)}" data-enabled="${w.bookmarked?'false':'true'}" aria-label="${w.bookmarked?'取消收藏':'收藏'} ${esc(w.term)}" aria-pressed="${w.bookmarked?'true':'false'}" title="${w.bookmarked?'取消收藏':'收藏'}">${w.bookmarked?'★':'☆'}</button></div></div>
 <div class="v11-card-center"><div class="v11-language">${esc(langNames[w.language])}${w.level?' · '+esc(w.level):''}</div><h2 class="v11-term">${esc(w.term)}</h2>${graduationBadge(w)}
 <div class="v11-reading-actions">${w.reading?`<button type="button" class="v11-lite-btn" data-reading="1" aria-expanded="${state.readingRevealed}">${state.readingRevealed?'隱藏讀音':'◉ 顯示讀音'}</button>`:''}<button type="button" class="v11-lite-btn" data-speak="term">▷ 朗讀</button></div>
 ${w.reading && state.readingRevealed?`<div class="v11-reading" aria-live="polite">${esc(w.reading)}</div>`:''}</div>
 ${state.revealed?`<div class="v11-answer" aria-live="polite"><strong>${esc(w.meaning_zh)}</strong>${w.part_of_speech?`<p class="small muted">${esc(w.part_of_speech)}</p>`:''}${w.example?`<p class="example">${esc(w.example)}</p>`:''}${w.example_zh?`<p class="translation">${esc(w.example_zh)}</p>`:''}${w.example?'<button class="v11-lite-btn" data-speak="example">▷ 朗讀例句</button>':''}</div>`:''}
 ${graduationActions(w)}
 <button class="v11-answer-toggle" data-reveal="1" aria-expanded="${state.revealed}">${state.revealed?'收起答案與例句':'顯示答案與例句'} <span aria-hidden="true">${state.revealed?'⌃':'⌄'}</span></button>
 <details class="v11-study-details"><summary>學習資料</summary><div class="v11-study-detail-row"><span>複習模式</span><strong>${modeLabel(w)}</strong></div>${w.due_date?`<div class="v11-study-detail-row"><span>下次複習</span><strong>${esc(w.due_date)}</strong></div>`:''}<div class="v11-study-detail-row"><span>熟習指數</span><strong>${mastery}%</strong></div><div class="v11-study-detail-actions"><button class="v11-quiet-btn" data-edit="${esc(w.id)}">編輯</button><button class="v11-quiet-btn" data-known="${esc(w.id)}">已認識</button></div></details>
 </section>${state.revealed?`<div class="v11-rating-buttons" aria-label="評估記憶程度"><button class="v11-rating again" data-rating="again">忘記<span>Again</span></button><button class="v11-rating hard" data-rating="hard">困難<span>Hard</span></button><button class="v11-rating good" data-rating="good">記得<span>Good</span></button><button class="v11-rating easy" data-rating="easy">容易<span>Easy</span></button></div>`:''}`;
}
function cardArea(){if(state.tab==='today' && state.studyComplete)return `<div class="empty">本輪今日新詞已完成。${reviewOutbox.length?'部分評分仍在背景同步。':''}</div><button class="outline wide" data-restart-lesson="1">重新瀏覽今日詞包</button>`;if(!state.words.length)return `<div class="empty">${state.tab==='review'?(state.reviewLoading?'正在載入下一批複習單字…':state.reviewWaitingForSync?'正在同步上一批評分，完成後載入下一批…':'目前沒有到期的單字。'):'這一天尚無可學習的新詞。可以到 GitHub Actions 生成每日詞包。'}${reviewOutbox.length?'（部分評分仍在背景同步）':''}</div>`;state.selected=Math.max(0,Math.min(state.selected,state.words.length-1));const w=state.words[state.selected];return `<div class="toolbar"><span class="small">第 ${state.selected+1} / ${state.words.length} 詞</span><span class="small">${esc(langNames[w.language])}</span></div>${card(w)}<div class="card-nav"><button class="secondary" data-move="-1" ${state.selected===0?'disabled':''}>← 上一詞</button><button class="secondary" data-move="1" ${state.selected>=state.words.length-1?'disabled':''}>下一詞 →</button></div>`}
function libraryItems(){
 if(!state.words.length)return '<div class="empty">這個條件下沒有單字。</div>';
 const nav=`<div class="card-nav"><button class="secondary" data-page="-1" ${state.page===0?'disabled':''}>上一頁</button><button class="secondary" data-page="1" ${state.words.length<100?'disabled':''}>下一頁 →</button></div>`;
 if(state.libraryEditing){
   const rows=state.words.map(w=>`<div class="v11-edit-row"><div><input type="checkbox" class="library-check" data-select-word="${esc(w.id)}" aria-label="選取 ${esc(w.term)}" ${state.selectedWordIds.has(w.id)?'checked':''}/></div><div class="v11-edit-term"><strong>${esc(w.term)}</strong><span class="small muted">${modeLabel(w)}${w.graduation_pending?' · 建議畢業':''}</span></div><div class="v11-edit-mastery">${w.status==='known'?'100%':w.status==='pending'?'—':`${Number(w.mastery_percent||0)}%`}</div><div class="v11-edit-language">${esc(w.language.toUpperCase())}</div></div>`).join('');
   return `<div class="v11-edit-table"><div class="v11-edit-row v11-edit-head"><span>選</span><span>單字</span><span>熟習指數</span><span>語言</span></div>${rows}</div>${nav}`;
 }
 return state.words.map(w=>`<article class="list-card v11-library-card"><div class="line-between"><div class="library-term"><span class="tag light">${esc(langNames[w.language])}</span> <strong class="list-word">${esc(w.term)}</strong>${w.part_of_speech?.trim()?` <span class="tag v121-pos-tag" title="詞性">${esc(w.part_of_speech.trim())}</span>`:''} <span class="tag ${w.review_mode==='focus'?'focus-tag':w.review_mode==='sleep'?'sleep-tag':''}">${modeLabel(w)}</span>${graduationBadge(w)}</div><div class="row-actions"><button class="icon-btn" data-library-speak="${esc(w.id)}" aria-label="朗讀 ${esc(w.term)}">▶</button><button class="icon-btn" data-bookmark="${esc(w.id)}" data-enabled="${w.bookmarked?'false':'true'}" aria-label="收藏 ${esc(w.term)}">${w.bookmarked?'★':'☆'}</button>${w.status==='deleted'?'<span class="tag">回收區</span>':`<button class="secondary" data-edit="${esc(w.id)}">編輯</button>`}</div></div><p class="list-meaning">${esc(w.meaning_zh||'尚未填寫')}</p>${score(w,false)}${graduationActions(w)}<details><summary>讀音及雙語例句</summary><div class="details-body">${esc(w.reading)}<p>${esc(w.example)}</p><p class="muted">${esc(w.example_zh)}</p></div></details></article>`).join('')+nav;
}
function bulkBar(){
 if(!state.libraryEditing)return `<div class="v11-library-edit-entry"><button type="button" class="outline" data-toggle-library-edit="1">進入批量修改模式</button></div>`;
 const size=state.selectedWordIds.size;
 const here=state.words.filter(w=>['active','pending','known','deleted'].includes(w.status));
 const allPageSelected=here.length>0&&here.every(w=>state.selectedWordIds.has(w.id));
 const recycled=state.libraryStatus==='deleted';
 return `<section class="v11-bulk-toolbar" aria-label="批量修改工具列"><div class="v11-bulk-heading"><strong>批量修改模式</strong><span class="small muted">第 ${state.page+1} 頁 · ${size} 詞已選 · 跨頁勾選保留</span><button type="button" class="outline" data-toggle-library-edit="1">退出修改模式</button></div><div class="v11-bulk-actions"><button class="outline" data-select-page="1" ${!here.length?'disabled':''}>${allPageSelected?'取消本頁選取':`全選本頁（${here.length}詞）`}</button><button class="secondary" data-clear-selection="1" ${!size?'disabled':''}>清除所有勾選</button>${recycled?`<button class="primary" data-restore-words="1" ${size?'':'disabled'}>還原已選詞（${size}）</button>`:`<label class="v11-bulk-choice"><span class="visually-hidden">批量操作</span><select id="bulk-review-mode" class="select-input"><option value="focus" ${state.bulkMode==='focus'?'selected':''}>重點複習</option><option value="normal" ${state.bulkMode==='normal'?'selected':''}>一般複習</option><option value="sleep" ${state.bulkMode==='sleep'?'selected':''}>休眠</option><option value="known" ${state.bulkMode==='known'?'selected':''}>已認識</option><option value="delete" ${state.bulkMode==='delete'?'selected':''}>批量刪除（回收區）</option></select></label><button class="${state.bulkMode==='delete'?'secondary':'primary'}" data-apply-review-mode="1" ${size?'':'disabled'}>${state.bulkMode==='delete'?`批量刪除（${size}）`:`批量套用（${size}）`}</button>`}</div></section>`;
}
function librarySortControls(){
 const options=[
  ['newest','最新加入優先'],['oldest','最早加入優先'],
  ['alpha_asc','字母／五十音（A→Z／あ→ん）'],['alpha_desc','字母／五十音（Z→A／ん→あ）'],
  ['mastery_asc','熟習指數：低→高'],['mastery_desc','熟習指數：高→低'],
  ['due_asc','下次複習：最早優先'],['due_desc','下次複習：最晚優先'],
  ['repetitions_asc','複習成功次數：少→多'],['repetitions_desc','複習成功次數：多→少'],
  ['pos_asc','詞性：升序'],['pos_desc','詞性：降序'],
  ['priority','複習模式：重點→一般→休眠'],
 ];
 return `<div class="search-row library-sort-row"><label for="library-sort" class="sort-label">排序方式</label><select id="library-sort" class="select-input">${options.map(([key,label])=>`<option value="${key}" ${state.librarySort===key?'selected':''}>${label}</option>`).join('')}</select><span class="small muted">排序涵蓋全部符合條件的詞彙，再分頁顯示；日語按假名讀音排序。</span></div>`;
}
function bulkGenerationPanel(){
 const job=state.bulkJob;
 const active=job&&['queued','running','cancelling'].includes(job.status);
 const failed=job&&job.status==='failed';
 const labels={queued:'已提交，等待 GitHub 執行',running:'GitHub 正在生成',cancelling:'正在等待本批完成後取消',failed:'工作中斷，可繼續',completed:'已完成',cancelled:'已取消'};
 const status=job?`<div class="bulk-generation-progress" role="status"><strong>${esc(labels[job.status]||job.status)}</strong><span class="small muted"> 已完成 ${Number(job.completed)}/${Number(job.requested)} 詞${job.skipped?` · 跳過 ${Number(job.skipped)} 詞`:''} · 尚餘 ${Number(job.remaining)} 詞</span>${job.error?`<p class="small muted">上次錯誤：${esc(job.error)}</p>`:''}<div class="bulk-generation-job-actions"><button type="button" class="outline" data-bulk-refresh="1">刷新進度</button>${failed?`<button type="button" class="primary" data-bulk-resume="${esc(job.id)}">繼續未完成詞彙</button>`:''}${['queued','running','failed'].includes(job.status)?`<button type="button" class="secondary" data-bulk-cancel="${esc(job.id)}">放棄這次任務</button>`:''}</div></div>`:'';
 const disabled=active||failed||!state.words.length;
 return `<section class="setting-card bulk-generation-panel"><h3>大量生成 · 手動執行</h3><p class="small muted">由你按鈕觸發 GitHub Actions，內部每批10詞。每批通過檢查後立即存入 Turso；失敗時已完成內容不會重做。</p><div class="bulk-generation-controls"><label>本次處理<select class="select-input" id="bulk-generation-count"><option value="10" ${state.bulkGenerationCount===10?'selected':''}>10 詞</option><option value="50" ${state.bulkGenerationCount===50?'selected':''}>50 詞</option><option value="100" ${state.bulkGenerationCount===100?'selected':''}>100 詞</option></select></label><button type="button" class="primary" data-bulk-start="1" ${disabled?'disabled':''}>提交大量生成</button></div>${job?status:'<p class="small muted">目前沒有大量生成紀錄；工作只會由你手動提交，不設自動排程。</p>'}<p class="small muted">提交後可離開頁面，返回時按「刷新進度」。若仍有未完成的工作，請先繼續或取消，不要建立重複工作。</p></section>`;
}
function customPage(){return heading('我的生字','手動保存單字，或存入待補全清單並按鈕生成')+summary()+`<section class="setting-card"><h3>新增生字</h3><form id="custom-form" class="vocab-form"><label>語言<select name="language" class="select-input"><option value="en">英語</option><option value="ja">日語</option><option value="es">西班牙語</option></select></label><label>單字／詞組 <input name="term" required maxlength="120" class="search-input" placeholder="輸入遇上的生字"/></label><label>原句或語境（選填）<textarea name="context_sentence" rows="2" maxlength="1200" placeholder="貼上原句，可讓 AI 更準確理解詞義"></textarea></label><label>錄入方式<select name="mode" id="custom-mode" class="select-input"><option value="ai">AI 補全：先存入我的生字</option><option value="manual">自行填寫：直接加入複習</option></select></label><div id="manual-fields" hidden><label>繁體中文詞義（必填）<textarea name="meaning_zh" rows="2" maxlength="1000"></textarea></label><label>讀音 <input name="reading" maxlength="1000" class="search-input"/></label><label>詞性 <input name="part_of_speech" maxlength="1000" class="search-input"/></label><label>外語例句 <textarea name="example" rows="2" maxlength="1000"></textarea></label><label>例句中譯 <textarea name="example_zh" rows="2" maxlength="1000"></textarea></label><label>程度 <input name="level" maxlength="1000" class="search-input"/></label><label>主題 <input name="topic" maxlength="1000" class="search-input"/></label></div><button class="primary wide" type="submit">儲存生字</button></form></section><section class="setting-card bulk-import"><h3>批量匯入生字</h3><p class="small muted">只需語言及單字。匯入後進入「等待 AI 補全」，不會立即呼叫 Gemini；仍由你手動每次生成最多10詞。</p><form id="bulk-form" class="vocab-form"><label>整批的語言<select name="bulk_language" class="select-input"><option value="en">英語</option><option value="ja">日語</option><option value="es">西班牙語</option><option value="mixed">混合語言（每行指定）</option></select></label><label>每行一詞<textarea name="bulk_text" rows="7" class="bulk-textarea" placeholder="contingent&#10;articulation&#10;epistemology"></textarea></label><p class="small muted">同一語言：每行一個詞。混合語言：例如 en,contingent 或 ja,見合わせる 或 es,aprovechar。可用逗號或 Tab 分隔；CSV 首行 language,term 可直接貼上。</p><label>或上傳 TXT／CSV 檔案<input type="file" id="bulk-file" accept=".txt,.csv,text/plain,text/csv" /></label><button class="primary wide" type="submit">檢查並匯入（最多100詞）</button></form>${state.bulkResult?`<div class="bulk-result" role="status"><strong>上次匯入：新增 ${state.bulkResult.added} 詞，跳過 ${state.bulkResult.skipped} 詞</strong>${state.bulkResult.skipped_items.length?`<details><summary>查看跳過的單字</summary><ul>${state.bulkResult.skipped_items.map(w=>`<li>第${w.row}行 ${esc(w.language)} · ${esc(w.term)}：${esc(w.reason)}</li>`).join('')}</ul></details>`:''}</div>`:''}</section><section class="setting-card"><div class="line-between"><div><h3>等待 AI 補全</h3><p class="small muted">每次只取清單最前面的10個生字；不會自動執行。</p></div><span class="tag">${state.words.length}詞（最多顯示150）</span></div><button class="primary wide" data-generate="1" ${!state.words.length||state.bulkJob&&['queued','running','cancelling'].includes(state.bulkJob.status)?'disabled':''}>用 Gemini 補全前 ${Math.min(10,state.words.length)} 詞</button><p class="small muted">一次提交最多10詞，可能同時包含三種語言；生成成功後自動加入複習。請檢查 AI 回傳內容。</p>${bulkGenerationPanel()}${state.words.length?`<div class="pending-bulk-actions"><label class="check-row"><input type="checkbox" data-select-pending-page="1" ${state.words.every(w=>state.selectedPendingIds.has(w.id))?'checked':''}/> 全選目前顯示的生字</label><span class="small muted" id="pending-selected-count">已勾選 ${state.selectedPendingIds.size} 詞</span><button type="button" id="pending-delete-button" class="secondary" data-delete-pending="1" ${state.selectedPendingIds.size?'':'disabled'}>刪除已勾選生字</button></div>`+state.words.map((w,i)=>`<article class="pending-item"><input type="checkbox" class="library-check" data-select-pending="${esc(w.id)}" ${state.selectedPendingIds.has(w.id)?'checked':''} aria-label="選取 ${esc(w.term)}"/><div><span class="small muted">${i<10?'本批':'候補'} · ${esc(langNames[w.language])}</span><strong>${esc(w.term)}</strong>${w.context_sentence?`<div class="small muted">${esc(w.context_sentence)}</div>`:''}</div><button class="secondary" data-edit="${esc(w.id)}">編輯</button></article>`).join(''):'<div class="empty">暫時沒有等待補全的生字。</div>'}</section>`}
function settingsPage(){return heading('設定','語音及學習方式')+reviewBatchInfo()+`<section class="setting-card"><h3>複習詞彙分配比例</h3><p class="small muted">每批最多50個到期詞，優先分配重點詞與一般詞；不足的一類由另一類補足，不設每日上限。</p><label>重點複習比例 <select id="focus-percent" class="select-input">${[50,60,70,80,90].map(n=>`<option value="${n}" ${state.focusPercent===n?'selected':''}>重點 ${n}% ／ 一般 ${100-n}%（50詞約 ${Math.ceil(50*n/100)}:${50-Math.ceil(50*n/100)}）</option>`).join('')}</select></label></section><section class="setting-card"><h3>自動畢業規則</h3><p class="small muted">重點詞在一次「記得／容易」的成功複習後，同時達熟習指數90%、連續成功5次、且距前次實際複習至少30日，便自動轉入一般複習。是否永久加入已認識由你決定。</p></section><section class="setting-card"><h3>朗讀速度</h3><label for="speech-rate">${state.speed.toFixed(2)}× <span id="speed-label"></span></label><input type="range" id="speech-rate" min="0.65" max="1.2" step="0.05" value="${state.speed}"/><p>使用裝置的系統語音朗讀單字和例句。</p></section><section class="setting-card"><h3>熟習指數說明</h3><p>0–99% 是根據連續成功次數、複習間隔、難易系數和逾期天數估算的啟發式指標，不等於科學校準的記憶概率。標記「已認識」會顯示100%，但只代表你的自行判斷。</p></section><section class="setting-card"><h3>永久防重複</h3><p>詞庫和「已認識」單字會一直保留；單字經過編輯後，舊寫法亦保留在歷史排除清單中，不會被每日產詞重新加入。</p></section><section class="setting-card"><h3>登入安全</h3><p>AI 金鑰只放在 Vercel 和 GitHub 的環境變數；不會送至瀏覽器。</p><button class="outline" data-logout="1">登出</button></section>`}
function reviewBatchInfo(){return `<section class="setting-card"><h3>分批載入 · 無每日上限</h3><p>每次最多載入50個到期單字，依設定比例預留重點與一般詞彙名額，名額不足由另一類補足。完成一批並同步評分後，會自動載入下一批，直到全部完成。今日已完成 <strong>${state.stats?.review_done_today||0}</strong> 個間隔複習單字。</p></section>`}
function render(){
 document.querySelectorAll('[data-tab]').forEach(n=>n.classList.toggle('active',n.dataset.tab===state.tab));
 const root=$('main-view');
 if(state.tab==='today')root.innerHTML=heading('今日新詞','每日英、日、西各10詞',`<input type="date" class="date-input" id="lesson-date" value="${esc(state.date)}"/>`)+summary()+`<div class="daily-retry-tools"><button type="button" class="outline" data-retry-daily="1">補生成今天缺少的單字</button><span class="small muted">只在今日30詞未齊時向 GitHub 提交補救工作</span></div>`+filters()+graduationNotice()+cardArea();
 else if(state.tab==='review')root.innerHTML=heading('間隔複習','每批50詞 · 不設每日上限 · 重點詞優先')+reviewCompactSummary()+filters()+graduationNotice()+cardArea();
 else if(state.tab==='library')root.innerHTML=heading('詞庫','保留完整詞義及複習紀錄；需要時進入批量修改模式')+filters()+`<div class="search-row"><input id="search" class="search-input" value="${esc(state.q)}" placeholder="搜尋詞義或單字"/><button class="outline" data-search="1">搜尋</button></div><div class="search-row"><select id="library-status" class="select-input"><option value="active" ${state.libraryStatus==='active'?'selected':''}>學習中</option><option value="known" ${state.libraryStatus==='known'?'selected':''}>已認識</option><option value="pending" ${state.libraryStatus==='pending'?'selected':''}>待補全</option><option value="deleted" ${state.libraryStatus==='deleted'?'selected':''}>回收區</option><option value="all" ${state.libraryStatus==='all'?'selected':''}>全部詞彙</option></select><select id="library-mode" class="select-input"><option value="all" ${state.libraryMode==='all'?'selected':''}>全部複習模式</option><option value="focus" ${state.libraryMode==='focus'?'selected':''}>重點複習</option><option value="normal" ${state.libraryMode==='normal'?'selected':''}>一般複習</option><option value="sleep" ${state.libraryMode==='sleep'?'selected':''}>休眠</option><option value="graduation" ${state.libraryMode==='graduation'?'selected':''}>建議畢業（待確認）</option></select><label class="check-row"><input id="star-only" type="checkbox" ${state.bookmarked?'checked':''}/>僅收藏</label></div>`+librarySortControls()+bulkBar()+libraryItems();
 else if(state.tab==='custom')root.innerHTML=customPage();
 else root.innerHTML=settingsPage();
}
function pageCacheKey(){return JSON.stringify([state.tab,state.lang,state.date,state.q,state.bookmarked,state.page,state.libraryStatus,state.libraryMode,state.librarySort]);}
function showLoading(){
 document.querySelectorAll('[data-tab]').forEach(n=>n.classList.toggle('active',n.dataset.tab===state.tab));
 $('main-view').innerHTML='<div class="empty" role="status" aria-live="polite">正在載入詞彙…</div>';
}
async function getDashboard(){
 if(dashboardCache && Date.now()-dashboardCache.saved<CACHE_MS)return dashboardCache.data;
 if(dashboardInflight)return dashboardInflight;
 const epoch=cacheEpoch;
 const request=api('/api/dashboard').then(data=>{
   if(epoch===cacheEpoch)dashboardCache={data,saved:Date.now()};
   return data;
 }).finally(()=>{if(dashboardInflight===request)dashboardInflight=null});
 dashboardInflight=request;
 return request;
}
async function reload(){
 const ticket=++reloadSequence;
 const tab=state.tab,lang=state.lang,date=state.date;
 const key=pageCacheKey();
 const startingEpoch=cacheEpoch;
 if(tab==='settings'){
   state.words=[];showLoading();
   try{const settings=await api('/api/review/settings');if(ticket!==reloadSequence)return;state.focusPercent=settings.focus_percent??80;}catch(err){toast(err.message)}
   if(ticket===reloadSequence)render();return;
 }
 const cached=pageCache.get(key);
 if(cached && Date.now()-cached.saved<CACHE_MS){state.words=tab==='review'?cached.words.filter(w=>!ratedReviewSession.has(w.id)&&!reviewOutbox.some(x=>x.word_id===w.id)):cached.words.slice();state.stats=cached.stats;render();return;}
 // Immediately acknowledge tab/filter changes, rather than leaving an old tab
 // visible until both Vercel requests and all database queries finish.
 showLoading();
 try{
   let words=[],stats=state.stats;
   if(tab==='today'){
     const [d,a]=await Promise.all([getDashboard(),api(`/api/lesson?date=${encodeURIComponent(date)}${lang==='all'?'':`&lang=${lang}`}`)]);
     stats=d;words=a.words;
   }else if(tab==='review'){
     const [d,a]=await Promise.all([getDashboard(),api(`/api/reviews?limit=${state.reviewBatchSize}${lang==='all'?'':`&lang=${lang}`}`)]);
     stats=d;words=a.words;
   }else if(tab==='library'){
     const q=new URLSearchParams({q:state.q,bookmarked:String(state.bookmarked),offset:String(state.page*100),limit:'100',status:state.libraryStatus,mode:state.libraryMode,sort:state.librarySort});
     if(lang!=='all')q.set('lang',lang);
     words=(await api('/api/library?'+q)).words;
   }else if(tab==='custom'){
     const [d,a,b]=await Promise.all([getDashboard(),api('/api/pending'),api('/api/pending/bulk/status')]);
     stats=d;words=a.words;state.bulkJob=b.job;
   }
   // Discard a slow response if the user has switched tabs meanwhile.
   if(ticket!==reloadSequence)return;
   if(tab==='review')words=words.filter(w=>!ratedReviewSession.has(w.id)&&!reviewOutbox.some(x=>x.word_id===w.id));
   state.stats=stats;state.words=words.slice();
   if(tab==='custom'){const available=new Set(state.words.map(w=>w.id));for(const id of state.selectedPendingIds)if(!available.has(id))state.selectedPendingIds.delete(id);}
   if(tab==='today' && !state.studyComplete && state.words.length){
     const rated=todayRated();
     if(rated.has(state.words[state.selected]?.id)){
       const firstUnrated=state.words.findIndex(w=>!rated.has(w.id));
       if(firstUnrated<0)state.studyComplete=true;
       else state.selected=firstUnrated;
     }
   }
   if(startingEpoch===cacheEpoch)pageCache.set(key,{saved:Date.now(),words:words.slice(),stats});
   render();
 }catch(err){
   if(ticket!==reloadSequence)return;
   state.words=[];
   toast(err.message);render();
 }
}
let reviewBatchToken=0;
async function fetchMoreReviews(){
 if(state.tab!=='review'||state.reviewLoading)return;
 if(reviewOutbox.length || reviewFlushing){state.reviewWaitingForSync=true;render();return}
 state.reviewWaitingForSync=false;
 state.reviewLoading=true;
 const token=++reviewBatchToken;
 const lang=state.lang;
 render();
 try{
   const [stats,data]=await Promise.all([getDashboard(),api(`/api/reviews?limit=${state.reviewBatchSize}${lang==='all'?'':`&lang=${lang}`}`)]);
   if(token!==reviewBatchToken || state.tab!=='review'||state.lang!==lang)return;
   state.stats=stats;
   state.words=data.words.filter(w=>!ratedReviewSession.has(w.id));
   state.selected=0;
   state.revealed=false;state.readingRevealed=false;
 }catch(err){if(token===reviewBatchToken)toast(err.message)}
 finally{if(token===reviewBatchToken){state.reviewLoading=false;render()}}
}
function updatePendingSelectionUI(){
 const count=$('pending-selected-count'),button=$('pending-delete-button');
 if(count)count.textContent=`已勾選 ${state.selectedPendingIds.size} 詞`;
 if(button)button.disabled=!state.selectedPendingIds.size;
 const page=document.querySelector('[data-select-pending-page]');
 if(page)page.checked=state.words.length>0 && state.words.every(w=>state.selectedPendingIds.has(w.id));
}
function bulkDescription(result){
 const names={en:'英語',ja:'日語',es:'西班牙語'};
 const totals=Object.entries(result.by_language||{}).filter(([k,n])=>n).map(([k,n])=>`${names[k]||k}${n}詞`).join('、');
 const samples=(result.examples||[]).slice(0,8).map(x=>x.term).join('、');
 return `共 ${result.selected} 詞（${totals}）\n部分詞彙：${samples}${result.selected>8?'…':''}`;
}
async function removeSelectedWords(ids){
 if(!ids.length){toast('請先勾選要刪除的詞彙');return false}
 if(reviewOutbox.length){toast('仍有評分尚未同步。請先同步後再刪除。');void flushReviewOutbox();return false}
 const path='/api/words/delete/bulk';
 const req={ids,dry_run:true};
 const preview=await api(path,{method:'POST',body:JSON.stringify(req)});
 const question=`確認將以下單字移至回收區？\n${bulkDescription(preview)}\n\n刪除後會停止學習與複習，但可從詞庫「回收區」還原。`;
 if(!confirm(question))return false;
 if(prompt('為防止誤刪，請輸入「刪除」以確認：')!=='刪除'){toast('已取消刪除');return false}
 req.dry_run=false;
 const result=await api(path,{method:'POST',body:JSON.stringify(req)});
 state.selectedWordIds.clear();state.selectedPendingIds.clear();state.page=0;
 ratedReviewSession.clear();
 toast(`已將 ${result.selected} 個詞彙移至回收區，可在詞庫還原`);
 await reload();
 return true;
}
async function restoreSelectedWords(){
 const ids=Array.from(state.selectedWordIds);
 if(!ids.length){toast('請先勾選回收區中的詞彙');return}
 const path='/api/words/restore/bulk',request={ids,dry_run:true};
 const preview=await api(path,{method:'POST',body:JSON.stringify(request)});
 if(!confirm(`確認還原 ${preview.selected} 個詞彙？\n${bulkDescription(preview)}`))return;
 request.dry_run=false;
 await api(path,{method:'POST',body:JSON.stringify(request)});
 state.selectedWordIds.clear();state.page=0;toast(`已還原 ${preview.selected} 個詞彙`);await reload();
}
async function applyBulkMode(){
 const ids=Array.from(state.selectedWordIds);
 if(!ids.length){toast('請先在詞庫勾選學習中的詞彙');return}
 if(reviewOutbox.length){toast('仍有評分尚未同步。請先完成同步，再批量修改狀態。');void flushReviewOutbox();return}
 if(state.bulkMode==='delete'){await removeSelectedWords(ids);return}
 const endpoint='/api/words/review-mode/bulk';
 const request={ids,mode:state.bulkMode,dry_run:true};
 const preview=await api(endpoint,{method:'POST',body:JSON.stringify(request)});
 const labels={focus:'重點複習',normal:'一般複習',sleep:'休眠',known:'已認識'};
 const message=`確認把勾選的 ${preview.selected} 個詞彙設為「${labels[state.bulkMode]}」？
 只有這些被勾選的單字會被修改，未勾選詞彙保持原狀。${state.bulkMode==='known'?'\n已認識詞將退出複習，並永久防止再次生成。':''}`;
 if(!confirm(message))return;
 request.dry_run=false;
 const out=await api(endpoint,{method:'POST',body:JSON.stringify(request)});
 state.selectedWordIds.clear();state.page=0;
 ratedReviewSession.clear();
 toast(`已更新 ${out.selected} 個詞彙`);
 await reload();
}
function speak(text,lang){if(!('speechSynthesis' in window)){toast('此瀏覽器不支援語音合成');return}window.speechSynthesis.cancel();const u=new SpeechSynthesisUtterance(text);u.lang=speechCodes[lang]||'en-US';u.rate=state.speed;const voices=window.speechSynthesis.getVoices();const v=voices.find(v=>v.lang.toLowerCase()===u.lang.toLowerCase())||voices.find(v=>v.lang.toLowerCase().startsWith(lang));if(v)u.voice=v;window.speechSynthesis.speak(u)}
function editInput(label,name,value='',multiline=false){return `<label>${esc(label)}${multiline?`<textarea name="${name}" rows="2" maxlength="1000">${esc(value)}</textarea>`:`<input class="search-input" name="${name}" maxlength="1000" value="${esc(value)}"/>`}</label>`}
async function openEditor(id){const {word:w}=await api('/api/words/'+encodeURIComponent(id));state.editId=id;const dialog=$('editor-dialog');$('editor-content').innerHTML=`<div class="line-between"><h2>編輯詞彙</h2><button type="button" class="secondary" data-close-editor="1">關閉</button></div><p class="small muted">${esc(langNames[w.language])} · ${w.status==='known'?'已認識':w.status==='pending'?'待補全':'學習中'} · 來源：${w.source==='manual'?'個人輸入':'每日生成'}</p><form id="edit-form" class="vocab-form">${editInput('單字／詞組','term',w.term)}${editInput('繁體中文詞義','meaning_zh',w.meaning_zh,true)}${editInput('讀音','reading',w.reading)}${editInput('詞性','part_of_speech',w.part_of_speech)}${editInput('外語例句','example',w.example,true)}${editInput('例句中譯','example_zh',w.example_zh,true)}${editInput('程度','level',w.level)}${editInput('主題','topic',w.topic)}<label>遇見的原句（供 AI 參考）<textarea name="context_sentence" rows="2" maxlength="1200">${esc(w.context_sentence)}</textarea></label><button class="primary wide" type="submit">儲存修改</button>${w.status==='pending'?'<button class="outline wide" type="button" data-editor-activate="1">儲存並加入複習（不使用 AI）</button>':''}</form><div class="editor-danger"><p class="small muted">如果 AI 生成錯誤，可將詞彙退回待補全清單；如你已經認識，就標記為「已認識」，不再出現在每日學習或複習。</p><div class="editor-buttons"><button type="button" class="outline" data-requeue="${esc(w.id)}" ${w.status==='pending'?'disabled':''}>重新加入待生成</button><button type="button" class="secondary" data-known="${esc(w.id)}" ${w.status==='known'?'disabled':''}>標記為已認識</button></div></div>`;if(typeof dialog.showModal==='function')dialog.showModal();else dialog.setAttribute('open','')}
function closeEditor(){const d=$('editor-dialog');if(d.open&&d.close)d.close();else d.removeAttribute('open');state.editId=null}
function editorPayload(){const form=$('edit-form');const fields=['term','reading','part_of_speech','meaning_zh','example','example_zh','level','topic','context_sentence'];return Object.fromEntries(fields.map(k=>[k,form.elements[k].value.trim()]))}
async function submitEditor(activate=false){if(!state.editId)return;const payload={...editorPayload(),activate};const r=await api('/api/words/'+encodeURIComponent(state.editId),{method:'PATCH',body:JSON.stringify(payload)});closeEditor();toast(activate?'已加入複習清單':'修改已儲存');await reload();return r.word}
async function setKnown(id){if(!confirm('將詞彙標記為已認識？它會退出每日詞包及複習，但仍可在「詞庫 → 已認識」找到，並永久排除 AI 再生成。'))return;await api(`/api/words/${encodeURIComponent(id)}/known`,{method:'POST',body:'{}'});state.selectedWordIds.delete(id);if(state.graduationNotice?.id===id)state.graduationNotice=null;closeEditor();toast('已加入已認識字庫，永久排除重複生成');await reload()}
async function decideGraduation(id,choice){
 if(!['known','keep'].includes(choice))return;
 if(reviewOutbox.length){toast('有評分尚未同步，請完成同步後再確認畢業。');void flushReviewOutbox();return;}
 if(choice==='known' && !confirm('確認將這個已畢業的詞彙加入已認識字庫？之後不再安排複習。'))return;
 try{
   const r=await api(`/api/words/${encodeURIComponent(id)}/graduation`,{method:'POST',body:JSON.stringify({choice})});
   if(state.graduationNotice?.id===id)state.graduationNotice=null;
   toast(choice==='known'?'已加入已認識字庫':'已保留一般複習，畢業提示已確認');
   await reload();
 }catch(err){toast(err.message)}
}
async function requeue(id){if(!confirm('將這個詞彙退回「我的生字」待補全？目前的複習排程將重設，歷史紀錄仍保留。'))return;await api(`/api/words/${encodeURIComponent(id)}/requeue`,{method:'POST',body:'{}'});closeEditor();toast('已放回待 AI 補全清單');await reload()}
$('shell').addEventListener('click',async e=>{const t=e.target.closest('button');if(!t)return;try{
 if(t.dataset.toggleLibraryEdit){state.libraryEditing=!state.libraryEditing;if(!state.libraryEditing)state.selectedWordIds.clear();render();return}
 if(t.dataset.selectPage){const ids=state.words.filter(w=>['active','known','pending','deleted'].includes(w.status)).map(w=>w.id);const all=ids.length>0 && ids.every(id=>state.selectedWordIds.has(id));for(const id of ids){if(all)state.selectedWordIds.delete(id);else state.selectedWordIds.add(id)}render();return}
 if(t.dataset.clearSelection){state.selectedWordIds.clear();render();return}
 if(t.dataset.deletePending){const visible=new Set(state.words.map(w=>w.id));await removeSelectedWords(Array.from(state.selectedPendingIds).filter(id=>visible.has(id)));return}
 if(t.dataset.restoreWords){await restoreSelectedWords();return}
 if(t.dataset.applyReviewMode){await applyBulkMode();return}
 if(t.dataset.dismissGraduation){state.graduationNotice=null;render();return}
 if(t.dataset.graduation){await decideGraduation(t.dataset.graduationId,t.dataset.graduation);return}
 if(t.dataset.viewGraduates){state.tab='library';state.libraryStatus='active';state.libraryMode='graduation';state.page=0;state.selectedWordIds.clear();await reload();return}
 if(t.dataset.tab){if(!state.libraryEditing)state.selectedWordIds.clear();state.selectedPendingIds.clear();++reviewBatchToken;state.reviewLoading=false;state.reviewWaitingForSync=false;state.tab=t.dataset.tab;state.lang='all';state.page=0;state.selected=0;state.studyComplete=false;state.revealed=false;state.readingRevealed=false;await reload();return}
 if(t.dataset.lang){state.lang=t.dataset.lang;state.page=0;state.selected=0;state.studyComplete=false;state.revealed=false;state.readingRevealed=false;await reload();return}
 if(t.dataset.move){state.selected+=Number(t.dataset.move);state.revealed=false;state.readingRevealed=false;render();return}
 if(t.dataset.reveal){state.revealed=!state.revealed;render();return}
 if(t.dataset.reading){state.readingRevealed=!state.readingRevealed;render();return}
 if(t.dataset.rating){if(t.disabled)return;t.disabled=true;rateAndAdvance(t.dataset.rating);return}
 if(t.dataset.retrySync){reviewSyncError='';void flushReviewOutbox();return}
 if(t.dataset.restartLesson){state.studyComplete=false;todayRated().clear();state.selected=0;state.revealed=false;state.readingRevealed=false;render();return}
 if(t.dataset.bookmark){await api('/api/bookmark/'+encodeURIComponent(t.dataset.bookmark),{method:'POST',body:JSON.stringify({enabled:t.dataset.enabled==='true'})});await reload();return}
 if(t.dataset.speak){const w=state.words[state.selected];if(w)speak(t.dataset.speak==='term'?w.term:w.example,w.language);return}
 if(t.dataset.librarySpeak){const w=state.words.find(w=>w.id===t.dataset.librarySpeak);if(w)speak(w.term,w.language);return}
 if(t.dataset.edit){await openEditor(t.dataset.edit);return}
 if(t.dataset.known){await setKnown(t.dataset.known);return}
 if(t.dataset.requeue){await requeue(t.dataset.requeue);return}
 if(t.dataset.closeEditor){closeEditor();return}
 if(t.dataset.editorActivate){await submitEditor(true);return}
 if(t.dataset.retryDaily){
   if(!confirm('確認從 GitHub Actions 再次生成今天尚未完成的詞彙？已完成的語言會自動略過；提交不等於生成完成。'))return;
   t.disabled=true;
   const oldText=t.textContent;
   t.textContent='正在提交 GitHub Actions…';
   try{
     const result=await api('/api/daily/retry',{method:'POST',body:'{}'});
     toast(result.message);
     if(result.queued){
       const details=Object.entries(result.counts).map(([lang,num])=>`${lang}: ${num}/10`).join('、');
       // GitHub may queue the run; acceptance does not mean generation succeeded.
       const notice=$('notice');
       if(result.actions_url && result.actions_url.startsWith('https://github.com/')){
         notice.appendChild(document.createTextNode(' '));
         const link=document.createElement('a');
         link.href=result.actions_url;
         link.target='_blank';link.rel='noopener noreferrer';
         link.textContent='查看 GitHub Actions';
         notice.appendChild(link);
       }
       alert(`已提交今日補生成工作（${details}）。\n請到 GitHub Actions 查看執行狀態，稍後返回本頁重新整理。`);
     }
   }finally{t.disabled=false;t.textContent=oldText}
   return;
 }
 if(t.dataset.bulkStart){
   const count=Number(state.bulkGenerationCount);
   if(!confirm(`確認由 GitHub Actions 補全最多 ${count} 詞？\n每批10詞、逐批儲存；不會自動按日執行。`))return;
   t.disabled=true;try{const result=await api('/api/pending/bulk/start',{method:'POST',body:JSON.stringify({count})});
     toast(result.message);invalidateReadCache();await reload();
   }finally{t.disabled=false}return;
 }
 if(t.dataset.bulkResume){
   if(!confirm('確認繼續上次尚未完成的大量生成工作？已成功寫入的詞彙不會重做。'))return;
   t.disabled=true;try{const result=await api('/api/pending/bulk/resume',{method:'POST',body:JSON.stringify({job_id:t.dataset.bulkResume})});
     toast(result.message);invalidateReadCache();await reload();
   }finally{t.disabled=false}return;
 }
 if(t.dataset.bulkCancel){
   if(!confirm('放棄這次大量生成工作？已成功補全的詞彙會保留；執行中的一批可能完成後才停止。'))return;
   t.disabled=true;try{const result=await api('/api/pending/bulk/cancel',{method:'POST',body:JSON.stringify({job_id:t.dataset.bulkCancel})});
     toast(result.message);invalidateReadCache();await reload();
   }finally{t.disabled=false}return;
 }
 if(t.dataset.bulkRefresh){invalidateReadCache();await reload();return;}
 if(t.dataset.generate){t.disabled=true;t.textContent='Gemini 正在補全（最多10詞）…';try{const out=await api('/api/pending/generate',{method:'POST',body:'{}'});toast(`已補全 ${out.generated} 詞並加入複習，可在詞庫中檢查或編輯`);await reload()}finally{t.disabled=false}return}
 if(t.dataset.search){state.q=$('search').value.trim();state.page=0;await reload();return}
 if(t.dataset.page){state.page=Math.max(0,state.page+Number(t.dataset.page));await reload();return}
 if(t.dataset.logout){await api('/api/logout',{method:'POST',body:'{}'});showLogin();return}
 }catch(err){toast(err.message)}});
function parseBulkEntries(raw,selectedLang){
 const lines=raw.replace(/^\uFEFF/,'').split(/\r?\n/);
 const items=[];
 for(let i=0;i<lines.length;i++){
   const line=lines[i].trim();
   if(!line)continue;
   // CSV header from an exported two-column language/term file.
   if(!items.length && /^[\"']?(?:language|lang|語言)[\"']?\s*[,\t;]\s*[\"']?(?:term|word|單字|詞彙|生字)[\"']?\s*$/i.test(line))continue;
   const explicit=line.match(/^\s*["']?(en|ja|es)["']?\s*[,\t;:]\s*(.+)$/i);
   const lang=explicit?explicit[1].toLowerCase():selectedLang;
   let term=explicit?explicit[2].trim():line;
   if(term.startsWith('"')&&term.endsWith('"')&&term.length>=2){term=term.slice(1,-1).replace(/""/g,'"')}
   if(!['en','ja','es'].includes(lang))throw new Error(`第 ${i+1} 行尚未指定語言。混合模式請使用 en,單字／ja,單字／es,單字。`);
   if(!term || term.length>120)throw new Error(`第 ${i+1} 行的單字必須為1–120字元。`);
   items.push({language:lang,term});
   if(items.length>100)throw new Error('每次最多匯入100詞。請將清單分批提交。');
 }
 if(!items.length)throw new Error('請輸入至少一個單字。');
 return items;
}
$('shell').addEventListener('submit',async e=>{if(e.target.id==='bulk-form'){
 e.preventDefault();const form=e.target,button=form.querySelector('[type=submit]');
 try{
   const items=parseBulkEntries(form.elements.bulk_text.value,form.elements.bulk_language.value);
   if(!confirm(`確認將 ${items.length} 個生字匯入待 AI 補全清單？\n只會儲存，不會立即呼叫 Gemini；重複詞自動跳過。`))return;
   button.disabled=true;button.textContent='正在匯入…';
   const result=await api('/api/words/bulk',{method:'POST',body:JSON.stringify({items})});
   state.bulkResult=result;
   toast(`成功加入 ${result.added} 詞，跳過 ${result.skipped} 個重複詞。`);
   await reload();
 }catch(err){toast(err.message);button.disabled=false;button.textContent='檢查並匯入（最多100詞）'}
 return;
 }if(e.target.id==='custom-form'){
 e.preventDefault();const form=e.target,mode=form.elements.mode.value;const data={language:form.elements.language.value,term:form.elements.term.value.trim(),context_sentence:form.elements.context_sentence.value.trim(),mode};if(!data.term){toast('請輸入單字');return}
 if(mode==='manual'){for(const k of ['meaning_zh','reading','part_of_speech','example','example_zh','level','topic'])data[k]=form.elements[k].value.trim()}
 const button=form.querySelector('[type=submit]');button.disabled=true;try{await api('/api/words',{method:'POST',body:JSON.stringify(data)});toast(mode==='ai'?'已加入我的生字，等待手動生成':'已加入詞庫及複習清單');await reload()}catch(err){toast(err.message);button.disabled=false}
 }else if(e.target.id==='edit-form'){e.preventDefault();try{await submitEditor(false)}catch(err){toast(err.message)}}});
$('shell').addEventListener('change',async e=>{try{if(e.target.id==='bulk-review-mode'){state.bulkMode=e.target.value;return}if(e.target.dataset.selectWord){if(e.target.checked)state.selectedWordIds.add(e.target.dataset.selectWord);else state.selectedWordIds.delete(e.target.dataset.selectWord);render();return}if(e.target.dataset.selectPending){if(e.target.checked)state.selectedPendingIds.add(e.target.dataset.selectPending);else state.selectedPendingIds.delete(e.target.dataset.selectPending);updatePendingSelectionUI();return}if(e.target.dataset.selectPendingPage){for(const w of state.words){if(e.target.checked)state.selectedPendingIds.add(w.id);else state.selectedPendingIds.delete(w.id)}document.querySelectorAll('[data-select-pending]').forEach(el=>{el.checked=e.target.checked});updatePendingSelectionUI();return}if(e.target.id==='bulk-generation-count'){state.bulkGenerationCount=Number(e.target.value);return}if(e.target.id==='focus-percent'){
   const out=await api('/api/review/settings',{method:'POST',body:JSON.stringify({focus_percent:Number(e.target.value)})});
   state.focusPercent=out.focus_percent;toast(`已設為重點 ${out.focus_percent}% ／ 一般 ${out.normal_percent}%`);render();return
 }if(e.target.id==='library-mode'){state.libraryMode=e.target.value;state.page=0;await reload();return}if(e.target.id==='library-sort'){state.librarySort=e.target.value;state.page=0;await reload();return}if(e.target.id==='lesson-date'){state.date=e.target.value;state.selected=0;state.studyComplete=false;state.revealed=false;state.readingRevealed=false;await reload()}if(e.target.id==='star-only'){state.bookmarked=e.target.checked;state.page=0;await reload()}if(e.target.id==='library-status'){if(!state.libraryEditing)state.selectedWordIds.clear();state.libraryMode='all';state.libraryStatus=e.target.value;state.bulkMode=state.libraryStatus==='active'?'focus':'delete';state.page=0;await reload();return}if(e.target.id==='custom-mode'){$('manual-fields').hidden=e.target.value!=='manual'}if(e.target.id==='bulk-file' && e.target.files?.length){const file=e.target.files[0];if(file.size>100000){toast('檔案超過100 KB，請拆分後再匯入');return}try{const raw=await file.text();const textarea=e.target.closest('form').elements.bulk_text;textarea.value=raw;toast('已讀取檔案，請確認語言與單字後按「匯入」')}catch{toast('無法讀取檔案')}}}catch(err){toast(err.message)}});
$('shell').addEventListener('input',e=>{if(e.target.id==='speech-rate'){state.speed=Number(e.target.value);localStorage.setItem('speechSpeed',String(state.speed));$('speed-label').textContent=state.speed.toFixed(2)+'×'}});
$('shell').addEventListener('keydown',async e=>{if(e.target.id==='search'&&e.key==='Enter'){e.preventDefault();state.q=e.target.value.trim();state.page=0;await reload()}});
init();
