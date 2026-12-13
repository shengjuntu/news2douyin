(async()=>{
  const box=document.getElementById('market-picks');
  if(!box)return;
  try{
    const response=await fetch('/api/v1/trade-policy/market-picks',{cache:'no-store',redirect:'error'});
    if(!response.ok)return;
    const {items}=await response.json(), list=box.querySelector('.market-pick-list');
    for(const x of items){
      if(!/^[a-f0-9]{64}$/.test(x.id))continue;
      const link=document.createElement('a'), label=document.createElement('small');
      label.textContent=x.label;
      link.href='/radar/trade-policy/discovery/'+x.id;
      link.append(label,document.createTextNode(x.title));
      list.appendChild(link);
    }
    box.hidden=!list.children.length;
  }catch{/* A disconnected analysis server must not block the policy dashboard. */}
})();
