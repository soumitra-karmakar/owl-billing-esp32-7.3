(()=>{
 const src=new URL('owl_signature.wav?v=965',document.currentScript.src).href;
 const audio=new Audio(src);audio.preload='auto';audio.volume=1;audio.muted=false;
 const pending=new Map(),seen=new Set();let playing=false,overlay;
 const storageKey=k=>'owl-sound-v964:'+k;
 function played(k){try{return sessionStorage.getItem(storageKey(k))==='1';}catch(_){return false;}}
 function mark(k){try{sessionStorage.setItem(storageKey(k),'1');}catch(_){}}
 async function flush(){
  if(playing)return;
  for(const [key,expiry] of pending){
   if(Date.now()>expiry||played(key)){pending.delete(key);continue;}
   playing=true;
   try{audio.currentTime=0;await audio.play();mark(key);pending.delete(key);}
   catch(e){playing=false;console.warn('OWL payment audio playback failed:',e.name);}
   return;
  }
 }
 audio.addEventListener('ended',()=>{playing=false;flush();});
 audio.addEventListener('error',()=>{playing=false;});
 setInterval(()=>{if(pending.size&&!playing)flush();},2000);
 window.OWLSuccess={show(key){
  key=String(key||'unkeyed');if(seen.has(key))return;seen.add(key);
  if(!played(key)){pending.set(key,Date.now()+60000);flush();}
  if(overlay)overlay.remove();
  const el=document.createElement('div');overlay=el;el.className='owl-celebration';el.setAttribute('role','status');el.innerHTML='<div class="owl-celebration-card"><div class="success-check" aria-hidden="true">✓</div><h2>Payment successful</h2><p>Payment confirmed by OWL STORE.</p></div>';document.body.appendChild(el);
  setTimeout(()=>{el.remove();if(overlay===el)overlay=null;},2600);
 }};
})();
