export const el = id => document.getElementById('sem-' + id);
export function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
export function button(label, act, cls = 'ghost') {
  const b = element('button', label, cls);
  b.type = 'button';
  b.addEventListener('click', act);
  return b;
}
export function link(label, href, internal = false) {
  if (typeof href !== 'string' || !href) return null;
  let url;
  try { url = new URL(href, location.origin); } catch { return null; }
  if (!['http:', 'https:'].includes(url.protocol) || (internal && url.origin !== location.origin)) return null;
  const a = element('a', label);
  a.href = url.href;
  if (url.origin !== location.origin) {
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
  }
  return a;
}
export const api = '/api/radar/world/semantic';
export async function request(path, payload, signal) {
  const options = {signal};
  if (payload != null) {
    options.method = 'POST';
    options.headers = {'Content-Type':'application/json'};
    options.body = JSON.stringify(payload);
  }
  const r = await fetch(api + path, options);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请求失败（HTTP ' + r.status + '）');
  return data;
}
export function offsetDay(date, diff) {
  const d = new Date(date + 'T00:00:00Z');
  d.setUTCDate(d.getUTCDate() + diff);
  return d.toISOString().slice(0, 10);
}
const labels=JSON.parse(document.getElementById('semantic-map').dataset.labels || '{}');
let regionNames;
try {regionNames=new Intl.DisplayNames('zh-CN',{type:'region'});} catch { /* Use the configured country labels. */ }
export function attributeLabel(kind, raw) {
  const value=String(raw || '').trim();
  if(!value) return '未标注';
  const key=value.toLowerCase(), defined=labels[kind]?.[key];
  if(typeof defined==='string' && defined) return defined;
  if(kind==='country' && /^[a-z]{2}$/i.test(key)) return regionNames?.of(key.toUpperCase()) || key.toUpperCase();
  return value;
}
export function metadata(p) {
  const parts = [p.occurred_on ? '发生 ' + p.occurred_on : '发生日期待核'];
  const receipt = p.day || p.first_day;
  if (receipt) parts.push('收录 ' + receipt);
  if (p.historical) parts.push('历史补录');
  const place = p.place?.trim();
  if (place) parts.push(/^[a-z]{2}$/i.test(place) ? attributeLabel('country',place) : place);
  else if(p.country) parts.push(attributeLabel('country',p.country));
  return parts.join(' · ');
}
