(() => {
  const form=document.querySelector(".tw-form"), panel=document.querySelector("#new");
  const add=document.getElementById("open-form"), soy=document.getElementById("soy");
  const field=k=>form.elements.namedItem(k);
  add.addEventListener("click",()=>{
    if (!soy){location.href=form.action.replace(/\/watch$/,"")+"?product=#new";return}
    panel.open=true;panel.scrollIntoView();field("product").focus();
  });
  if(soy)soy.onclick=()=>{
    field("product").value="大豆";field("hs").value="120190";
    field("reporter").value="156 · 中国";field("partner").value="000 · 基准";field("product").focus();
  };
  for(const key of ["reporter","partner"])field(key).onfocus=()=>field(key).select();
  // Only replace read-only content, never interrupt form edits, evidence or scrolling.
  const update=document.getElementById("update");
  const url=new URL(location.href);url.searchParams.delete("queued");
  if(url.hash==="#new")panel.open=true;
  if(!document.querySelector(".tw-task"))return;
  let busy=false;
  window.setInterval(async()=>{
    if(document.hidden||busy)return;
    busy=true;
    try{
      const r=await fetch(url,{cache:"no-store",redirect:"error"});
      if(!r.ok)return;
      const d=new DOMParser().parseFromString(await r.text(),"text/html");
      const changed=[".tw-tasklist","#leads nav",".tw-idea"].some(k=>
        d.querySelector(k)?.textContent!==document.querySelector(k)?.textContent);
      if(!changed)return;
      update.textContent="有更新，点击查看";
      if(panel.open||document.querySelector(".tw-source[open]")||scrollY>40||document.activeElement!==document.body)return;
      location.replace(url);
    }catch{}finally{busy=false}
  },12000);
})();
