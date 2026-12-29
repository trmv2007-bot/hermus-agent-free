(() => {
  const $ = (s) => document.querySelector(s);
  const token = new URLSearchParams(location.search).get('token') || localStorage.getItem('rover_gateway_token') || '';

  async function api(path, options={}) {
    const headers = new Headers(options.headers || {});
    headers.set('Accept','application/json');
    if(token) headers.set('X-Rover-Token', token);
    if(options.body && !headers.has('Content-Type')) headers.set('Content-Type','application/json');
    // Reads go through the room's one scheduler (scheduler.js); writes keep
    // their own socket so an approval never waits behind a poll.
    const method=String(options.method||'GET').toUpperCase();
    let ok, status, data, text;
    if(method==='GET' && window.RoverBus){
      const res=await window.RoverBus.get(path,{...options,headers});
      ok=res.ok; status=res.status; data=res.data; text=res.text||'';
    }else{
      const r=await fetch(path,{...options,headers});
      ok=r.ok; status=r.status; text=await r.text();
      try{ data=text?JSON.parse(text):{} }catch{ data={message:text}; }
    }
    if(!ok){
      const body=(data&&typeof data==='object')?data:{};
      const raw=String(body.message||body.detail||body.error||'').trim();
      const htmlError=raw.startsWith('<!') || raw.toLowerCase().includes('<html') || String(text||'').trim().startsWith('<!');
      throw new Error(htmlError ? 'Personal Space is temporarily unavailable.' : (raw||('HTTP '+status)));
    }
    return data&&typeof data==='object'?data:{};
  }

  const esc=(v)=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  let snapshot=null;

  function render(data){
    snapshot=data;
    const status=$('#personalSpaceStatus');
    const headline=$('#personalSpaceHeadline');
    const detail=$('#personalSpaceDetail');
    const proposal=$('#personalSpaceProposal');
    if(status) status.textContent=String(data.status||'quiet').replace(/_/g,' ').replace(/^./, function(c){ return c.toUpperCase(); });
    if(headline){
      headline.textContent=data.status==='proposal_ready'
        ? 'Rover found something worth showing you.'
        : data.status==='curious'
          ? 'Rover is exploring a thought.'
          : data.status==='waiting'
            ? 'Rover is giving you space.'
            : data.status==='daily_cap'
              ? 'Rover has finished its background time for today.'
              : data.status==='resting'
                ? 'Rover is keeping quiet.'
                : 'Rover has its own time.';
    }
    if(detail){
      const idle=Math.floor(Number(data.idle_for_seconds||0)/60);
      detail.textContent=data.status==='proposal_ready'
        ? String(data.pending_proposals||1)+' suggestion waiting for you'
        : data.status==='curious'
          ? 'Thinking privately; no action is being taken.'
          : data.status==='daily_cap'
            ? 'No more background time today.'
            : idle+' min since you were last active';
    }
    if(proposal){
      const p=(data.proposals||[]).find(x=>x.status==='pending');
      proposal.innerHTML=p
        ? '<strong>'+esc(p.title)+'</strong><small>'+esc(p.summary||'')+'</small>'
        : '<span>No proposal waiting for you.</span>';
    }
  }

  async function refresh(){
    try{ render(await api('/personal-space?limit=6')); }
    catch(e){
      const status=$('#personalSpaceStatus');
      const headline=$('#personalSpaceHeadline');
      const detail=$('#personalSpaceDetail');
      const proposal=$('#personalSpaceProposal');
      if(status) status.textContent='Unavailable';
      if(headline) headline.textContent='Personal Space is paused.';
      if(detail) detail.textContent='Reconnect to see its latest state. Your main workspace is unaffected.';
      if(proposal) proposal.innerHTML='<span>No proposal can be shown right now.</span>';
    }
  }

  function openSpace(){
    if(!snapshot) return refresh();
    $('#modalTitle').textContent='Personal Space';
    const p=(snapshot.proposals||[]).find(x=>x.status==='pending');
    const lines=[
      'Status: '+String(snapshot.status||'').toUpperCase(),
      'Idle: '+Math.floor(Number(snapshot.idle_for_seconds||0)/60)+' min',
      'Today: '+String(snapshot.daily_cycles||0)+' / '+String(snapshot.daily_cap||0)+' cycles',
      '',
      p ? 'Suggestion' : 'No suggestion waiting',
      p ? [
        'Title: '+p.title,
        'Category: '+p.category,
        'Confidence: '+p.confidence,
        '',
        p.summary||'',
        '',
        'Why: '+(p.why||''),
        '',
        'Next: '+(p.next_action||'')
      ].join('\n') : 'Rover is quietly waiting or exploring.'
    ];
    $('#modalLog').textContent=lines.join('\n');
    const modal=$('.modal');
    let actions=$('#personalSpaceActions');
    if(!actions){
      actions=document.createElement('div'); actions.id='personalSpaceActions'; actions.className='personal-space-actions';
      $('#modalLog').after(actions);
    }
    actions.innerHTML='';
    const think=document.createElement('button'); think.textContent='Think now'; think.type='button'; think.className='personal-space-action';
    think.onclick=async()=>{ think.disabled=true; try{ await api('/personal-space/run',{method:'POST'}); await refresh(); openSpace(); }catch(e){ $('#modalLog').textContent='Personal Space error: '+e.message; } finally{ think.disabled=false; } };
    actions.appendChild(think);
    if(p){
      const approve=document.createElement('button'); approve.textContent='Approve'; approve.type='button'; approve.className='personal-space-action primary';
      approve.onclick=async()=>{ approve.disabled=true; try{ await api('/personal-space/proposals/'+encodeURIComponent(p.id)+'/approve',{method:'POST'}); await refresh(); openSpace(); }catch(e){ $('#modalLog').textContent='Approval failed: '+e.message; } finally{ approve.disabled=false; } };
      const dismiss=document.createElement('button'); dismiss.textContent='Dismiss'; dismiss.type='button'; dismiss.className='personal-space-action';
      dismiss.onclick=async()=>{ dismiss.disabled=true; try{ await api('/personal-space/proposals/'+encodeURIComponent(p.id)+'/dismiss',{method:'POST'}); await refresh(); openSpace(); }catch(e){ $('#modalLog').textContent='Dismiss failed: '+e.message; } finally{ dismiss.disabled=false; } };
      actions.appendChild(approve); actions.appendChild(dismiss);
    }
    $('#overlay').classList.add('open'); $('#overlay').setAttribute('aria-hidden','false');
  }

  document.addEventListener('click',e=>{
    if(e.target.closest('#personalSpaceOpen') || e.target.closest('#personalSpaceOpenDock')) openSpace();
  });
  refresh();
  if(window.RoverBus) window.RoverBus.every('personal-space',15000,refresh,{immediate:false});

  window.RoverPersonalSpace={refresh,open:openSpace,api,get snapshot(){return snapshot;}};
})();
