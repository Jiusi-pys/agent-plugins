'use strict';
const $ = s => document.querySelector(s);
const data = JSON.parse($('#data').textContent);
const {kind, questions:qs, mode} = data;
const review = kind==='review', test = kind==='retest', vocab = kind==='vocabulary';
const key = 'fenbi-'+data.deck;
const esc = v => String(v ?? '—').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;');
const fmt = (v,u='') => v==null?'—':esc(v)+u;
const pct = v => fmt(v,'%');
const status = v => v==null?'未知':v?'对':'错';
const blocks = a => (a||[]).map(b => !b?'<span class="warn">内容缺失</span>':
  typeof b==='string'?`<div class="text">${esc(b)}</div>`:
  /^data:image\/[\w.+-]+;base64,/.test(b.image)?`<img alt="原图" src="${esc(b.image)}">`:'[图片不可用]').join('');
const table = (heads,rows) => `<div class="scroll"><table><thead><tr>${heads.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
<tbody>${rows.map(row=>`<tr>${row.map(x=>`<td>${x}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
const btn = (id,label,css='') => `<button id="${id}" class="${css}">${label}</button>`;
const main = $('section'), nav = $('nav');
let state = {index:0,items:Object.fromEntries(qs.map(q=>[q.id,{}]))};
try { state = JSON.parse(localStorage.getItem(key)) || state; } catch {}
function save(){
  try { localStorage.setItem(key,JSON.stringify(state)); $('#save').textContent='已在本机保存'; }
  catch { $('#save').textContent='本地保存不可用，请导出'; }
}
const current = () => qs[state.index];
const item = () => state.items[current().id];
const passed = q => state.items[q.id].choice===q.correct;
const failed = () => qs.filter(q=>!passed(q)||state.items[q.id].star).map(q=>q.id);
function download(obj,title){
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob([JSON.stringify(obj,null,2)],{type:'application/json'}));
  a.download=title+'.json'; a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),5000);
}
$('#export').onclick=()=>{
  const result={kind,mode,deck:data.deck,...state,questions:qs,exportedAt:new Date().toISOString()};
  if(review) result.questions=qs.filter(q=>state.items[q.id].reveal);
  if(test&&!state.submitted) result.questions=qs.map(({id,prompt,options})=>({id,prompt,options}));
  if(test && state.submitted) result.review=failed();
  if(review) result.retest=qs.filter(q=>state.items[q.id].confirmed).map(q=>q.id);
  if(kind==='analyze') Object.assign(result,data);
  download(result,kind+'-'+data.deck.slice(0,8));
};
if(data.warnings.length) $('#notice').innerHTML=`<details class="warn"><summary>${data.warnings.length} 项数据缺口</summary>${data.warnings.map(esc).join('<br>')}</details>`;

function report(){
  const metrics = x => [x.known+'/'+x.n,pct(x.rate),fmt(x.right,'s'),fmt(x.wrong,'s'),pct(x.site),x.paired,fmt(x.gap,' pp')];
  const heads = ['判定/总数','正确率','对题均时','错含空均时','全站均值','配对数','配对差'];
  const papers = data.papers.map(p=>[esc(p.date),esc(p.category),esc(p.title),esc(p.id),esc(p.score)+' / '+esc(p.full),...metrics(p)]);
  nav.innerHTML=`<input id="filter" placeholder="搜索题型、题号或异常" value="${esc(state.filter||'')}"><label><input type="checkbox" id="flag" ${state.flag?'checked':''}> 仅待复盘</label>${btn('queue','导出筛选后的复盘清单')}`;
  const filtered=()=>qs.filter(q=>(!state.flag||q.tags.length)&&[q.id,q.title,q.topic,q.module,...q.tags].join(' ').includes(state.filter||''));
  $('#queue').onclick=()=>download(filtered().filter(q=>q.tags.length&&q.usable).map(q=>q.id),'review');
  function list(){
    $('#list').innerHTML=table(['记录 # 题号','最小题型','本人/正确','结果','秒','全站','易错项','黄标','异常','来源','原始快照'],
      filtered().map(q=>[esc(q.id),esc(q.topic),esc(q.user)+' / '+esc(q.correct),status(q.ok),esc(q.seconds),pct(q.site),esc(q.trap),
        q.marked==null?'未知':q.marked?'是':'否',esc(q.tags.join(' · '))+(q.usable?'':' 暂不可答'),esc(q.source),esc(q.snapshot)]));
  }
  $('#filter').oninput=e=>{state.filter=e.target.value;save();list();};
  $('#flag').onchange=e=>{state.flag=e.target.checked;save();list();};
  main.innerHTML=`<h2>记录对比 · ${qs.length} 题</h2>
    <small>成绩为原记录分数，正确率按筛选范围计算。全站仅比较有个人结果和全站数据的题，差值单位为百分点。超时 &gt; ${data.slow} 秒。</small>
    ${table(['日期','场景','名称','记录','分数/满分',...heads],papers)}
    <h2>考点变化</h2>${table(['场景','考点',...heads,'最近两次','历次正确率（样本）','广东选调频次与出处'],
      data.groups.map(g=>[esc(g.category),esc(g.topic),...metrics(g),esc(g.trend),
      g.series.map(s=>esc(s.date.slice(0,10))+' '+pct(s.rate)+' ('+s.known+')').join(' → '),esc(g.frequency||'待核验')]))}
    ${data.attempts.length?'<h2>复测记录</h2>'+table(['模式','题目','考点','前 → 后','秒','原错因','本次自述','标星'],
      data.attempts.map(a=>[esc(a.mode),esc(a.id),esc(a.topic),status(a.before)+' → '+status(a.ok),fmt(a.oldSeconds)+' → '+fmt(a.seconds),esc(a.cause),esc(a.after),a.star?'★':''])):''}
    <h2>逐题明细</h2><div id="list"></div>`;
  list();
}

function field(name,label){
  return `<label>${label}<textarea data-field="${name}" rows="2">${esc(item()[name]||'')}</textarea></label>`;
}
function go(i){state.index=i;if((review||test)&&!state.submitted)item().elapsed??=0;save();render();window.scrollTo(0,0);}
function wordCard(q){
  const fields=['基本释义','语义侧重','感情色彩','程度轻重','适用对象','固定搭配'];
  main.innerHTML=`<article><h2>${esc(q.id)}</h2>${btn('flip',item().show?'收起辨析':'查看辨析','primary')}
    ${item().show?fields.map(k=>`<p><b>${k}　</b>${esc(q.definition[k]||'待补充')}</p>`).join(''):''}
    ${Object.entries(q.contexts).map(([id,c])=>`<details><summary>${esc(id)} · ${esc(c.source)}　${esc(c.date)}</summary>
    ${blocks(c.prompt)}<p>本人 ${esc(c.user)} / 正确 ${esc(c.correct)}</p>
    <p class="note">${esc(c.analysis||'该语境待辨析')}</p>真题例句　${esc(c.example)}</details>`).join('')}
    ${(q.mistakes||[]).map(esc).join('<br>')}${field('mistake','新的个人误区（可注明题号）')}</article>`;
  $('#flip').onclick=()=>{item().show=!item().show;save();render();};
}
function mastery(){
  const mean = a => a.length?(a.reduce((x,y)=>x+y,0)/a.length).toFixed(1):'—';
  const known = qs.filter(q=>q.ok!=null);
  const timed = qs.filter(q=>q.seconds!=null && state.items[q.id].elapsed!=null);
  return `<article><h2>${({original:'原题纠错',similar:'陌生同类',mixed:'陌生混合'})[mode]} · ${qs.filter(passed).length} / ${qs.length} 正确</h2>
    本次正确率 ${mean(qs.map(q=>100*passed(q)))}%　待复盘 ${failed().length} 题（含标星）
    <p>配对正确率（${known.length} 题，%） ${mean(known.map(q=>100*q.ok))} → ${mean(known.map(q=>100*passed(q)))}
    <br>配对均时（${timed.length} 题，秒） ${mean(timed.map(q=>q.seconds))} → ${mean(timed.map(q=>state.items[q.id].elapsed))}</p>
    <small>陌生题以匹配的原记录为参照。单次通过仅代表本组表现。</small>
    ${table(['题号','考点','正误','秒','结论'],qs.map((q,i)=>[i+1,esc(q.topic),status(passed(q)),fmt(state.items[q.id].elapsed),!passed(q)||state.items[q.id].star?'再复盘':'本次通过']))}</article>`;
}
function card(q){
  const a=item(), locked=review?a.locked:state.submitted, reveal=review?a.reveal:state.submitted;
  const buttons=Object.keys(q.options).map(k=>`<button data-option="${esc(k)}" class="${a.choice?.includes(k)?'on':''}" ${locked?'disabled':''}>${esc(k)}</button>`).join(' ');
  main.innerHTML=(test&&reveal?mastery():'')+`<article>
    <div class="row"><small>${q.multi?'多选':'单选'} · 第 ${state.index+1} 题</small><b id="time">${a.elapsed||0} 秒</b></div>
    ${blocks(q.prompt)}<p>${buttons}　${test&&!locked?btn('star',a.star?'★ 已标星':'☆ 标星'):''}</p>
    ${review&&!locked?btn('lock','锁定重答，记录思路','primary'):''}
    ${review&&locked?field('reason','当时为什么这样选？')+field('exclude','当时为什么排除其他选项？未排除可如实填写')+(reveal?'':btn('reveal','查看答案与解析','primary')):''}
    ${test?field('reason','本次思路')+(reveal?'':btn('submit','交卷并判分','primary')):''}
    <p class="warn" id="error"></p></article>`;
  if(reveal){
    main.insertAdjacentHTML('beforeend',`<article><h2>${status(passed(q))} · 正确答案 ${esc(q.correct)}</h2>
    <p>${esc(q.topic)} · ${esc(q.source)} · ${esc(q.date)} · ${esc(q.id)}</p>
    <p>原记录 ${esc(q.baseline||'')} ${esc(q.user)}（${fmt(q.seconds,'秒')}）　重答 ${esc(a.choice)}（${fmt(a.elapsed,'秒')}）</p>
    ${blocks(q.solution)}${q.analysis?`<div class="note text">${esc(q.analysis)}</div>`:''}
    ${review?field('rejected','回看时补充：为什么排除正确项？')+
      field('cause','本人确认的真实错因（知识缺陷 / 思维缺陷 / 执行失误 + 具体原因）')+
      field('rule','可复用规则')+btn('confirm',a.confirmed?'已确认，列入复测':'确认错因并列入复测','primary'):
      `<p>原错因　${esc(q.cause)}</p>`+field('after','本次错因或改进（本人填写）')}</article>`);
  }
  document.querySelectorAll('[data-option]').forEach(b=>b.onclick=()=>{
    const k=b.dataset.option, s=a.choice||'';
    a.choice=q.multi?(s.includes(k)?s.replace(k,''):[...s,k].sort().join('')):k;
    save();render();
  });
  function act(id,fn){if($('#'+id)) $('#'+id).onclick=()=>{const msg=fn();if(msg) $('#error').textContent=msg;else{save();render();}};}
  act('lock',()=>{if(!a.choice)return '请先独立作答';a.locked=true;});
  act('star',()=>{a.star=!a.star;});
  act('reveal',()=>{if(!a.reason?.trim()||!a.exclude?.trim())return '请先记录选择和排除理由';a.reveal=true;});
  act('confirm',()=>{if(!a.cause?.trim()||!a.rule?.trim())return '请填写本人确认的错因和规则';a.confirmed=true;});
  act('submit',()=>{
    const blank=qs.filter(x=>!state.items[x.id].choice).length;
    if(!confirm(`还有 ${blank} 题未答，确认交卷？`))return '已取消交卷';
    state.submitted=true;
    for(const x of qs) state.items[x.id].ok=passed(x);
  });
}
function render(){
  nav.innerHTML=btn('prev','上一项')+`<select id="jump">${qs.map((q,i)=>`<option value="${i}" ${i===state.index?'selected':''}>${vocab?esc(q.id):i+1} ${state.items[q.id].star?'★':''}${state.items[q.id].choice?' ✓':''}</option>`).join('')}</select> / ${qs.length}`+btn('next','下一项');
  $('#prev').disabled=!state.index; $('#next').disabled=state.index===qs.length-1;
  $('#prev').onclick=()=>go(state.index-1); $('#next').onclick=()=>go(state.index+1);
  $('#jump').onchange=e=>go(Number(e.target.value));
  if(vocab)wordCard(current());else card(current());
  document.querySelectorAll('[data-field]').forEach(el=>{
    if((review&&item().reveal&&['reason','exclude'].includes(el.dataset.field))||
        (test&&state.submitted&&el.dataset.field==='reason'))el.readOnly=true;
    el.oninput=()=>{
      item()[el.dataset.field]=el.value;
      if(review && item().confirmed){item().confirmed=false;$('#confirm').textContent='重新确认错因并列入复测';}
      save();
    };
  });
}
if(kind==='analyze')report();else render();
if(review||test)item().elapsed??=0;
if(review||test)setInterval(()=>{
  if(document.hidden||state.submitted||item().locked)return;
  item().elapsed=(item().elapsed||0)+1;$('#time').textContent=item().elapsed+' 秒';save();
},1000);
