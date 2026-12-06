import {el, element, button, link, request, offsetDay, metadata} from './semantic-ui.js?v=0.64.0';
import {createPlot} from './semantic-plot.js?v=0.64.0';
import {initDaily, initSpeech} from './semantic-controls.js?v=0.64.0';
import {initMaterials} from './semantic-materials.js?v=0.64.0';

const root = document.getElementById('semantic-map');
const today = root.dataset.today, earliest = '1979-01-01', date = el('filters').elements.day;
const limit = 20;
let day = root.dataset.day, snapshot = null, query = '', anchor = null, hits = null, related = null;
let lastSuccessfulQuery = '';
let kind = 'groups', returnTo = null, activeRequest, lastList = [], anchorDetail = null;
const plot = createPlot(openPoint, openBox);
const materials = initMaterials({scope, openPoint, anchorId:() => anchor?.action_id, searchQuery:() => lastSuccessfulQuery, focusQuestion:() => el('query').focus()});
const configureSpeech=initSpeech(el('query'), el('mic'), el('speech'));
const daily = initDaily({day:() => day, navigate, update:updateDaily});
const week = () => el('days').value === '7';
function scope() {
  const first = week() ? offsetDay(day,-6) : day;
  return {start_day:first < earliest ? earliest : first, end_day:day, map_day:day};
}
function rangeText() {
  return scope().start_day === day ? day : scope().start_day + ' 至 ' + day;
}
function status(s) { el('read-status').textContent = s || ''; }
function controls() {
  el('prev').disabled = day <= earliest;
  el('next').disabled = day >= today;
  el('purpose').textContent = anchor ? '翻日追踪 · ' + anchor.title : query ? '翻日查询 · ' + query : '';
}
function heading(label,back) {
  el('heading').textContent = label; el('back').hidden = !back;
  el('back').textContent = back || '返回';
  el('list').replaceChildren(); el('list').scrollTop=0;
  lastList = [];
}
function begin() {
  activeRequest?.abort();
  activeRequest = new AbortController();
  return activeRequest.signal;
}
function clearContext() {
  hits=null; related=null; anchorDetail=null; lastSuccessfulQuery=''; anchor=null; returnTo=null;
  plot.setOverlay([], ''); plot.clearFocus(); materials.clear(); controls();
}
function updateDaily(d) {
  if (d.day !== day) return;
  configureSpeech(Boolean(d.voice_transcription));
  const revised = !snapshot || d.revision !== snapshot.revision;
  if (snapshot && revised) plot.clearFocus();
  snapshot=d;
  if (revised) {
    plot.setDaily(d,week());
    setOverlay();
    if (kind === 'groups') groups();
    if (kind === 'search' && hits) showSearch();
  }
}
function setOverlay() {
  const res = related || hits;
  const valid = res && res.map_day === day && res.map_revision === snapshot?.revision;
  let plotted = valid ? res.items : [];
  if (related?.role === 'trace') {
    const sample = new Map((snapshot?.layout?.points || []).map(p=>[p.action_id,p]));
    plotted = related.items.map(p => valid && Number.isFinite(p.x) && Number.isFinite(p.y) ? p : sample.get(p.action_id)).filter(Boolean);
  }
  plot.setOverlay(plotted, related ? related.role || 'near' : 'query');
}
function locate(p) {
  const drawn = plot.find(p.action_id);
  if (drawn) plot.focus(drawn);
}
function navigate(newDay) {
  if (!newDay || newDay < earliest || newDay > today) return;
  begin();
  day=newDay; date.value=day; snapshot=null; related=null; hits=null; returnTo=null;
  plot.clearFocus(); plot.setOverlay([], ''); plot.setDaily(null,week());
  materials.clear(); controls();
  history.replaceState(null,'','?day='+encodeURIComponent(day));
  daily.load();
  if (anchor) trace();
  else if (query) search();
  else groups();
}
function row(p, note) {
  const card = element('div',null,'sem-row');
  card.dataset.action=p.action_id;
  const main = element('div',null,'sem-row-main');
  main.append(button(p.title || '查看进展',() => openPoint(p),'sem-open'));
  main.append(element('small',metadata(p)));
  if (note) main.append(element('small',note));
  card.append(main, materials.check(p));
  return card;
}
function groups() {
  kind='groups'; returnTo=null; anchor=null; anchorDetail=null; related=null; controls();
  plot.setOverlay([], ''); plot.clearFocus();
  heading('相似进展',null);
  const layout = snapshot?.layout || {};
  const clusters = (layout.clusters || []).filter(c => week() || c.today_count);
  for (const c of clusters) {
    const count = week() ? c.count : c.today_count;
    const b=button(c.label + ' · ' + count, () => {
      const data = [...(layout.points || []),...(c.examples || [])].filter(p => p.cluster_id===c.id && (week() || p.day===day));
      openList('分组内进展',[...new Map(data.map(p=>[p.action_id,p])).values()], '该组共 ' + count + ' 项，下列为本版图中样本。');
      plot.group(c.id);
    },'sem-open');
    const box = element('div',null,'sem-row'); box.append(b); el('list').append(box);
  }
  const noise = (layout.points || []).filter(p => p.cluster_id == null && (week() || p.day===day));
  if (noise.length) el('list').append(button('未归组 · 图中 ' + noise.length, () => openList('未归组进展',noise,'显示本版图中样本')));
  status(!clusters.length && !noise.length ? '可以按描述查询该时段已编码的进展。' : '');
}
function openList(title, points, msg) {
  begin(); kind='list'; anchor=null; related=null; controls(); setOverlay();
  heading(title, query ? '返回命中' : '返回分组'); status(msg);
  lastList = points; let offset = 0;
  function more() {
    el('list').querySelector('[data-more]')?.remove();
    for (const p of points.slice(offset,offset+40)) el('list').append(row(p));
    offset+=40;
    if (offset<points.length) {
      const b=button('继续查看',more); b.dataset.more='1'; el('list').append(b);
    }
  }
  more();
}
function openBox(points) {
  plot.clearFocus();
  openList('框选进展',points,'选中当前视窗内 ' + points.length + ' 个已绘制点');
}
function showSearch() {
  kind='search'; anchor=null; anchorDetail=null; related=null; returnTo=null; controls();
  heading('查询命中', '结束检索'); setOverlay();
  if (!hits) return;
  const cov = hits.coverage || {};
  let note = rangeText() + ' · 已扫描 ' + (hits.scanned ?? 0) + ' 项 · 命中 ' + (hits.matched ?? hits.items.length) + ' 项';
  if (Number.isFinite(hits.result_cap) && hits.matched>hits.result_cap) note+=' · 可翻阅前 '+hits.result_cap+' 项';
  if (Number.isInteger(cov.total)) note += ' · 已就绪 ' + cov.ready + '/' + cov.total;
  if (hits.items.length && (!snapshot?.revision || hits.map_revision !== snapshot?.revision || !hits.items.some(p=>Number.isFinite(p.x)&&Number.isFinite(p.y))))
    note += ' · 当前日图缺少匹配坐标，命中可从列表打开';
  status(note);
  for (const p of hits.items) el('list').append(row(p,p.match_note));
  if (!hits.items.length) el('list').append(element('p','这个时段没有达到相似度要求的已编码进展。'));
  if (hits.has_more) el('list').append(button('更多命中',() => search(true)));
}
async function search(more=false) {
  const signal=begin();
  kind='search';
  if (!more) { anchor=null; related=null; hits=null; anchorDetail=null; plot.clearFocus(); plot.setOverlay([], ''); }
  heading('查询命中','结束检索'); controls(); status('正在搜索 ' + rangeText() + ' 的已编码进展…');
  try {
    const res=await request('/search',{query,...scope(),limit,offset:more && hits ? hits.items.length : 0},signal);
    if (signal.aborted) return;
    hits={...res,items:more && hits ? [...hits.items,...res.items] : res.items};
    lastSuccessfulQuery=query;
    showSearch();
  } catch(e) { if (!signal.aborted) { if(more && hits) showSearch(); status(e.message); } }
}
function selectSource(s) {
  const box=element('div',null,'sem-ev');
  box.append(element('p',s.title || '来源报道'));
  const msg = [s.kind === 'archived' ? '归档报道' : s.kind === 'publisher' ? '出版方材料' : '索引摘录'];
  if (s.published_at) msg.push(s.published_at.slice(0,10));
  if (s.revision) msg.push('r'+s.revision);
  box.append(element('small',msg.join(' · '),'desk-meta'));
  if(s.excerpt) box.append(element('p',s.excerpt,'sem-quote'));
  for(const a of [link('归档版本',s.path,true),link('发布者原文',s.url)]) if(a) box.append(a);
  return box;
}
function displayAction(p, more=false) {
  anchorDetail = more && anchorDetail ? {...p,sources:[...anchorDetail.sources,...p.sources]} : p;
  anchor={...anchor,...p};
  const item=anchorDetail;
  heading('所选进展', query ? '返回命中' : '返回列表'); controls();
  el('list').append(row(p));
  status('');
  const actions=element('div',null,'sem-tools');
  actions.append(button('附近相似',neighbors),button('追踪这件事',trace));
  el('list').append(actions,element('h3','来源'));
  for(const s of item.sources || []) el('list').append(selectSource(s));
  if(!item.sources?.length) el('list').append(element('p','尚无可回查的来源材料。'));
  if(item.sources_more) el('list').append(button('更多来源',() => loadDetail(true)));
  const back='/radar/world/semantic?day='+day;
  const links=element('div',null,'sem-tools');
  if(p.story_id) links.append(link('议题时间线','/radar/world/stories/'+encodeURIComponent(p.story_id)+'?'+new URLSearchParams({back}),true));
  if(p.progress_key) links.append(link('进展关系','/radar/world/relations?'+new URLSearchParams({progress:p.progress_key,back}),true));
  el('list').append(links);
}
async function loadDetail(more=false) {
  if(!anchor) return;
  const signal=begin(), offset=more ? anchorDetail.next_offset : 0;
  kind='detail';
  status('正在读取进展与来源…');
  try {
    const p=await request('/action?'+new URLSearchParams({action_id:anchor.action_id,limit:16,offset}),null,signal);
    if(!signal.aborted) displayAction(p,more);
  } catch(e) { if(!signal.aborted) {status(e.message); el('list').append(button('重试读取',()=>loadDetail(more)));} }
}
function openPoint(p) {
  if (!p?.action_id) return;
  if(kind==='list') returnTo={items:lastList.slice(),title:el('heading').textContent,msg:el('read-status').textContent};
  else if(kind!=='detail') returnTo=null;
  anchor={...p}; anchorDetail=null;
  heading('所选进展',query ? '返回命中' : '返回列表');
  locate(p); controls(); loadDetail();
}
async function neighbors() {
  if(!anchor) return;
  const signal=begin();
  kind='neighbors'; heading('附近相似','回到选中进展'); controls(); status('正在比较原始向量…');
  try {
    const res=await request('/neighbors',{anchor_id:anchor.action_id,...scope(),limit,offset:0},signal);
    if(signal.aborted) return;
    related=res; setOverlay(); locate(anchor);
    status(rangeText()+' · 锚点「'+anchor.title+'」 · '+(res.matched ?? res.items.length)+' 项相似线索，显示 '+res.items.length+' 项');
    for (const p of res.items) el('list').append(row(p,Number.isFinite(p.score) ? '余弦相似度 '+p.score.toFixed(3) : '相似线索'));
    if(!res.items.length) el('list').append(element('p','所选日期没有达到相似度要求的其他进展。'));
  } catch(e) { if(!signal.aborted) status(e.message); }
}
async function trace() {
  if(!anchor) return;
  const signal=begin();
  kind='trace'; related=null; setOverlay(); controls();
  heading('前后进展','回到选中进展'); status('正在查找「'+anchor.title+'」的前情与后续…');
  try {
    const res=await request('/trace',{anchor_id:anchor.action_id,...scope(),limit,offset:0},signal);
    if(signal.aborted) return;
    const dated=res.items || [], unknown=res.undated || [];
    related={...res,role:'trace',items:[...dated,...unknown]};setOverlay();
    let note='追踪「'+anchor.title+'」 · 首次收录 '+rangeText();
    if(res.same_story_truncated) note+=' · 显示部分同议题进展';
    if(res.unavailable) note+=' · '+res.unavailable;
    status(note);
    for(const p of dated) el('list').append(row(p,(p.match_kind==='same_story' ? '同一议题' : '可能相关')+(p.reason ? ' · '+p.reason : '')));
    if (unknown.length) el('list').append(element('h3','发生日期待核'));
    for(const p of unknown) el('list').append(row(p,p.reason || '可能相关'));
    if (!dated.length && !unknown.length) el('list').append(element('p','这个时段未找到可接入这条线的进展。可向前一天或后一天继续查。'));
  } catch(e) { if(!signal.aborted) status(e.message); }
}
el('back').onclick = () => {
  begin();
  if((kind==='trace' || kind==='neighbors') && anchor) {
    related=null; setOverlay(); locate(anchor); loadDetail();
  } else if(kind==='detail' && returnTo) {
    const old=returnTo; returnTo=null; plot.clearFocus(); openList(old.title,old.items,old.msg);
  } else if(kind==='search') {
    query=''; clearContext(); groups();
  } else if(query) {
    plot.clearFocus(); if(hits) showSearch(); else search();
  } else groups();
};
el('search').onsubmit = e => {
  e.preventDefault();
  const text=el('query').value.trim();
  if(!text) { el('query').focus(); return; }
  clearContext(); query=text; search();
};
el('filters').onsubmit = e => { e.preventDefault(); if(date.reportValidity()) navigate(date.value); };
el('days').onchange = () => navigate(day);
el('prev').onclick = () => navigate(offsetDay(day,-1));
el('next').onclick = () => navigate(offsetDay(day,1));
controls();
daily.load();

if (el('query').value.trim()) {
  query = el('query').value.trim();
  search();
}
