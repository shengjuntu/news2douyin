(() => {
'use strict';
const root = document.querySelector('[data-radar]');
if (!root) return;
const facetRequests=new Map(),facetStatus=document.querySelector('[data-radar-facet-status]'),facetRetry=document.querySelector('[data-radar-facet-retry]');
function facetKey(){const u=new URL(root.dataset.radarFacetUrl,location.href);for(const key of ['offset','limit','view'])u.searchParams.delete(key);u.searchParams.sort();return u.pathname+'?'+u.searchParams;}
function applyFacets(d){
 const valid=n=>typeof n==='number'&&Number.isSafeInteger(n)&&n>=0;
 if(!valid(d.total)||!d.radar_stats||!['total','analyzed','source_count'].every(k=>valid(d.radar_stats[k]))||!Array.isArray(d.channels)||!Array.isArray(d.providers)||![...d.channels,...d.providers].every(row=>valid(row.count)))throw Error('精确统计响应不完整');
 for(const n of root.querySelectorAll('[data-radar-stat]'))n.textContent=(n.dataset.radarStat==='total'?d.total:d.radar_stats[n.dataset.radarStat]).toLocaleString('zh-CN');
 const pages=root.querySelector('[data-radar-pages]');if(pages){const totalPages=Math.ceil(d.total/Number(pages.dataset.limit));pages.textContent=d.total?'第 '+pages.dataset.page+' / '+totalPages.toLocaleString('zh-CN')+' 页 · 共 '+d.total.toLocaleString('zh-CN')+' 条':'当前范围共 0 条';}
 const channels=new Map(d.channels.map(row=>[row.id,row.count])),providers=new Map(d.providers.map(row=>[row.id,row.count]));
 for(const n of root.querySelectorAll('[data-radar-channel-count]'))n.textContent=channels.has(n.dataset.radarChannelCount)?channels.get(n.dataset.radarChannelCount).toLocaleString('zh-CN'):'…';
 for(const n of root.querySelectorAll('[data-radar-provider-label]'))n.textContent=n.dataset.radarProviderLabel+' · '+(providers.has(n.value)?providers.get(n.value).toLocaleString('zh-CN'):'…');
 const history=root.querySelector('[data-radar-historical]');if(history)history.hidden=!(d.historical&&d.total>0);
 const empty=root.querySelector('[data-radar-empty-label]');if(empty)empty.textContent=d.total===0?'当前范围没有事件。':'当前页没有可展示的事件，可返回上一页查看。';
}
async function loadFacets(refresh=false){
 if(!root.dataset.radarFacetUrl||!facetStatus)return;
 const key=facetKey();if(refresh)facetRequests.delete(key);
 for(const n of root.querySelectorAll('[data-radar-stat],[data-radar-channel-count]'))n.textContent='…';
 for(const n of root.querySelectorAll('[data-radar-provider-label]'))n.textContent=n.dataset.radarProviderLabel+' · …';
 const pages=root.querySelector('[data-radar-pages]');if(pages)pages.textContent='第 '+pages.dataset.page+' 页 · 总页数统计中';
 const empty=root.querySelector('[data-radar-empty-label]');if(empty)empty.textContent='当前页没有可展示的事件，完整范围统计中。';
 root.dataset.facetState='loading';facetStatus.classList.remove('desk-error');facetStatus.textContent='精确统计中，事件列表可继续操作。';facetRetry.disabled=true;facetRetry.textContent='统计中…';
 if(!facetRequests.has(key))facetRequests.set(key,fetch(key,{cache:'no-store'}).then(async response=>{if(!response.ok)throw Error('统计服务暂时不可用');const result=await response.json();return result;}));
 try{const result=await facetRequests.get(key);if(key!==facetKey())return;applyFacets(result);root.dataset.facetState='ready';facetStatus.textContent='当前范围的精确统计已更新。';facetRetry.textContent='刷新统计';}
 catch(error){facetRequests.delete(key);if(key!==facetKey())return;root.dataset.facetState='error';facetStatus.classList.add('desk-error');facetStatus.textContent='精确统计暂未完成，请重试。事件列表和翻页仍可使用。';facetRetry.textContent='重试统计';const pages=root.querySelector('[data-radar-pages]');if(pages)pages.textContent='第 '+pages.dataset.page+' 页 · 总页数暂不可用';}
 finally{if(key===facetKey())facetRetry.disabled=false;}
}
facetRetry?.addEventListener('click',()=>loadFacets(true));

// Full navigation keeps shareable filters and permits separate list and graph queries.
const scrollKey = 'n2d:organized-list-scroll';
function rememberList(target) {
  try {
    const url = new URL(target.href, location.href);
    sessionStorage.setItem(scrollKey, JSON.stringify({
      path: url.pathname, offset: url.searchParams.get('offset') || '0', y: window.scrollY,
      filters: ['channel','band','q','provider','country','period','topic','mode','limit'].map(k => url.searchParams.get(k) || ''),
    }));
  } catch { /* Storage may be disabled in private browsing. */ }
}
if (root.dataset.currentView === 'list') {
  root.addEventListener('click', event => {
    const link = event.target.closest('a[data-event-graph],a[data-radar-view="graph"]');
    if (link) rememberList(link);
  });
  const here = new URL(location.href);
  try {
    const stored = JSON.parse(sessionStorage.getItem(scrollKey) || 'null');
    const cameFromGraph = document.referrer && new URL(document.referrer).origin === location.origin
      && new URL(document.referrer).searchParams.get('view') === 'graph';
    const comparable = ['channel','band','q','provider','country','period','topic','mode','limit']
      .map(k => here.searchParams.get(k) || '');
    if (cameFromGraph && stored && stored.path === here.pathname && stored.offset === (here.searchParams.get('offset') || '0')
        && JSON.stringify(comparable) === JSON.stringify(stored.filters) && !here.hash && Number.isFinite(stored.y)) {
      requestAnimationFrame(() => window.scrollTo(0, stored.y));
    }
  } catch { /* The fragment and browser history still work without saved scroll. */ }
  loadFacets();
}
})();
