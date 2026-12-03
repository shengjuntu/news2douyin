import {el, element, attributeLabel} from './semantic-ui.js?v=0.64.0';
const NS = 'http://www.w3.org/2000/svg';
function svg(tag, attrs) {
  const n = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) n.setAttribute(key, value);
  return n;
}
function color(key) {
  if (!key) return '#8697a4';
  let hash = 0;
  for (const c of key) hash = (hash * 31 + c.charCodeAt(0)) >>> 0;
  return 'hsl(' + (hash * 137 % 360) + ' 62% 64%)';
}
const projectable = p => Number.isFinite(p?.x) && Number.isFinite(p?.y);

export function createPlot(onPoint, onBox) {
  const plot = el('plot'), picker = el('points');
  let data, showWeek = false, overlay = [], extra = null, activeId = '', role = '', highlightGroup = null;
  let drag = null, ignoreClickUntil = 0;
  let cache = new Map(), overlays = new Set(), scale = 1, center = [0, 0], rect = null, start = null;
  const all = () => Array.from(cache.values());
  const xy = p => [350+(p.x-center[0])*196*scale, 210-(p.y-center[1])*196*scale];
  const toMap = e => new DOMPoint(e.clientX,e.clientY).matrixTransform(plot.getScreenCTM().inverse());
  const modeColor = () => el('color').value;
  function rebuild() {
    cache = new Map();
    overlays = new Set();
    for (const p of data?.layout?.points || []) {
      if ((showWeek || p.day === data.day) && projectable(p)) cache.set(p.action_id, p);
    }
    if (extra && projectable(extra)) cache.set(extra.action_id, extra);
    for (const p of overlay) {
      if (projectable(p)) {
        cache.set(p.action_id, {...cache.get(p.action_id), ...p});
        overlays.add(p.action_id);
      }
    }
    picker.replaceChildren(new Option('选择进展', ''));
    for (const p of all()) picker.add(new Option((p.day || '') + ' · ' + p.title, p.action_id));
    picker.value = activeId;
    draw();
  }
  function legend(points) {
    const key = modeColor(), box = el('legend');
    box.replaceChildren();
    if (key === 'cluster_id') {
      box.append(element('span','颜色表示语义分组'));
    } else {
      const counts = new Map();
      for (const p of points) counts.set(p[key] || '', (counts.get(p[key] || '') || 0) + 1);
      const sample = [...counts].sort((a,b) => b[1]-a[1]);
      for (const [val] of sample.slice(0,8)) {
        const tag = element('span', null, 'sem-key');
        const chip = element('i', null, 'sem-swatch');
        chip.style.background = color(val);
        tag.dataset.value=val;
        tag.append(chip, document.createTextNode(attributeLabel(key,val)));
        box.append(tag);
      }
      if (sample.length > 8) box.append(element('span','另 ' + (sample.length-8) + ' 类'));
    }
    if (showWeek) box.append(element('span','● 当日收录　○ 前六日'));
    if (overlays.size) box.append(element('span',role === 'trace' ? '绿环 · 追踪进展' : role === 'near' ? '青环 · 相似线索' : '金环 · 查询命中'));
  }
  function draw() {
    plot.replaceChildren();
    const points = all(), layer = document.createDocumentFragment(), key = modeColor();
    // Paint selected points last, leaving overlapping base points selectable in the picker.
    for (const p of points.sort((a,b) => (overlays.has(a.action_id)+2*(a.action_id === activeId))-(overlays.has(b.action_id)+2*(b.action_id === activeId)))) {
      const [x, y] = xy(p);
      if (x < 0 || x > 700 || y < 0 || y > 420) continue;
      const on = p.action_id === activeId, hit = overlays.has(p.action_id), stroke = color(p[key]);
      const selectedGroup = highlightGroup !== null && (p.cluster_id || '') === highlightGroup;
      if (on || hit) layer.append(svg('circle', {cx:x,cy:y,r:on ? 9 : 6.7,fill:'none',
        stroke:on ? '#fff' : role === 'trace' ? '#95d391' : role === 'near' ? '#5dcdbf' : '#ffbd61','stroke-width':on ? 2.5 : 1.6,'pointer-events':'none'}));
      const dot = svg('circle',{cx:x,cy:y,r:on || hit ? 4.6 : 3.5,fill:p.day === data?.day ? stroke : '#101923',
        stroke,'stroke-width':1.6,opacity:on || hit || selectedGroup ? 1 : (overlays.size || highlightGroup !== null) ? .41 : .9});
      dot.dataset.action = p.action_id;
      const title = svg('title',{}); title.textContent = p.title;
      dot.append(title);
      dot.addEventListener('click', () => { if (plot.dataset.box !== 'true' && performance.now()>ignoreClickUntil) onPoint(p); });
      layer.append(dot);
    }
    plot.append(layer);
    legend(points);
    plot.style.touchAction = scale > 1 || plot.dataset.box === 'true' ? 'none' : 'pan-y';
    el('zoom-out').disabled = scale <= 1;
    el('zoom-in').disabled = scale >= 16;
    el('empty').hidden = points.length > 0;
    if (!points.length) el('empty').textContent = data?.revision ? '本时段没有可绘制的进展' : '暂无已发布日图，仍可查已编码进展';
    const layout = data?.layout || {};
    const total = showWeek ? layout.point_count : layout.today_count;
    el('display').textContent = '图中 ' + points.length + ' 点' + (Number.isInteger(total) ? ' · 本版范围内已布局 ' + total + ' 项' : '') +
      (layout.provisional && points.length ? ' · 临时坐标' : '');
  }
  function focus(p) {
    activeId = p.action_id; highlightGroup = null;
    if (projectable(p)) {
      extra = p;
      center = [p.x,p.y];
      scale = Math.max(scale,2);
    }
    rebuild();
  }
  function reset() { center = [0,0]; scale = 1; draw(); }
  function endBox() {
    if (rect) rect.remove();
    start = null; rect = null;
  }
  function toggleBox(on) {
    endBox();
    plot.dataset.box = String(on);
    el('box').setAttribute('aria-pressed',String(on));
    plot.style.touchAction = on || scale > 1 ? 'none' : 'pan-y';
  }
  el('box').onclick = () => toggleBox(plot.dataset.box !== 'true');
  plot.addEventListener('pointerdown', e => {
    if(e.button !== 0) return;
    if(plot.dataset.box !== 'true') {
      if(scale>1) drag={start:toMap(e),pan:[...center],moved:false};
      return;
    }
    e.preventDefault();
    start = toMap(e);
    rect = svg('rect',{x:start.x,y:start.y,width:0,height:0,fill:'#5dcdbf','fill-opacity':.15,stroke:'#80ebdf','pointer-events':'none'});
    plot.append(rect);
    plot.setPointerCapture(e.pointerId);
  });
  plot.addEventListener('pointermove', e => {
    if(drag && e.buttons) {
      const p=toMap(e), dx=p.x-drag.start.x, dy=p.y-drag.start.y;
      if(!drag.moved && Math.hypot(dx,dy)<5) return;
      drag.moved=true;
      if(!plot.hasPointerCapture(e.pointerId)) plot.setPointerCapture(e.pointerId);
      center=[drag.pan[0]-dx/(196*scale),drag.pan[1]+dy/(196*scale)];draw();
      return;
    }
    if (!start) return;
    const q = toMap(e);
    for (const [k,v] of Object.entries({x:Math.min(start.x,q.x),y:Math.min(start.y,q.y),width:Math.abs(q.x-start.x),height:Math.abs(q.y-start.y)})) rect.setAttribute(k,v);
  });
  plot.addEventListener('pointerup', e => {
    if(drag) { if(drag.moved) ignoreClickUntil=performance.now()+120; drag=null;return; }
    if (!start) return;
    const q = toMap(e);
    const left = Math.min(start.x,q.x), right = Math.max(start.x,q.x), top = Math.min(start.y,q.y), bottom = Math.max(start.y,q.y);
    const hits = all().filter(p => { const [x,y] = xy(p); return x >= left && x <= right && y >= top && y <= bottom; });
    toggleBox(false);
    onBox(hits);
  });
  plot.addEventListener('pointercancel', () => {drag=null;toggleBox(false);});
  plot.addEventListener('keydown',e=>{
    const arrows={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,1],ArrowDown:[0,-1]};
    const direction=arrows[e.key];
    if(direction && scale>1) {e.preventDefault();center=center.map((v,i)=>v+direction[i]*.25/scale);draw();}
  });
  el('color').onchange = draw;
  el('zoom-in').onclick = () => { scale=Math.min(16,scale*2); draw(); };
  el('zoom-out').onclick = () => { scale=Math.max(1,scale/2); if(scale===1) center=[0,0]; draw(); };
  el('reset').onclick = reset;
  picker.onchange = () => { const p = cache.get(picker.value); if (p) onPoint(p); };
  return {
    setDaily(snapshot, week) { data=snapshot; showWeek=week; rebuild(); },
    setOverlay(points, kind) { overlay=points; role=kind; rebuild(); },
    clearFocus() { drag=null;activeId=''; extra=null; highlightGroup=null; center=[0,0]; scale=1; toggleBox(false); rebuild(); },
    group(id) { highlightGroup=id || ''; draw(); },
    focus, find:id => cache.get(id),
  };
}
