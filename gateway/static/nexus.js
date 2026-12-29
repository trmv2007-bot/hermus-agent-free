(() => {
  const $ = (s) => document.querySelector(s);
  const token = new URLSearchParams(location.search).get('token') || localStorage.getItem('rover_gateway_token') || '';
  if (token) localStorage.setItem('rover_gateway_token', token);
  const state = { online:false, busy:false, mission:null, kernel:null, runStream:null, missionLive:false, missionData:null, workshop:false, workshopProject:null, workshopFile:null, workshopDirty:false, sessionId:localStorage.getItem('rover_session_id')||'', mediaRecorder:null, voiceChunks:[], voiceActive:false, _kernelEvents:new Set(), streamWatchdog:null, firstRunEventAt:0, attentionExpanded:false, attentionBusy:new Set() };

  async function ensureSession(){
    if(state.sessionId) return state.sessionId;
    try{
      const data=await api('/conversation/session',{method:'POST',body:JSON.stringify({user_id:'default',platform:'web'})});
      state.sessionId=String(data.session_id||'');
      if(state.sessionId) localStorage.setItem('rover_session_id',state.sessionId);
    }catch{}
    return state.sessionId;
  }

  async function api(path, options={}) {
    const headers = new Headers(options.headers || {});
    headers.set('Accept','application/json');
    if (token) headers.set('X-Rover-Token', token);
    if (options.body && !headers.has('Content-Type')) headers.set('Content-Type','application/json');
    // Reads go through the room's one scheduler: first-screen state comes from
    // the console state bundle, everything else from one bounded queue. Writes
    // keep their own socket so a submit never waits behind a poll.
    const method = String(options.method || 'GET').toUpperCase();
    let ok, status, data, text;
    if (method === 'GET' && window.RoverBus) {
      const res = await window.RoverBus.get(path, {...options, headers});
      ok = res.ok; status = res.status; data = res.data; text = res.text || '';
    } else {
      const r = await fetch(path, {...options, headers});
      ok = r.ok; status = r.status; text = await r.text();
      try { data = text ? JSON.parse(text) : {}; } catch { data = {message:text}; }
    }
    if (!ok) {
      const body = (data && typeof data === 'object') ? data : {};
      const raw=String(body.message || body.detail || body.error || '').trim();
      const htmlError=raw.startsWith('<!') || raw.toLowerCase().includes('<html') || String(text || '').trim().startsWith('<!');
      throw new Error(htmlError ? `ROVER service returned an unexpected page (HTTP ${status})` : (raw || `HTTP ${status}`));
    }
    return data && typeof data === 'object' ? data : {};
  }

  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  /* Periodic pollers (model catalog every 30s, kernel every 2.5s) report the
   * same healthy line over and over. A quiet system must not paint the feed
   * with repeats: an identical message collapses into ONE row with a ×N
   * counter and the timestamp of the latest occurrence. The match scans every
   * row, not just the first — pollers interleave (a kernel event between two
   * catalog heartbeats used to break the run and stack duplicates) — and the
   * surviving row moves to the top, matching how a new event would sit. */
  function addEvent(text, kind='info') {
    const host=$('#activity'); if(!host)return;
    if (host.querySelector('.empty-event')) host.innerHTML='';
    const stamp=()=>new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
    const prev=[...host.children].find(r=>r.dataset.msg===text && r.dataset.kind===kind);
    if (prev){
      const n=(Number(prev.dataset.repeat)||1)+1;
      prev.dataset.repeat=String(n);
      const c=prev.querySelector('.count'); if(c) c.textContent='×'+n;
      const t=prev.querySelector('time'); if(t) t.textContent=stamp();
      if (prev!==host.firstElementChild) host.prepend(prev);
      return;
    }
    const row=document.createElement('div'); row.className='event';
    row.dataset.msg=text; row.dataset.kind=kind; row.dataset.repeat='1';
    row.innerHTML=`<i class="${kind}"></i><span>${esc(text)}</span><b class="count" aria-label="repeated"></b><time>${stamp()}</time>`;
    host.prepend(row); while(host.children.length>7)host.lastElementChild.remove();
  }
  /* A status chip's colour must follow its words: "ATTENTION" and
     "DISCONNECTED" used to keep the green "ok" tag forever. */
  function stateTone(label) {
    const L = String(label || '').trim().toUpperCase();
    if (/(ATTENTION|DISCONNECT|ERROR|FAIL|OFFLINE|DENIED|BLOCK|STOP)/.test(L)) return 'bad';
    if (/(READY|IDLE|DONE|COMPLETE|SUCCESS)/.test(L)) return 'ok';
    return 'warn';
  }
  function setState(label, detail='') {
    const stateEl=$('#coreState'); const detailEl=$('#coreDetail');
    if(stateEl) {
      stateEl.textContent=label;
      if (stateEl.classList && stateEl.classList.remove) {
        stateEl.classList.remove('ok', 'warn', 'bad', 'err');
        stateEl.classList.add(stateTone(label));
      }
    }
    if(detailEl) detailEl.textContent=detail;
    document.body.dataset.state=label.toLowerCase().replace(/\s+/g,'-');
    // The hero chip's second line ("Idle. The queue is clear.") is owned by
    // control-core's poller. While a run is live, that line must agree with
    // the run instead of contradicting the label two pixels away; otherwise
    // it mirrors this state's own detail so label+line always match.
    const now=$('#coreNow');
    // Two writers share the hero: nexus (live run) and control-core (queue
    // poller). While a run is live nexus owns the second line; when idle it
    // must NOT mirror the chip's own detail into it — the same sentence then
    // sat twice, stacked, and the 2.5s kernel poll fought the 5s queue poll.
    if(now && (state.busy || state.missionLive)) {
      now.textContent = state.commandInFlight
        ? `working on “${state.commandInFlight}”`
        : 'working on your request…';
    }
  }

  /* ------------------------------------------------------------------ *
   * Conversation transcript — the answer must never be swallowed again.
   *
   * The run bus publishes the final response as 'agent_response' with the
   * full text; before round 3 that event only flipped a status chip and the
   * answer was lost. The transcript renders it, keeps the last stretch of
   * the conversation in localStorage so a refresh does not erase it, and
   * turns "no model backend" answers into a one-click fix. */
  const TRANSCRIPT_KEY='rover_transcript_v1';
  const MODEL_HELP_RE=/ollama|no usable (hosted )?provider|no model backend|model backend|api key|provider.*not|not running at/i;
  function transcriptLoad(){
    try{ const raw=JSON.parse(localStorage.getItem(TRANSCRIPT_KEY)||'[]'); return Array.isArray(raw)?raw.slice(-20):[]; }catch{ return []; }
  }
  function transcriptSave(rows){
    try{ localStorage.setItem(TRANSCRIPT_KEY, JSON.stringify(rows.slice(-20))); }catch{/* private mode etc */}
  }
  function messageEl(role, text, error){
    const row=document.createElement('div');
    row.className='msg '+role+(error?' error':'');
    const who=role==='user'?'You':'ROVER';
    row.innerHTML='<div class="msg-who">'+esc(who)+'</div>'
      +'<div class="msg-text">'+esc(text).replace(/\n/g,'<br>')+'</div>'
      +(MODEL_HELP_RE.test(String(text||''))
        ? '<div class="msg-actions"><button type="button" class="btn ghost" data-goto="systems">Connect a model →</button></div>'
        : '');
    return row;
  }
  function addMessage(role, text, opts={}){
    const body=$('#transcriptBody'); if(!body) return;
    if(body.querySelector('.note')) body.innerHTML='';
    body.appendChild(messageEl(role, text, !!opts.error));
    body.scrollTop=body.scrollHeight;
    const rows=transcriptLoad();
    rows.push({role:String(role),text:String(text),error:!!opts.error,at:Date.now()});
    transcriptSave(rows);
  }
  function transcriptRestore(){
    const body=$('#transcriptBody'); if(!body) return;
    const rows=transcriptLoad();
    if(!rows.length) return;
    body.innerHTML='';
    rows.forEach(r=>body.appendChild(messageEl(r.role==='user'?'user':'rover', String(r.text||''), !!r.error)));
    body.scrollTop=body.scrollHeight;
  }
  /* ---------------------------------------------------------- approvals
   * A yellow action stops the run and waits for a person. The run stream
   * publishes 'approval_required' with the card; the dashboard used to ignore
   * that event, so the turn sat silent for its whole wait and then died on the
   * job timeout - it looked stuck. One inline card per request, deduped by id
   * because a reconnect replays the run from the start. */
  function findApprovalCards(id){
    const body=$('#transcriptBody'); if(!body) return [];
    return [...body.querySelectorAll('[data-approval-id]')].filter(el=>el.dataset.approvalId===String(id||''));
  }
  function settleApprovalCard(id, text, decision){
    const cards=findApprovalCards(id);
    const label=decision==='deny' ? 'Denied' : decision==='approve' ? 'Approved' : '';
    cards.forEach(card=>{
      if(card.dataset.resolved) return;
      card.dataset.resolved='true';
      const actions=card.querySelector('.approval-actions');
      if(actions) actions.remove();
      if(label){ const title=card.querySelector('.approval-title'); if(title) title.textContent=label; }
      if(text){ const line=document.createElement('div'); line.className='approval-result'; line.textContent=text; (card.querySelector('.msg-text')||card).appendChild(line); }
      card.classList.toggle('resolved',true);
    });
    return cards.length;
  }
  function approvalCard(request, resolvedDecision=null){
    const data=request || {};
    const id=String(data.id || '');
    if(!id) return null;
    const body=$('#transcriptBody'); if(!body) return null;
    if(body.querySelector('.note')) body.innerHTML='';
    const existing=findApprovalCards(id)[0];
    if(existing){ if(resolvedDecision) settleApprovalCard(id,'',resolvedDecision); return existing; }
    const card=document.createElement('div');
    card.className='msg rover approval-card';
    card.dataset.approvalId=id;
    const title=esc(data.title || ('Approve '+String(data.tool || 'this action')));
    const what=esc(data.summary || data.suggested_purpose || 'ROVER wants to change something on this computer.');
    const targets=Array.isArray(data.suggested_resources) ? data.suggested_resources.join(', ') : '';
    card.innerHTML='<div class="msg-who">Needs your approval</div>'
      +'<div class="msg-text"><strong class="approval-title">'+title+'</strong><br>'+what
      +(targets?'<br><span class="approval-targets">'+esc(targets)+'</span>':'')
      +'</div>'
      +'<div class="msg-actions approval-actions">'
      +'<button type="button" class="btn primary" data-approval-act="approve">Approve</button>'
      +'<button type="button" class="btn ghost" data-approval-act="deny">Deny</button>'
      +'<span class="approval-note" role="status"></span></div>';
    body.appendChild(card);
    body.scrollTop=body.scrollHeight;
    // The card lands at the end of a long transcript, sometimes below the
    // fold of the page: a waiting person must see the Approve/Deny buttons.
    if(card.scrollIntoView) try{ card.scrollIntoView({block:'nearest'}); }catch{}
    const note=card.querySelector('.approval-note');
    card.querySelector('.approval-actions')?.addEventListener('click', async (e)=>{
      const btn=e.target.closest('[data-approval-act]');
      if(!btn || card.dataset.resolved) return;
      const decision=btn.dataset.approvalAct==='deny' ? 'deny' : 'approve';
      const buttons=[...card.querySelectorAll('[data-approval-act]')];
      buttons.forEach(b=>{ b.disabled=true; });
      if(note) note.textContent='recording '+decision+'...';
      try{
        const out=await api('/permissions/pending/resolve',{method:'POST',body:JSON.stringify({id, decision, ttl_minutes:decision==='approve'?30:null, max_uses:decision==='approve'?1:null, retry:decision==='approve'})});
        if(out && (out.success===false || out.error) && !out.grant && !out.retry){
          if(note) note.textContent=String(out.error || out.message || 'the request could not be resolved');
          buttons.forEach(b=>{ b.disabled=false; });
          return;
        }
        if(decision==='approve'){
          const retried=out && out.retry;
          const outcome=String(
            (retried && retried.result && (retried.result.output || retried.result.message))
            || (retried && (retried.output || retried.message || retried.error))
            || (out && out.success ? 'allowed' : (out && out.error) || 'allowed')
          ).slice(0,400);
          settleApprovalCard(id, 'Approved. '+outcome, 'approve');
          addEvent('Approved: '+String(data.tool || 'action'),'info');
        } else {
          settleApprovalCard(id, 'Denied. Nothing was changed.', 'deny');
          addEvent('Denied: '+String(data.tool || 'action'),'info');
        }
      }catch(err){
        if(note) note.textContent='could not record that: '+err.message;
        buttons.forEach(b=>{ b.disabled=false; });
      }
    });
    if(resolvedDecision) settleApprovalCard(id,'',resolvedDecision);
    return card;
  }
  function markApprovalsOrphaned(){
    const body=$('#transcriptBody'); if(!body) return;
    body.querySelectorAll('[data-approval-id]').forEach(card=>{
      if(card.dataset.resolved) return;
      if(card.querySelector('.approval-orphan')) return;
      const line=document.createElement('div');
      line.className='approval-orphan';
      line.textContent='This run has stopped waiting. You can still approve or deny here, or later under Waiting for you.';
      (card.querySelector('.msg-text')||card).appendChild(line);
    });
  }

  $('#transcriptClear')?.addEventListener('click',()=>{
    transcriptSave([]);
    const body=$('#transcriptBody');
    if(body) body.innerHTML='<div class="note">Ask ROVER anything — answers stream here and are kept in this browser.</div>';
  });
  function renderCapabilities(entries) {
    /* /api/v1/system/capabilities is a capability SUMMARY, not a flat map of
     * {name: {available}} — providers is a list of provider dicts, tools a
     * dict of 200+ tool specs, transcription carries available_models. The
     * old probe (available ?? ready ?? ok) came out undefined for every one
     * of those shapes, so the rail claimed providers/tools UNAVAILABLE while
     * tool count read READY two rows below. Each row now reads the shape the
     * backend actually sends and names what it found. */
    const list=$('#capabilities'); if(!list)return;
    list.innerHTML='';
    const rows=[];
    const add=(name,label,ok)=>rows.push({name,label,ok});
    const e=entries && typeof entries==='object' ? entries : {};
    const hasData=e.providers || e.tools || e.tool_count!=null || e.circuit || e.speech || e.transcription || e.avatar;
    if(!hasData){ list.innerHTML='<div class="empty-event">No capability data reported</div>'; return; }
    const providers=Array.isArray(e.providers)?e.providers:[];
    const configured=providers.filter(p=>p && (p.configured || p.has_credentials)).length;
    add('providers', configured ? configured+' configured' : 'none configured', configured>0);
    const toolCount=Number(e.tool_count ?? (e.tools?Object.keys(e.tools).length:0))||0;
    add('tools', toolCount ? toolCount+' ready' : 'none registered', toolCount>0);
    const circ=e.circuit && typeof e.circuit==='object' ? e.circuit : {};
    const circN=Object.keys(circ.providers||circ).length;
    add('circuit', circN ? circN+' registered' : 'none registered', circN>0);
    const speech=e.speech && typeof e.speech==='object' ? e.speech : {};
    add('speech', speech.available ? String(speech.backend||'ready') : 'off', !!speech.available);
    const tx=e.transcription && typeof e.transcription==='object' ? e.transcription : {};
    const txModels=Array.isArray(tx.available_models)?tx.available_models.length:0;
    const txReady=!!(tx.faster_whisper_installed||txModels>0);
    add('transcription', txReady ? (tx.current_model && tx.current_model!=='none' ? tx.current_model : 'models ready · none selected') : 'off', txReady);
    const avatar=e.avatar && typeof e.avatar==='object' ? e.avatar : {};
    add('avatar', avatar.available ? 'ready' : (avatar.configured ? 'configured · not probed' : 'optional'), !!avatar.available);
    rows.forEach(({name,label,ok})=>{
      const row=document.createElement('div'); row.className='cap';
      const cls=ok?'ready':'muted';
      const title=name+' — '+label;
      row.innerHTML=`<span title="${esc(title)}">${esc(name)}</span><b class="${cls}" title="${esc(title)}">${esc(label||'—')}</b>`;
      list.appendChild(row);
    });
    if (!rows.length) list.innerHTML='<div class="empty-event">No capability data reported</div>';
  }

  /* The health payload is not a flat map of subsystems: the top level is
   * {ok, python, venv, capabilities:{name:{present,status,reason,install}}}.
   * Treating those scalars as subsystems once listed the payload's own keys
   * (ok, python, venv, capabilities) as broken — every install was DEGRADED
   * forever, even healthy ones. healthFacts() reads the payload the way the
   * backend means it: ok is the overall verdict, capabilities is the
   * subsystem list, and a missing required module carries the exact pip
   * command that repairs it. */
  function healthFacts(health){
    const caps=health && typeof health==='object' && health.capabilities && typeof health.capabilities==='object'
      ? health.capabilities : {};
    const entries=Object.entries(caps);
    const missing=entries.filter(([,v])=>v && v.present===false);
    const requiredMissing=entries.filter(([k,v])=>k.indexOf('required.')===0 && v && v.present===false);
    const shortName=(k)=>String(k).replace(/^required\./,'').replace(/_/g,' ');
    return {
      total: entries.length,
      ready: entries.length - missing.length,
      missing: missing.map(([k,v])=>({name: shortName(k), install: String((v&&v.install)||'')})),
      requiredMissing: requiredMissing.map(([k,v])=>({name: shortName(k), install: String((v&&v.install)||'')})),
      ok: !!(health && health.ok===true),
      venvOk: !!(health && health.venv===true),
      python: health && health.python ? String(health.python) : '',
    };
  }

  /* The badge explains itself on hover/focus instead of posing a riddle:
   * what the probe checked, what is actually missing (by name), and where the
   * full report lives. Built from the live snapshot, so it never drifts. */
  function badgeTitle(healthy, health){
    const f=healthFacts(health);
    if(!f.total) return 'No capability data reported yet — Diagnostics → Run diagnostics gives the full picture.';
    const score=' capabilities ready ('+f.ready+' of '+f.total+')';
    if(healthy){
      const extras=f.missing.length
        ? ' · '+f.missing.length+(f.missing.length===1 ? ' optional extra off: ' : ' optional extras off: ')+f.missing.map(m=>m.name).join(', ')
        : ' · no optional extras missing';
      return 'HEALTHY —'+score+extras+'.';
    }
    const gaps=[];
    if(f.requiredMissing.length) gaps.push(f.requiredMissing.length+(f.requiredMissing.length===1 ? ' distribution module missing: ' : ' distribution modules missing: ')+f.requiredMissing.map(m=>m.name).join(', '));
    if(!f.venvOk) gaps.push('no usable project venv (running on '+ (f.python||'the system interpreter') +')');
    return 'DEGRADED —'+score+(gaps.length ? ' · '+gaps.join(' · ') : '')+'. Diagnostics → Run diagnostics lists each fix.';
  }
  function syncJarvisStatus(online, healthy, health) {
    const label=$('#jarvisStatusLabel');
    const badge=$('#jarvisStatusBadge');
    const topLabel=$('#stateLabel');
    const dot=$('#stateDot');
    if(online){
      if(topLabel) topLabel.textContent='Online';
      if(dot) dot.className='state-dot';
      if(label) label.textContent=healthy ? 'Healthy' : 'Degraded';
      if(badge){
        /* the badge is the pill around #jarvisStatusLabel: write the label, never
           the badge's textContent, or the span itself is destroyed. */
        badge.classList.toggle('warn', !healthy);
        badge.title=badgeTitle(healthy, health);
      }
    } else {
      if(topLabel) topLabel.textContent='Offline';
      if(dot) dot.className='state-dot bad';
      if(label) label.textContent='Offline';
      if(badge){
        badge.classList.remove('warn');
        badge.title='Rover is not answering — the page keeps its last snapshot and keeps retrying.';
      }
    }
  }

  async function refresh() {
    const started=performance.now();
    try {
      const [health, caps] = await Promise.all([api('/api/v1/system/health'), api('/api/v1/system/capabilities')]);
      state.online=true;
      const healthEntries = health && typeof health === 'object' ? health : {};
      const f=healthFacts(healthEntries);
      const healthy=f.ok;
      state.lastHealthHealthy = healthy;
      state.lastHealth = healthEntries;
      syncJarvisStatus(true, healthy, healthEntries);
      /* The Goal card belongs to the mission stream: capability counts live in
         "What it can do", not under the Goal heading. Only undo the offline
         note this function itself wrote. */
      if(!state.missionLive && !state.missionData) {
        const detail=$('#missionDetail');
        if(detail && detail.dataset.offline){ detail.textContent='no active goal'; delete detail.dataset.offline; }
      }
      renderCapabilities(caps.capabilities || caps);
      if (!state.busy) setState('READY','awaiting your command');
      document.body.style.setProperty('--rtt', `${Math.round(performance.now()-started)}ms`);
    } catch (e) {
      state.online=false; syncJarvisStatus(false, false);
      if(!state.missionLive && !state.missionData) { const detail=$('#missionDetail'); if(detail){ detail.textContent='Rover is not answering - goal state unknown'; detail.dataset.offline='1'; } }
      setState('DISCONNECTED','local service unavailable'); addEvent(e.message,'error');
    }
  }

  function missionReset(){
    if(state.runStream){ try{state.runStream.close();}catch{} state.runStream=null; }
    state.missionLive=false;
    state.missionData=null;
  }

  function renderMission(data){
    state.missionData=data;
    const status=$('#missionStatus');
    const detail=$('#missionDetail');
    const progress=$('#missionProgress');
    const pulse=$('#missionPulse');
    if(status) status.textContent=String(data.status||'WORKING').toUpperCase();
    if(detail) detail.textContent=String(data.detail||'processing');
    if(progress) progress.textContent=String(data.progress||'Live execution stream connected');
    if(pulse) pulse.style.opacity=(data.terminal ? '.45' : '1');
    if(data.terminal) state.missionLive=false;
  }

  function handleRunEvent(type, event){
    if(!state.firstRunEventAt){
      state.firstRunEventAt=Date.now();
      if(state.streamWatchdog){ clearTimeout(state.streamWatchdog); state.streamWatchdog=null; }
    }
    let payload={};
    try{ payload=JSON.parse(event.data||'{}'); }catch{}
    const data=(payload && payload.data) || {};
    const mission=state.missionData || {status:'WORKING',detail:'processing',step:0,total:0,tool:'',verification:false};
    const step=Number(data.step||data.i||0);
    const total=Number(data.of||data.total||mission.total||0);
    let status=mission.status, detail=mission.detail, progress=mission.progress;

    if(type==='run_started' || type==='job_started' || type==='agent_started'){
      status='WORKING'; detail='starting execution'; progress='Run connected';
    } else if(type==='step_started'){
      status='WORKING'; detail='executing plan'; progress=(data.unlimited||!total) ? `Step ${step||'?'}` : `Step ${step} / ${total}`;
    } else if(type==='llm_delta' || type==='llm_finished'){
      status='THINKING'; detail='reasoning through the current step'; progress=progress || 'Model active';
    } else if(type==='tool_call'){
      status='WORKING'; detail='using '+String(data.tool||data.name||'tool'); progress=total ? `Step ${step||mission.step||'?'} / ${total}` : 'Tool execution';
    } else if(type==='tool_result'){
      status='WORKING'; detail='tool result received'; progress=String(data.ok===false?'tool reported an issue':'tool completed');
    } else if(type==='subagent'){
      status='WORKING'; detail='specialist agent active'; progress=String(data.role||data.name||'delegated worker');
    } else if(type==='plan_ready'){
      const planSteps=(data.steps||[]);
      status='WORKING'; detail='plan ready'; progress=planSteps.length?`${planSteps.length} steps`:'plan';
      if(planSteps.length) addEvent('Plan: '+planSteps.map((s,i)=>`${i+1}. ${s.goal}`).join(' · '));
    } else if(type==='plan_step'){
      status='WORKING';
      detail=String(data.status==='done'?'step verified':'step needs attention');
      progress=`Step ${data.step||'?'} / ${data.of||'?'} · ${data.status||''}`;
    } else if(type==='routing_decision'){
      progress=`model ${data.model||''} (${data.tier||''})`;
    } else if(type==='receipt'){
      if(data.verified){
        addEvent('Verified: '+String(data.claim||'the change reads back'),'info');
      } else {
        status='ATTENTION';
        detail='the turn could not verify its work';
        addEvent('Not verified: '+String((data.problems||[]).join('; ')||data.claim||''),'error');
      }
    } else if(type==='verification' || type==='mission_verification'){
      status='VERIFYING'; detail='checking evidence'; progress=String(data.message||data.status||'Verification in progress');
    } else if(type==='cancel_requested' || type==='run_cancelled'){
      status='CANCELLING'; detail='stopping safely'; progress='Cancellation requested';
    } else if(type==='run_error' || type==='mission_error'){
      status='ERROR'; detail=String(data.error||data.message||'run failed'); progress='Execution failed';
      state.busy=false;
      state.commandInFlight='';
      mission.terminal=true;
      addMessage('rover', String(data.error||data.message||'The run failed.'), {error:true});
    } else if(type==='run_finished' || type==='mission_finished' || type==='stream_end'){
      const finalStatus=String(data.status||'finished').toLowerCase();
      status=finalStatus==='finished'||finalStatus==='completed'||finalStatus==='succeeded'?'COMPLETED':'FINISHED';
      detail=state.lastResponse ? 'answered — see the conversation' : 'execution complete';
      progress=data.duration_ms ? `Finished · ${data.duration_ms}ms` : 'Verified run complete';
      state.busy=false;
      state.commandInFlight='';
      mission.terminal=true;
      markApprovalsOrphaned();
      if(!state.lastResponse && (type==='run_finished'||type==='mission_finished')){
        addMessage('rover',
          'The run finished'+(data.duration_ms?` in ${data.duration_ms}ms`:'')+' but returned no response text. Open Running now and click the job row for its event log.',
          {error:false});
      }
    } else if(type==='approval_required'){
      const request=data.approval_request || data.request || {};
      status='WAITING'; detail='needs your approval'; progress=String(request.title || 'Waiting for you to approve or deny');
      approvalCard(request);
      addEvent('Approval needed: '+String(request.title || request.tool || 'action'),'info');
    } else if(type==='approval_resolved'){
      const id=String(data.approval_id || data.id || (data.approval_request && data.approval_request.id) || '');
      const decision=String(data.decision || '').toLowerCase()==='deny' ? 'deny' : 'approve';
      if(id) settleApprovalCard(id,'',decision);
      status='WORKING'; detail='approval recorded'; progress=decision==='deny' ? 'Denied - continuing without that action' : 'Approved - continuing';
    } else if(type==='agent_response'){
      status='WORKING'; detail='final response ready'; progress='Response received';
      // Round 3: the response text IS the product. Render it, remember it,
      // and let a run that ends without one say so honestly.
      const text=String(data.text||'').trim();
      if(text){
        state.lastResponse=text;
        addMessage('rover', text);
        state.answeredAt=Date.now();
        const activeTab=document.querySelector('nav [role=tab].on');
        if(activeTab && activeTab.dataset.tab!=='overview' && window.toast){
          window.toast('ROVER answered — see the conversation on Home','info');
        }
      }
    } else if(type==='job_status'){
      status=String(data.status||data.stage||status).toUpperCase(); detail=String(data.message||'queue update'); progress=String(data.stage||data.status||progress);
    }

    mission.status=status; mission.detail=detail; mission.progress=progress; mission.step=step||mission.step||0; mission.total=total||mission.total||0;
    renderMission(mission);

    if(type==='tool_call' || type==='tool_result' || type==='verification' || type==='run_error' || type==='run_finished')
      addEvent((data.message||data.tool||data.name||type), type.includes('error')?'error':'info');

    if(type==='run_finished' || type==='run_error' || type==='stream_end'){
      if(state.runStream){ try{state.runStream.close();}catch{} state.runStream=null; }
      setState(status, detail);
    }
  }

  const STREAM_FIRST_EVENT_MS = 20000;

  function connectRun(runId){
    if(!runId) return;
    if(state.runStream){ try{state.runStream.close();}catch{} }
    if(state.streamWatchdog){ clearTimeout(state.streamWatchdog); state.streamWatchdog=null; }
    state.missionLive=true;
    state.firstRunEventAt=0;
    state.missionData={status:'WORKING',detail:'connecting to execution',progress:'Opening live stream',step:0,total:0,terminal:false};
    renderMission(state.missionData);
    const query=token ? `?token=${encodeURIComponent(token)}` : '';
    const source=new EventSource('/stream/run/'+encodeURIComponent(runId)+query);
    state.runStream=source;
    const types=['run_started','job_started','step_started','llm_delta','llm_finished','tool_call','tool_result','subagent','verification','mission_verification','plan_ready','plan_step','routing_decision','receipt','cancel_requested','run_cancelled','run_error','mission_error','run_finished','mission_finished','stream_end','agent_response','job_status','approval_required','approval_resolved','acknowledgement_required','acknowledgement_resolved'];
    types.forEach(type=>source.addEventListener(type,e=>handleRunEvent(type,e)));
    source.onopen=()=>{ addEvent('Live updates connected'); };
    source.onerror=()=>{
      if(state.missionLive) addEvent('Live updates reconnecting','error');
    };
    // A stream that never delivers a single event must not leave the core
    // saying WORKING forever with nothing in the conversation. Say what
    // happened, say where the answer is, and stop pretending to be live.
    state.streamWatchdog=setTimeout(()=>{
      if(state.runStream!==source || state.firstRunEventAt || !state.busy) return;
      try{ source.close(); }catch{}
      state.runStream=null; state.missionLive=false; state.busy=false; state.commandInFlight='';
      renderMission({status:'ATTENTION',detail:'live stream did not connect',
        progress:'the run is still recorded server-side',step:0,total:0,terminal:true});
      addEvent('run stream delivered no events in '+Math.round(STREAM_FIRST_EVENT_MS/1000)+'s','error');
      addMessage('rover','The live stream for this run delivered no events, so the answer is not in this conversation. The run itself is recorded: open Running now and click the newest job row to read its result.',{error:true});
      setState('ATTENTION','live stream did not connect');
    }, STREAM_FIRST_EVENT_MS);
  }

  /* A reload used to forget the run that was still going: the stream stopped,
   * the approval card disappeared, and the person came back to a quiet page
   * while the turn sat waiting (or timing out). Presence carries the active
   * run id; ask the run endpoint whether it still exists, then reattach -
   * /stream/run replays what was missed from event 0. */
  const ACTIVE_PRESENCE_STATES=new Set(['thinking','working','verifying','learning','waiting_approval']);
  async function resumeActiveRun(){
    if(state.busy || state.runStream) return false;
    try{
      const data=await api('/presence');
      const presence=(data && data.presence) || {};
      const runId=String(presence.run_id || '');
      if(!runId || !ACTIVE_PRESENCE_STATES.has(String(presence.state || ''))) return false;
      let run;
      try{ run=await api('/api/nexus/runs/'+encodeURIComponent(runId)+'?after=0'); }
      catch{ return false; } // the bus no longer knows this run (restart) - leave the page quiet
      const status=String(((run && run.run) || {}).status || '').toLowerCase();
      if(['finished','failed','cancelled','error'].includes(status)) return false;
      state.busy=true; state.lastResponse=null; state.mission=runId;
      state.commandInFlight=String(presence.last_goal || presence.active_goal || '').slice(0,48);
      addEvent('Reattached to active run '+runId);
      connectRun(runId);
      return true;
    }catch{ return false; }
  }

  async function sendCommand(value=null) {
    const input=$('#command'); const command=(value ?? input.value).trim(); if(!command)return;
    input.value=''; missionReset(); state.busy=true; state.lastResponse=null;
    state.commandInFlight=command.length>48 ? command.slice(0,48)+'…' : command;
    setState('WORKING','processing your request');
    addMessage('user', command);
    addEvent(`Command · ${command}`);
    // The command bar speaks natural language, so it must start a real run:
    // POST /jobs (kind=runtime.turn) returns a run_id and streams the answer
    // on /stream/run/{run_id}. The old primary — POST /api/v1/commands — is
    // the console-command ledger: it recorded {ok:true, command_id:null} and
    // started nothing, which is why requests vanished without a word.
    try {
      const result=await api('/jobs',{method:'POST',body:JSON.stringify({kind:'runtime.turn',payload:{text:command,platform:'web',mode:'chat',stream:true,session_id:await ensureSession(),user_id:'default'}})});
      const id=result.run_id || result.job_id; state.mission=id || null;
      addEvent(`Request accepted${id ? ` · ${id}` : ''}`); setState('WORKING',id ? `run ${id}` : 'request accepted');
      if(result.run_id) connectRun(result.run_id);
      else if(id) addEvent(`Queued as ${id} — no live stream for this kind`);
      else { state.busy=false; state.missionLive=false; addMessage('rover','The request was queued but returned no run id. Open Running now to follow it.',{error:true}); }
    } catch (e) {
      state.busy=false; state.missionLive=false; state.commandInFlight='';
      addEvent(e.message,'error'); setState('ATTENTION',e.message);
      addMessage('rover', 'Your request could not be started: '+e.message, {error:true});
    }
  }

  // ROVER contextual surfaces. These are real engine capabilities, not legacy
  // dashboard tabs: each action is invoked only when its context is opened.
  const surfaces = {
    'System health': ['/api/v1/system/health'],
    'Capabilities': ['/api/v1/system/capabilities'],
    'Console manifest': ['/api/v1/console/manifest'],
    'Dashboard state': ['/api/v1/system/health'],
    'Snapshot': ['/api/v1/system/health'],
    'Replay': ['/api/v1/runs/'],
    'Safety Event Timeline': ['/safety/events'],
    'Safety report': ['/safety/report?format=markdown'],
    'Safety preflight': ['/safety/preflight'],
    'Capability registry': ['/capabilities/registry'],
    'Devices': ['/devices'],
    'Agents': ['/api/v1/agents/list'],
    'Routines': ['/routines'],
    'Focus': ['/focus'],
    'Learning': ['/learning'],
    'Personal Space': ['/personal-space'],
  };

  // Explicit projection helpers keep the canonical surfaces directly callable by tests and extensions.
  async function refreshFocus(){ return api('/focus'); }
  async function refreshLearning(){ return api('/learning?limit=6'); }
  async function refreshRoutines(){ return api('/routines'); }
  async function validateRoutine(payload={}){ return api('/routines/validate',{method:'POST',body:JSON.stringify(payload)}); }

  // Canonical ROVER action registry. These routes are backend capabilities;
  // the Nexus shell presents them contextually rather than as permanent controls.
  const actions = {
    resolveApprovalBundle: '/permissions/bundles/resolve',
    capabilityRegistrySetup: '/capabilities/registry/setup',
    capabilityLedgerDiscover: '/capabilities/ledger/discover',
    capabilityLedgerPropose: '/capabilities/ledger/propose',
    localDefenseScan: '/local-defense/scan',
    localDefenseMission: '/local-defense/missions',
    missionPreflight: '/missions/preflight',
    autonomyPreflight: '/safety/preflight',
    emergencyStop: '/computer/control/emergency-stop',
    computerRun: '/computer/run',
    doctorRun: '/doctor/run',
    telemetryRecent: '/events/recent?limit=100',
    runTimeline: '/api/v1/runs/',
    commandGateway: '/api/v1/commands',
  };

  async function contextualAction(name, payload={}) {
    const path=actions[name]; if(!path) throw new Error(`Unknown ROVER action: ${name}`);
    return api(path,{method:'POST',body:JSON.stringify(payload)});
  }

  async function open(name) {
    $('#modalTitle').textContent=name; $('#modalLog').textContent='Loading…'; $('#overlay').classList.add('open'); $('#overlay').setAttribute('aria-hidden','false');
    const path=(surfaces[name] || [])[0];
    if(!path){$('#modalLog').textContent='Contextual ROVER surface available through command and subsystem actions.';return;}
    try {
      if(path.endsWith('/')) { $('#modalLog').textContent='Replay surface — source: '+path+' · mode: replay. Live goal state streams on the Goals board.'; return; }
      const value=await api(path);
      if(typeof value==='string'){ $('#modalLog').textContent=value; }
      else { $('#modalLog').innerHTML=window.humanSummary ? window.humanSummary(value) : '<div class="note">done — open Diagnostics for the full probe results.</div>'; }
    } catch(e) { $('#modalLog').textContent=e.message; }
  }

  $('#paletteClose')?.addEventListener('click',()=>showPalette(false));
  $('#paletteBtn')?.addEventListener('click',()=>showPalette(true));
  // Theme: the head script sets data-theme before paint; this keeps the toggle
  // button in sync and remembers the choice on both pages. No timers.
  const themeBtn = $('#themeToggle');
  function currentTheme(){
    const now = document.documentElement.dataset.theme;
    if(now === 'light' || now === 'dark') return now;
    try{ const saved = localStorage.getItem('rover-theme'); if(saved === 'light' || saved === 'dark') return saved; }catch{}
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
  }
  function paintTheme(theme){
    const light = theme === 'light';
    const next = light ? 'Switch to dark theme' : 'Switch to light theme';
    if(themeBtn){ themeBtn.setAttribute('aria-label', next); themeBtn.setAttribute('title', next); }
    const label = $('#themeToggleLabel');
    if(label) label.textContent = light ? 'Dark' : 'Light';
  }
  function setTheme(theme){
    const next = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try{ localStorage.setItem('rover-theme', next); }catch{}
    paintTheme(next);
  }
  paintTheme(currentTheme());
  themeBtn?.addEventListener('click',()=>setTheme(currentTheme() === 'light' ? 'dark' : 'light'));
  $('#palette')?.addEventListener('click',e=>{
    const tabItem=e.target.closest('[data-palette-tab]');
    if(tabItem){
      showPalette(false);
      const tab=tabItem.dataset.paletteTab;
      if(window.selectTab) window.selectTab(tab);
      else { const b=document.querySelector('#tabbtn-'+tab); if(b) b.click(); }
      return;
    }
    const item=e.target.closest('[data-palette-open]');
    if(item){showPalette(false);open(item.dataset.paletteOpen);}
  });

  document.addEventListener('click', e => {
    const nav=e.target.closest('[data-open]'); if(nav)open(nav.dataset.open);
    const suggestion=e.target.closest('[data-command]'); if(suggestion)sendCommand(suggestion.dataset.command);
    // Cross-panel jumps: every dead-end we render offers the next step, so
    // "Connect a model →" actually goes somewhere.
    const goto=e.target.closest('[data-goto]');
    if(goto){ if(window.selectTab) window.selectTab(goto.dataset.goto); else { const b=document.querySelector('#tabbtn-'+goto.dataset.goto); if(b) b.click(); } }
    if(e.target.closest('[data-close]')){$('#overlay').classList.remove('open');$('#overlay').setAttribute('aria-hidden','true');}
    if(e.target.closest('#send'))sendCommand();
  });
  $('#command')?.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();sendCommand();}});
  window.addEventListener('keydown',e=>{if(e.key==='Escape'){if($('#palette')?.classList.contains('open')){showPalette(false);}else{$('#overlay')?.classList.remove('open');$('#overlay')?.setAttribute('aria-hidden','true');}}if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){e.preventDefault();const cmd=$('#command');if(cmd)cmd.focus();else location.href='/companion';}if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='p'){e.preventDefault();showPalette(true);}});
  // One scheduler owns every timer in the room (scheduler.js).
  if (window.RoverBus) window.RoverBus.every('nexus-refresh', 10000, refresh, {immediate:false});
  refresh();
  transcriptRestore();
  resumeActiveRun();

  // Discoverable capability vocabulary for contextual ROVER surfaces:
  // Snapshot, Replay, Emergency stop, Goals, Goal runs stream here as Rover works,
  // Check before starting, Start goal if ready, Run the check, Start even if blocked,
  // create approval prompts, allow_preflight_planning,
  // Approve all, Deny all, Nothing is waiting, Safety core,
  // pendingCount, blockedMissionCount, Safety Event Timeline, #safetyEvents,
  // refreshSafetyEvents, updateSafetyCore, setPill("#pendingCount"), setPill("#blockedMissionCount"),
  // Generate safety report, Set up a capability, Request activation,
  // Add a capability, Suggest a setup, Run approved Downloads scan,
  // Start Downloads scan goal, List scan reports, Doctor/Computer controls,
  // /jobs, /queue/status, /events/recent, /dashboard/events, /remote/status,
  // /remote/approvals, /doctor/status, /doctor/run, /api/v1/runs/.
  // Command palette: PALETTE_ITEMS, Ctrl K focus, Ctrl P palette, e.key.toLowerCase()==='p'.
  window.RoverNexus = { api, sendCommand, contextualAction, actions, state,
    // Exposed for the Node test harness; not part of the page contract.
    __test: { addMessage, transcriptLoad, transcriptRestore, renderPalette, paletteMove, paletteRunActive, messageEl, attentionKey, attentionDismissed, dismissAttention, attentionView, attentionRowHtml, handleRunEvent, connectRun, approvalCard, settleApprovalCard, resumeActiveRun, addEvent, setState, stateTone, badgeTitle, healthFacts, renderCapabilities } };

  const MODEL_ROLES = new Set(['default','reasoning','vision','coding','background','doctor','voice']);
  const modelState = { catalog:null, selected:null, health:null, inFlight:false, probed:false };

  function currentModelRole(){
    const select=$('#modelRole');
    return select && MODEL_ROLES.has(select.value) ? select.value : 'default';
  }

  function roleFilter(row, role){
    const caps=row.capabilities || {};
    if(role==='vision') return caps.vision === 'yes';
    if(role==='default' || role==='reasoning' || role==='coding') return caps.tools === 'yes';
    return true;
  }

  function modelLabel(row){
    return (row.provider_name || row.provider || 'provider') + ' / ' + (row.id || row.ref || 'unknown');
  }

  /* What the ladder is really doing beside what the person picked: the saved
   * selection is the configured model, and a backup answering for it is said
   * out loud instead of being mistaken for a different configured model. */
  function effectiveModel(){
    const effective=(modelState.selected && modelState.selected.effective) || {};
    const configured=effective.configured || {};
    const resolved=effective.resolved || {};
    const answering=effective.answering || {};
    const degraded=effective.degraded || {};
    const configuredRef=String(configured.ref || '');
    const answeringRef=String(answering.ref || resolved.model || '');
    const backup=!!(degraded.active || resolved.degraded || answering.degraded ||
      (configuredRef && answeringRef && configuredRef !== answeringRef));
    const backupName=String(answering.model || resolved.name || answeringRef || '');
    return { configured:configured, resolved:resolved, answering:answering, degraded:degraded,
      backup:backup, backupName:backupName, configuredRef:configuredRef, answeringRef:answeringRef };
  }

  function backupSuffix(){
    const eff=effectiveModel();
    return eff.backup && eff.backupName ? ' · backup answering: ' + eff.backupName : '';
  }

  function renderModelSelect(){
    const role=currentModelRole();
    const select=$('#modelSelect');
    const meta=$('#modelMeta');
    const fleet=$('#modelFleet');
    const pill=$('#modelPill');
    const homeModel=$('#homeModel');
    if(!select || !meta || !fleet) return;

    const catalog=modelState.catalog || {};
    const selections=(modelState.selected && modelState.selected.selections) || {};
    const configured=selections[role] || 'auto';
    const models=(catalog.models || []).filter(row=>roleFilter(row,role));

    select.innerHTML='';
    const auto=document.createElement('option');
    auto.value='auto';
    auto.textContent='AUTO · best available';
    select.appendChild(auto);

    models.forEach(row=>{
      const option=document.createElement('option');
      option.value=row.ref;
      option.textContent=modelLabel(row) + (row.reachable===false ? ' · offline' : '');
      select.appendChild(option);
    });
    select.value=models.some(row=>row.ref===configured) ? configured : 'auto';

    if(models.length){
      const live=models.filter(row=>row.source==='live').length;
      const providers=new Set(models.map(row=>row.provider)).size;
      const reachable=models.filter(row=>row.reachable!==false).length;
      const health=(modelState.health && modelState.health.models) || {};
      const activeStats=Object.entries(health).filter(([ref])=>models.some(row=>row.ref===ref));
      const avg=activeStats.length
        ? Math.round(activeStats.reduce((sum,[,v])=>sum+Number(v.avg_latency_ms||0),0)/activeStats.length)
        : null;
      meta.textContent=models.length + ' selectable · ' + live + ' live · ' + providers + ' provider(s) · ' + reachable + ' reachable · ' +
        (avg !== null ? ('avg ' + avg + 'ms · ') : '') + 'role ' + role;
      fleet.innerHTML=models.slice(0,9).map(row=>{
        const reach=row.reachable===false ? 'offline' : (row.source==='live' ? 'live' : 'cached');
        const caps=Object.entries(row.capabilities||{}).filter(([,v])=>v==='yes').slice(0,3).map(([k])=>k).join(' · ');
        return '<span class="model-chip ' + (row.source==='live' ? 'live' : '') + '" title="' +
          esc((row.capability_notes||[]).join('; ')) + '">' + esc((row.provider||'provider') + '/' + (row.id||'model')) +
          ' · ' + esc(reach) + (caps ? ' · ' + esc(caps) : '') + '</span>';
      }).join('');
    } else {
      meta.textContent='No compatible deployments for this role yet.';
      fleet.innerHTML='<div class="empty-event">No model is reachable right now. Add an API key (Helpers → API keys) or start a local runtime, then refresh.<br>'
        +'<button type="button" class="btn ghost" data-goto="systems">Show me how →</button></div>';
    }

    const defaultRole=role==='default';
    const suffix=defaultRole ? backupSuffix() : '';
    if(pill) pill.textContent='Model · ' + (select.value==='auto' ? 'Auto' : select.value) + suffix;
    /* Home keeps one plain model line; the full Models card sits in Diagnostics.
     * Until the first catalog answer (or while the first probe runs) the line
     * says it is checking instead of claiming no model is reachable. */
    if(homeModel){
      const chosen=models.find(row=>row.ref===select.value);
      /* A populated catalog with nothing in this role is really empty; only a
       * cold/unprobed catalog (no cached count yet) is still "checking". */
      const checking=!modelState.probed && !(Number((modelState.catalog && modelState.catalog.count) || 0) > 0);
      homeModel.textContent = select.value==='auto'
        ? (models.length ? 'Auto, best available' : (checking ? 'Checking models…' : 'none reachable'))
        : (chosen ? modelLabel(chosen)+(chosen.reachable===false ? ' (offline)' : '') : select.value);
      if(suffix) homeModel.textContent = homeModel.textContent + suffix;
    }
  }

  async function refreshModels(probe){
    if(modelState.inFlight) return;
    modelState.inFlight=true;
    let autoProbe=false;
    if(probe) modelState.probed=true;
    try{
      const query=probe ? '?probe=true&refresh=true' : '?probe=false&refresh=false';
      const fresh=probe ? {fresh:true} : undefined;
      const results=await Promise.all([
        api('/models/catalog' + query, fresh),
        api('/models/selected', fresh),
        api('/models/health', fresh)
      ]);
      modelState.catalog=results[0];
      modelState.selected=results[1];
      modelState.health=results[2];
      // First paint on a machine with stored keys but a cold catalog: a cache
      // read finds nothing until providers are probed once. Probe automatically
      // instead of claiming no model is reachable when the brain is answering.
      if(!probe && !Number(modelState.catalog.count || 0) && !modelState.probed) autoProbe=true;
      renderModelSelect();
      addEvent('Model catalog · ' + String(modelState.catalog.count || 0) + ' deployment(s) discovered');
    }catch(e){
      const meta=$('#modelMeta');
      if(meta) meta.textContent='Models are temporarily unavailable. Everything else still works.';
      const pill=$('#modelPill');
      if(pill) pill.textContent='Model · unavailable';
      const homeModel=$('#homeModel');
      if(homeModel) homeModel.textContent='unavailable';
      const fleet=$('#modelFleet');
      if(fleet) fleet.innerHTML='<div class="model-state unavailable"><span>Model hub unavailable</span><small>The model hub could not be reached. It usually comes back on its own; if not, open Diagnostics → Local engine.</small><button type="button" class="btn ghost" data-goto="systems">Open Diagnostics →</button></div>';
    }finally{
      modelState.inFlight=false;
      if(autoProbe){
        const meta=$('#modelMeta');
        if(meta) meta.textContent='Scanning model providers…';
        const fleet=$('#modelFleet');
        if(fleet) fleet.innerHTML='<div class="empty-event">Looking for models from your configured providers…</div>';
        const homeModel=$('#homeModel');
        if(homeModel) homeModel.textContent='Checking models…';
        refreshModels(true);
      }
    }
  }

  async function saveModelSelection(){
    const role=currentModelRole();
    const select=$('#modelSelect');
    if(!select) return;
    try{
      const result=await api('/models/select',{
        method:'POST',
        body:JSON.stringify({role:role,model:select.value || 'auto'})
      });
      modelState.selected=result;
      renderModelSelect();
      addEvent('Model ' + role + ' · ' + (select.value || 'auto') + ' selected');
      setState('READY','model · ' + (select.value || 'auto'));
    }catch(e){
      addEvent('Model selection rejected · ' + e.message,'error');
      setState('ATTENTION',e.message);
    }
  }

  /* Attention dismissal is per-browser and keyed on title+detail so a real
   * new problem (different text) always resurfaces. */
  const ATTENTION_DISMISS_KEY='rover_attention_dismissed_v1';
  /* "Never show" is permanent and separate from the capped Dismiss history:
   * a problem dismissed for good must not fall out of a 50-row ring and
   * resurface later. Unique by key, never evicted. */
  const ATTENTION_FORGOT_KEY='rover_attention_forgotten_v1';
  function attentionKey(item){
    const ids=item&&Array.isArray(item.ids)&&item.ids.length ? '|'+item.ids.join(',') : '';
    return String((item&&item.title)||'')+'|'+String((item&&item.detail)||'')+ids;
  }
  /* Where the primary button of an attention item should land. Unknown
   * sources keep the old Diagnostics jump. */
  function attentionAction(item){
    const target=String((item&&item.target)||'systems');
    if(target==='approvals') return {target:'approvals', label:'Review'};
    if(target==='safety') return {target:'safety', label:'Open safety'};
    if(target==='missions') return {target:'missions', label:'Open goals'};
    return {target:'systems', label:'Diagnose'};
  }
  function readAttentionStore(key, cap){
    try{
      const raw=JSON.parse(localStorage.getItem(key)||'[]');
      if(!Array.isArray(raw)) return [];
      const rows=raw.filter(k=>typeof k==='string'&&k);
      return cap ? rows.slice(-cap) : rows;
    }catch{ return []; }
  }
  function attentionDismissed(){
    const soft=readAttentionStore(ATTENTION_DISMISS_KEY,50);
    const hard=readAttentionStore(ATTENTION_FORGOT_KEY,0);
    return hard.length ? soft.concat(hard.filter(k=>!soft.includes(k))) : soft;
  }
  /* Pure view model for the Needs-you card: removed items are filtered first,
   * then the list is capped, so a fresh problem can never hide behind an old
   * stack. Overflow is reported separately ("+N more") rather than rendered
   * as fake attention-item rows. */
  function attentionView(items, dismissed, limit, expanded){
    const hidden=Array.isArray(dismissed)?dismissed:[];
    const all=(Array.isArray(items)?items:[]).filter(item=>item && !hidden.includes(attentionKey(item)));
    const cap=Math.max(1, Number(limit)||8);
    const shown=expanded ? all : all.slice(0,cap);
    return {rows:shown, extra:Math.max(0, all.length-shown.length), total:all.length};
  }

  /* The gateway is up but the health probe is not fully green. A sentence like
   * "the health probe found nothing healthy" sends the user to the Doctor with
   * no idea what to fix; this fallback names the gaps and carries the exact
   * pip line when the backend could provide one, so the fastest fix is
   * copy-paste close and the full report is one click away. */
  function degradedHealthAttention(){
    const f=healthFacts(state.lastHealth);
    const installCmds=f.requiredMissing.map(m=>m.install).filter(Boolean);
    const pip=installCmds.length ? installCmds.join(' ') : '';
    const why=[];
    if(f.requiredMissing.length) why.push(f.requiredMissing.length+' distribution modules missing ('+f.requiredMissing.map(m=>m.name).join(', ')+')');
    if(!f.venvOk) why.push('no usable project venv');
    return '<div class="attention-item warn"><i></i><span><strong>'
      +(f.requiredMissing.length ? 'Install is not fully provisioned' : 'Capability probe reports gaps')
      +'</strong><small>'+(why.join(' · ')||'The capability probe reports gaps.')
      +(pip ? ' Fastest fix: <code>'+esc(pip)+'</code>' : '')
      +'</small><span class="att-actions"><button type="button" class="btn ghost" data-goto="systems">Diagnose</button></span></span></div>';
  }

  function dismissAttention(key, permanent){
    if(!key) return;
    if(permanent){
      const rows=readAttentionStore(ATTENTION_FORGOT_KEY,0).filter(k=>k!==key); rows.push(key);
      try{ localStorage.setItem(ATTENTION_FORGOT_KEY, JSON.stringify(rows)); }catch{/* ignore */}
      try{
        const soft=readAttentionStore(ATTENTION_DISMISS_KEY,50).filter(k=>k!==key);
        localStorage.setItem(ATTENTION_DISMISS_KEY, JSON.stringify(soft.slice(-50)));
      }catch{/* ignore */}
      return;
    }
    const rows=readAttentionStore(ATTENTION_DISMISS_KEY,50).filter(k=>k!==key); rows.push(key);
    try{ localStorage.setItem(ATTENTION_DISMISS_KEY, JSON.stringify(rows.slice(-50))); }catch{/* ignore */}
  }

  /* Current-gen hierarchy: the moment something actually needs a person, the
   * "Needs you" card stops being one equal card in a two-column grid and
   * becomes the full-width lead of Home. When nothing needs you it collapses
   * back to the quiet overview card. */
  function syncAttentionLead(host){
    const has=!!(host && host.querySelector && host.querySelector('.attention-item'));
    const card=$('#needsYouCard');
    if(card && card.classList) card.classList.toggle('has-attention', has);
    const scope=card && card.closest ? card.closest('.today-grid') : null;
    if(scope && scope.classList) scope.classList.toggle('needs-lead', has);
  }

  function attentionRowHtml(item){
    const sev=String(item.severity||'').toLowerCase();
    const cls=sev==='critical' ? 'bad' : (sev==='high'||sev==='medium' ? 'warn' : '');
    const act=attentionAction(item);
    const source=String(item.source||'');
    const key=attentionKey(item);
    // Approvals and the emergency stop cannot be dismissed: hiding them would
    // leave a real decision invisible until it expires.
    const canDismiss=source!=='permissions' && source!=='safety';
    const reqs=(item && Array.isArray(item.requests)) ? item.requests.slice(0,3) : [];
    const reqRows=reqs.length
      ? '<span class="att-requests">'+reqs.map(req=>{
          const rid=String((req&&req.id)||'');
          if(!rid) return '';
          const title=String((req&&req.title)||'Approval required');
          const sub=String((req&&(req.summary||req.tool))||'').slice(0,160);
          return '<span class="att-request" data-request-id="'+esc(rid)+'"><span><strong>'+esc(title)+'</strong>'
            +(sub ? '<small>'+esc(sub)+'</small>' : '')
            +'</span><span class="att-actions">'
            +'<button type="button" class="btn ghost" data-attention-resolve="approve" data-request-id="'+esc(rid)+'">Approve</button>'
            +'<button type="button" class="btn ghost" data-attention-resolve="deny" data-request-id="'+esc(rid)+'">Deny</button>'
            +'</span></span>';
        }).join('')+'</span>'
      : '';
    return '<li class="attention-item '+cls+'" data-attention-key="'+esc(key)+'"><i></i><span><strong>'+esc(item.title||'Attention')+'</strong><small>'+esc(item.detail||'')+'</small>'
      +reqRows
      +'<span class="att-actions"><button type="button" class="btn ghost" data-goto="'+esc(act.target)+'">'+esc(act.label)+'</button>'
      +(canDismiss ? '<button type="button" class="btn ghost" data-attention-dismiss="'+esc(key)+'">Dismiss</button><button type="button" class="btn ghost" data-attention-forget="'+esc(key)+'">Never show</button>' : '')
      +'</span></span></li>';
  }

  function renderAttention(host, kernel){
    const dismissed=attentionDismissed();
    const view=attentionView(kernel && kernel.attention, dismissed, 8, !!state.attentionExpanded);
    if(!view.total){
      host.innerHTML=state.lastHealthHealthy===false
        ? degradedHealthAttention()
        : '<div class="empty-event">'+esc(String(((kernel&&kernel.summary)||{}).headline||'All systems ready'))+'</div>';
    } else {
      // The overflow row is deliberately NOT .attention-item: it is not a
      // problem and must never drive the lead layout or the status count.
      // It only exists while there are more than 8 live items to fold; once
      // dismissals bring the list back under the cap it disappears, and the
      // expanded flag resets so the next burst starts collapsed.
      if(view.total<=8 && state.attentionExpanded) state.attentionExpanded=false;
      const more=view.total>8
        ? '<li class="attention-more"><span>'+esc(view.extra ? (view.extra===1?'1 more item':view.extra+' more items') : 'all '+view.total+' items shown')+'</span>'
          +'<button type="button" class="btn ghost" data-attention-toggle="'+(state.attentionExpanded?'collapse':'expand')+'">'+(state.attentionExpanded?'Show fewer':'Show all')+'</button>'
          +'</li>'
        : '';
      host.innerHTML=view.rows.map(attentionRowHtml).join('')+more;
    }
    syncAttentionLead(host);
    return view;
  }

  function wireAttentionClick(host){
    host.onclick=(ev)=>{
      const target=ev && ev.target;
      const btn=target && target.closest ? target.closest('button') : null;
      if(!btn || !host.contains(btn)) return;
      if(btn.dataset.attentionToggle){
        state.attentionExpanded=btn.dataset.attentionToggle==='expand';
        if(state.kernel) renderKernel(state.kernel);
        return;
      }
      if(btn.dataset.attentionDismiss){
        dismissAttention(btn.dataset.attentionDismiss,false);
        if(state.kernel) renderKernel(state.kernel);
        return;
      }
      if(btn.dataset.attentionForget){
        dismissAttention(btn.dataset.attentionForget,true);
        addEvent('Attention item hidden for good','info');
        if(state.kernel) renderKernel(state.kernel);
        return;
      }
      const decision=btn.dataset.attentionResolve;
      if(decision==='approve' || decision==='deny'){
        const rid=String(btn.dataset.requestId||'');
        if(!rid || state.attentionBusy.has(rid)) return;
        state.attentionBusy.add(rid);
        const card=btn.closest('.att-request');
        if(card && card.querySelectorAll) card.querySelectorAll('button').forEach(b=>{b.disabled=true;});
        const payload={id:rid,decision:decision,ttl_minutes:decision==='approve'?30:null,max_uses:decision==='approve'?1:null,retry:decision==='approve'};
        api('/permissions/pending/resolve',{method:'POST',body:JSON.stringify(payload)})
          .then(res=>{
            const ok=!(res && res.success===false);
            addEvent((ok ? (decision==='approve' ? 'Approved once: ' : 'Denied: ') : 'Approval failed: ')+rid+(res && res.error ? ' - '+res.error : ''), ok ? 'info' : 'error');
          })
          .catch(e=>addEvent('Approval '+rid+' failed: '+e.message,'error'))
          .finally(()=>{ state.attentionBusy.delete(rid); refreshKernel(); });
      }
    };
  }

  function renderKernel(kernel){
    if(!kernel) return;
    state.kernel=kernel;
    const summary=kernel.summary || {};
    // Single-writer rule: while a user command is in flight the run stream
    // owns the hero chip. The kernel poller only writes when nothing is live,
    // otherwise the label said THINKING while the line under it said "Idle.".
    if(!state.missionLive && !state.busy) setState(String(summary.state || 'idle').replace(/_/g,' '), String(summary.detail || 'ready'));

    const active=Number(summary.active_runs || 0);
    const attentionCount=Number(summary.attention_count || 0);

    const host=$('#attention');
    let view={rows:[],extra:0,total:0};
    if(host){
      /* Attention items must be actionable: "Review" jumps to Waiting for
       * you, "Dismiss" hides the item for this browser, "Never show" hides
       * it for good. Pending approval rows carried by the kernel can be
       * approved once (30 minutes, one use) or denied right here. A degraded
       * gateway with no attention items still earns a pointer to the Doctor
       * instead of claiming "All systems ready" under a DEGRADED badge. */
      wireAttentionClick(host);
      view=renderAttention(host, kernel);
    }

    const status=$('#attentionStatus');
    const visibleAttention=host ? (view.total || (state.lastHealthHealthy===false ? 1 : 0)) : attentionCount;
    if(status) status.textContent=visibleAttention ? (visibleAttention===1 ? '1 item needs you' : visibleAttention+' items need you') : 'Nothing needs you right now';
    // One count everywhere: the status line, the Diagnostics health value and
    // the card lead are all driven by the items actually shown.
    const health=$('#healthValue');
    if(health) health.textContent = active
      ? (active + (active===1 ? ' active task' : ' active tasks'))
      : (visibleAttention ? (visibleAttention + (visibleAttention===1 ? ' attention item' : ' attention items')) : 'READY');

    const recent=(kernel.events && kernel.events.recent) || [];
    recent.slice(-4).forEach(ev=>{
      if(!ev || !ev.summary) return;
      const key='kernel:'+String(ev.event_id||ev.at||ev.summary);
      if(state._kernelEvents.has(key)) return;
      state._kernelEvents.add(key);
      while(state._kernelEvents.size>40) state._kernelEvents.delete(state._kernelEvents.values().next().value);
      addEvent(ev.summary, String(ev.type||'').includes('error') ? 'error' : 'info');
    });
  }

  async function refreshKernel(){
    try{
      return renderKernel(await api('/presence/kernel?user_id=default&include_events=true'));
    }catch(e){
      const host=$('#attention');
      if(host) host.innerHTML='<div class="empty-event">Presence kernel unavailable — inspect system state.</div>';
      syncAttentionLead(host);
      return null;
    }
  }

  async function refreshAttention(){
    return refreshKernel();
  }

  $('#modelRole')?.addEventListener('change', renderModelSelect);
  $('#modelSelect')?.addEventListener('change', renderModelSelect);
  $('#modelRefresh')?.addEventListener('click',()=>refreshModels(true));
  $('#modelSave')?.addEventListener('click',saveModelSelection);

  function showPalette(open=true){
    const host=$('#palette'); if(!host)return;
    host.classList.toggle('open',open);
    host.setAttribute('aria-hidden',open?'false':'true');
    if(open){ paletteActive=0; const q=$('#paletteInput'); if(q)q.value=''; renderPalette(); setTimeout(()=>$('#paletteInput')?.focus(),0); }
  }

  const PALETTE_ITEMS=[
    ['Focus','See what matters right now'],
    ['Learning','Inspect lessons, skills and episodes'],
    ['Personal Space','Enter ROVER private curiosity space'],
    ['Routines','View and manage proactive routines'],
    ['Devices','Inspect desktop, browser, remote and Android state'],
    ['Models','Inspect runtime-discovered model deployments'],
    ['Capabilities','Inspect available capabilities'],
    ['System health','Inspect live system health'],
    ['Console manifest','Open the full subsystem console'],
    ['Dashboard state','Inspect runtime state'],
  ];
  /* The eleven tabs are the palette's primary destinations (roadmap item 10):
     type a tab name or a plain keyword ("approvals", "missions", "jobs",
     "models") and Enter switches to that tab. Labels match the rail. */
  const TAB_PALETTE_ITEMS=[
    ['Home','overview, today, what needs you','overview'],
    ['Waiting for you','approvals, approval requests, pending, yes or no','approvals'],
    ['Goals','missions, mission list, start a goal','missions'],
    ['Running now','jobs, runs, queue, replay, remote approvals','jobs'],
    ['Helpers','agents, helper team, messages, api keys','agents'],
    ['Your computer','pc, mouse, keyboard, recent tasks','computer'],
    ['Who Rover is','presence, check-ins, identity, personal space','presence'],
    ['Memory','recall, remembers, skills','memory'],
    ['What it can do','capabilities, powers, setup','capabilities'],
    ['Safety','emergency stop, red lines, undo history','safety'],
    ['Diagnostics','systems, console, checks, health, telemetry, models, engine, doctor','systems'],
  ];
  function paletteEntries(q){
    const want=(text)=>String(text).toLowerCase().includes(q);
    const tabs=TAB_PALETTE_ITEMS.filter(([name,desc])=>want(name+' '+desc))
      .map(([name,desc,tab])=>({kind:'tab',name,desc,tab}));
    const surfaces=PALETTE_ITEMS.filter(([name,desc])=>want(name+' '+desc))
      .map(([name,desc])=>({kind:'surface',name,desc}));
    return tabs.concat(surfaces);
  }
  /* A command palette is a keyboard instrument first: arrow keys move the
   * active row, Enter runs it, and the digit hints (1–9) are real shortcuts,
   * not decoration. */
  let paletteActive=0;
  function paletteItemsNow(){ return Array.from(document.querySelectorAll('#paletteList .palette-item')); }
  function paletteMarkActive(){
    const items=paletteItemsNow();
    if(paletteActive>=items.length) paletteActive=Math.max(0,items.length-1);
    items.forEach((el,i)=>el.classList.toggle('active',i===paletteActive));
    if(items[paletteActive] && items[paletteActive].scrollIntoView) items[paletteActive].scrollIntoView({block:'nearest'});
  }
  function paletteMove(delta){
    const items=paletteItemsNow(); if(!items.length) return;
    paletteActive=(paletteActive+delta+items.length)%items.length;
    paletteMarkActive();
  }
  function paletteRunActive(){
    const items=paletteItemsNow();
    const it=items[paletteActive]||items[0];
    if(it) it.click();
  }
  function renderPalette(){
    const input=$('#paletteInput'); const host=$('#paletteList'); if(!host)return;
    const q=String(input?.value||'').toLowerCase();
    const items=paletteEntries(q);
    host.innerHTML=items.length?items.map((it,i)=>{
      const attr=it.kind==='tab' ? 'data-palette-tab="'+esc(it.tab)+'"' : 'data-palette-open="'+esc(it.name)+'"';
      return '<button class="palette-item'+(i===paletteActive?' active':'')+'" '+attr+'><b>'+esc(it.name)+'</b><span>'+esc(it.desc)+'</span><kbd>'+String(i+1)+'</kbd></button>';
    }).join(''):'<div class="empty-event">No ROVER surface found.</div>';
  }
  $('#paletteInput')?.addEventListener('keydown',e=>{
    if(e.key==='ArrowDown'){ e.preventDefault(); paletteMove(1); }
    else if(e.key==='ArrowUp'){ e.preventDefault(); paletteMove(-1); }
    else if(e.key==='Enter'){ e.preventDefault(); paletteRunActive(); }
    else if(/^[1-9]$/.test(e.key)){
      const it=paletteItemsNow()[Number(e.key)-1];
      if(it){ e.preventDefault(); it.click(); }
    }
  });
  $('#paletteInput')?.addEventListener('input',()=>{ paletteActive=0; renderPalette(); });

  const originalOpen = open;
  open = async function(name){
    if(name === 'Personal Space' && window.RoverPersonalSpace){
      window.RoverPersonalSpace.open();
      return;
    }
    if(name === 'Focus' || name === 'Learning'){
      try{
        const endpoint=name==='Focus' ? '/focus' : '/learning?limit=6';
        const data=await api(endpoint);
        $('#modalTitle').textContent=name;
        $('#modalLog').innerHTML=window.humanSummary ? window.humanSummary(data) : '<div class="note">loaded — details render on the matching tab.</div>';
        $('#overlay').classList.add('open');
        $('#overlay').setAttribute('aria-hidden','false');
      }catch(e){
        $('#modalTitle').textContent=name;
        $('#modalLog').textContent=name+' unavailable: '+e.message;
        $('#overlay').classList.add('open');
        $('#overlay').setAttribute('aria-hidden','false');
      }
      return;
    }
    if(name === 'Routines'){
      try{
        const data=await api('/routines');
        const rows=Array.isArray(data.routines)?data.routines:[];
        $('#modalTitle').textContent='Routines';
        $('#modalLog').textContent=rows.length
          ? rows.map(r=>[
              String(r.enabled?'ON ':'OFF ') + String(r.name||r.id||'routine'),
              'trigger='+String(r.event_type||''),
              'action='+String(r.action_type||''),
              'task='+String(r.task||'').slice(0,220),
              'cooldown='+String(r.cooldown_seconds||0)+'s'
            ].join('\n')).join('\n\n')
          : 'No routines configured.';
        $('#overlay').classList.add('open');
        $('#overlay').setAttribute('aria-hidden','false');
      }catch(e){
        $('#modalTitle').textContent='Routines';
        $('#modalLog').textContent='Routine discovery unavailable: '+e.message;
        $('#overlay').classList.add('open'); $('#overlay').setAttribute('aria-hidden','false');
      }
      return;
    }
    if(name === 'Models'){
      await refreshModels(true);
      const cat=(modelState.catalog||{});
      const models=Array.isArray(cat.models)?cat.models:[];
      const sel=(modelState.selected||{}).selections||{};
      const selKeys=Object.keys(sel);
      const rows=[];
      rows.push('<div class="kv"><span class="k">discovered models</span><span class="v">'+esc(String(cat.count||models.length))+'</span></div>');
      rows.push('<div class="kv"><span class="k">selected</span><span class="v">'+esc(selKeys.length?selKeys.map(k=>k+': '+sel[k]).join(' · '):'auto — best available')+'</span></div>');
      if(!models.length){
        rows.push('<div class="note">No deployments discovered. Add an API key (Helpers → API keys) or start a local runtime, then refresh the Model fleet panel.</div>');
      } else {
        models.slice(0,8).forEach(m=>rows.push('<div class="kv"><span class="k">'+esc(String(m.provider||'?')+'/'+String(m.id||m.ref||'?'))+'</span><span class="v">'+esc(String(m.source||'runtime'))+'</span></div>'));
        if(models.length>8){ rows.push('<div class="note">+'+(models.length-8)+' more in the catalog.</div>'); }
      }
      $('#modalTitle').textContent='Models';
      $('#modalLog').innerHTML=rows.join('');
      $('#overlay').classList.add('open');
      $('#overlay').setAttribute('aria-hidden','false');
      return;
    }
    return originalOpen(name);
  };

  /* Kernel refresh is event-driven. The dashboard event bus already pushes
   * every approval / job / task / presence change over one WebSocket, so a
   * 2.5 s poll was pure noise. A relevant event debounces one refresh; the
   * RoverBus fallback is slow (30 s) and only covers a dropped socket. */
  const KERNEL_EVENT_RE=/^(permission\.|job\.|task_|pc_monitor$|rover_notice$|session_failed$|emergency_stop)/;
  const kernelLive={ws:null, retry:null, retryMs:2000, timer:null};
  function kernelEventRelevant(msg){
    const type=String((msg&&msg.type)||'');
    if(!type) return false;
    if(type==='presence.changed'){
      const d=(msg.data&&typeof msg.data==='object')?msg.data:{};
      // Presence ticks on every step; only the states that can move attention
      // (a waiting approval, an error, a run ending) are worth a kernel read.
      return !!d.run_id || ['waiting_approval','error','idle','sleeping'].includes(String(d.state||''));
    }
    return KERNEL_EVENT_RE.test(type);
  }
  function scheduleKernelRefresh(){
    if(kernelLive.timer) return;
    kernelLive.timer=setTimeout(()=>{ kernelLive.timer=null; Promise.resolve(refreshKernel()).catch(()=>{}); }, 350);
  }
  function scheduleKernelReconnect(){
    if(kernelLive.retry) return;
    kernelLive.retry=setTimeout(()=>{ kernelLive.retry=null; connectKernelStream(); }, kernelLive.retryMs);
    kernelLive.retryMs=Math.min(30000, kernelLive.retryMs*2);
  }
  function connectKernelStream(){
    if(!('WebSocket' in window)) return;
    if(kernelLive.ws && (kernelLive.ws.readyState===0 || kernelLive.ws.readyState===1)) return;
    try{
      kernelLive.ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/dashboard/events'+(token?'?token='+encodeURIComponent(token):''));
    }catch{ scheduleKernelReconnect(); return; }
    kernelLive.ws.onopen=()=>{ kernelLive.retryMs=2000; };
    kernelLive.ws.onmessage=(ev)=>{
      let msg; try{ msg=JSON.parse(ev.data); }catch{ return; }
      if(!msg || typeof msg!=='object' || msg.kind==='ping') return;
      if(msg.kind==='snapshot'){ scheduleKernelRefresh(); return; }
      if(kernelEventRelevant(msg)) scheduleKernelRefresh();
    };
    kernelLive.ws.onclose=()=>{ kernelLive.ws=null; scheduleKernelReconnect(); };
    kernelLive.ws.onerror=()=>{ try{ if(kernelLive.ws) kernelLive.ws.close(); }catch{/* ignore */} };
  }

  refreshModels(false);
  refreshKernel();
  if (window.RoverBus) {
    window.RoverBus.every('models', 30000, ()=>refreshModels(false), {immediate:false});
    window.RoverBus.every('kernel', 30000, refreshKernel, {immediate:false});
  }
  connectKernelStream();

  // -------------------------------------------------------------- CONVERSATION + VOICE
  async function startVoice(){
    if(state.voiceActive) return stopVoice();
    if(!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder){
      addEvent('Voice input is unavailable in this browser','error'); return;
    }
    try{
      const stream=await navigator.mediaDevices.getUserMedia({audio:true});
      const rec=new MediaRecorder(stream);
      state.mediaRecorder=rec; state.voiceChunks=[]; state.voiceActive=true;
      const btn=$('#voiceButton'); if(btn) btn.textContent='■';
      rec.ondataavailable=e=>{if(e.data.size) state.voiceChunks.push(e.data);};
      rec.onstop=async()=>{
        stream.getTracks().forEach(t=>t.stop());
        state.voiceActive=false; if(btn) btn.textContent='◎';
        const blob=new Blob(state.voiceChunks,{type:rec.mimeType||'audio/webm'});
        await sendVoiceBlob(blob);
      };
      rec.start();
      addEvent('Listening…');
      setState('LISTENING','speak your request');
    }catch(e){
      state.voiceActive=false; addEvent('Microphone · '+e.message,'error');
    }
  }

  function stopVoice(){
    try{state.mediaRecorder?.stop();}catch{}
    state.mediaRecorder=null;
  }

  async function sendVoiceBlob(blob){
    try{
      await ensureSession();
      const query='?session_id='+encodeURIComponent(state.sessionId||'')+'&user_id=default';
      const r=await fetch('/voice/command'+query,{
        method:'POST',
        headers:{'Content-Type':blob.type||'audio/webm',...(token?{'X-Rover-Token':token}:{})},
        body:blob
      });
      const data=await r.json();
      if(!r.ok) throw new Error(data.error||data.message||('HTTP '+r.status));
      if(data.ack?.audio_url){
        try{await new Audio(data.ack.audio_url).play();}catch{}
      }
      const runId=data.run_id;
      state.mission=runId||state.mission;
      state.busy=true; state.lastResponse=null;
      state.commandInFlight='voice request';
      addMessage('user','🎙 voice request');
      addEvent('Voice request accepted');
      if(runId) connectRun(runId);
    }catch(e){
      addEvent('Voice · '+e.message,'error');
      setState('ATTENTION',e.message);
    }
  }

  // -------------------------------------------------------------- WORKSHOP
  function setWorkshop(open){
    const host=$('#workshop');
    if(!host) return;
    state.workshop=!!open;
    host.classList.toggle('open',state.workshop);
    host.setAttribute('aria-hidden',state.workshop?'false':'true');
    document.body.classList.toggle('workshop-mode',state.workshop);
    if(state.workshop) refreshWorkshop();
  }

  function renderWorkshopTree(tree){
    const host=$('#workshopTree');
    if(!host) return;
    const rows=Array.isArray(tree)?tree:[];
    host.innerHTML=rows.length ? rows.map(item=>{
      const cls=item.type==='directory'?'workshop-item':'workshop-item workshop-file';
      const icon=item.type==='directory'?'▸':'·';
      const size=item.type==='file' && item.size!=null ? String(item.size)+'b':'';
      return '<div class="'+cls+'" data-workshop-path="'+esc(item.path)+'" data-workshop-type="'+esc(item.type)+'"><span>'+icon+'</span><span>'+esc(item.name)+'</span><small>'+esc(size)+'</small></div>';
    }).join('') : '<div class="empty-event">Project is empty.</div>';
  }

  function renderWorkshopProjects(projects,current){
    const host=$('#workshopProjects');
    if(!host) return;
    const rows=Array.isArray(projects)?projects:[];
    host.innerHTML=rows.length ? rows.map(p=>{
      const name=String(p.name||'');
      return '<div class="workshop-item '+(name===current?'active':'')+'" data-workshop-project="'+esc(name)+'"><span>◇</span><span>'+esc(name)+'</span></div>';
    }).join('') : '<div class="empty-event">No workspace projects.</div>';
  }

  function humanWorldFact(v){
    if(v==null) return 'unknown';
    if(typeof v==='string') return v;
    if(Array.isArray(v)){ return v.length ? v.slice(0,4).map(x=>String((x&&(x.path||x.file||x.name))||x)).join(', ')+(v.length>4?' +'+(v.length-4)+' more':'') : 'clean'; }
    if(typeof v==='object'){ const s=Object.entries(v).slice(0,3).map(([k,val])=>k+': '+(Array.isArray(val)?val.length+' item(s)':String(val))).join(' · '); return s||'none'; }
    return String(v);
  }
  function renderWorkshopContext(ctx=null){
    const host=$('#workshopContext');
    if(!host) return;
    ctx=ctx||null;
    const k=ctx?.presence||state.kernel||{};
    const world=(ctx?.presence?.world?.facts || ctx?.world?.facts || k.world?.facts)||{};
    const summary=(ctx?.summary || k.summary)||{};
    const rows=[
      ['STATE',String(summary.state||'idle')],
      ['ATTENTION',String((ctx?.attention||k.attention||[]).length)+' active'],
      ['WORKSPACE',ctx?.project||state.workshopProject||'none'],
      ['GIT',String(world['workspace.git.branch']?.value||'unknown')],
      ['GIT STATUS',humanWorldFact(world['workspace.git.status']?.value)],
      ['BROWSER',world['browser.state']?.value ? humanWorldFact(world['browser.state'].value):'not connected'],
      ['WORLD',world['world.last_refresh_at']?.value||'unknown']
    ];
    const memories=Array.isArray(ctx?.memory)?ctx.memory.slice(0,4):[];
    const memoryRows=memories.map((m,i)=>['MEMORY '+(i+1),String(m.content||m.text||m.value||'').slice(0,220)]);
    const goals=Array.isArray(ctx?.goals)?ctx.goals.slice(0,3):[];
    const goalRows=goals.map((g,i)=>['GOAL '+(i+1),String(g.title||g.goal||'').slice(0,160)]);
    host.innerHTML=rows.concat(goalRows,memoryRows).map(([label,value])=>'<div class="context-row"><label>'+esc(label)+'</label><span>'+esc(value)+'</span></div>').join('');
  }

  function renderWorkshopMission(){
    const host=$('#workshopMission');
    if(!host) return;
    if(!state.missionData && !state.mission) {
      host.innerHTML='<div class="empty-event">No active goal</div>';
      return;
    }
    const m=state.missionData||{};
    host.innerHTML=[
      ['STATE',m.status||'WORKING'],
      ['DETAIL',m.detail||''],
      ['PROGRESS',m.progress||''],
      ['RUN',state.mission||'']
    ].map(([label,value])=>'<div class="mission-run-row"><b>'+esc(label)+'</b><span>'+esc(value)+'</span></div>').join('');
  }

  async function refreshWorkshop(){
    try{
      const project=state.workshopProject ? '?project='+encodeURIComponent(state.workshopProject) : '';
      const snap=await api('/workshop/snapshot'+project);
      state.workshopProject=snap.current||snap.project||state.workshopProject;
      $('#workshopProject').textContent=state.workshopProject||'No project';
      renderWorkshopProjects(snap.projects,state.workshopProject);
      renderWorkshopTree(snap.tree);
      renderWorkshopContext();
      renderWorkshopMission();
      const query=state.workshopFile ? state.workshopFile.split('/').pop() : state.workshopProject;
      const ctx=await api('/context?project='+encodeURIComponent(state.workshopProject||'')+'&query='+encodeURIComponent(query||'')+'&user_id=default&memory_limit=4');
      renderWorkshopContext(ctx);
    }catch(e){
      const tree=$('#workshopTree'); if(tree) tree.innerHTML='<div class="empty-event">'+esc(e.message)+'</div>';
    }
  }

  async function openWorkshopFile(path){
    if(!path || path==='.') return;
    try{
      const project=state.workshopProject ? '&project='+encodeURIComponent(state.workshopProject) : '';
      const data=await api('/workshop/file?path='+encodeURIComponent(path)+project);
      if(data.editable===false){
        addEvent('Workshop · binary/non-editable file','error');
        return;
      }
      state.workshopFile=path; state.workshopDirty=false;
      $('#workshopFileName').textContent=path;
      $('#workshopEditor').disabled=false;
      $('#workshopEditor').value=String(data.content||'');
      $('#workshopFileMeta').textContent=String(data.size||0)+' bytes · '+(data.editable?'editable':'read only');
      $('#workshopDirty').textContent='';
      $('#workshopSave').disabled=false;
    }catch(e){ addEvent('Workshop · '+e.message,'error'); }
  }

  function markWorkshopDirty(){
    state.workshopDirty=true;
    $('#workshopDirty').textContent='UNSAVED';
  }

  async function saveWorkshopFile(){
    if(!state.workshopFile) return;
    const editor=$('#workshopEditor');
    try{
      const result=await api('/workshop/file',{
        method:'PUT',
        body:JSON.stringify({
          project:state.workshopProject,
          path:state.workshopFile,
          content:editor.value
        })
      });
      if(!result.success) throw new Error(result.error||'save failed');
      state.workshopDirty=false;
      $('#workshopDirty').textContent='SAVED';
      addEvent('Workshop · saved '+state.workshopFile);
      await refreshWorkshop();
    }catch(e){
      addEvent('Workshop · save failed · '+e.message,'error');
    }
  }

  // Three clicks on the ROVER mark opens the second JARVIS workspace.
  function setJarvisWorkspace(open){
    const host=$('#jarvisWorkspace');
    if(!host)return;
    host.classList.toggle('open',!!open);
    host.setAttribute('aria-hidden',open?'false':'true');
    document.body.classList.toggle('jarvis-workspace-mode',!!open);
    if(open) $('#jwCommand')?.focus();
  }
  let logoClicks=0, logoTimer=null;
  $('#roverLogo')?.addEventListener('click',e=>{
    e.preventDefault();
    logoClicks++;
    clearTimeout(logoTimer);
    logoTimer=setTimeout(()=>{logoClicks=0;},1300);
    if(logoClicks>=3){logoClicks=0;setJarvisWorkspace(true);}
  });
  document.addEventListener('click',e=>{
    if(e.target.closest('[data-jarvis-close]'))setJarvisWorkspace(false);
    if(e.target.closest('[data-deep-workshop]')){setJarvisWorkspace(false);setWorkshop(true);}
  });
  $('#workshopClose')?.addEventListener('click',()=>setWorkshop(false));
  $('#workshopRefresh')?.addEventListener('click',refreshWorkshop);
  $('#workshopSave')?.addEventListener('click',saveWorkshopFile);
  $('#workshopEditor')?.addEventListener('input',markWorkshopDirty);
  $('#workshopProjects')?.addEventListener('click',async e=>{
    const item=e.target.closest('[data-workshop-project]');
    if(!item) return;
    const name=item.dataset.workshopProject;
    try{
      const out=await api('/workshop/project/use',{method:'POST',body:JSON.stringify({name})});
      if(!out.success) throw new Error(out.error||'project switch failed');
      state.workshopProject=name; state.workshopFile=null;
      $('#workshopEditor').disabled=true; $('#workshopEditor').value='';
      $('#workshopSave').disabled=true; await refreshWorkshop();
    }catch(err){ addEvent('Workshop · '+err.message,'error'); }
  });
  $('#workshopTree')?.addEventListener('click',e=>{
    const item=e.target.closest('[data-workshop-path]');
    if(item && item.dataset.workshopType==='file') openWorkshopFile(item.dataset.workshopPath);
  });
  $('#workshopAsk')?.addEventListener('click',()=>requestAnimationFrame(()=>$('#workshopCommand')?.focus()));
  $('#workshopMissionOpen')?.addEventListener('click',()=>{
    if(state.mission) {
      const mission=state.missionData||{};
      $('#modalTitle').textContent='Goal '+state.mission;
      $('#modalLog').innerHTML=window.humanSummary ? window.humanSummary(mission) : '<div class="note">goal '+esc(state.mission)+' — live state is on the Goals tab.</div>';
      $('#overlay').classList.add('open'); $('#overlay').setAttribute('aria-hidden','false');
    }
  });
  $('#workshopSend')?.addEventListener('click',()=>{
    const input=$('#workshopCommand'); const value=(input?.value||'').trim();
    if(!value) return;
    input.value='';
    setWorkshop(false);
    sendCommand(value);
  });
  $('#workshopCommand')?.addEventListener('keydown',e=>{
    if(e.key==='Enter'){e.preventDefault();$('#workshopSend')?.click();}
  });

  window.RoverNexus.refreshWorkshop = refreshWorkshop;
  
  window.RoverNexus.refreshModels = refreshModels;
  window.RoverNexus.saveModelSelection = saveModelSelection;
  window.RoverNexus.refreshAttention = refreshAttention;

})();


/* JARVIS workspace UI bindings: visual shell + live agent roster. */
(() => {
  const root = document;
  const q = (s) => root.querySelector(s);
  const api = (path, options = {}) => window.RoverNexus?.api
    ? window.RoverNexus.api(path, options)
    : Promise.reject(new Error('Rover is not ready yet'));

  async function refreshAgentRoster() {
    const host = q('#agentList');
    if (!host) return;
    try {
      const data = await api('/api/v1/agents/list');
      const agents = Array.isArray(data?.agents) ? data.agents : [];
      if (!agents.length) {
        host.innerHTML = '<div class="agent-row muted-row"><span class="agent-avatar">✥</span><div><strong>No active subagents</strong><small>Agents appear here when spawned</small></div><i></i></div>';
        return;
      }
      host.innerHTML = agents.slice(0, 8).map((a) => {
        const name = String(a.name || a.role || 'Agent');
        const role = String(a.role || 'general').replace(/_/g, ' ');
        const state = String(a.state || 'idle').replace(/_/g, ' ');
        const live = !['stopped','error','failed','dead'].includes(String(a.state || '').toLowerCase());
        return '<div class="agent-row">'
          + '<span class="agent-avatar">✥</span>'
          + '<div><strong>' + escJarvis(name) + '</strong><small>' + escJarvis(role + ' · ' + state) + '</small></div>'
          + '<i style="background:' + (live ? 'var(--jarvis-good)' : '#536b80') + ';box-shadow:' + (live ? '0 0 9px var(--jarvis-good)' : 'none') + '"></i>'
          + '</div>';
      }).join('');
    } catch (e) {
      host.innerHTML = '<div class="agent-row muted-row"><span class="agent-avatar">◌</span><div><strong>Agent roster is quiet</strong><small>No live agents are reporting right now</small></div><i></i></div>';
    }
  }

  function escJarvis(value) {
    return String(value ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  }

  function syncGreeting() {
    const el = q('#heroGreeting');
    if (!el) return;
    const hour = new Date().getHours();
    el.textContent = hour < 5 ? 'Good night.' : hour < 12 ? 'Good morning.' : hour < 18 ? 'Good afternoon.' : 'Good evening.';
  }

  root.addEventListener('click', (event) => {
    const workshop = event.target.closest('[data-workshop-open]');
    if (workshop) {
      event.preventDefault();
      const close = q('#overlay');
      if (close) { close.classList.remove('open'); close.setAttribute('aria-hidden', 'true'); }
      const host = q('#workshop');
      if (host) {
        host.classList.add('open');
        host.setAttribute('aria-hidden', 'false');
        document.body.classList.add('workshop-mode');
        window.RoverNexus?.refreshWorkshop?.();
      }
    }

    if (event.target.closest('#globalSearch')) {
      window.dispatchEvent(new KeyboardEvent('keydown', { key:'p', ctrlKey:true }));
    }

    if (event.target.closest('[data-close-workbench]')) {
      q('#workshop')?.classList.remove('open');
      q('#workshop')?.setAttribute('aria-hidden', 'true');
      document.body.classList.remove('workshop-mode');
    }
  });

  syncGreeting();
  refreshAgentRoster();
  if (window.RoverBus) window.RoverBus.every('agent-roster', 15000, refreshAgentRoster, {immediate:false});
})();
