import {el, element, button, link, request} from './semantic-ui.js?v=0.64.0';

const stances={reported:'报道所述',attributed:'引述',denied:'否认',context:'背景'};
function makeId() {
  const bytes=new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return [...bytes].map(b=>b.toString(16).padStart(2,'0')).join('');
}
export function initMaterials({scope,openPoint,focusQuestion,anchorId,searchQuery}) {
  const items=new Map();
  let key='', intentId='', delivered='', generation=0;
  let asking=false, sending=false;
  function show() {
    el('materials').hidden=!items.size;
    el('material-count').textContent='已选材料 · '+items.size+'/8 项进展';
    el('material-list').replaceChildren(...Array.from(items.values(),p => {
      const li=element('li');
      li.append(button(p.title,()=>openPoint(p),'sem-cite'),button('移除',()=>toggle(p,false)));
      return li;
    }));
    document.querySelectorAll('#sem-list input[data-pick]').forEach(box=>{
      box.checked=items.has(box.dataset.pick);
      box.disabled=items.size >= 8 && !box.checked;
    });
    el('ask').disabled=asking; el('research').disabled=sending;
  }
  function invalidate() {
    ++generation;
    asking=false; sending=false;
    key=''; intentId=''; delivered='';
    el('answer').replaceChildren(); el('dispatch').replaceChildren(); show();
  }
  function toggle(p,on) {
    if(on && items.size<8) items.set(p.action_id,p);
    if(!on) items.delete(p.action_id);
    invalidate();
  }
  function check(p) {
    const label=element('label');
    label.title='选为问答或深入调查的材料';
    const box=element('input');
    box.type='checkbox'; box.dataset.pick=p.action_id;
    box.setAttribute('aria-label','选为材料 · '+p.title);
    box.checked=items.has(p.action_id); box.disabled=items.size>=8 && !box.checked;
    box.onchange=()=>toggle(p,box.checked);
    label.append(box);
    return label;
  }
  function payload(target) {
    const question=el('query').value.trim();
    if(!question) {target.textContent='请在上方输入要核对的问题。';focusQuestion();return null;}
    if(!items.size) return null;
    const {start_day,end_day}=scope();
    return {question,action_ids:[...items.keys()].sort(),start_day,end_day,anchor_id:anchorId?.() || undefined};
  }
  function finding(f) {
    const box=element('div',null,'sem-ev');
    box.append(element('small',stances[f.stance] || '材料回答','desk-meta'),element('p',f.text));
    for(const c of f.citations || []) {
      const citation=element('div',null,'sem-quote');
      const p=items.get(c.action_id);
      if(p) citation.append(button('定位 · '+(c.title || p.title),()=>openPoint(p),'sem-cite'));
      if(c.quote) citation.append(element('p',c.quote));
      if(c.context && c.context!==c.quote) {
        const more=element('details');
        more.append(element('summary','查看引文上下文'),element('p',c.context));
        citation.append(more);
      }
      for(const a of [link('归档版本',c.path,true),link('原文',c.url)]) if(a) citation.append(a);
      box.append(citation);
    }
    return box;
  }
  el('ask').onclick=async()=>{
    const box=el('answer'), data=payload(box);
    if(!data || asking) return;
    const mark=generation;
    asking=true; show(); box.textContent='正在依据所选材料回答…';
    try {
      const result=await request('/answer',data);
      if(mark!==generation) return;
      box.replaceChildren(element('h3','材料问答'),element('p',data.question));
      if(result.message) box.append(element('p',result.message,'desk-meta'));
      for(const f of result.findings || []) box.append(finding(f));
    } catch(e) { if(mark===generation) box.textContent=e.message; }
    finally { if(mark===generation) {asking=false;show();} }
  };
  el('research').onclick=async()=>{
    const box=el('dispatch'), data=payload(box);
    if(!data || sending) return;
    data.search_query=searchQuery?.() || '';
    const nowKey=JSON.stringify(data);
    if(nowKey !== key) {key=nowKey;intentId=makeId();delivered='';}
    if(delivered) {location.assign(delivered); return;}
    const mark=generation;
    sending=true;show();box.textContent='正在发起深入调查…';
    try {
      const result=await request('/research',{...data,request_id:intentId});
      if(mark!==generation) return;
      const a=link('打开调查',result.path,true);
      box.replaceChildren(element('p',result.error || result.status || '调查已创建'));
      if(a) {delivered=a.href;box.append(a);}
    } catch(e) { if(mark===generation) box.textContent=e.message; }
    finally { if(mark===generation){ sending=false;show(); } }
  };
  el('clear').onclick=()=>{items.clear();invalidate();};
  el('query').addEventListener('input',invalidate);
  return {check,clear(){items.clear();invalidate();}};
}
