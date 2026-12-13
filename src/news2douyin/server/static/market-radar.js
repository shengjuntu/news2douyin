(() => {
  const mode=document.querySelector('select[name=mode]');
  if(mode){
    const update=()=>{
      const custom=document.querySelector('#custom');
      custom.hidden=mode.value!=='custom';
      custom.querySelector('input').required=!custom.hidden;
    };
    mode.addEventListener('change',update);update();
  }
  const summary=document.querySelector('#progress');
  if(summary?.dataset.state!=='running')return;
  let changed=false;
  document.addEventListener('input',()=>{changed=true});
  setInterval(()=>{
    if(document.hidden||changed||document.activeElement!==document.body||window.scrollY>60||document.querySelector('details[open]'))return;
    location.reload();
  },15000);
})();
