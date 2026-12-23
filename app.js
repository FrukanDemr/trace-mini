const state = {
  minutes: 60,
  status: '',
  service: '',
  chartService: '',
  search: '',
  traces: [],
  services: [],
  overview: null,
  selectedTrace: null,
  selectedSpan: null,
  refreshBusy: false,
};
let toastTimer;
let searchTimer;
const $ = (selector, root=document) => root.querySelector(selector);
const $$ = (selector, root=document) => [...root.querySelectorAll(selector)];
const escapeHtml = value => String(value ?? '').replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
const niceNumber = (value, digits=2) => value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toLocaleString('en-US',{maximumFractionDigits:digits});
const timeRangeName = minutes => ({15:'Last 15 minutes',60:'Last 60 minutes',180:'Last 3 hours',1440:'Last 24 hours'}[minutes] || `Last ${minutes} minutes`);

function toast(message){
  const node=$('#toast');node.textContent=message;node.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>node.classList.remove('show'),2200);
}
async function getJson(url){
  const response=await fetch(url,{headers:{Accept:'application/json'},cache:'no-store'});
  const data=await response.json().catch(()=>({error:`HTTP ${response.status}`}));
  if(!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}
function setConnection(ok, storedSpans=0){
  const banner=$('#receiverBanner');
  $('#receiverIcon').textContent=ok?'●':'!';
  $('#receiverTitle').textContent=ok?'OpenTelemetry receiver':'Backend unavailable';
  $('#receiverMessage').textContent=ok?`Listening on OTLP/HTTP :4318 and OTLP/gRPC :4317 · ${storedSpans.toLocaleString()} spans stored locally.`:'Cannot reach the local API. Start the server with python3 server.py.';
  $('#sidebarDbState').textContent=ok?'SQLite · connected':'SQLite · offline';
  $('#receiverTopDot').style.background=ok?'#64d5a4':'#ff7276';
  if(banner)banner.classList.toggle('receiver-offline',!ok);
  $('#apiError').hidden=true;
}
function setApiError(message){
  const error=$('#apiError');error.textContent=`Backend/API error: ${message}`;error.hidden=false;
}
function formatTimestamp(ns){
  const date=new Date(Number(ns)/1e6);
  if(Number.isNaN(date.getTime())) return '—';
  return date.toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false})+'.'+String(date.getMilliseconds()).padStart(3,'0');
}
function formatDuration(value){
  if(value==null||!Number.isFinite(Number(value))) return '—';
  return `${niceNumber(value, value<10?2:1)} ms`;
}
function queryString(params){return new URLSearchParams(Object.entries(params).filter(([,value])=>value!==''&&value!=null)).toString()}

async function loadDashboard({quiet=false}={}){
  if(state.refreshBusy)return;
  state.refreshBusy=true;
  try{
    const health=await getJson('/healthz');
    setConnection(true,health.stored_spans||0);
    const overviewParams={minutes:state.minutes};
    if(state.chartService)overviewParams.service=state.chartService;
    const traceParams={minutes:state.minutes,limit:12,search:state.search,status:state.status,service:state.service};
    const [overview,traceResult,serviceResult]=await Promise.all([
      getJson(`/api/overview?${queryString(overviewParams)}`),
      getJson(`/api/traces?${queryString(traceParams)}`),
      getJson(`/api/services?minutes=${state.minutes}`),
    ]);
    state.overview=overview;state.traces=traceResult.traces||[];state.services=serviceResult.services||[];window.currentEdges=serviceResult.edges||[];
    renderOverview();renderTraceList();renderServiceMap();
    if(!state.selectedTrace && state.traces.length){
      await selectTrace(state.traces[0].trace_id,{quiet:true});
    }else if(state.selectedTrace && !state.traces.some(item=>item.trace_id===state.selectedTrace.trace_id) && (state.search||state.service||state.status)){
      clearWaterfall();
    }else if(!state.traces.length){
      clearWaterfall();
    }
  }catch(error){
    setConnection(false);
    setApiError(error.message);
    if(!quiet)toast(`Refresh failed: ${error.message}`);
  }finally{state.refreshBusy=false;}
}
function renderOverview(){
  const data=state.overview;if(!data)return;
  $('#metricRps').innerHTML=`${niceNumber(data.requests_per_sec,3)}<span class="metric-unit"> traces/s</span>`;
  $('#metricTraceCount').textContent=`${Number(data.trace_count||0).toLocaleString()} traces`;
  $('#metricP95').innerHTML=`${niceNumber(data.p95_ms,1)}<span class="metric-unit"> ms</span>`;
  $('#metricP50').textContent=`p50 ${niceNumber(data.p50_ms,1)} ms`;
  $('#metricError').innerHTML=`${niceNumber(data.error_rate,2)}<span class="metric-unit">%</span>`;
  $('#metricErrors').textContent=`${Number(data.error_count||0).toLocaleString()} errors`;
  $('#metricServices').innerHTML=`${Number(data.active_services||0)}<span class="metric-unit"> services</span>`;
  const degraded=state.services.filter(service=>service.status==='degraded').length;
  $('#serviceHealth').textContent=degraded?`${degraded} degraded`:(data.active_services?'● all healthy':'Awaiting spans');
  $('#serviceHealth').className=`trend ${degraded?'negative':data.active_services?'neutral':'neutral'}`;
  $('#serviceDegraded').textContent=`${Number(data.slow_count||0).toLocaleString()} slow traces · ${Number(data.error_count||0).toLocaleString()} errors`;
  $('#tabAllCount').textContent=Number(data.trace_count||0).toLocaleString();
  $('#tabErrorCount').textContent=Number(data.error_count||0).toLocaleString();
  $('#tabSlowCount').textContent=Number(data.slow_count||0).toLocaleString();
  $('#navTraceCount').textContent=Number(data.trace_count||0)>99?'99+':String(data.trace_count||0);
  $('#navAlertDot').hidden=!data.error_count;
  const timeLabel=state.minutes<60?`${state.minutes} minutes`:state.minutes===60?'hour':state.minutes===1440?'24 hours':`${state.minutes/60} hours`;
  const isFiltered=Boolean(state.status||state.service||state.search);
  $('#traceFooter').textContent=isFiltered?`Showing ${state.traces.length} matching traces · newest first`:`Showing latest ${state.traces.length} of ${Number(data.trace_count||0).toLocaleString()} traces in the selected ${timeLabel}`;
  $('#rangeLabel').textContent=timeRangeName(state.minutes);
  drawLatencyChart(data.series||[]);
}
function drawSparkline(target,values,color){
  const node=$(target);if(!node)return;
  const valid=values.filter(value=>value!=null&&Number.isFinite(value));
  if(valid.length<2){node.innerHTML='';return;}
  const min=Math.min(...valid),max=Math.max(...valid),spread=max-min||1;
  const points=values.map((value,index)=>{
    const x=index/(values.length-1)*90+1;
    const y=value==null?20:24-((value-min)/spread)*18;
    return `${index?'L':'M'}${x.toFixed(1)} ${y.toFixed(1)}`;
  }).join(' ');
  node.innerHTML=`<path d="${points}" stroke="${color}"/>`;
}
function drawLatencyChart(series){
  const fields=[['p50_ms','#55d6bf'],['p95_ms','#947dff'],['p99_ms','#de74c4']];
  const all=series.flatMap(bucket=>fields.map(([key])=>bucket[key]).filter(value=>value!=null));
  const maxValue=all.length?Math.max(1,...all):0;
  const scale=maxValue?Math.ceil(maxValue/100)*100:100;
  const yOf=value=>150-(Number(value||0)/scale)*130;
  const pathFor=key=>{
    let open=false;let path='';
    series.forEach((bucket,index)=>{
      const value=bucket[key];if(value==null){open=false;return;}
      const x=series.length<2?260:index/(series.length-1)*520;
      path+=`${open?' L':' M'}${x.toFixed(1)} ${yOf(value).toFixed(1)}`;open=true;
    });
    return path.trim();
  };
  const p50=pathFor('p50_ms'),p95=pathFor('p95_ms'),p99=pathFor('p99_ms');
  $('#p50Line').setAttribute('d',p50);$('#p95Line').setAttribute('d',p95);$('#p99Line').setAttribute('d',p99);
  const lastValid=[...series].reverse().find(item=>item.p99_ms!=null);
  const completeSeries=series.length>1&&series.every(item=>item.p99_ms!=null);
  $('#latencyArea').setAttribute('d',completeSeries?`${p99} L520 155 L0 155 Z`:'' );
  const points=[];
  series.forEach((bucket,index)=>{
    const x=series.length<2?260:index/(series.length-1)*520;
    fields.forEach(([key,color])=>{
      if(bucket[key]==null)return;
      points.push(`<circle cx="${x.toFixed(1)}" cy="${yOf(bucket[key]).toFixed(1)}" r="3" fill="${color}" stroke="#11151c" stroke-width="1.5"><title>${key.replace('_ms','')} ${formatDuration(bucket[key])}</title></circle>`);
    });
  });
  $('#latencyPoints').innerHTML=points.join('');
  const labels=[scale,scale*.75,scale*.5,scale*.25,0].map(value=>niceNumber(value,0));
  $('#chartYLabels').innerHTML=labels.map(value=>`<span>${value}</span>`).join('');
  const xIndices=[0,Math.floor((series.length-1)*.25),Math.floor((series.length-1)*.5),Math.floor((series.length-1)*.75),series.length-1];
  const xLabels=[...new Set(xIndices)].map(index=>{
    const bucket=series[index];return bucket?new Date(bucket.timestamp/1e6).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit',hour12:false}):'';
  });
  $('#chartXLabels').innerHTML=xLabels.map(label=>`<span>${label}</span>`).join('');
  const current=state.overview||{};
  $('#summaryP50').textContent=formatDuration(current.p50_ms);$('#summaryP95').textContent=formatDuration(current.p95_ms);$('#summaryP99').textContent=formatDuration(current.p99_ms);
  if(lastValid){$('#chartTooltip').hidden=false;$('#chartTooltip').innerHTML=`<b>${new Date(lastValid.timestamp/1e6).toLocaleTimeString('en-GB',{hour:'2-digit',minute:'2-digit',hour12:false})}</b><span>p99 <strong>${formatDuration(lastValid.p99_ms)}</strong></span>`;}
  else{$('#chartTooltip').hidden=true;}
  drawSparkline('#sparkRps',series.map(item=>item.count), '#55d8c4');
  drawSparkline('#sparkLatency',series.map(item=>item.p95_ms), '#9b8cff');
  drawSparkline('#sparkErrors',series.map(item=>item.error_rate), '#ff777d');
}
function renderTraceList(){
  const traces=state.traces;
  $('#traceCount').textContent=traces.length;
  $('#emptyState').hidden=traces.length!==0;
  if(!traces.length){
    $('#emptyState').innerHTML=state.search||state.status||state.service?'No traces match the selected filters.':'No traces in this time range. Configure an OTLP exporter to send spans to this instance.';
  }
  const slowThreshold=state.overview?.slow_threshold_ms||500;
  $('#traceRows').innerHTML=traces.map(trace=>{
    const status=trace.status||'ok';
    return `<tr data-id="${escapeHtml(trace.trace_id)}" class="${state.selectedTrace?.trace_id===trace.trace_id?'selected':''}">
      <td class="mono">${escapeHtml(trace.trace_id.slice(0,16))}…</td><td class="trace-root">${escapeHtml(trace.root_span_name)}</td>
      <td><span class="service-cell"><i class="service-mark ${status==='error'?'bad':status==='slow'?'warn':''}"></i>${escapeHtml(trace.root_service)}</span></td>
      <td><span class="status-pill ${status==='error'?'error':status==='slow'?'warn':'ok'}">● ${status.toUpperCase()}</span></td>
      <td class="latency-cell ${trace.duration_ms>=slowThreshold?'slow':'fast'}">${formatDuration(trace.duration_ms)}</td>
      <td class="span-count">${Number(trace.span_count)}</td><td class="mono">${formatTimestamp(trace.started_ns)}</td><td class="row-menu">···</td></tr>`;
  }).join('');
  $$('#traceRows tr').forEach(row=>row.addEventListener('click',()=>selectTrace(row.dataset.id)));
}
function renderServiceMap(){
  const map=$('#serviceMap');const nodes=$('#serviceNodes');const edgeLayer=$('#mapEdges');
  const services=state.services.slice(0,6);const names=new Set(services.map(service=>service.name));
  const positions=new Map();
  services.forEach((service,index)=>{
    const col=index%3,row=Math.floor(index/3);const x=[1,34,67][col];const y=row===0?26:76;
    positions.set(service.name,{x,y,cx:x*7+62,cy:y*2.5});
  });
  const edges=(window.currentEdges||[]).filter(edge=>names.has(edge.source)&&names.has(edge.target));
  edgeLayer.innerHTML=edges.map(edge=>{
    const from=positions.get(edge.source),to=positions.get(edge.target);if(!from||!to)return'';
    const lift=from.cy===to.cy?-24:0;const d=`M ${from.cx} ${from.cy} C ${from.cx+55} ${from.cy+lift}, ${to.cx-55} ${to.cy+lift}, ${to.cx} ${to.cy}`;
    const bad=services.find(item=>item.name===edge.source)?.status==='degraded'||services.find(item=>item.name===edge.target)?.status==='degraded';
    return `<path class="map-edge ${bad?'degraded':''}" d="${d}" marker-end="url(#${bad?'mapArrowWarn':'mapArrow'})"><title>${escapeHtml(edge.source)} → ${escapeHtml(edge.target)} · ${edge.calls} calls</title></path>`;
  }).join('');
  nodes.innerHTML=services.map((service,index)=>{
    const pos=positions.get(service.name);return `<button class="service-node ${service.status==='degraded'?'degraded':''} ${state.service===service.name?'selected':''}" data-service="${escapeHtml(service.name)}" style="--x:${pos.x}%;--y:${pos.y}%"><span class="node-status"></span><span class="node-copy"><strong>${escapeHtml(service.name)}</strong><small>${Number(service.span_count).toLocaleString()} spans <b>·</b> p95 ${formatDuration(service.p95_ms)}</small></span>${service.error_count?`<span class="node-alert">!</span>`:''}</button>`;
  }).join('');
  nodes.querySelectorAll('.service-node').forEach(node=>node.addEventListener('click',()=>setService(state.service===node.dataset.service?'':node.dataset.service)));
  $('#serviceMapEmpty').hidden=services.length>0;
  $('#mapStatus').textContent=services.length?`${services.length} services observed`:'Waiting for telemetry';
  const calls=edges.reduce((sum,edge)=>sum+Number(edge.calls||0),0);
  $('#serviceMapCount').textContent=`${services.length} services · ${calls} cross-service calls`;
  const bars=state.services.slice(0,8);
  $('#healthBars').innerHTML=bars.map(service=>`<i class="${service.status==='degraded'?'warn':''}" title="${escapeHtml(service.name)}"></i>`).join('');
  if(!services.length)$('#healthBars').innerHTML='';
  window.currentEdges=window.currentEdges||[];
}
function setService(service){
  state.service=service;renderServiceMap();loadDashboard({quiet:true});
}
function setStatus(status){
  state.status=status;
  $$('.filter-tab').forEach(tab=>tab.classList.toggle('active',tab.dataset.filter===(status||'all')));
  loadDashboard({quiet:true});
}
function renderTraceMenu(button,options,onSelect){
  $$('.option-menu').forEach(menu=>menu.remove());
  const rect=button.getBoundingClientRect();const menu=document.createElement('div');menu.className='option-menu';
  menu.style.top=`${rect.bottom+5}px`;menu.style.left=`${Math.min(rect.left,window.innerWidth-220)}px`;
  menu.innerHTML=options.map(item=>`<button data-value="${escapeHtml(item.value)}" class="${item.active?'chosen':''}">${escapeHtml(item.label)}${item.active?'<span>✓</span>':''}</button>`).join('');document.body.appendChild(menu);
  menu.querySelectorAll('button').forEach(item=>item.addEventListener('click',()=>{onSelect(item.dataset.value);menu.remove()}));
  const close=event=>{if(!menu.contains(event.target)&&event.target!==button){menu.remove();document.removeEventListener('click',close)}};
  setTimeout(()=>document.addEventListener('click',close),0);
}
async function selectTrace(id,{quiet=false}={}){
  try{
    const trace=await getJson(`/api/traces/${encodeURIComponent(id)}`);state.selectedTrace=trace;state.selectedSpan=trace.spans?.[0]||null;
    renderTraceList();renderWaterfall(trace);
  }catch(error){if(!quiet)toast(`Could not load trace: ${error.message}`);}
}
function clearWaterfall(){
  state.selectedTrace=null;state.selectedSpan=null;$('#selectedTraceId').textContent='Select a trace';$('#waterfallSubtitle').textContent='Span timing and attributes will appear here.';
  $('#waterfallStatus').className='status-pill';$('#waterfallStatus').textContent='● WAITING';$('#copyTrace').disabled=true;
  $('#spanList').innerHTML='<div class="span-empty">Select a trace to inspect its spans.</div>';$('#waterfallRuler').innerHTML='<span>0 ms</span><span></span><span></span><span></span><span></span><span></span>';
  $('#spanDetails').hidden=true;renderTraceList();
}
function renderWaterfall(trace){
  $('#selectedTraceId').textContent=trace.trace_id;$('#copyTrace').disabled=false;
  $('#waterfallSubtitle').textContent=`${trace.root_span_name} · ${trace.root_service} · ${formatDuration(trace.duration_ms)} · ${trace.span_count} spans`;
  const badge=$('#waterfallStatus');badge.className=`status-pill ${trace.status==='error'?'error':trace.status==='slow'?'warn':'ok'}`;badge.textContent=`● ${trace.status.toUpperCase()}`;
  const duration=Math.max(Number(trace.duration_ms)||0,0.01);
  $('#waterfallRuler').innerHTML=Array.from({length:6},(_,index)=>`<span>${niceNumber(duration*index/5,0)} ms</span>`).join('');
  $('#spanList').innerHTML=(trace.spans||[]).map((span,index)=>{
    const start=Math.max(0,(Number(span.start_ns)-Number(trace.started_ns))/1e6);
    const left=Math.min(99,Math.max(0,start/duration*100));
    const width=Math.max(.7,Math.min(100-left,Number(span.duration_ms)/duration*100));
    const barClass=span.status_code===2?'error':span.kind===2?'amber':index%3===1?'purple':'';
    return `<div class="span-row ${state.selectedSpan?.span_id===span.span_id?'selected-span':''}" data-span="${span.span_id}"><div class="span-label"><span class="span-indent" style="width:${Math.min(index*5,22)}px"></span><span class="span-toggle">${span.parent_span_id?'›':'⌄'}</span><span class="span-name" title="${escapeHtml(span.name)}">${escapeHtml(span.name)}</span><span class="span-service">${escapeHtml(span.service_name)}</span></div><div class="span-timeline"><i class="span-bar ${barClass}" style="left:${left}%;width:${width}%"></i><span class="span-duration ${left+width>82?'left':'right'}" style="left:${left+width>82?left:Math.min(99,left+width)}%">${formatDuration(span.duration_ms)}</span></div></div>`;
  }).join('')||'<div class="span-empty">This trace has no spans.</div>';
  $$('#spanList .span-row').forEach(row=>row.addEventListener('click',()=>{
    state.selectedSpan=trace.spans.find(span=>span.span_id===row.dataset.span);$$('#spanList .span-row').forEach(item=>item.classList.toggle('selected-span',item===row));showSpanDetails();
  }));
  $('#spanDetails').hidden=true;
}
function showSpanDetails(){
  if(!state.selectedSpan){toast('Select a span first');return;}
  const span=state.selectedSpan;const panel=$('#spanDetails');
  panel.innerHTML=`<div class="span-detail-heading"><strong>${escapeHtml(span.name)}</strong><button id="closeSpanDetails" aria-label="Close details">×</button></div><div class="span-detail-meta">${escapeHtml(span.service_name)} · ${formatDuration(span.duration_ms)} · ${span.status_code===2?'ERROR':'OK'}</div><pre>${escapeHtml(JSON.stringify({span_id:span.span_id,parent_span_id:span.parent_span_id,kind:span.kind,scope_name:span.scope_name,status_message:span.status_message,attributes:span.attributes,events:span.events,links:span.links},null,2))}</pre>`;
  panel.hidden=false;$('#closeSpanDetails').addEventListener('click',()=>panel.hidden=true);
}

$('#traceSearch').addEventListener('input',()=>{clearTimeout(searchTimer);searchTimer=setTimeout(()=>{state.search=$('#traceSearch').value.trim();loadDashboard({quiet:true})},220)});
$$('.filter-tab').forEach(tab=>tab.addEventListener('click',()=>setStatus(tab.dataset.filter==='all'?'':tab.dataset.filter)));
$('#rangeSelect').addEventListener('click',()=>renderTraceMenu($('#rangeSelect'),[15,60,180,1440].map(value=>({value:String(value),label:timeRangeName(value),active:value===state.minutes})),value=>{state.minutes=Number(value);loadDashboard()}));
$('#statusFilter').addEventListener('click',()=>renderTraceMenu($('#statusFilter'),[
  {value:'',label:'Any status',active:!state.status},{value:'error',label:'Errors',active:state.status==='error'},
  {value:'slow',label:`Slow (≥ ${niceNumber(state.overview?.slow_threshold_ms||500,0)} ms)`,active:state.status==='slow'},
  {value:'ok',label:'Healthy',active:state.status==='ok'},
],value=>setStatus(value)));
$('#serviceFilter').addEventListener('click',()=>renderTraceMenu($('#serviceFilter'),[
  {value:'',label:'All services',active:!state.service},...state.services.map(item=>({value:item.name,label:item.name,active:item.name===state.service})),
],value=>setService(value)));
$('#latencyService').addEventListener('click',()=>renderTraceMenu($('#latencyService'),[
  {value:'',label:'All services',active:!state.chartService},...state.services.map(item=>({value:item.name,label:item.name,active:item.name===state.chartService})),
],value=>{state.chartService=value;$('#latencyService').innerHTML=`${escapeHtml(value||'All services')} <span>⌄</span>`;loadDashboard({quiet:true})}));
$('#clearService').addEventListener('click',()=>setService(''));
$('#refreshButton').addEventListener('click',()=>{const glyph=$('.refresh-glyph');glyph.classList.add('spin');loadDashboard().finally(()=>setTimeout(()=>glyph.classList.remove('spin'),350))});
$('#dismissBanner').addEventListener('click',()=>$('#receiverBanner').hidden=true);
$('#exportButton').addEventListener('click',()=>{
  const payload={exported_at:new Date().toISOString(),source:'trace-mini SQLite',minutes:state.minutes,traces:state.traces};
  const url=URL.createObjectURL(new Blob([JSON.stringify(payload,null,2)],{type:'application/json'}));const link=document.createElement('a');link.href=url;link.download='trace-mini-traces.json';link.click();URL.revokeObjectURL(url);toast('Visible traces exported as JSON');
});
$('#copyTrace').addEventListener('click',async()=>{if(!state.selectedTrace)return;try{await navigator.clipboard.writeText(state.selectedTrace.trace_id);toast('Trace ID copied')}catch{toast(state.selectedTrace.trace_id)}});
$('#expandTrace').addEventListener('click',()=>{$('.waterfall-panel').classList.toggle('expanded');toast('Waterfall row spacing toggled')});
$('#showSpanDetails').addEventListener('click',showSpanDetails);
$('#viewAll').addEventListener('click',()=>{state.status='';state.service='';state.chartService='';state.search='';$('#traceSearch').value='';$('#latencyService').innerHTML='All services <span>⌄</span>';setStatus('')});
$$('.nav-item').forEach(item=>item.addEventListener('click',()=>{
  $$('.nav-item').forEach(nav=>nav.classList.remove('active'));item.classList.add('active');
  const targets={Overview:$('.page-heading'),Traces:$('.trace-panel'),Services:$('.service-panel'),Alerts:$('.trace-panel'),Logs:$('#receiverBanner'),Metrics:$('#receiverBanner'),Deployments:$('.sidebar-bottom')};
  if(item.dataset.page==='Alerts')setStatus('error');
  targets[item.dataset.page]?.scrollIntoView({behavior:'smooth',block:'start'});
}));
$('.command').addEventListener('click',()=>$('#traceSearch').focus());
document.addEventListener('keydown',event=>{if(event.key==='/'&&document.activeElement.tagName!=='INPUT'){event.preventDefault();$('#traceSearch').focus()}if((event.metaKey||event.ctrlKey)&&event.key.toLowerCase()==='k'){event.preventDefault();$('#traceSearch').focus()}});
window.addEventListener('resize',()=>$$('.option-menu').forEach(menu=>menu.remove()));
window.currentEdges=[];

// The UI refreshes from the SQLite-backed API; the receiver never invents telemetry.
loadDashboard();
setInterval(()=>loadDashboard({quiet:true}),5000);
