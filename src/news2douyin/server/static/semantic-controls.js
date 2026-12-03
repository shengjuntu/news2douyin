import {el, element, link, request} from './semantic-ui.js?v=0.64.0';

function initNative(input, mic, note) {
  const Speech=window.SpeechRecognition || window.webkitSpeechRecognition;
  if(!Speech || !window.isSecureContext) {
    note.textContent='语音输入在支持识别的 HTTPS 浏览器中可用。';
    return;
  }
  let recognition;
  mic.hidden=false;
  mic.onclick=()=>{
    if(recognition) {recognition.stop();return;}
    const before=input.value.trim();
    let finalText='', received=false;
    try {
      recognition=new Speech();
      recognition.lang='zh-CN';recognition.interimResults=true;recognition.continuous=false;
      recognition.onresult=e=>{
        let pending='';
        for(let i=e.resultIndex;i<e.results.length;i++) {
          const text=e.results[i][0].transcript;
          if(e.results[i].isFinal) {finalText+=text;received=true;} else pending+=text;
        }
        input.value=(before+(before?' ':'')+finalText+pending).trim().slice(0,600);
        input.dispatchEvent(new Event('input',{bubbles:true}));
      };
      recognition.onerror=e=>{note.textContent=e.error==='not-allowed' ? '未获得麦克风权限，可直接输入文字。' : '语音识别未完成，可编辑文字后搜索。';};
      recognition.onend=()=>{
        recognition=null;mic.textContent='语音输入';mic.setAttribute('aria-pressed','false');
        if(received) note.textContent='文字可编辑，确认后点「在图上查找」。';
        else if(note.textContent.startsWith('正在')) note.textContent='未获得完整转写，可直接输入。';
        input.focus();
      };
      recognition.start();
      mic.textContent='结束录音';mic.setAttribute('aria-pressed','true');
      note.textContent='正在使用浏览器语音识别…';
    } catch {recognition=null;mic.textContent='语音输入';note.textContent='当前浏览器无法开始录音，可直接输入。';}
  };
}
export function initSpeech(input, mic, note) {
  initNative(input, mic, note);
  const nativeClick = mic.onclick, nativeAvailable = !mic.hidden;
  const file = el('file'), upload = el('audio'), cancel = el('cancel-mic');
  const mimeByExt = {ogg:'audio/ogg',oga:'audio/ogg',webm:'audio/webm',mp3:'audio/mpeg',m4a:'audio/mp4',mp4:'audio/mp4',wav:'audio/wav',flac:'audio/flac'};
  let relay = null, state = '', generation = 0, stream, recorder, timer, transfer;
  function release() {
    clearTimeout(timer);
    if(recorder?.state === 'recording') recorder.stop();
    recorder = null;
    stream?.getTracks().forEach(t=>t.stop()); stream=null;
  }
  function controls() {
    if(!relay) return;
    mic.disabled = !!state && state !== 'recording';
    mic.textContent = state === 'recording' ? '完成录音并转写' : '语音输入';
    mic.setAttribute('aria-pressed',String(state==='recording'));
    cancel.hidden=!state; upload.disabled=!!state;
  }
  function stop() {
    ++generation;
    transfer?.abort();release();state='';controls();
  }
  cancel.onclick=()=>{stop();note.textContent='已取消。';};
  window.addEventListener('pagehide',stop);
  async function transcribe(blob, type) {
    if(!blob.size || blob.size>8*1024*1024) {note.textContent='音频必须大于零且不超过 8 MiB。';state='';controls();return;}
    const token=++generation;
    transfer=new AbortController();state='sending';controls();
    note.textContent='正在转写，文字返回后可编辑…';
    try {
      const res=await fetch('/api/radar/world/semantic/transcribe',{method:'POST',body:blob,
        headers:{'Content-Type':type},signal:transfer.signal});
      const data=await res.json().catch(()=>({}));
      if(!res.ok) throw new Error(typeof data.detail==='string'?data.detail:'语音转写失败（HTTP '+res.status+'）');
      if(token!==generation) return;
      const spoken=String(data.text || '').trim();
      if(!spoken) throw new Error('没有识别到文字。');
      const full=[input.value.trim(),spoken].filter(Boolean).join(' ');
      input.value=full.slice(0,600);input.dispatchEvent(new Event('input',{bubbles:true}));input.focus();
      note.textContent=full.length>600?'转写已保留前 600 字，确认后再搜索。':'请确认或编辑文字，然后搜索。';
    } catch(e) {if(token===generation) note.textContent=e.message;}
    finally {if(token===generation){state='';transfer=null;controls();}}
  }
  upload.onclick=()=>{file.value='';file.click();};
  file.onchange=()=>{
    const f=file.files[0];
    if(!f || !relay || state) return;
    const type=f.type.split(';')[0];
    const accepted=Object.values(mimeByExt).includes(type)||type==='audio/x-wav';
    const mime=accepted?type:mimeByExt[f.name.split('.').pop().toLowerCase()];
    if(!mime){note.textContent='请选择 WAV、MP3、M4A、FLAC、OGG 或 WebM 音频。';return;}
    transcribe(f,mime);
  };
  async function record() {
    if(state==='recording') {state='stopping';controls();if(recorder?.state==='recording')recorder.stop();return;}
    if(state) return;
    const token=++generation;
    state='permission';controls();note.textContent='正在等待麦克风权限…';
    try {
      const incoming=await navigator.mediaDevices.getUserMedia({audio:true});
      if(token!==generation){incoming.getTracks().forEach(t=>t.stop());return;}
      stream=incoming;
      const type=['audio/webm','audio/ogg','audio/mp4'].find(t=>MediaRecorder.isTypeSupported(t));
      const rec=type?new MediaRecorder(stream,{mimeType:type}):new MediaRecorder(stream);
      recorder=rec;
      const parts=[]; let bytes=0;
      rec.ondataavailable=e=>{if(token!==generation)return;bytes+=e.data.size;if(bytes>8*1024*1024){stop();note.textContent='录音超过 8 MiB，请缩短后重试。';}else parts.push(e.data);};
      rec.onerror=()=>{if(token===generation){stop();note.textContent='麦克风录音出错，可以上传语音。';}};
      rec.onstop=()=>{
        if(token!==generation)return;
        const mime=(rec.mimeType || type || '').split(';')[0];
        release();
        if(!Object.values(mimeByExt).includes(mime)){state='';controls();note.textContent='浏览器录音格式不受支持，可以上传语音。';return;}
        transcribe(new Blob(parts,{type:mime}),mime);
      };
      rec.start(500);state='recording';controls();
      note.textContent='正在录音，最长 60 秒。完成后发送到已配置的转写服务。';
      timer=setTimeout(()=>{if(rec.state==='recording') rec.stop();},60000);
    } catch(e) {if(token===generation){ stop();note.textContent='无法开始录音，可以上传语音或输入文字。';}}
  }
  return enabled=>{
    if(relay===enabled) return;
    if(relay) stop();
    relay=enabled;
    upload.hidden=!relay; cancel.hidden=true;
    const canRecord=!!(window.isSecureContext && navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
    mic.hidden=relay?!canRecord:!nativeAvailable;
    mic.onclick=relay?record:nativeClick;
    mic.title=relay?'录音并发送到已配置的转写服务':'使用浏览器的语音识别';
    if(!relay) {
      note.textContent=nativeAvailable?'':'当前浏览器和服务环境仅支持文字输入。';
      return;
    }
    controls();
    note.textContent=canRecord?'语音由已配置的转写服务处理，转写后可编辑。':'可上传语音到已配置的转写服务，或直接输入文字。';
  };
}
const states={absent:'尚无日图',queued:'排队中',building:'生成中',ready:'已发布',empty:'该窗口无动作记录',partial:'部分完成',failed:'生成失败'};
function historyTable(rows) {
  const box=el('jobs');box.replaceChildren();
  if(!rows?.length) return;
  const table=element('table'), head=table.createTHead().insertRow(), body=table.createTBody();
  for(const name of ['日期','任务','版本']) head.append(element('th',name));
  for(const item of rows) {
    const r=body.insertRow();
    r.insertCell().append(link(item.day,'?day='+encodeURIComponent(item.day),true));
    r.insertCell().textContent=states[item.state] || item.state;
    r.insertCell().textContent=item.revision?'v'+item.revision:'—';
  }
  box.append(table);
}
export function initDaily({day,navigate,update}) {
  const today=document.getElementById('semantic-map').dataset.today;
  let poll,version=0,sending=false;
  async function load() {
    clearTimeout(poll);
    const current=day(), seq=++version;
    try {
      const d=await request('?'+new URLSearchParams({day:current}));
      if(seq!==version || current!==day()) return;
      const notes=[states[d.state] || d.state];
      if(d.revision) notes.push('v'+d.revision);
      if(d.cutoff_at) notes.push('数据截至 '+new Date(d.cutoff_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})+' 北京时间');
      if(d.stale) notes.push('新数据待更新');
      if(d.source_coverage && !d.source_coverage.bootstrap_complete) notes.push('旧进展初次扫描中，当前数量为暂计');
      if(d.embedding_state==='disabled') notes.push('向量生成已停用');
      if(d.embedding_state==='unconfigured') notes.push('尚未配置嵌入服务');
      if(d.embedding_state==='error') notes.push('最近一次向量任务出错');
      if(!d.enabled) notes.push('地图后台已停用');
      if(d.error) notes.push(d.error);
      el('status').textContent=notes.join(' · ');
      const c=d.coverage;
      el('coverage').textContent=d.revision?'本版当日应处理 '+c.total+' · 已编码 '+c.ready+' · 等待 '+c.pending+' · 编码中 '+c.running+' · 缺材料 '+c.missing+' · 失败 '+c.failed:'首次发布后显示向量覆盖数量。';
      el('generate').textContent=(d.revision?'更新':'生成')+(current===today?'今日版':'日图');
      el('today').hidden=current===today;
      el('generate').disabled=d.state==='building' || sending || !d.enabled;
      el('today').disabled=sending || !d.enabled;
      el('range').querySelector('button').disabled=sending || !d.enabled;
      el('schedule').textContent='每日北京时间 '+(d.schedule_time || '00:30')+' 生成前一日地图。';
      const idx=d.world_index_coverage?.state, names={pending:'等待扫描',indexing:'扫描中',scanned:'已完成一轮',disabled:'已停用',error:'扫描出错'};
      el('index').textContent=idx?'上游事件索引 · '+(names[idx] || idx):'';
      historyTable(d.history);update(d);
      const busy=['queued','building'].includes(d.state) || el('manage').open && d.history?.some(r=>['queued','building'].includes(r.state));
      if(d.enabled && (busy || d.stale || d.state==='partial' && (d.background_coverage?.pending || d.background_coverage?.running || !d.source_coverage?.bootstrap_complete)))
        poll=setTimeout(load,busy?6500:30000);
    } catch(e) {
      if(seq!==version || current!==day()) return;
      el('status').textContent='读取日图失败 · '+e.message;
      if(!el('empty').hidden) el('empty').textContent='日图暂不可用，可以查询已编码的进展';
      poll=setTimeout(load,30000);
    }
  }
  async function generate(start,end,showDay) {
    if(sending) return;
    sending=true;
    const b=[el('generate'),el('today'),el('range').querySelector('button')];
    b.forEach(n=>n.disabled=true);
    try {
      const r=await request('/generate',{start_day:start,end_day:end});
      el('feedback').textContent='已提交 '+r.requested+' 天的任务';
      if(showDay && showDay!==day()) navigate(showDay);
    } catch(e) {el('feedback').textContent=e.message;}
    finally {sending=false;load();}
  }
  el('manage').addEventListener('toggle',()=>{if(el('manage').open) load();});
  el('generate').onclick=()=>generate(day(),day());
  el('today').onclick=()=>generate(today,today,today);
  el('range').onsubmit=e=>{
    e.preventDefault();
    generate(el('range').elements.start.value,el('range').elements.end.value);
  };
  return {load};
}
