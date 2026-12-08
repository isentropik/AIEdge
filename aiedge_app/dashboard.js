(() => {
'use strict';
const $=id=>document.getElementById(id);
const captureErrors={
 capture_database_wait:'Capture is waiting for the local database. It will save the gap and resume when the database is ready.',
 capture_database_retry:'The capture database was temporarily unavailable. The missed photo is recorded as a gap. Capture will try the next scheduled slot.',
 OperationalError:'Capture paused after a local database error. The last confirmed photo is shown.',
 transfer_context_changed:'Capture paused. Recovery settings or software changed after a photo transfer was interrupted. Review the gap to resume capture.',
 unknown_capture_outcome:'Capture paused. The app could not confirm that the last photo was saved. Review the gap to resume capture.',
 ConnectionResetError:'Capture connection reset. The attempt is recorded as unknown.',
 camera_connection_reset:'Capture connection reset. The attempt is recorded as unknown.',
 duplicate_camera_header:'Camera returned repeated capture metadata. The image was rejected.',
 invalid_camera_header:'Camera returned invalid capture metadata. The image was rejected.',
 invalid_image_length:'Camera returned an invalid image length or transfer format. The image was rejected.',
 camera_authentication_failed:'Camera login was rejected. Check its credentials in app configuration.',
 camera_api_unavailable:'This camera firmware does not provide the remote capture API.',
 camera_busy:'Camera is busy. The next scheduled capture will try again.',
 camera_lighting_unverified:'Lighting activation is unverified. Open Setup → Lighting to load and activate the saved settings. No picture was requested.',
 camera_unavailable:'Camera is unavailable. Check the device and camera connection.',
 camera_clock_unsynchronized:'Camera is waiting for its clock to synchronize.',
 camera_clock_changed:'Camera time changed during capture. That image was rejected.',
 incomplete_capture_clock:'Camera returned incomplete timing metadata. That image was rejected.',
 duplicate_capture_clock_header:'Camera returned conflicting timing headers. That image was rejected.',
 invalid_capture_clock_id:'Camera returned an invalid clock identifier. That image was rejected.',
 invalid_capture_clock_tick:'Camera returned an invalid capture clock. That image was rejected.',
 camera_settings_unavailable:'Camera settings could not be applied. Check the device setup.',
 camera_startup_recovery:'Camera startup was interrupted or its recovery guard failed. Automatic initialization is paused; check device diagnostics.',
 camera_lighting_failed:'Camera lighting failed. The image was rejected.',
 camera_demo_mode:'The camera is in demo mode. Live capture is unavailable.',
 camera_worker_unavailable:'The camera could not start a capture. The next scheduled capture will try again.',
 camera_certificate_invalid:'Camera TLS certificate could not be verified.',
 camera_timeout:'Camera did not respond in time. The next scheduled capture will try again.',
 camera_name_unresolved:'Camera name could not be resolved. Check its address.',
 camera_connection_failed:'Could not connect to the camera. Check its power and network address.',
 camera_http_error:'Camera returned an unexpected response.',
 camera_status_invalid:'Camera returned invalid readiness information. No picture was requested.',
 camera_protocol_unsupported:'Camera firmware uses an unsupported capture protocol. No picture was requested.',
 stored_image_corrupt:'A saved image failed its integrity check. The original file has been kept.',
 stored_image_missing:'A saved image is missing from app storage.',
 storage_low_space:'Capture paused: local storage is low on space. Existing images are kept.',
 storage_unavailable:'Capture paused: local storage is unavailable.'
};
const date=value=>value?new Date(value).toLocaleString():'—';
const theme=$('theme');
try {theme.value=localStorage.getItem('aiedge-theme')||'system';} catch {}
function applyTheme(){
  document.documentElement.dataset.theme=theme.value;
  try {localStorage.setItem('aiedge-theme',theme.value);} catch {}
}
theme.onchange=applyTheme;applyTheme();
let activePage='overview';
function page(name){
  const changed=activePage!==name;
  activePage=name;
  $('error').hidden=!$('error').textContent||$('error').dataset.owner===name;
  for(const id of ['overview','captures','setup','format','settings']){
    $('page-'+id).hidden=id!==name;$(id+'-tab').setAttribute('aria-current',id===name?'page':'false');
  }
  $('title').textContent={overview:'Overview',captures:'Captures',setup:'Setup',format:'Number format',settings:'Settings'}[name];
  window.AIEdgeNotices?.sync();
  if(changed)refresh();
}
window.showAppPage=page;
const routes={setup:'setup',settings:'settings',overview:'overview',captures:'captures',calibration:'setup',format:'format'};
let routeHash=null;
function route(){
 const changed=routeHash!==location.hash;routeHash=location.hash;
 const startAtTop=()=>{if(!changed)return;const requested=routeHash;const reset=()=>{if(location.hash===requested)window.scrollTo?.(0,0);};if(window.requestAnimationFrame)window.requestAnimationFrame(reset);else reset();};
 if(!/^#captures\/[1-9][0-9]*$/.test(location.hash))window.AIEdgeReview?.close();
 if(window.AIEdgeFlow?.route(location.hash)){startAtTop();return;}
 const review=/^#captures\/([1-9][0-9]*)$/.exec(location.hash);
 const name=review?'captures':routes[location.hash.slice(1)]||'overview';page(name);
 if(review){$('title').textContent='Review capture';window.AIEdgeReview?.open(Number(review[1]));}
 if(name==='setup')window.openCalibration();
 if(name==='format')window.openReadingFormat();
 startAtTop();
}
for(const [hash,name] of Object.entries(routes).filter(([hash])=>hash!=='calibration'))$(name+'-tab').onclick=()=>{
 if(location.hash==='#'+hash)route();else location.hash=hash;
};
window.addEventListener('hashchange',route);
let busy=false,timer=null,galleryKey=null,imageHash=null,imageFailed=false;
let historyPage=null,historyCursors=[null],historyBusy=false,historyFailed=false;
let usageBusy=false,lastGas=null,nextHealthCheck=0,gasMode=null,overviewUnavailable=false;
let overviewCaptureError;
function historyPath(){const before=historyCursors[historyCursors.length-1];return 'api/capture-history'+(before?'?before='+before:'');}
function historyControls(){
 $('history-newer').disabled=historyBusy||historyCursors.length===1;
 $('history-older').disabled=historyBusy||!historyPage?.next_before;
 $('history-summary').textContent=historyPage?.items.length?(historyCursors.length===1?'Latest captures':'Earlier captures')+' · '+historyPage.items.length:historyPage?'No stored captures':historyFailed?'History unavailable':'Loading captures…';
 $('empty-gallery').hidden=!historyPage||historyFailed||historyPage.items.length>0;
}
async function moveHistory(older){
 if(historyBusy)return;
 const previous=[...historyCursors];
 if(older){if(!historyPage?.next_before)return;historyCursors.push(historyPage.next_before);}
 else{if(historyCursors.length===1)return;historyCursors.pop();}
 historyBusy=true;historyControls();
 try{historyPage=await get(historyPath());gallery(historyPage.items);historyError(null);}
 catch(error){historyCursors=previous;historyError(error);}
 finally{historyBusy=false;historyControls();}
}
function historyError(error){
 historyFailed=!!error;
 $('empty-gallery').hidden=historyFailed||!!historyPage?.items.length;
 $('history-error').hidden=!error;
 $('history-error').textContent=error?'Capture history could not be loaded. Use Refresh to try again.':'';
 if(window.AIEdgeNotices)window.AIEdgeNotices.show('history-error',$('history-error').textContent,!!error,window.AIEdgeNotices.connection(error)&&!['storage_startup_failed','storage_unavailable'].includes(error?.code));
 $('empty-gallery').textContent=error?'Capture history unavailable.':'No stored captures yet.';
 if(error&&!historyPage)$('history-summary').textContent='History unavailable';
}
$('history-newer').onclick=()=>moveHistory(false);$('history-older').onclick=()=>moveHistory(true);
$('latest-image').onerror=()=>{imageFailed=true;$('latest-image').hidden=true;$('empty-image').hidden=false;$('empty-image').querySelector('strong').textContent='Image unavailable';$('empty-image').querySelector('p').textContent='The saved image could not be loaded. Use Refresh to try again.';};
$('latest-image').onload=()=>{imageFailed=false;$('latest-image').hidden=false;$('empty-image').hidden=true;};
let ingressRenewal=null, nextIngressCheck=0, ingressDenied=false;
function pollsOverview(){
  return activePage==='overview' && window.AIEdgeIntegration && gasMode!=='other';
}
function reconnectIngress(){
  if(ingressDenied)return false;
  if(ingressRenewal||Date.now()<nextIngressCheck)return true;
  try{
    const host=window.parent;
    if(!host||host===window||host.location.origin!==location.origin)return false;
    const panel=/^\/(?:(?:app|hassio\/ingress)\/)?((?:[a-z0-9_]+_)?aiedge)\/?$/.exec(host.location.pathname);
    const hass=host.document.querySelector('home-assistant')?.hass;
    if(!panel||!hass?.callWS||!/^\/api\/hassio_ingress\/[^/]+\/$/.test(location.pathname))return false;
    if(document.hidden)return true;
    const slug=panel[1];
    nextIngressCheck=Date.now()+15000;
    // The HA panel authorizes this user for this app. Only renew after one of
    // our polling GETs was denied. Never retry a settings or capture action.
    ingressRenewal=(async()=>{
      const info=await hass.callWS({type:'supervisor/ingress/info',slug});
      if(info.slug!==slug||info.state!=='started'||new URL(info.ingress_url,location.origin).href!==location.origin+location.pathname)return;
      const {session}=await hass.callWS({type:'supervisor/ingress/session',slug});
      if(typeof session!=='string'||!/^[A-Za-z0-9_-]+$/.test(session))return;
      document.cookie='ingress_session='+session+';path=/api/hassio_ingress/;SameSite=Strict'+(location.protocol==='https:'?';Secure':'');
      // A second denial with a fresh session needs an access check. A valid
      // dashboard response rearms recovery for a later independent outage.
      ingressDenied=true;
    })().catch(error=>{
      if(error?.code==='unauthorized'||error?.code==='forbidden')ingressDenied=true;
    }).finally(()=>{ingressRenewal=null;});
    return true;
  }catch{return false;} // Standalone or cross-origin embed.
}
async function get(path){
  const response=await fetch(path,{cache:'no-store',signal:AbortSignal.timeout(8000)});
  const dashboardRead=path===(pollsOverview()?'api/overview':'api/status');
  if(!response.ok){
    let message='Could not load app status.',code='status_unavailable';
    if(response.status===503){
      code='app_unavailable';message='The app is temporarily unavailable. Retrying automatically.';
      try{
        const reason=(await response.json()).code;
        if(reason==='storage_startup_failed'){code=reason;message='App storage could not be opened. Capture and MQTT are stopped. Check the data volume or restore a backup, then restart AIEdge.';}
        else if(reason==='storage_unavailable'){code=reason;message='Local storage is unavailable. Saved images have not been replaced.';}
        else if(reason==='http_busy'){code=reason;message='The app is busy. Retrying automatically.';}
      }catch{}
    }
    if(dashboardRead&&(response.status===401||response.status===403)){
      message=reconnectIngress()?'Reconnecting to Home Assistant…':'Check your Home Assistant sign-in and app access.';
    }
    const error=Error(message);error.code=code;error.status=response.status;throw error;
  }
  const result=await response.json();
  if(dashboardRead){ingressDenied=false;nextIngressCheck=0;}
  return result;
}
function renderRecognition(result){
  const r=typeof result==='object'&&result?result:{state:'not_configured'};
  const labels={not_configured:'Recognition is not configured.',waiting_for_image:'Waiting for an image.',pending:'Processing the latest image.',estimated:'Set the number format to calculate a reading.',rejected:'Image rejected. No total available.'};
  const rejected={alignment_rejected:'Alignment failed. Check the reference image and markers.',
    one_or_more_dials_rejected:'A dial could not be read. Check its crop and visibility.',
    image_does_not_match_calibration:'Image dimensions changed. Review the calibration.',
    stored_image_corrupt:'The saved image failed its integrity check. No reading available.',
    stored_image_missing:'The saved image is missing. No reading available.'};
  $('reading-status').textContent=(r.state==='rejected'&&rejected[r.error])||labels[r.state]||'Recognition unavailable.';
  const list=$('dial-results');list.replaceChildren();list.hidden=!(r.dial_positions?.length);
  for(const [i,dial] of (r.dial_positions||[]).entries()){
    const row=document.createElement('div'),name=document.createElement('dt'),value=document.createElement('dd');
    name.textContent=dial.name||'Dial '+(i+1);
    value.textContent=dial.state==='estimated'&&Number.isFinite(dial.position)?dial.position.toFixed(2):'Rejected';
    row.append(name,value);list.append(row);
  }
}
function renderConsumption(c){
 const units={ft3:'ft³',m3:'m³',L:'L',gal_us:'US gal',kWh:'kWh'};
 $('consumption-value').textContent='—';$('consumption-rate').textContent='—';$('consumption-anchor').hidden=true;
 const states={not_configured:'Set the number format to track consumption.',waiting_for_image:'Waiting for an image.',recovering:'Restoring the saved capture sequence.',pending:'Waiting for the latest dial estimates.',anchored:'Waiting for another capture.',estimated:'Estimate · accuracy not yet verified',within_noise:'No change resolved within the reading tolerance.',bounded:'Only a range can be established.',ambiguous:'Complete turns cannot be determined for this interval.'};
 const reasons={capture_clock_missing:'Capture timing is missing. A new anchor is required.',capture_clock_invalid:'Capture timing is invalid. No consumption available.',reading_pipeline_changed:'Review the number format after the calibration change.',consumption_image_rejected:'The latest image could not be used for consumption.',consumption_positions_contradict_bounds:'Dial movement contradicts the configured bounds.',consumption_runtime_unavailable:'Consumption engine could not be loaded.',consumption_storage_unavailable:'Consumption is waiting for local storage.',consumption_saved_state_invalid:'Saved consumption could not be verified. Its records have been kept.'};
 $('consumption-status').textContent=c?(states[c.state]||reasons[c.reason]||'No consumption available.'):'Consumption is not configured.';
 if(c&&(c.state==='estimated'||c.state==='anchored')&&Number.isFinite(c.value)&&typeof c.text==='string'){
  const unit=units[c.unit]||c.unit;$('consumption-value').textContent=c.text+' '+unit;
  if(typeof c.average_rate_per_minute_text==='string')$('consumption-rate').textContent=c.average_rate_per_minute_text+' '+unit+'/min';
 }
 if(c?.anchor_captured_at){$('consumption-anchor').textContent='Anchor '+date(c.anchor_captured_at);$('consumption-anchor').hidden=false;}
}
function gallery(rows){
  const key=JSON.stringify(rows);
  if(key===galleryKey)return;
  galleryKey=key;$('gallery').replaceChildren();$('empty-gallery').hidden=rows.length>0||historyFailed;
  for(const row of rows){
    const card=document.createElement('button');card.type='button';card.className='panel capture';
    card.onclick=()=>{location.hash='captures/'+row.event_id;};
    card.setAttribute('aria-label','Review capture '+date(row.captured_at));
    const image=document.createElement('img');if(row.compact_preview){
      image.src='compact-preview/'+row.event_id;card.disabled=true;
      card.setAttribute('aria-label','Fine dial crop '+date(row.captured_at));
    }else if(!row.image_expired)image.src='image/'+row.sha256;
    if(row.image_expired){image.hidden=true;card.disabled=true;}
    image.alt=(row.compact_preview?'Fine dial crop ':'Meter capture ')+date(row.captured_at);image.loading='lazy';
    image.onerror=()=>{image.hidden=true;card.classList.add('image-unavailable');};
    const body=document.createElement('div');body.className='body';
    const stamp=document.createElement('div');stamp.textContent='Captured '+date(row.captured_at);
    const meta=document.createElement('small');meta.textContent=Math.round(row.bytes/1024)+' KB · '+(row.duplicate_image?'Repeated image · ':'')+(row.review_error?'Review unavailable':row.reviewed_dials===null||row.reviewed_dials===undefined?'Unlabeled':row.reviewed_dials+' of '+row.review_dials+' reviewed');
    const received=document.createElement('small');received.textContent='Received '+date(row.received_at);received.style.display='block';
    body.title='Frame '+row.frame_id;
    const action=document.createElement('div');action.className='capture-action';const label=document.createElement('span');label.textContent=row.compact_preview==='anchor_pending'?'Fine dial · full photo transferring':row.compact_preview?'Fine dial crop':row.image_expired?'Photo expired · reading kept':'Review image';action.append(label);
    body.append(stamp,received,meta,action);card.append(image,body);$('gallery').append(card);
  }
}
function renderOriginalRetry(issue){
  const notice=$('original-retry');
  const labels={queue_head:'Checking the original-photo queue',jpeg:'Downloading the full photo',
    proof:'Downloading photo verification data',receipt_head:'Confirming delivery of the saved photo',
    ack:'Acknowledging the saved photo'};
  notice.textContent=issue?(labels[issue.operation]||'Processing the full photo')+
    (issue.cause==='TimeoutError'?' timed out. Will retry.':' will retry.'):'';
  notice.hidden=!issue;
}
function render(s){
  window.renderEventSelection?.(s.event_selection,s.configuration);
  renderConsumption(s.consumption);
  renderRecognition(s.recognition);window.latestReading=s.reading;window.latestRecognition=s.recognition;
  window.renderPhysicalReading?.(s.reading,s.recognition);
  $('mqtt-state').textContent=({disabled:'Off',starting:'Connecting',connected:'Connected',publishing:'Publishing',waiting_for_format:'Needs number format',waiting_for_reading:'Waiting for reading',disconnected:'Disconnected',error:'Connection failed'})[s.mqtt?.state]||'Not connected';
  $('count').textContent=s.captures;$('unique').textContent=s.unique_images;$('failures').textContent=s.failures;
  $('schedule').textContent=s.capture_enabled?'Every '+s.interval_seconds+' seconds':'Disabled';
  const cameraLabels={not_checked:'Waiting for camera check',checking:'Checking camera',ready:'Camera ready',busy:'Camera busy',camera_unavailable:'Camera unavailable',settings_unavailable:'Camera settings unavailable',startup_recovery:'Camera startup recovery',clock_unsynchronized:'Waiting for camera clock',demo_mode:'Camera in demo mode',unavailable:'Camera unreachable'};
  $('camera-status').textContent=s.capture_enabled?(cameraLabels[s.camera?.state]||'Waiting for camera check'):'Capture disabled';
  $('missed').textContent=s.capture_recovery?.schedule?.uncovered_photo_slots ?? '—';$('received').textContent=date(s.latest?.received_at);
  renderOriginalRetry(s.capture_recovery?.original_download_issue);
  $('storage-state').textContent=({ready:'Ready',low_space:'Low space',unavailable:'Unavailable'})[s.storage?.state]||'Unavailable';
  $('storage-free').textContent=Number.isFinite(s.storage?.free_bytes)?(s.storage.free_bytes/(1024**3)).toFixed(1)+' GiB':'—';
  $('capture-time').textContent=s.latest?'Captured '+date(s.latest.captured_at):'Waiting for the first image';
  if(!imageFailed){
    $('empty-image').querySelector('strong').textContent='No captures yet';
    $('empty-image').querySelector('p').textContent=s.capture_enabled?'Waiting for the camera to return an image.':'Camera capture is not enabled.';
  }
  $('latest-image').hidden=!s.latest||imageFailed;$('empty-image').hidden=!!s.latest&&!imageFailed;
  if(activePage==='overview' && $('capture-operations').open && s.latest?.sha256!==imageHash){
    imageHash=s.latest?.sha256||null;
    if(imageHash){imageFailed=false;$('latest-image').src='image/'+imageHash;}
  }
  renderIssue(s);
  window.AIEdgeFlow?.renderStatus(s);
  $('checked-at').textContent='Checked '+new Date().toLocaleTimeString();
}
function renderIssue(s){
  const configIssue=s.configuration?.state==='invalid';
  const issue=configIssue?(s.configuration.code==='setup_storage_unavailable'?'Setup storage could not be opened. Capture and MQTT are stopped. Check the data volume, then restart AIEdge.':s.configuration.code==='mqtt_identity_unavailable'?'The saved MQTT identity could not be loaded. Capture and MQTT are stopped. Restore the identity from backup, then restart AIEdge.':'App configuration could not be loaded. Capture and MQTT are stopped. Correct the app options and restart AIEdge.'):
    s.recognition?.error==='stored_result_invalid'?'The stored recognition result is damaged. Its image and original record have been kept.':
    s.setup_recovery?.code==='recognition_runtime_unavailable'?'Recognition engine could not load. Check the app runtime and model files.':
    s.setup_recovery?'Saved calibration could not be loaded. Open Calibration to recover it.':
    s.format_recovery?'Saved number format could not be loaded. Open Number format to replace it.':
    s.recognition_error?'Recognition is waiting for local storage.':
    s.last_error?(captureErrors[s.last_error.error]||'Capture failed: '+s.last_error.error):
    s.capture_enabled&&s.storage?.state==='low_space'?'Capture paused: local storage is low on space. Existing images are kept.':'';
  $('error').dataset.owner=configIssue?'':s.setup_recovery?'setup':s.format_recovery?'format':'';
  $('error').dataset.noticeKind='action';
  $('error').hidden=!issue||$('error').dataset.owner===activePage;$('error').textContent=issue;
  window.AIEdgeNotices?.sync();
}
async function refreshHistory(){
  if(historyBusy)return;
  historyBusy=true;historyControls();
  try {
    historyPage=await get(historyPath());
    gallery(historyPage.items);historyError(null);
  } catch(error){historyError(error);}
  finally{historyBusy=false;historyControls();}
}
function compactOverview(){
  return activePage==='overview' && gasMode==='gas' && !$('capture-operations').open;
}
async function refreshStatus(){
  if(busy)return;
  busy=true;
  try {
    const state=await get('api/status');
    if(activePage==='overview' && gasMode==='other')acceptUsage(state);
    if(compactOverview())renderIssue(state);
    else render(state);
  } catch(error){
    // A diagnostic outage has its own scope. Gas has a separate request and timestamp.
    if(compactOverview()){
      $('error').dataset.owner='';
      const storage=error.code==='storage_startup_failed'||error.code==='storage_unavailable';
      $('error').textContent=storage?error.message:'Capture diagnostics could not be refreshed.';
      $('error').dataset.noticeKind=storage?'action':'connection';
      $('error').hidden=false;window.AIEdgeNotices?.sync();return;
    }
    window.AIEdgeFlow?.statusUnavailable();
    renderOriginalRetry(null);
    renderConsumption({state:'unavailable',value:null});
    $('consumption-status').textContent='Status unavailable.';
    window.latestReading={state:'unavailable',value:null};
    window.renderPhysicalReading?.(window.latestReading);
    $('meter-value').textContent='—';$('reading-status').textContent='Status unavailable.';
    const storageFailed=error.code==='storage_startup_failed',storageUnavailable=error.code==='storage_unavailable';
    $('camera-status').textContent=storageFailed?'Capture stopped':storageUnavailable?'Storage unavailable':error.code==='http_busy'?'App busy':error.code==='app_unavailable'?'App unavailable':'Connection lost';$('mqtt-state').textContent=storageFailed?'Stopped':'Unknown';
    $('storage-state').textContent=storageFailed||storageUnavailable?'Unavailable':'Unknown';$('storage-free').textContent='—';
    $('schedule').textContent=storageFailed?'Stopped':'Unavailable';
    for(const id of ['count','unique','failures','missed','received'])$(id).textContent='—';
    $('checked-at').textContent='Last check '+new Date().toLocaleTimeString();
    // History has its own result/error; a status outage must not discard it.
    if(!imageHash){$('empty-image').querySelector('strong').textContent='Image unavailable';$('empty-image').querySelector('p').textContent='Saved images could not be checked.';$('capture-time').textContent='Capture status unavailable';}
    $('dial-results').hidden=true;$('error').dataset.owner='';$('error').hidden=false;
    $('error').dataset.noticeKind=window.AIEdgeNotices?(window.AIEdgeNotices.connection(error)&&!storageFailed&&!storageUnavailable?'connection':'action'):'connection';
    $('error').textContent=error.name==='TimeoutError'?'The app did not respond. Retrying automatically.':error instanceof TypeError?'Connection to the app was lost. Retrying automatically.':error.message;
    window.AIEdgeNotices?.sync();
  } finally {busy=false;}
}
function acceptUsage(state){
  if(!state?.mqtt || typeof state.mqtt.state!=='string')throw Error('Invalid overview response.');
  const registerReading=window.AIEdgeIntegration.render(state);
  gasMode=state.mqtt.overview_meter || (state.mqtt.state==='disabled'?'other':null);
  lastGas=gasMode==='gas' && Object.values(state.mqtt.usage||{}).some(p=>p?.event_id||p?.through?.event_id)?state:null;
  const notice=$('usage-connection');
  notice.hidden=true;notice.textContent='';
  window.dispatchEvent(new CustomEvent('aiedge-overview-ready',{detail:{reconnected:overviewUnavailable,registerReading}}));
  overviewUnavailable=false;
}
async function refreshUsage(){
  if(usageBusy)return;
  usageBusy=true;
  try {
    const state=await get('api/overview');
    acceptUsage(state);
    if(Object.hasOwn(state,'capture_error') && overviewCaptureError!==state.capture_error){
      overviewCaptureError=state.capture_error;
      nextHealthCheck=0;
    }
    const healthCanWait=compactOverview()&&!state.capture_error&&window.AIEdgeCharts?.loadingWindow;
    if(!busy && !healthCanWait && activePage==='overview' && !$('capture-operations').open && (!compactOverview() || Date.now()>=nextHealthCheck)){
      nextHealthCheck=Date.now()+60000;
      refreshStatus();
    }
  } catch(error){
    const notice=$('usage-connection');
    overviewUnavailable=true;
    if(error.status===401||error.status===403)lastGas=null;
    if(lastGas)window.AIEdgeIntegration.render(lastGas);
    else if(gasMode!=='other')window.AIEdgeIntegration.render(null);
    const detail=error.status===401||error.status===403?error.message:
      error.code==='storage_startup_failed'||error.code==='storage_unavailable'?error.message:'Retrying automatically.';
    notice.textContent=(lastGas?'Stale · Showing the last received gas readings. ':'Gas readings could not be loaded. ')+detail;
    notice.hidden=false;
  } finally {usageBusy=false;}
}
function refresh(){
  clearTimeout(timer);
  if(pollsOverview()){
    refreshUsage();
    if($('capture-operations').open)refreshStatus();
  } else refreshStatus();
  if(activePage==='captures')refreshHistory();
  if(!document.hidden)timer=setTimeout(refresh,5000);
}
$('capture-operations').addEventListener('toggle',()=>{if(activePage==='overview')refresh();});
$('refresh').onclick=()=>{if(imageFailed){imageHash=null;$('latest-image').removeAttribute('src');}galleryKey=null;window.dispatchEvent(new CustomEvent('aiedge-refresh-images',{detail:activePage}));refresh();};
window.addEventListener('aiedge-reading-format-saved',refresh);
window.addEventListener('aiedge-calibration-saved',refresh);
function resumePolling(){
  clearTimeout(timer);
  if(document.hidden)return;
  // The last session can expire while the device sleeps or the network is down.
  // The renewal cooldown still applies when the connection or visibility flaps.
  ingressDenied=false;
  refresh();
}
document.addEventListener('visibilitychange',resumePolling);
window.addEventListener('online',resumePolling);
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',route,{once:true});
else route();
refresh();
})();

