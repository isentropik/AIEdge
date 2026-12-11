(() => {
'use strict';
const $ = id => document.getElementById(id);
const chartRelease = document.documentElement?.dataset?.chartRelease;
const svgNS = 'http://www.w3.org/2000/svg';
const number = new Intl.NumberFormat(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
function svg(tag, attrs = {}, text) {
  const node = document.createElementNS(svgNS,tag);
  for (const [k,v] of Object.entries(attrs)) node.setAttribute(k,v);
  if (text !== undefined) node.textContent = text;
  return node;
}
const centsFormats=Object.fromEntries(['floor','ceil'].map(mode=>[mode,new Intl.NumberFormat('en-US',{
  useGrouping:false,maximumFractionDigits:2,roundingMode:mode
})]));
const cents=(value,mode)=>Math.round(100*Number(centsFormats[mode].format(value)));
const formats=new Map();
function timeFormat(zone,style) {
  const key=zone+'|'+style;
  if(!formats.has(key)){
    const options={timeZone:zone,hour:'numeric',minute:'2-digit'};
    if(style==='seconds'||style==='exact')options.second='2-digit';
    if(style==='range'||style==='exact')options.timeZoneName='short';
    if(style==='offset')options.timeZoneName='longOffset';
    formats.set(key,new Intl.DateTimeFormat(style==='offset'?'en-US':undefined,options));
  }
  return formats.get(key);
}
function clock(t,zone,exact=false) {
  return timeFormat(zone,exact?'exact':'minute').format(t);
}
function plottedThrough(stops,zone) {
  const last=stops.findLast(s=>s.point||s.hour?.use!=null);
  return last?'Through '+clock(last.to,zone):'No supported readings in this window';
}
function zonePart(format,t) {
  return format.formatToParts(t).find(p=>p.type==='timeZoneName').value;
}
function clockSpan(from,to,zone) {
  const format=timeFormat(zone,'range');
  return zonePart(format,from)===zonePart(format,to)?format.formatRange(from,to):format.format(from)+' – '+format.format(to);
}
function offsetAt(t,zone) {
  const match=/([+-])(\d\d):(\d\d)/.exec(zonePart(timeFormat(zone,'offset'),t));
  return match?(match[1]==='-'?-1:1)*(Number(match[2])*60+Number(match[3]))*60000:0;
}
// Align to local wall time even for fractional-hour offsets and clock changes.
function axisTicks(start,end,width,zone) {
  const span=end-start;
  if(span<=0)return [{time:start,label:clock(start,zone)}];
  const labelWidth=span<120000?88:50;
  const slots=Math.max(1,Math.min(7,Math.floor(width/labelWidth)));
  const minStep=span/slots;
  const step=([1,2,5,10,15,30,60,120,300,600,900,1800,3600,7200,10800,14400,21600,43200,86400]
    .map(seconds=>seconds*1000).find(ms=>ms>=minStep)||86400000);
  const labelFormat=timeFormat(zone,step<60000?'seconds':'minute');
  const ticks=[];
  const add=(from,to,offset)=>{
    for(let t=Math.ceil((from+offset)/step)*step-offset;t<=to;t+=step){
      const label=labelFormat.format(t);
      ticks.push({time:t,label:step>=3600000?label.replace(':00',''):label});
    }
  };
  const first=offsetAt(start,zone),last=offsetAt(end,zone);
  if(first===last)add(start,end,first);
  else{
    let lo=start,hi=end;
    while(hi-lo>1){
      const mid=Math.floor((lo+hi)/2);
      if(offsetAt(mid,zone)===first)lo=mid;else hi=mid;
    }
    add(start,lo,first);add(hi,end,last);
    const seen=new Set(),repeated=new Set();
    for(const t of ticks){if(seen.has(t.label))repeated.add(t.label);seen.add(t.label);}
    for(const t of ticks)if(repeated.has(t.label))t.label+=' '+zonePart(timeFormat(zone,'range'),t.time);
  }
  return ticks;
}
// Rolling labels name real interval closes, including a partial final interval.
function intervalTicks(stops,start,end,width,zone){
  const format=timeFormat(zone,'minute');
  const ticks=stops.map(({to})=>({time:to,label:format.format(to)}));
  const labels=new Map();
  for(const t of ticks)labels.set(t.label,(labels.get(t.label)||0)+1);
  const selected=[];
  let right=-Infinity;
  for(const t of ticks){
    if(labels.get(t.label)>1)t.label+=' '+zonePart(timeFormat(zone,'range'),t.time);
    const x=width*(t.time-start)/Math.max(1,end-start);
    const half=t.label.length*3.6;
    if(x-half<right+10)continue;
    selected.push(t);
    right=x+half;
  }
  return selected;
}
function rateTicks(edges,start,end,width,zone){
  if(start===end)return [{time:end,label:clock(end,zone)}];
  const format=timeFormat(zone,'minute'),labels=edges.map(t=>format.format(t).replace(':00',''));
  const ticks=edges.map((time,i)=>({time,label:labels.indexOf(labels[i])===labels.lastIndexOf(labels[i])?
    labels[i]:labels[i]+' '+zonePart(timeFormat(zone,'range'),time)}));
  const stride=Math.max(1,Math.ceil((ticks.length-1)/Math.max(1,Math.floor(width/53))));
  const room=(end-start)*49/width;
  return ticks.filter((tick,i)=>i===0||i===ticks.length-1||(i%stride===0&&tick.time<=end-room));
}
// Bound consumption at a clock boundary from the saved daily totals on either side.
// Each completed hour selects its last actual measurement; the final hour uses the headline.
function dayHours(points, midnight, recent, hourly) {
  const last=points.at(-1), hour=3600000;
  if(midnight==null)return [{point:last,from:null,to:last[0]}];
  const stops=[];
  const suffix=Array(points.length+1).fill(Infinity);
  const eligible=p=>p[2]!=null&&p[3]!=null&&(p[5]!=='Partial coverage'||p[6]===true);
  for(let i=points.length-1;i>=0;i--)
    suffix[i]=eligible(points[i])?Math.min(points[i][3],suffix[i+1]):suffix[i+1];
  let i=0, priorLow=0, left=[0,0];
  for(let from=midnight;from<last[0]||!stops.length;from+=hour){
    const to=Math.min(from+hour,last[0]), first=i;
    // Historical times are truncated to milliseconds. A point stamped at an
    // hour boundary can safely bound it from above, even with sub-ms precision.
    while(i<points.length&&points[i][0]<to){
      if(eligible(points[i]))priorLow=Math.max(priorLow,points[i][2]);
      i++;
    }
    const final=to===last[0];
    const right=final&&eligible(last)?[Math.max(priorLow,last[2]),last[3]]:[priorLow,suffix[i]];
    const point=final?last:i>first?points[i-1]:null;
    let range=null;
    if(point&&(!final||eligible(last))&&left[0]<=left[1]&&right[0]<=right[1]&&left[0]<=right[1]&&Number.isFinite(right[1])){
      // Recorder bounds are published in hundredths. Round their difference
      // outwards for any source that supplies finer precision.

      range=[Math.max(0,cents(right[0],'floor')-cents(left[1],'ceil'))/100,
             (cents(right[1],'ceil')-cents(left[0],'floor'))/100];
      if(recent){
        // The published hour and its four adjacent quarters are separate
        // constraints. Only add quarters that lie entirely inside this slot.
        const inside=part=>part.start>=from&&part.end<=to;
        const covers=part=>part.start<=from&&part.end>=to;
        const contained=recent.slice(1).filter(inside).reduce((sum,q)=>sum+cents(q.low,'floor'),0);
        const lower=Math.max(range[0],contained/100,inside(recent[0])?recent[0].low:0);
        const upper=Math.min(range[1],...recent.filter(covers).map(q=>q.high));
        range=lower<=upper?[lower,upper]:null;
      }
    }
    const measured=hourly?.get(from);
    if(measured&&range&&measured.end===to){
      const lo=Math.max(range[0],measured.range[0]),hi=Math.min(range[1],measured.range[1]);
      range=lo<=hi?[lo,hi]:null;
    }
    stops.push({point,from,to,range});
    if(final)break;
    left=right;
  }
  return stops;
}
// Drawing and inspection share the same hourly measurements. Separate runs
// prevent interpolation across missing hours or incompatible readings.
function hourlyRuns(groups,stops){
  const first=groups[0][0],slots=new Map();
  for(const [slot,s] of stops.entries())if(s.point)slots.set(s.point,slot);
  if(!slots.has(first))slots.set(first,Math.max(0,stops.findIndex(s=>s.to>first[0])));
  const runs=[];
  let last=null,run=null,previousSlot=-1;
  for(const group of groups){
    for(const p of group){
      if(last&&(p[0]<=last[0]||p[2]==null||p[3]==null||last[2]==null||last[3]==null||
         last[2]>p[3]||p[1]==null||last[1]==null||p===group[0]&&p[6]===false))run=null;
      last=p;
      if(!slots.has(p))continue;
      const slot=slots.get(p);
      if(!run||slot>previousSlot+1){run=[];runs.push(run);}
      run.push(p);
      previousSlot=slot;
    }
  }
  return runs;
}

// A shared, slope-limited tangent keeps the line and both edges smooth through
// each actual point. Every cubic stays between its two endpoint values and the
// nominal stays inside the ribbon, even where a bound levels off or changes sign.
function trendPaths(run,x,y,band=true,line=true,smooth=true){
  const point=(px,v)=>px.toFixed(2)+' '+y(v).toFixed(2);
  const xx=run.map(p=>x(p[0]));
  const slope=run.map((p,i)=>{
    let low=Infinity,high=-Infinity;
    for(const j of [i-1,i+1]){
      if(j<0||j>=run.length)continue;
      const width=xx[j]-xx[i];
      if(!width)return 0;
      for(let k=1;k<=3;k++){
        const rate=(run[j][k]-p[k])/width;
        low=Math.min(low,rate);high=Math.max(high,rate);
      }
    }
    return low===Infinity?0:low>0?low:high<0?high:0;
  });
  function segment(i,j,k){
    if(!smooth)return ' L'+point(xx[j],run[j][k]);
    const dx=(xx[j]-xx[i])/3,a=run[i][k],b=run[j][k];
    return ' C'+point(xx[i]+dx,a+dx*slope[i])+' '+point(xx[j]-dx,b-dx*slope[j])+' '+point(xx[j],b);
  }
  const lines=[],bands=[];
  const first=run[0],end=run.length-1;
  if(band&&first[2]!=null&&first[3]!=null){
    let area='M'+point(xx[0],first[3]);
    for(let i=1;i<=end;i++)area+=segment(i-1,i,3);
    area+=' L'+point(xx[end],run[end][2]);
    for(let i=end;i>0;i--)area+=segment(i,i-1,2);
    bands.push(svg('path',{class:'plot-band',d:area+' Z'}));
  }
  if(line&&first[1]!=null){
    let path='M'+point(xx[0],first[1]);
    for(let i=1;i<=end;i++)path+=segment(i-1,i,1);
    lines.push(svg('path',{class:'plot-estimate',d:path}));
  }
  return {lines,bands};
}

// A displayed knot is always an actual meter event. Keep the first and last
// event of each basis and the final observation of each elapsed clock hour.
function meterRuns(points,midnight,verified,extra){
  const runs=[];
  let prev,run,bucket,firstInRun;
  for(const p of points){
    const hour=Math.floor((p[0]-midnight)/3600000);
    const reset=!prev || typeof prev[3]!==typeof p[3] || hour>bucket+1 ||
      p[0]<=prev[0] || p[2]<=prev[2] || p[1]<prev[1];
    if(reset){run=[];runs.push(run);firstInRun=true;}
    if(!reset && hour===bucket && !firstInRun&&!extra?.has(prev[2]))run.pop();
    run.push([p[0],p[1],p[1],p[1],p[2],p[3]]);
    firstInRun=reset;
    prev=p;bucket=hour;
  }
  if(verified)return runs;
  return runs.flatMap(run=>{
    const out=[];
    for(const p of run){
      if(!out.length||out.at(-1).at(-1)[5]!==p[5])out.push([]);
      out.at(-1).push(p);
    }
    return out;
  });
}
// The publisher pairs this archive with the exact nominal state. On days without
// a midnight bracket the range recorder has no coverage map. The fine-dial
// archive still records its own anchor and the endpoints of each interruption.
function dialCoverage(archive,event,stamp,estimate){
  const points=archive?.points, gaps=archive?.dial_gaps, from=archive?.dial_from;
  if(!points?.length||!Array.isArray(gaps)||!from)return null;
  const first=points[0],tail=points.at(-1);
  if(first[2]!==from[0]||first[0]!==from[1]||tail[2]!==event||tail[0]!==stamp||tail[1]!==estimate)return null;
  if(!Number.isSafeInteger(archive.midnight)||archive.midnight>first[0])return null;
  let lastEnd=archive.midnight;
  for(const gap of gaps){
    if(!Array.isArray(gap)||gap.length!==2||!gap.every(Number.isSafeInteger)||
       gap[0]<lastEnd||gap[1]<=gap[0]||gap[1]>stamp)return null;
    lastEnd=gap[1];
  }
  const internal=gaps.filter(gap=>gap[1]>from[1]);
  let next=0,prior=null;
  for(const point of points){
    const [time,value,id,group]=point;
    if(!Number.isSafeInteger(time)||!Number.isFinite(value)||value<0||
       !Number.isSafeInteger(id)||id<=0||!Number.isSafeInteger(group)||group<0)return null;
    if(prior){
      if(time<=prior[0]||value<prior[1]||id<=prior[2])return null;
      const begin=next;
      while(next<internal.length&&internal[next][1]<=time)next++;
      // If the archive cannot locate every break between two saved knots,
      // keep the original disconnected groups.
      if(next-begin!==group-prior[3]||(next>begin&&internal[begin][0]<prior[0]))return null;
    }
    prior=point;
  }
  return next===internal.length?{first:from,through:[event,stamp],gaps:internal,fromFineDial:true}:null;
}
// Evidence is optional and arrives after the nominal chart has painted.
let trackedReply=null,trackedRequest=null,trackedBusy=false;
function requestTracked(headline){
  const archive=headline?.movement, source=headline?.source;
  if(!source||!archive?.dial_from||!archive.points?.length)return;
  const key=JSON.stringify([archive.format,archive.midnight,archive.dial_from,source.event_id,source.captured_at,source.source_sha256]);
  if(trackedBusy||trackedRequest===key)return;
  trackedRequest=key;trackedBusy=true;
  fetch('api/tracked-bounds'+(calendar?'?end='+calendar.end:''),{cache:'no-store',signal:AbortSignal.timeout(30000)})
    .then(r=>r.ok?r.json():null).then(data=>{
      if(trackedRequest!==key||data?.format!==archive.format||data.midnight!==archive.midnight||
         data.event!==source.event_id||data.measured_at!==source.captured_at||data.digest!==source.source_sha256||
         JSON.stringify(data.anchor)!==JSON.stringify(archive.dial_from)||!Array.isArray(data.edges)||!Array.isArray(data.joins))return;
      trackedReply=data;showDay();
    }).catch(()=>{trackedRequest=null;}).finally(()=>{
      trackedBusy=false;
      if(latest?.source&&latest.source.event_id!==source.event_id)requestTracked(latest);
    });
}
function trackedRanges(movement,coverage){
  const totals=new Map(),uses=new Map(),edges=coverage?.edges;
  if(!edges||!movement?.length)return {totals,uses};
  const opening=movement[0][2]===coverage.first[0];
  let sum=[0,0];
  totals.set(movement[0][2],[0,0]);
  const valid=r=>Array.isArray(r)&&r.length===2&&r.every(Number.isSafeInteger)&&0<=r[0]&&r[0]<=r[1];
  for(let i=1;i<movement.length;i++){
    const [at,,id]=movement[i],a=movement[i-1];
    const edge=edges.find(e=>e.end?.[0]===id&&e.end[1]===at&&e.start?.[0]===a[2]&&e.start[1]===a[0]);
    if(!valid(edge?.use)){sum=null;continue;}
    uses.set(id,edge.use.map(v=>v/100));
    if(opening&&valid(edge.total))sum=edge.total;
    else if(sum)sum=sum.map((v,j)=>v+edge.use[j]);
    if(sum)totals.set(id,sum.map(v=>v/100));
  }
  return {totals,uses};
}
function intervalRate(s){
  const tracked=s.tracked,q=s.hour;
  const from=tracked?.from??q?.start??s.from,to=tracked?s.point[0]:s.to;
  const bounds=tracked?tracked.range:s.range;
  const volume=q?.use??tracked?.amount??(bounds?(bounds[0]+bounds[1])/2:null);
  if(from==null||to<=from||volume==null)return null;
  const factor=3600000/(to-from);
  return {value:volume*factor,bounds:bounds?.map(v=>v*factor),volume};
}
function formatBounds(bounds){
  return bounds?bounds.map((v,i)=>number.format(cents(v,i?'ceil':'floor')/100)).join('–'):'';
}
function chart(){
  const host=$('day-curve'),tip=$('day-tip');
  const title=$('day-tip-title'),amount=$('day-tip-amount'),rateValue=$('day-tip-rate');
  const totalRange=$('day-tip-total-range'),rateBounds=$('day-tip-rate-range');
  const graphic=svg('svg',{'aria-hidden':'true'});
  host.append(graphic);
  let model,chosen,atX,atY,usageY,cursor,dot,active=-1,inspecting=false,drawnWidth=0,plotBottom=0;
  let zoomToRates=false;
  const rangeButton=$('gas-range-scale');
  rangeButton?.addEventListener?.('click',()=>{zoomToRates=!zoomToRates;draw();});
  function hide(){
    inspecting=false;tip.hidden=true;
    if(cursor)cursor.setAttribute('visibility','hidden');
    if(dot)dot.setAttribute('visibility','hidden');
  }
  function pick(index,show=true){
    if(!model?.points.length)return;
    const i=Math.max(0,Math.min(index,model.stops.length-1)),stop=model.stops[i],p=stop.point;
    if(i===active&&show===inspecting)return;
    active=i;inspecting=show;chosen=stop.from??stop.to;
    const from=stop.tracked?.from??stop.hour?.start??stop.unknownHour??stop.from;
    const to=stop.tracked?p[0]:stop.to;
    const time=from==null?clock(to,model.zone,true):clockSpan(from,to,model.zone);
    const status=stop.hour?.provisional?'Provisional':stop.hour?.partial||stop.tracked?.partial?'Partial':
      stop.hour?.estimated||p?.minimumTravel?'Estimated':p?.[5];
    title.textContent=[time,status].filter(Boolean).join(' · ');
    const total=p?.[1]??(stop.reset?0:null);
    const bounds=model.bounds.totals.get(p?.[4])??(p?.[2]!=null&&p[3]!=null?p.slice(2,4):null);
    const totalSpan=formatBounds(bounds),rateSpan=formatBounds(stop.rate?.bounds);
    amount.textContent=total==null?'—':number.format(total)+' ft³';
    rateValue.textContent=stop.rate?number.format(stop.rate.value)+' ft³/h':'—';
    totalRange.textContent=totalSpan?'('+totalSpan+')':'';
    rateBounds.textContent=rateSpan?'('+rateSpan+')':'';
    host.setAttribute('aria-valuenow',i);
    host.setAttribute('aria-valuetext',[time,total==null?'Total unavailable':'Total '+amount.textContent,
      totalSpan&&'Range '+totalSpan+' ft³',stop.rate?'Rate '+rateValue.textContent:'Interval unavailable',
      rateSpan&&'Range '+rateSpan+' ft³/h',status].filter(Boolean).join(' · '));
    tip.hidden=!show;
    const px=atX(stop.tracked?p[0]:stop.to),level=p?.[1]??p?.[2];
    const py=stop.hour?usageY(stop.rate.value):level==null?plotBottom/2:atY(level);
    tip.dataset.hour=String(!!stop.hour);
    if(show){
      const width=tip.offsetWidth||0,left=px<drawnWidth/2?px+9:px-9-width;
      tip.style.left=Math.max(0,Math.min(left,drawnWidth-width))+'px';
      const height=tip.offsetHeight||0;
      const preferred=py>height+10?py-height-8:py+8;
      tip.style.top=Math.max(0,Math.min(preferred,plotBottom-height))+'px';
    }
    cursor.setAttribute('visibility',show?'visible':'hidden');
    cursor.setAttribute('transform','translate('+px+' 0)');
    dot.setAttribute('class',stop.hour?'plot-selected-use':'plot-estimate-dot');
    dot.setAttribute('visibility',show&&(stop.hour||p?.[1]!=null)?'visible':'hidden');
    // A daily sample can precede its hour close. Keep that reading at its measured time.
    dot.setAttribute('cx',p?atX(p[0])-px:0);
    dot.setAttribute('cy',py);
  }
  function draw() {
    if (!model?.points.length || !host.clientWidth) return;
    const {groups,points,start,zone} = model;
    const w=host.clientWidth,h=w<440?226:320;
    const left=36,right=w-36,top=12,bottom=h-27;
    const gridIntervals=4;
    function scale(peak,fixedGrid=false){
      const raw=(peak||1)/(fixedGrid?gridIntervals:3),unit=10**Math.floor(Math.log10(raw));
      const steps=fixedGrid?[1,1.5,2,2.5,3,5,10]:[1,2,2.5,5,10];
      const step=(steps.find(v=>v*unit>=raw)||10)*unit;
      const max=fixedGrid?gridIntervals*step:Math.max(step,Math.ceil(peak/step)*step);
      return {max,y:v=>bottom-(bottom-top)*v/max};
    }
    const totalLabel=$('total-key-label');
    $('chart-legend').hidden=false;
    const total=scale(Math.max(0,...points.map(p=>Math.max(p[3]??0,p[1]??0)),...(model.summary?.extent||[]),...(model.movement||[]).map(p=>p[1]),
      ...Array.from(model.bounds.totals.values(),r=>r[1])));
    const intervals=model.stops.filter(s=>s.rate);
    const useKey=$('use-series-key'),tracked=intervals.some(s=>s.tracked);
    useKey.dataset.tracked=String(tracked&&!intervals.some(s=>s.tracked?.range||s.range));
    useKey.title='Average gas rate and supported range, right axis';
    $('interval-key').textContent='Rate (ft³/h)';
    useKey.hidden=!intervals.length;
    if(totalLabel)totalLabel.textContent=(model.trackedWindow||model.coverage?.edges?'Tracked total':model.movement?'Hourly total trend':'Total')+(intervals.length?' · left':'');
    if(model.summary){
      if(totalLabel){
        totalLabel.textContent='Cumulative'+(intervals.length?' · left':'');
        totalLabel.parentElement.title='Cumulative gas use in ft³. The solid line shows the meter estimate. Shading spans its lower and upper bounds.';
      }
      useKey.title='Meter change divided by elapsed time, in cubic feet per hour';
    }
    const peakRate=Math.max(0,...intervals.map(s=>s.rate.value));
    const upperRate=Math.max(peakRate,...intervals.map(s=>s.rate.bounds?.[1]??0));
    const profile=model.summary?.profile;
    const rateScale=scale(peakRate,profile);
    const canZoom=profile&&peakRate>0&&upperRate>rateScale.max;
    const zoomed=!!canZoom&&zoomToRates;
    const usage=zoomed?rateScale:scale(upperRate,profile);
    if(rangeButton){
      rangeButton.hidden=!canZoom;
      rangeButton.setAttribute('aria-pressed',String(zoomed));
      rangeButton.textContent=zoomed?'Show full rate range':'Zoom to rates';
    }
    const end=model.stops.at(-1).to, span=Math.max(1,end-start);
    const x=t=>end===start?(left+right)/2:left+(right-left)*(t-start)/span,y=total.y;
    atX=x; atY=y; usageY=usage.y; drawnWidth=w; plotBottom=bottom;
    graphic.setAttribute('viewBox','0 0 '+w+' '+h);
    graphic.style.height=h+'px';
    const nodes=[];
    const tickLabel=v=>Number(v.toPrecision(6)).toLocaleString(undefined,{maximumSignificantDigits:4,notation:v>=1000?'compact':'standard'});
    for(let i=0;i<=gridIntervals;i++){
      const fraction=i/gridIntervals,pos=bottom-(bottom-top)*fraction;
      nodes.push(svg('line',{x1:left,x2:right,y1:pos,y2:pos,class:'plot-grid'}),
        svg('text',{x:left-7,y:pos+4,'text-anchor':'end',class:'total-tick'},tickLabel(total.max*fraction)));
      if(intervals.length)nodes.push(svg('text',{x:right+7,y:pos+4,class:'use-tick'},tickLabel(usage.max*fraction)));
    }
    const runs=model.rolling?groups:hourlyRuns(groups,model.rangeStops);
    const lines=[];
    if(model.summary){
      const defs=svg('defs');
      for(const [i,series] of model.summary.series.entries()){
        const clip=svg('clipPath',{id:'daily-span-'+i,clipPathUnits:'userSpaceOnUse'});
        const from=Math.max(start,series.run[0][0]);
        const until=Math.min(end,series.run.at(-1)[0]);
        if(until>from)clip.append(svg('rect',{x:x(from),y:0,width:x(until)-x(from),height:h}));
        defs.append(clip);
        const clipped=svg('g',{'clip-path':'url(#daily-span-'+i+')','data-day-series':i,
          'data-start':from,'data-end':until});
        const run=series.run;
        clipped.append(...trendPaths(run,x,y,false,true,false).lines);
        let band=[];
        function shade(){
          if(band.length>1){
            const area=trendPaths(band,x,y,true,false,false).bands[0];
            clipped.insertBefore(area,clipped.firstChild);
            for(const k of [2,3]){
              const side=trendPaths(band.map(p=>[p[0],p[k],p[k],p[k]]),x,y,false,true,false).lines[0];
              side.setAttribute('class','plot-bound-edge');clipped.append(side);
            }
          }
          band=[];
        }
        for(const p of run){
          if(p[2]==null||p[3]==null)shade();
          if(p[2]!=null&&p[3]!=null)band.push(p);
        }
        shade();nodes.push(clipped);
        if(series.betweenTicks)continue;
        for(const p of run)if(start<=p[0]&&p[0]<=end){
          if(model.summary.profile&&model.summary.resets.includes(p[0]))continue;
          if(p[2]!=null&&p[3]>p[2]&&run.length===1)nodes.push(svg('line',{class:'plot-bound-edge',x1:x(p[0]),x2:x(p[0]),y1:y(p[2]),y2:y(p[3])}));
          lines.push(svg('circle',{cx:x(p[0]),cy:y(p[1]),r:2,class:'plot-estimate-dot','data-event':p[4],
            'data-time':p[0],'data-total':p[1],...(p[2]==null||p[3]==null?{}:{'data-low':p[2],'data-high':p[3]})}));
        }
      }
      nodes.push(defs);
      for(const t of model.summary.resets){
        const px=x(t);
        nodes.push(svg('line',{x1:px,x2:px,y1:top,y2:bottom,class:'plot-midnight'}));
        const opening=model.summary.profile&&model.stops.find(s=>s.to===t)?.point;
        lines.push(svg('circle',{cx:px,cy:y(0),r:3.5,class:'plot-reset','data-midnight':t,
          ...(opening?{'data-time':t,'data-total':opening[1],'data-low':opening[2],'data-high':opening[3]}:{})}));
      }
    }
    let coverageClip=null;
    if(model.coverage){
      // Clip the hourly guide at the exact stored capture times. A gap does
      // not change the shape on either side, or manufacture an extra knot.
      coverageClip=svg('clipPath',{id:'meter-capture-coverage',clipPathUnits:'userSpaceOnUse'});
      let from=Math.max(start,model.coverage.first[1]);
      const until=Math.min(end,model.coverage.through[1]);
      function span(to){
        if(to>from)coverageClip.append(svg('rect',{x:x(from),y:0,width:x(to)-x(from),height:h}));
      }
      for(const [a,b] of model.coverage.gaps){
        if(b<=from||a>=until)continue;
        span(Math.min(a,until));from=Math.max(from,b);
      }
      span(until);
      const defs=svg('defs');defs.append(coverageClip);nodes.push(defs);
    }
    function drawRun(run,band,line){
      const trend=trendPaths(run,x,y,band,line);
      if(coverageClip)for(const path of [...trend.lines,...trend.bands])path.setAttribute('clip-path','url(#meter-capture-coverage)');
      nodes.push(...trend.bands);lines.push(...trend.lines);
      if(line)for(const p of run)if(p[4]!=null&&p[1]!=null)lines.push(svg('circle',{
        cx:x(p[0]),cy:y(p[1]),r:p[0]===end?2.7:1.8,class:'plot-estimate-dot','data-event':p[4]
      }));
    }
    for(const run of runs)drawRun(run,true,!model.movement);
    if(model.movement){
      for(const run of meterRuns(model.movement,model.midnight??start,!!model.coverage,model.coverage?.extra)){
        let band=[];
        for(const p of run){
          const range=model.bounds.totals.get(p[4]);
          if(!range||!model.bounds.uses.has(p[4])){
            if(band.length>1)drawRun(band,true,false);
            band=[];
          }
          if(range){[p[2],p[3]]=range;band.push(p);}
        }
        if(band.length>1)drawRun(band,true,false);
        drawRun(run,false,true);
      }
    }
    {
      const gapKey=$('day-gap-key');
      gapKey.hidden=!model.gaps.length;
      gapKey.title=model.summary||model.coverage?'Interruption in saved captures or meter tracking':'Break between published estimates';
      if(gapKey.lastChild?.nodeType===3)gapKey.lastChild.textContent=model.summary||model.coverage?'Reading gap':'History break';
      for(const [from,to] of model.gaps){
        nodes.push(svg('line',{class:'plot-history-gap',x1:x(from),x2:x(to),y1:bottom+2,y2:bottom+2,
          stroke:'var(--series)','stroke-width':3,'stroke-linecap':model.coverage?'butt':'round','data-from':from,'data-to':to}));
      }
    }
    nodes.push(...lines);
    const rateDots=[];
    for(const stop of model.stops){
      if(!stop.rate)continue;
      const measured=stop.tracked,range=stop.rate.bounds;
      const px=x(measured?stop.point[0]:stop.to),attrs=measured?{'data-through-event':stop.point[4]}:stop.hour?{'data-hour-end':stop.to,'data-start':stop.hour.start,'data-use':stop.hour.use,'data-rate':stop.rate.value}:{};
      if(range && (range[0]<range[1] || stop.hour?.optical && range[0]===range[1])){
        const [lo,hi]=range;
        // Keep narrow whiskers visible beside the dot, within its own interval.
        const spacing=px-x(measured?.from??stop.hour?.start??stop.from);
        const cap=Math.min(5.5,Math.max(1,(spacing-1)/2));
        const clipped=hi>usage.max,highY=usage.y(Math.min(hi,usage.max));
        const endCap=clipped?'M'+(px-cap)+' '+(highY+cap)+'l'+cap+' '+(-cap)+'l'+cap+' '+cap:
          'M'+(px-cap)+' '+highY+'h'+(cap*2);
        const whisker=svg('path',{class:'plot-whisker',...attrs,'data-lower':lo,'data-upper':hi,'data-clipped':clipped,
          d:endCap+' M'+px+' '+highY+'V'+usage.y(Math.min(lo,usage.max))+' M'+(px-cap)+' '+usage.y(Math.min(lo,usage.max))+'h'+(cap*2)});
        nodes.push(whisker);
      }
      const py=usage.y(stop.rate.value);
      rateDots.push(svg('circle',{class:'plot-usage-dot',...attrs,...(stop.hour?.estimated?{'data-estimated':'true'}:{}),cx:px,cy:py,r:stop.hour?4:3.1}));
    }
    nodes.push(...rateDots);
    let ticks=model.summary?rateTicks(model.summary.edges,start,end,right-left,zone):
      model.rolling&&!model.trackedWindow?intervalTicks(model.stops,start,end,right-left,zone):axisTicks(start,end,right-left,zone);
    if(model.summary?.resets.length){
      ticks=ticks.filter(t=>model.summary.resets.every(r=>Math.abs(x(r)-x(t.time))>55));
      ticks.push(...model.summary.resets.map(time=>({time,label:'Midnight'})));
    }
    for(const tick of ticks){
      const px=x(tick.time);
      const halfLabel=tick.label.length*3.4;
      const anchor=px<halfLabel?'start':px>w-halfLabel?'end':'middle';
      nodes.push(svg('line',{x1:px,x2:px,y1:bottom,y2:bottom+4,class:'plot-tick'}),
        svg('text',{x:px,y:h-6,'text-anchor':anchor,class:'time-tick','data-time':tick.time},tick.label));
    }
    cursor=svg('g',{class:'plot-cursor',visibility:'hidden','pointer-events':'none'});
    dot=svg('circle',{cx:0,r:4.3,class:'plot-estimate-dot'});
    cursor.append(svg('line',{x1:0,x2:0,y1:top,y2:bottom}),dot);
    nodes.push(cursor);
    graphic.replaceChildren(...nodes);
    const i=model.stops.findIndex(s=>(s.from??s.to)===chosen);
    active=-1;pick(i<0 ? model.stops.length-1 : i,inspecting);
  }
  function locate(e) {
    if(!model || !atX)return;
    const px=e.clientX-host.getBoundingClientRect().left;
    const stops=model.stops;
    const i=stops.findIndex((s,j)=>j===stops.length-1||px<=(atX(s.to)+atX(stops[j+1].to))/2);
    pick(i);
  }
  host.addEventListener('pointerdown',locate);
  host.addEventListener('pointermove',e=>{if(e.pointerType==='mouse'||e.buttons)locate(e);});
  host.addEventListener('pointerleave',e=>{if(e.pointerType==='mouse')hide();});
  host.addEventListener('pointercancel',hide);
  host.addEventListener('blur',hide);
  host.addEventListener('focus',()=>{if(!inspecting)pick(active<0?0:active);});
  document.addEventListener?.('pointerdown',e=>{if(inspecting&&!host.contains(e.target))hide();});
  host.addEventListener('keydown',e=>{
    if(e.key==='Escape'){hide();return;}
    if(!model)return;
    const i=model.stops.findIndex(s=>(s.from??s.to)===chosen);
    const next={ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:model.stops.length-1}[e.key];
    if(next!==undefined){e.preventDefault();pick(next);}
  });
  new ResizeObserver(()=>{if(host.clientWidth!==drawnWidth)draw();}).observe(host);
  return function update(groups, start, zone, key, empty, midnight, recent, clockBins, gaps=[], hourly=null, movement=null, coverage=null,summary=null) {
    if(!groups?.length&&!clockBins?.length){
      $('chart-legend').hidden=true;
      if(rangeButton)rangeButton.hidden=true;
      model=null; chosen=null; graphic.replaceChildren(); host.hidden=true;
      hide();active=-1;cursor=null;dot=null;drawnWidth=0;
      host.setAttribute('aria-valuetext','');
      $('day-history-status').textContent=empty||'';$('day-gap-key').hidden=true;
      return;
    }
    if(model?.key===key)return;
    const previous=model?.stops.at(-1);
    if(!previous || chosen===(previous.from??previous.to))chosen=null;
    const rangeStops=clockBins||dayHours(groups.flat(),midnight,recent,hourly)
      .filter(stop=>stop.to>start||stop.to===groups.at(-1).at(-1)[0]);
    const stops=movement&&!clockBins?rangeStops.map(stop=>{
      const p=movement.findLast(p=>(stop.from==null||p[0]>=stop.from)&&
        (p[0]<stop.to||stop.to===movement.at(-1)[0]&&p[0]===stop.to));
      const same=p&&p[2]===stop.point?.[4];
      return {...stop,point:p?[p[0],p[1],same?stop.point[2]:null,same?stop.point[3]:null,p[2]]:null};
    }):rangeStops;
    if(!clockBins&&coverage?.extra?.size){
      for(const [time,value,id] of movement){
        if(coverage.extra.has(id)&&!stops.some(s=>s.point?.[4]===id))
          stops.push({from:null,to:time,point:[time,value,null,null,id]});
      }
      stops.sort((a,b)=>a.to-b.to);
    }
    const bounds=trackedRanges(movement,coverage);
    if(coverage?.fromFineDial&&movement){
      const increments=new Map();
      for(let i=1;i<movement.length;i++){
        const a=movement[i-1],b=movement[i];
        if(a[2]<coverage.first[0]||a[0]<start||coverage.gaps.some(([l,r])=>l<=a[0]&&r>=b[0]))continue;
        const amount=(Math.round(b[1]*100)-Math.round(a[1]*100))/100;
        increments.set(b[2],{from:a[0],amount,range:bounds.uses.get(b[2]),
          partial:coverage.gaps.some(([l,r])=>l<b[0]&&r>a[0])});
      }
      for(const s of stops)if(!s.range||increments.get(s.point?.[4])?.range)s.tracked=increments.get(s.point?.[4]);
    }
    for(const s of stops)s.rate=intervalRate(s);
    const points=clockBins?stops.map(s=>s.point||[s.to,null,null,null]):groups.flat();
    model={groups,points,stops,rangeStops,movement,coverage,bounds,start,midnight,zone,key,summary,rolling:!!clockBins,trackedWindow:!!movement&&!!clockBins,gaps,loadingHistory:empty==='loading'};
    host.hidden=false; host.tabIndex=0;
    host.setAttribute('role','slider');
    host.setAttribute('aria-label','Inspect gas use by interval');
    host.setAttribute('aria-valuemin','0');host.setAttribute('aria-valuemax',stops.length-1);
    draw();
  };
}
const drawDay=chart();
const scaleKey='aiedge-active-scale:'+location.pathname;
const validScales=['1','6','12','24','today'];
try{
  const stored=sessionStorage.getItem(scaleKey);
  if(validScales.includes(stored))$('usage-period').value=stored;
}catch{}
let selection=$('usage-period').value||'today',rolling=null,activeSelection=null;
let dayView=null;
let calendar=null,browsing=null,cardCalendar=null;
function localOpening(end,zone){
  const fmt=new Intl.DateTimeFormat('sv-SE',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'});
  const day=fmt.format(end);
  let lo=end-36*3600000,hi=end;
  while(hi-lo>1){
    const mid=lo+Math.floor((hi-lo)/2);
    if(fmt.format(mid)===day)hi=mid;else lo=mid;
  }
  return hi;
}
const hourMs=3600000;
function rateMinutes(selection){
  return selection==='1'?10:60;
}
function completedTick(stamp,zone,minutes){
  return stamp-(stamp+offsetAt(stamp,zone))%(minutes*60000);
}
function fetchCalendar(current){
  const {end:stamp,zone,minutes}=current;
  const prepared=current===calendar&&minutes===60&&!browsing&&!current.force;
  return fetch('api/chart-hours?end='+stamp+(prepared?'&prepared=1':minutes===60?'':'&minutes='+minutes),
    {cache:'no-store',signal:AbortSignal.timeout(45000)})
    .then(async r=>{
      if(!r.ok)throw Error();
      const data=await r.json();
      const coversRequestedTick=prepared&&Number.isSafeInteger(data.end)&&data.end<=stamp&&
        completedTick(data.end,zone,10)===completedTick(stamp,zone,10);
      if((data.end!==stamp&&!coversRequestedTick)||data.zone!==zone||data.midnight!==current.midnight||
         (data.minutes??60)!==minutes||!Array.isArray(data.hours)||!Array.isArray(data.groups))throw Error();
      current.data=data;current.status='ready';current.savedScale=null;
      if(current===calendar&&data.registerProfile?.registerHead)cardCalendar=current;
    }).catch(()=>{
      if(current.data){current.boundsRetryAfter=Date.now()+15000;}
      else{current.status='unavailable';current.retryAfter=Date.now()+15000;}
    }).finally(()=>{
      if(current===calendar&&current.status==='ready')requestDetail();
      if(current===calendar||current===detail||current===browsing?.fine||current===browsing?.hourly)showSummary(dayView);
    });
}
function loadCalendar(stamp,zone,minutes){
  const current={end:stamp,zone,midnight:localOpening(stamp,zone),minutes,data:null,status:'loading'};
  fetchCalendar(current);
  return current;
}
function afterPaint(callback){
  if(document.hidden){setTimeout(callback,0);return;}
  requestAnimationFrame(()=>setTimeout(callback,0));
}
function savedKey(scale){
  return 'aiedge-chart-window:'+JSON.stringify([location.pathname,scale]);
}
function rememberWindow(current,scale,start,end){
  const data=current.data,profile=data.registerProfile;
  if(!chartRelease||!current.identity||!profile?.points.length)return;
  const from=completedTick(start-1,current.zone,rateMinutes(scale));
  const between=p=>p[0]>=from&&p[0]<=end;
  const overlaps=p=>p[1]>from&&p[0]<=end;
  const points=profile.points.filter(between);
  if(!points.length)return;
  const saved={release:chartRelease,identity:current.identity,end:data.end,close:end,start,scale,zone:data.zone,midnight:data.midnight,
    hours:data.hours.filter(q=>q.end>=from&&q.start<=end).map(({start,end,bounds})=>({start,end,bounds})),
    registerProfile:{points,openings:profile.openings,gaps:profile.gaps.filter(overlaps),
      modeled:profile.modeled.filter(overlaps),conflicts:profile.conflicts.filter(overlaps),
      recoveredGaps:(profile.recoveredGaps??[]).filter(overlaps),unknownGaps:(profile.unknownGaps??[]).filter(overlaps),
      supportedTicks:(profile.supportedTicks??[]).filter(t=>from<=t&&t<=end),
      photoConflicts:(profile.photoConflicts??[]).filter(q=>start<=q.time&&q.time<=end),
      rateIntervals:(profile.rateIntervals??[]).filter(r=>from<=r[0]&&r[1]<=end),
      estimatedChangeBounds:(profile.estimatedChangeBounds??[]).filter(r=>from<=r[1]&&r[1]<=end),
      reconciled:profile.reconciled,ceiling:profile.ceiling,provisionalFrom:profile.provisionalFrom,intervalEvidence:profile.intervalEvidence,
      sharedRateBounds:profile.sharedRateBounds,
      disputedAnchors:(profile.disputedAnchors??[]).filter(q=>from<=q.time&&q.time<=end),
      fineBounds:profile.fineBounds.filter(overlaps),
      changeBounds:(profile.changeBounds??[]).filter(r=>from<=r[1]&&r[1]<=end)}};
  try{sessionStorage.setItem(savedKey(scale),JSON.stringify(saved));}catch{}
}
function savedWindow(current,scale){
  if(!chartRelease||!current.identity)return null;
  try{
    const saved=JSON.parse(sessionStorage.getItem(savedKey(scale)));
    if(saved?.release===chartRelease&&saved.scale===scale&&saved.identity===current.identity&&saved.zone===current.zone&&saved.midnight===current.midnight&&
       saved.end<=current.end&&saved.close<=(scale==='today'?current.end:completedTick(current.end,current.zone,rateMinutes(scale)))&&
       current.end-saved.close<2*rateMinutes(scale)*60000&&
       saved.registerProfile?.points.length)return saved;
  }catch{}
  return null;
}
function stageWindow(current){
  const scale=selection;
  if(current.stageScale===scale)return;
  current.cancel?.abort();
  current.stageScale=scale;
  current.preview=savedWindow(current,scale);
  const cancel=new AbortController();
  current.cancel=cancel;
  const active=()=>calendar===current&&selection===scale&&!browsing&&!cancel.signal.aborted&&current.status==='loading';
  afterPaint(async()=>{
    if(!active())return;
    try{
      if(!current.preview){
        const response=await fetch('api/chart-window?end='+current.end+'&window='+scale,
          {cache:'no-store',signal:AbortSignal.any([cancel.signal,AbortSignal.timeout(4000)])});
        if(!active()||!response.ok)return;
        const w=await response.json();
        if(w.end!==current.end||w.zone!==current.zone||w.window!==scale||w.midnight!==current.midnight||
           w.close!==completedTick(w.asOf??current.end,current.zone,rateMinutes(scale)))return;
        if(w.registerProfile?.points.length)current.preview={...w,end:w.asOf};
        else if(w.points?.length)current.preview={...w,hours:[],published:true,registerProfile:{points:w.points,openings:w.openings,
          blocked:w.blocked,gaps:[],modeled:[],conflicts:[],reconciled:true,ceiling:w.ceiling,fineBounds:[]}};
      }
    }catch{}finally{
      if(active()){
        try{showSummary(dayView);}catch{current.preview=null;}
        afterPaint(()=>{
          if(active()&&!current.historyStarted){current.historyStarted=true;fetchCalendar(current);}
        });
      }
    }
  });
}
let manualChartRefresh=false,detail=null,calendarStamp=0,visibleSummary=null,calendarRegister=null;
window.addEventListener('aiedge-refresh-images',()=>{manualChartRefresh=true;});
function requestDetail(){
  if(browsing||!calendar||calendar.status==='loading'||calendar.data?.registerProfile?.points.length||rateMinutes(selection)!==10)return;
  if(detail?.zone===calendar.zone&&completedTick(detail.end,calendar.zone,10)===completedTick(calendarStamp,calendar.zone,10))return;
  detail=loadCalendar(calendarStamp,calendar.zone,10);
}
function setCalendar(zone,stamp,identity,register=null){
  calendarRegister=register;
  if(!zone || (calendar && (calendar.zone!==zone||calendar.identity!==identity))){
    calendar?.cancel?.abort();
    browsing=null;calendar=null;cardCalendar=null;detail=null;visibleSummary=null;
    $('gas-period-row').hidden=true;$('gas-latest').hidden=true;
    if(!zone)return;
  }
  calendarStamp=stamp?Date.parse(stamp):Date.now();
  const fresh=manualChartRefresh;
  manualChartRefresh=false;
  const refreshMinutes=calendar?.data?.registerProfile||calendar?.status==='loading'?10:60;
  if(fresh||calendar?.zone!==zone||calendar.retryAfter<=Date.now()||completedTick(calendarStamp,zone,refreshMinutes)!==completedTick(calendar.end,zone,refreshMinutes)||
     stamp&&!calendar.pinned){
    calendar?.cancel?.abort();
    calendar={end:calendarStamp,zone,midnight:localOpening(calendarStamp,zone),minutes:60,data:null,
      status:'loading',pinned:!!stamp,force:fresh,identity};
    detail=null;
  }else if(!browsing && calendar.status==='ready' && !calendar.checkingBounds &&
           !(calendar.boundsRetryAfter>Date.now()) && register?.status==='estimated'){
    const profile=calendar.data?.registerProfile,head=profile?.registerHead;
    const upper=register.upper_ft3==null?NaN:Number(register.upper_ft3);
    const at=Date.parse(register.measured_at);
    if(head && register.method==='photo_anchored_fine_dial' && profile.registerHeadUpper!=null && upper<profile.registerHeadUpper &&
       Number(register.value_ft3)<=upper && at>=head[0] && at<=calendarStamp &&
       (register.event_id>head[2] || (at===head[0] && register.source_sha256===head[3]))){
      // Keep the current graph visible while the server checks capture continuity.
      const current=calendar;
      current.end=calendarStamp;
      current.checkingBounds=true;
      fetchCalendar(current).finally(()=>{current.checkingBounds=false;});
    }
  }
  if(calendar.status==='loading'&&!browsing)stageWindow(calendar);
  requestDetail();
}
function chartBoundaries(start,end,minutes,zone){
  const edges=[start],width=minutes*60000;
  const sameOffset=offsetAt(start,zone)===offsetAt(end,zone);
  const step=sameOffset?width:60000;
  const first=sameOffset?completedTick(start,zone,minutes)+width:start+step;
  for(let t=first;t<end;t+=step){
    if(sameOffset||completedTick(t,zone,minutes)===t)edges.push(t);
  }
  if(end>start)edges.push(end);
  return edges;
}
// Hourly rates carry the two photo-backed register readings used in their
// subtraction. Reuse those values only on the hourly summary.
function hourlyPhotoReadings(intervals,points){
  const levels=new Map(), connects=new Set(), agreed=new Map(), pairs=[];
  for(const [from,to,proof] of intervals){
    if(proof?.basis!=='interpolated_hour'||to-from!==hourMs||proof.readings?.length!==2)continue;
    const [left,right]=proof.readings;
    if(left?.time!==from||right?.time!==to||!Number.isFinite(proof.use)||
       proof.bands?.length!==1||!(proof.bands[0][0]<=proof.use&&proof.use<=proof.bands[0][1])||
       !Number.isFinite(left.value)||!Number.isFinite(right.value)||right.value<left.value||
       Math.abs(right.value-left.value-proof.use)>0.000002)continue;
    const a=points.get(from),b=points.get(to);
    if(!a||!b||a[3]!==b[3]||![left,right].every(({time,value})=>{
      const [,lo,hi]=points.get(time);
      return Number.isFinite(lo)&&Number.isFinite(hi)&&lo<=value&&value<=hi;
    }))continue;
    for(const {time,value} of [left,right]){
      agreed.set(time,agreed.has(time)&&agreed.get(time)!==value?null:value);
    }
    pairs.push([left,right]);
  }
  for(const [left,right] of pairs){
    if(agreed.get(left.time)!==left.value||agreed.get(right.time)!==right.value)continue;
    levels.set(left.time,left.value);
    levels.set(right.time,right.value);
    connects.add(left.time);
  }
  return {levels,connects};
}
function constrainTotal(point,low,high){
  low=Math.max(0,low,point[2]??0);
  high=Math.min(high,point[3]??Infinity);
  if(low<=point[1]&&point[1]<=high){point[2]=low;point[3]=high;}
}
// Each link contains volume bounds over one interval. In chronological order
// an opening constrains its close. In reverse order a close constrains its opening.
function constrainIntervalTotals(links){
  for(const [a,b,lo,hi] of links){
    if(a[2]!=null&&a[3]!=null)constrainTotal(b,a[2]+lo,a[3]+hi);
  }
  for(let i=links.length-1;i>=0;i--){
    const [a,b,lo,hi]=links[i];
    if(b[2]!=null&&b[3]!=null)constrainTotal(a,b[2]-hi,b[3]-lo);
  }
}
function partialVolume(rates,from,to,register){
  let volume=0,low=0,high=0;
  for(let a=from;a<to;){
    const b=Math.min(to,a+600000),proof=rates.get(a+'/'+b);
    if(!proof||proof.bands?.length!==1||!Number.isFinite(proof.use))return null;
    const [lo,hi]=proof.bands[0];
    if(!Number.isFinite(lo)||!Number.isFinite(hi)||lo<0||lo>proof.use||proof.use>hi)return null;
    volume+=proof.use;low+=lo;high+=hi;a=b;
  }
  return {use:low<=register&&register<=high?register:volume,bands:[[low,high]],basis:'partial_dial'};
}
function registerSummary(hourly,start,end,minutes,view,rateDetail=null){
  const {data,zone}=hourly, profile=data.registerProfile;
  const points=new Map(profile.points.map(([t,...p])=>[t,p]));
  const photos=hourlyPhotoReadings(minutes===60&&profile.reconciled?profile.rateIntervals??[]:[],points);
  for(const [time,value] of photos.levels)points.get(time)[0]=value;
  const openings={...profile.openings};
  for(const [time,value] of photos.levels){
    const base=openings[time];
    if(base&&!base[4]&&base[3]===points.get(time)[3])openings[time]=[value,...base.slice(1)];
  }
  const resets=Object.keys(profile.openings).map(Number).filter(t=>start<=t&&t<=end);
  const edges=chartBoundaries(start,end,minutes,zone);
  const hours=new Map(data.hours.map(q=>[q.end,q]));
  const fineBounds=new Map(profile.fineBounds.map(([a,b,lo,hi])=>[a,{end:b,bounds:[lo,hi]}]));
  const unknown=profile.unknownGaps??[], recovered=profile.recoveredGaps??[];
  const supported=new Set(profile.supportedTicks??[]);
  const estimatedBounds=new Map((profile.estimatedChangeBounds??[]).map(([a,b,lo,hi])=>[a+'/'+b,[lo,hi]]));
  const insideUnknown=t=>unknown.some(([l,r])=>l<t&&t<r);
  function missingChange(from,to){
    if(to-from===hourMs&&photos.connects.has(from))return false;
    if(insideUnknown(from)||insideUnknown(to))return true;
    if(!unknown.some(([l,r])=>l<to&&from<r))return false;
    // Independent readings at both clock boundaries can support an interval
    // average even when the camera missed a photo inside that interval.
    const covered=opticalRates.get(from+'/'+to)?.interiorGaps;
    if(covered?.length && unknown.filter(([l,r])=>l<to&&from<r).every(([l,r])=>covered.some(([a,b])=>a===l&&b===r)))return false;
    return !(supported.has(from)&&supported.has(to)) && hours.get(to)?.start!==from && fineBounds.get(from)?.end!==to;
  }
  const opticalRates=new Map((profile.rateIntervals??[]).map(([a,b,proof])=>[a+'/'+b,proof]));
  for(const [a,b,proof] of rateDetail?.data?.rateIntervals??[])opticalRates.set(a+'/'+b,proof);
  const waitingForRates=rateDetail && !Array.isArray(rateDetail.data?.rateIntervals);
  const changes=new Map((profile.changeBounds??[]).map(([a,b,lo,hi])=>[a+'/'+b,[lo,hi]]));
  const days=Object.keys(profile.openings).map(Number).sort((a,b)=>a-b);
  const openingAt=t=>days.findLast(day=>day<=t);
  const baseAt=t=>openings[openingAt(t)];
  function difference(a,b,elapsed){
    if(!a||!b||a[3]!==b[3]||b[0]<a[0])return null;
    const use=b[0]-a[0];
    let hi=b[2]!=null && a[1]!=null?b[2]-a[1]:null;
    if(profile.ceiling>0 && hi!=null){
      const cap=profile.ceiling*elapsed/1000;
      if(use<=cap)hi=Math.min(hi,cap);
    }
    const lo=b[1]!=null && a[2]!=null?Math.max(0,b[1]-a[2]):0;
    return {use,bounds:hi!=null&&lo<=use&&use<=hi?[lo,hi]:null};
  }
  function total(t,base,opening){
    const p=points.get(t);
    if(!p||!base)return null;
    const q=difference(base,p,t-opening);
    if(!q)return null;
    if(t===opening)return [t,0,0,0];
    if(!base[4])useMeasuredRange(q,opening,t);
    return [t,q.use,q.bounds?.[0]??null,q.bounds?.[1]??null];
  }
  function useMeasuredRange(q,from,to){
    const range=changes.get(from+'/'+to);
    if(!range)return;
    const lo=Math.max(q.bounds?.[0]??0,range[0]),hi=Math.min(q.bounds?.[1]??Infinity,range[1]);
    if(lo<=q.use+0.000002&&q.use<=hi+0.000002&&lo<=hi)
      q.bounds=[Math.min(lo,q.use),Math.max(hi,q.use)];
  }
  function applyIntervalBounds(q,from,to){
    // Count each measured change once. Leave uncovered spans at their
    // conservative register bounds even when other parts of the hour are known.
    let low=0,high=0,uncovered=from,hasEvidence=false;
    function addUncovered(end){
      if(end===uncovered)return;
      const range=difference(points.get(uncovered),points.get(end),end-uncovered)?.bounds;
      low+=range?.[0]??0;
      high+=range?.[1]??Infinity;
    }
    for(let at=from;at<to;){
      const hour=hours.get(at+hourMs);
      const leg=hour?.start===at&&hour.bounds&&hour.end<=to?hour:fineBounds.get(at);
      if(leg?.bounds&&at<leg.end&&leg.end<=to){
        const startPoint=points.get(at),endPoint=points.get(leg.end);
        if(startPoint&&endPoint&&startPoint[3]===endPoint[3]){
          const use=endPoint[0]-startPoint[0],[lo,hi]=leg.bounds;
          if(lo-0.000002<=use&&use<=hi+0.000002){
            addUncovered(at);
            low+=Math.min(lo,use);high+=Math.max(hi,use);
            at=uncovered=leg.end;hasEvidence=true;continue;
          }
        }
      }
      // Advance to the next sampled ten-minute boundary, also from a clipped start.
      at+=600000-((at+offsetAt(at,zone))%600000);
    }
    if(!hasEvidence)return;
    addUncovered(to);
    low=Math.max(low,q.bounds?.[0]??0);high=Math.min(high,q.bounds?.[1]??Infinity);
    if(Number.isFinite(high)&&low-0.000002<=q.use&&q.use<=high+0.000002)
      q.bounds=[Math.max(0,Math.min(low,q.use)),Math.max(high,q.use)];
  }
  const stops=new Map(),series=[];
  let run=[];
  function flush(){
    if(run.length)series.push({run});
    run=[];
  }
  function connectsTo(point){
    const last=run.at(-1);
    return last[1]<=point[1] && points.get(last[0])[3]===points.get(point[0])[3] &&
      !missingChange(last[0],point[0]);
  }
  for(const t of edges){
    const day=openingAt(t),p=insideUnknown(t)&&!photos.levels.has(t)?null:total(t,baseAt(t),day);
    const stop={to:t,from:null,point:p,reset:resets.includes(t)};
    stops.set(t,stop);
    if(profile.blocked?.includes(t))flush();
    if(stop.reset){
      const prior=openingAt(t-1),close=total(t,openings[prior],prior);
      if(close&&t>start){
        stop.previousDayClose=close;
        if(run.length&&connectsTo(close))run.push(close);
      }
      flush();
    }
    if(!p){flush();continue;}
    if(run.length&&!connectsTo(p))flush();
    run.push(p);
  }
  flush();
  // If a capture gap takes out an hourly boundary, keep the parts of that
  // hour for which the ten-minute view has both levels and dial evidence.
  // These segments use the same cumulative estimates as the zoomed view.
  if(minutes===60){
    for(let i=1;i<edges.length;i++){
      const from=edges[i-1],to=edges[i];
      if(!missingChange(from,to))continue;
      let part=null;
      const step=600000;
      for(let a=completedTick(from,zone,10);a+step<=to;a+=step){
        const b=a+step;
        if(a<from||unknown.some(([l,r])=>l<b&&a<r)||profile.blocked?.includes(b))continue;
        const proof=opticalRates.get(a+'/'+b);
        if(!proof||!Number.isFinite(proof.use)||proof.bands?.length!==1)continue;
        const [lo,hi]=proof.bands[0];
        if(!(lo<=proof.use&&proof.use<=hi))continue;
        const opening=openingAt(a),base=openings[opening];
        const left=total(a,base,opening),right=total(b,base,opening);
        if(!left||!right||right[1]<left[1])continue;
        if(!part||part.at(-1)[0]!==a){
          part=[left];
          series.push({run:part,betweenTicks:true});
        }
        part.push(right);
      }
    }
  }
  for(const [i,t] of edges.entries()){
    const from=i?edges[i-1]:completedTick(t-1,zone,minutes);
    if(from>=t)continue;
    const partial=t!==completedTick(t,zone,minutes);
    const register=difference(points.get(from),points.get(t),t-from);
    const proof=opticalRates.get(from+'/'+t)??(minutes===60&&partial&&register
      ?partialVolume(opticalRates,from,t,register.use):null);
    const interpolated=minutes===60&&t-from===hourMs&&proof?.basis==='interpolated_hour';
    if(profile.blocked?.includes(t)||(!interpolated&&missingChange(from,t)))continue;
    let q;
    if(proof){
      if(proof.bands.length!==1 || !Number.isFinite(proof.use))continue;
      const [measuredLow,measuredHigh]=proof.bands[0];
      if(!(measuredLow<=proof.use && proof.use<=measuredHigh))continue;
      const absolute=difference(points.get(from),points.get(t),t-from)?.bounds;
      const relative=changes.get(from+'/'+t);
      const lower=Math.max(0,measuredLow,absolute?.[0]??0,relative?.[0]??0);
      const upper=Math.min(measuredHigh,absolute?.[1]??Infinity,relative?.[1]??Infinity);
      if(lower>upper)continue;
      if((interpolated||proof.basis==='register') && (proof.use<lower||upper<proof.use))continue;
      const delta=register?.use;
      if(profile.sharedRateBounds && !partial && !interpolated && delta!=null && (delta<lower-.000002||upper+.000002<delta))continue;
      const preferred=profile.sharedRateBounds && !partial && delta!=null && lower-.000002<=delta && delta<=upper+.000002 ? delta : proof.use;
      q={use:Math.min(upper,Math.max(lower,preferred)),bounds:[lower,upper],optical:true,estimated:interpolated||['register','estimated_dial'].includes(proof.basis)};
    }else{
      // A cold register-only preview can draw the total while the rate proof loads.
      if(data.published||waitingForRates)continue;
      q=register;
      if(!q)continue;
      applyIntervalBounds(q,from,t);
      useMeasuredRange(q,from,t);
      const selected=estimatedBounds.get(from+'/'+t);
      if(selected && selected[0]<=q.use+.000002 && q.use<=selected[1]+.000002)
        q.bounds=[Math.max(q.bounds?.[0]??0,Math.min(selected[0],q.use)),
                  Math.min(q.bounds?.[1]??Infinity,Math.max(selected[1],q.use))];
    }
    if(partial && !proof && profile.intervalEvidence){
      q.bounds=null;
      const point=stops.get(t).point;
      if(point){point[2]=null;point[3]=null;}
    }
    const gap=profile.gaps.find(([l,r])=>l<t&&t<r||l<from&&from<r)||
      profile.gaps.find(([l,r])=>r-l>=600000&&l<t&&from<r);
    const model=profile.modeled.find(([l,r])=>l<t&&t<r||l<from&&from<r);
    const conflict=!profile.reconciled || profile.conflicts.some(([a,b])=>a<t&&from<b);
    const provisional=conflict||profile.provisionalFrom!=null&&t>profile.provisionalFrom;
    Object.assign(q,{start:from,end:t,partial:t!==completedTick(t,zone,minutes),provisional,estimated:!!(q.estimated||gap||model||provisional||
      unknown.some(([l,r])=>l<t&&from<r)||recovered.some(([l,r])=>l<t&&from<r))});
    const stop=stops.get(t);
    Object.assign(stop,{hour:q,range:q.bounds});
  }
  if(minutes===60 && profile.reconciled && !profile.sharedRateBounds){
    const links=[];
    for(let i=1;i<edges.length;i++){
      const from=edges[i-1],t=edges[i],stop=stops.get(t);
      // At midnight the preceding rate belongs to the old day's closing point.
      const a=stops.get(from).point,b=stop.reset?stop.previousDayClose:stop.point;
      if(!a||!b||openingAt(from)===from&&baseAt(from)?.[4])continue;
      if(stop.hour?.bounds && !stop.hour.provisional){
        links.push([a,b,...stop.hour.bounds]);
      }else if(!stop.hour && a[3]!=null && b[3]!=null && b[1]>=a[1] &&
               !profile.blocked?.includes(t) && !(profile.provisionalFrom!=null&&t>profile.provisionalFrom) &&
               !profile.conflicts.some(([l,r])=>l<t&&from<r) && !unknown.some(([l,r])=>l<t&&from<r)){
        // Two supported levels on the same meter still run forward when the
        // dial cannot resolve a rate. There is no measured upper increment.
        links.push([a,b,0,Infinity]);
      }
    }
    constrainIntervalTotals(links);
  }
  if(profile.sharedRateBounds && end!==completedTick(end,zone,minutes)){
    const final=stops.get(end),prior=stops.get(completedTick(end,zone,minutes));
    if(final?.hour?.bounds&&final.point&&prior?.point&&openingAt(end)===openingAt(prior.to)){
      const [lo,hi]=final.hour.bounds,a=prior.point,b=final.point;
      // Warm partial readings arrive after the server snapshot. Project
      // forward from its canonical opening without changing a closed tick.
      if(a[2]!=null&&a[3]!=null&&a[2]+lo<=b[1]+.000002&&b[1]<=a[3]+hi+.000002){
        b[2]=Math.max(b[2]??0,Math.min(b[1],a[2]+lo));
        b[3]=Math.min(b[3]??Infinity,Math.max(b[1],a[3]+hi));
      }
    }
  }
  for(const stop of stops.values()){
    const q=stop.hour, t=stop.to;
    // When both tooltip rows cover the same interval, convert the displayed
    // volume to a rate. Both the register and dial must support that volume.
    if(q?.optical && stop.point && openingAt(t)===q.start && !baseAt(t)[4]){
      const [,volume,low,high]=stop.point;
      const lo=Math.max(q.bounds[0],low??0),hi=Math.min(q.bounds[1],high??Infinity);
      if(lo<=volume && volume<=hi){
        q.use=volume;
        stop.range=q.bounds=[lo,hi];
        stop.point[2]=lo;
        stop.point[3]=hi;
      }
    }
  }
  const extent=series.flatMap(({run})=>run.map(p=>p[3]??p[1]));
  const ordered=[...stops.values()].sort((a,b)=>a.to-b.to);
  const status=minutes<60?minutes+'-min averages':minutes/60+'-hour averages';
  const modeledHere=ordered.some(s=>s.hour?.estimated);
  const disputed=(profile.photoConflicts??[]).filter(q=>start<=q.time&&q.time<=end);
  const corrected=(profile.disputedAnchors??[]).find(q=>start<=q.time&&q.time<=end);
  const note=corrected?'Recovery reading at '+clock(corrected.time,zone)+' checked against adjacent photos':
    disputed.length===1?'Photo and register disagree at '+clock(disputed[0].time,zone):
    disputed.length?disputed.length+' conflicting photo readings':'';
  $('day-history-status').textContent=[status,modeledHere?'Hollow dots show estimated rates':'',
    ordered.at(-1)?.hour?.partial?'Includes current partial hour':'',baseAt(end)?.[4]?'Partial daily total':'',note,plottedThrough(ordered,zone)].filter(Boolean).join(' · ');
  const host=$('day-curve');
  host.dataset.endTime=new Date(end).toISOString();
  const endEvent=end===Date.parse(calendarRegister?.measured_at)?calendarRegister.event_id:
    end===profile.registerHead?.[0]?profile.registerHead[2]:end===view?.stamp?view.event:null;
  if(endEvent&&!browsing)host.dataset.endEvent=String(endEvent);else delete host.dataset.endEvent;
  drawDay([],start,zone,JSON.stringify(['register',data.end,profile.registerHeadUpper,start,end,minutes,data.published?'published':'verified',rateDetail?.status,hourly.tail?.proof?.bands]),null,hourly.midnight,null,ordered,
    unknown.filter(([a,b])=>a<end&&start<b).map(([a,b])=>[Math.max(start,a),Math.min(end,b)]),
    null,null,null,{series,extent,resets,edges,profile:true});
}
function requestChartTail(hourly,head,end){
  if(hourly.tail?.event===head.event_id)return;
  const tail={event:head.event_id};
  hourly.tail=tail;
  fetch('api/chart-tail?end='+end,{cache:'no-store',signal:AbortSignal.timeout(10000)})
    .then(r=>r.ok?r.json():null).then(row=>{
      if(calendar!==hourly||hourly.tail!==tail||row?.event!==head.event_id||row.digest!==head.source_sha256||
         row.end!==end||row.start!==completedTick(end,hourly.zone,10)||!row.proof)return;
      Object.assign(tail,row);
      showSummary(dayView);
    }).catch(()=>{});
}
function showSummary(view){
  const hourly=browsing?.hourly??calendar;
  const {zone,midnight,data}=hourly;
  const stamp=browsing?.end??calendarStamp;
  const minutes=rateMinutes(selection),fine=minutes===10;
  if(browsing && !data && hourly!==calendar){
    drawDay(null,null,zone,null,hourly.status==='loading'?'Loading selected date…':'History unavailable for this date');
    updateNavigation(hourly,browsing.start,browsing.end);
    return;
  }
  if(!browsing&&(hourly.status==='loading'||hourly.status==='unavailable'&&hourly.preview)){
    const p=hourly.preview;
    if(p&&hourly.stageScale===selection){
      // The source and time of a saved window remain its own while it is on screen.
      navZone=zone;navKey='';
      $('gas-period-day').textContent=dateLabel(selection==='today'?p.start:p.close);
      $('gas-period-time').textContent=windowLabel({start:p.start,end:p.close});
      $('gas-period-row').hidden=false;
      for(const id of ['gas-previous','gas-next','gas-jump'])$(id).disabled=true;
      registerSummary({...hourly,data:p},p.start,p.close,minutes,null);
      $('day-history-status').textContent+=hourly.status==='unavailable'?' · History unavailable':
        p.published?' · Checking dial history':' · Checking for updates';
    }else if(visibleSummary?.selection!==selection||visibleSummary.zone!==zone||visibleSummary.midnight!==midnight){
      drawDay(null,null,zone,null,'Loading selected chart…');
    }
    return;
  }
  if(data?.registerProfile?.points.length){
    let chart=hourly;
    const profile=data.registerProfile, points=profile.points;
    let end=Math.min(browsing?.end??completedTick(hourly.end,zone,minutes),completedTick(points.at(-1)[0],zone,minutes));
    if(!browsing && selection==='today' && profile.registerHead){
      const [at,raw,event]=profile.registerHead;
      const t=Date.parse(calendarRegister?.measured_at), head=points.find(p=>p[0]===at);
      if(head && at>=end && at<=stamp)end=at;
      // The shared history is prepared once per ten-minute interval. Fold a
      // newer, same-interval HA publication into this view at its actual time.
      if(head && t>at && t===stamp && completedTick(t,zone,10)===completedTick(at,zone,10) &&
         calendarRegister.event_id>event && Number(calendarRegister.value_ft3)>=raw){
        const value=head[1]+(Number(calendarRegister.value_ft3)-raw);
        const low=calendarRegister.lower_ft3==null?null:Number(calendarRegister.lower_ft3);
        const high=calendarRegister.upper_ft3==null?null:Number(calendarRegister.upper_ft3);
        if(Number.isFinite(low)&&Number.isFinite(high)&&low<=value&&value<=high &&
           (!profile.ceiling||value-head[1]<=profile.ceiling*(t-at)/1000)){
          const previous=points.findLast(p=>p[0]<at&&p[4]===head[4]);
          const floor=Math.max(low,head[2]??0,previous?.[2]??0);
          const tail=[t,value,floor<=value?floor:low,high,head[4]];
          if(profile.intervalEvidence)requestChartTail(hourly,calendarRegister,t);
          const rates=profile.rateIntervals??[],extra=hourly.tail;
          const rateIntervals=extra?.end===t&&extra.event===calendarRegister.event_id&&extra.proof
            ?[...rates,[extra.start,t,extra.proof]]:rates;
          chart={...hourly,data:{...data,registerProfile:{...profile,points:[...points.filter(p=>p[0]<t),tail],rateIntervals}}};
          end=t;
        }
      }
    }
    const requested=browsing?.start??(selection==='today'?midnight:end-Number(selection)*hourMs);
    const earliest=completedTick(points[0][0],zone,minutes)+minutes*60000;
    const start=Math.max(requested,earliest);
    if(start>end){
      drawDay(null,null,zone,null,'Waiting for the first completed meter interval');
      return;
    }
    updateNavigation(hourly,start,end);
    visibleSummary={selection,zone,midnight};
    window.AIEdgeIntegration?.renderChartHeadline?.();
    const rateDetail=fine?browsing?.fine:null;
    registerSummary(chart,start,end,minutes,view,rateDetail);
    if(rateDetail?.status==='loading')$('day-history-status').textContent+=' · Checking dial history';
    if(rateDetail?.status==='unavailable')$('day-history-status').textContent+=' · Dial history unavailable';
    if(!browsing&&hourly.savedScale!==selection){rememberWindow(chart,selection,start,end);hourly.savedScale=selection;}
    return;
  }
  const short=browsing?browsing.fine:detail;
  const source=fine?short:hourly;
  const end=browsing?.end??completedTick(source?.end??stamp,zone,minutes);
  const start=browsing?.start??(selection==='today'?midnight:end-Number(selection)*hourMs);
  if(browsing)view=browsing.view;
  updateNavigation(hourly,start,end);
  const status=hourly.status==='ready'?(source?.status??'loading'):hourly.status;
  if(!browsing&&status==='loading'&&visibleSummary?.selection===selection&&visibleSummary.zone===zone&&visibleSummary.midnight===midnight)return;
  visibleSummary=status==='ready'?{selection,zone,midnight}:null;
  const key=JSON.stringify(['rate',selection,minutes,start,end,status,hourly.end,source?.end,view?.key]);
  const host=$('day-curve'),stops=new Map(),series=[],extent=[];
  const stop=t=>{
    if(!stops.has(t))stops.set(t,{from:null,to:t,point:null});
    return stops.get(t);
  };
  const hours=data?.hours||[], byEnd=new Map(hours.map(q=>[q.end,q]));
  const partialHours=(data?.partialHours||[]).filter(q=>!byEnd.has(q.end))
    .map(q=>({...q,partial:true}));
  const resets=(data?.resets||[midnight]).filter(t=>start<=t&&t<=end);
  const knots=new Map(),closes=new Map();
  const dailySamples=[...(data?.dailyHours||[]),...(fine?short?.data?.dailyHours||[]:[])];
  const sample=(time,value,low,high,event=null)=>[time,value,low,high,event];
  for(const row of dailySamples)knots.set(row[0],sample(...row));
  const midnightTicks=new Set(data?.resets||[midnight]);
  for(const t of midnightTicks)knots.set(t,sample(t,0,0,0));
  if(view?.movement){
    const ranges=trackedRanges(view.movement,view.coverage).totals;
    const dailyRanges=new Map(view.visible.flat().filter(p=>p[2]!=null&&p[3]!=null&&p[6]!==false)
      .map(p=>[p[4],p.slice(2,4)]));
    const readings=new Map(view.movement.map(p=>[p[2],p]));
    for(const offset of [...(data?.offsets||[]),...(fine?short?.data?.offsets||[]:[])]){
      const source=readings.get(offset.event);
      if(!source||offset.time<midnight||midnightTicks.has(offset.time))continue;
      const range=ranges.get(offset.event)||dailyRanges.get(offset.event);
      knots.set(offset.time,sample(offset.time,source[1]+offset.use,
        range?range[0]+offset.bounds[0]:null,range?range[1]+offset.bounds[1]:null,offset.event));
    }
  }
  for(const row of [...(data?.openingLevels||[]),...(fine?short?.data?.openingLevels||[]:[])]){
    if(!midnightTicks.has(row[0]))knots.set(row[0],sample(...row));
  }
  // Each completed hour contributes its measured change to the daily estimate.
  // Start with an independently established daily level after a missing hour.
  for(const q of hours){
    const before=knots.get(q.start);
    if(!before)continue;
    const direct=knots.get(q.end);
    // Previous-day recorder totals represent the entire day and stand on their own.
    if(q.end<midnight&&direct&&!midnightTicks.has(q.end))continue;
    const destination=midnightTicks.has(q.end)?closes:knots;
    destination.set(q.end,sample(q.end,before[1]+q.use,
      before[2]!=null&&q.bounds?before[2]+q.bounds[0]:null,
      before[3]!=null&&q.bounds?before[3]+q.bounds[1]:null,direct?.[4]));
  }
  // An independently measured closing total also positions preceding clock
  // ticks. An absent interval ends this chain. Midnight has separate closing
  // and opening totals, so the new day's zero cannot seed the previous day.
  function recoverOpenings(intervals){
    for(let i=intervals.length-1;i>=0;i--){
      const q=intervals[i];
      if(knots.has(q.start)||!Number.isFinite(q.use)||q.use<0)continue;
      const closing=(midnightTicks.has(q.end)?closes:knots).get(q.end);
      if(!closing||closing[1]<q.use)continue;
      const value=closing[1]-q.use;
      const bounded=closing[2]!=null&&closing[3]!=null&&q.bounds;
      const low=bounded?Math.max(0,closing[2]-q.bounds[1]):null;
      const high=bounded?closing[3]-q.bounds[0]:null;
      const valid=bounded&&low<=value&&value<=high;
      knots.set(q.start,sample(q.start,value,valid?low:null,valid?high:null));
    }
  }
  recoverOpenings(hours);
  const samples=fine?(source?.data?.hours||[]):[...hours,...partialHours];
  if(!fine)for(const q of partialHours)byEnd.set(q.end,q);
  if(fine){
    for(const q of samples){
      byEnd.set(q.end,q);
      const before=knots.get(q.start);
      if(!before||knots.has(q.end)&&!midnightTicks.has(q.end))continue;
      const target=midnightTicks.has(q.end)?closes:knots;
      if(!target.has(q.end))target.set(q.end,sample(q.end,before[1]+q.use,
        before[2]!=null&&q.bounds?before[2]+q.bounds[0]:null,
        before[3]!=null&&q.bounds?before[3]+q.bounds[1]:null));
    }
    recoverOpenings(samples);
  }
  // The archive totals only tracked motion. A recovered register interval can
  // add motion the archive missed. Keep that correction when starting the next
  // run, using the change between two readings of the same daily accumulator.
  // This positions a partial total. Only an actual rate can connect the runs.
  // A Recorder group number belongs to its query window. The persisted
  // accumulator identity inside it can be compared between time scales.
  const levelSource=id=>id==null?null:JSON.stringify(Array.isArray(id)&&Array.isArray(id[0])?id[0]:id);
  function reconcile(rows, levels, step, ceiling, spans=[], hourLevels=null){
    if(!levels?.length)return;
    const raw=new Map(levels.map(([time,value,identity])=>[time,{value,id:JSON.stringify(identity),
      source:levelSource(identity)}]));
    const incoming=new Map(rows.map(q=>[q.end,q]));
    const byEnd=new Map(spans.map(q=>[q.end,q]));
    const ticks=new Set(rows.flatMap(q=>[q.start,q.end]));
    let last=null;
    for(const t of [...ticks].sort((a,b)=>a-b)){
      const q=incoming.get(t), before=q&&knots.get(q.start);
      const target=midnightTicks.has(t)?closes:knots;
      const reading=raw.get(t);
      let p=target.get(t);
      const clock=hourLevels?.get(t);
      const clockPoint=clock?.source && reading && clock.value===reading.value && clock.source===reading.source?p:null;
      if(before&&Number.isFinite(q.use)&&q.use>=0&&q.end-q.start===step){
        const value=before[1]+q.use;
        const bounded=q.bounds&&before[2]!=null&&before[3]!=null;
        if(!p||Math.abs(value-p[1])>.000001||p[2]==null&&bounded){
          p=sample(t,value,bounded?before[2]+q.bounds[0]:null,bounded?before[3]+q.bounds[1]:null);
        }
      }else if(reading&&last?.id===reading.id&&reading.value>=last.raw){
        const span=byEnd.get(t),observed=reading.value-last.raw;
        const measured=span?.start===last.time?span:null;
        if(measured&&measured.use==null&&observed>measured.bounds[1]){
          target.delete(t);last=null;continue;
        }
        const change=measured?(measured.use??Math.max(measured.bounds[0],observed)):observed;
        const value=last.level+change;
        if(measured||!p||Math.abs(value-p[1])>.000001){
          const low=last.low!=null?last.low+(measured?.bounds[0]??0):null;
          const high=last.high!=null&&measured?last.high+measured.bounds[1]:last.high!=null&&Number.isFinite(ceiling)&&ceiling>0
            ?last.high+ceiling*(t-last.time)/1000:null;
          const bounded=low!=null&&high!=null&&low<=value&&value<=high;
          p=sample(t,value,bounded?low:null,bounded?high:null);
          if(measured&&measured.use==null&&measured.bounds[0]>observed)p.minimumTravel=true;
        }
      }else if(!p&&reading){
        p=sample(t,reading.value,null,null);
      }
      // Zooming can place a clock-hour nominal using finer measured legs.
      // Keep its independent daily bounds when the source identity agrees.
      if(p && clockPoint?.[2]!=null && clockPoint[3]!=null)constrainTotal(p,clockPoint[2],clockPoint[3]);
      if(p)target.set(t,p);
      if(midnightTicks.has(t))last=null;
      else if(p&&reading)last={time:t,id:reading.id,raw:reading.value,level:p[1],low:p[2],high:p[3]};
      else if(p)last=null;
    }
  }
  reconcile([...hours,...partialHours],data?.trackedLevels,hourMs,data?.flowCeiling);
  if(fine){
    const hourLevels=new Map((data?.trackedLevels||[]).map(([t,value,identity])=>
      [t,{value,source:levelSource(identity)}]));
    reconcile(samples,short?.data?.trackedLevels,600000,short?.data?.flowCeiling,short?.data?.evidenceSpans,hourLevels);
  }
  // Clock-hour and ten-minute bounds can constrain each other at a shared
  // knot. Intersect only on the same measured change and same daily baseline.
  const links=[];
  for(const q of samples){
    const a=knots.get(q.start),b=(midnightTicks.has(q.end)?closes:knots).get(q.end);
    if(!a||!b||!q.bounds||Math.abs(b[1]-a[1]-q.use)>.011)continue;
    const [lo,hi]=q.bounds;
    links.push([a,b,lo,hi]);
  }
  constrainIntervalTotals(links);
  const spacing=minutes*60000;
  const edges=chartBoundaries(start,end,minutes,zone);
  function add(run){
    if(!run.length||run.at(-1)[0]<start||run[0][0]>end)return;
    const first=run.findIndex(p=>p[0]>=start);
    const visible=run.slice(Math.max(0,first-1));
    series.push({run:visible});
    for(const p of visible){
      extent.push(Math.max(p[1],p[3]??0));
      if(start<=p[0]&&p[0]<=end)stop(p[0]).point=p;
    }
  }
  let run=[];
  for(const [t,p] of [...knots].sort((a,b)=>a[0]-b[0])){
    if(t>end)break;
    if(completedTick(t,zone,minutes)!==t)continue;
    const previous=run.at(-1);
    if(previous&&(t-previous[0]!==spacing||byEnd.get(t)?.start!==previous[0]||midnightTicks.has(t)||p[1]<previous[1])){
      if(closes.has(t)&&previous[0]===t-spacing&&byEnd.get(t)?.start===previous[0])run.push(closes.get(t));
      add(run);run=[];
    }
    run.push(p);
  }
  add(run);
  // A prior day can end with a single saved observation before the next hour.
  // Preserve it if it falls on a displayed clock boundary.
  for(const group of data?.groups||[]){
    const last=group.at(-1);
    if(last&&edges.includes(last[0])&&last[0]<midnight&&
       ![...knots.keys()].some(t=>t>=Math.max(group[0][0],start)&&t<=last[0])){
      add([last]);
    }
  }
  for(const t of resets)stop(t).reset=true;
  const rows=new Map(samples.map(q=>[q.end,q]));
  const buckets=edges.map((to,i)=>{
    const from=i?edges[i-1]:completedTick(to-1,zone,minutes),q=rows.get(to);
    return q?.start===from?q:{start:from,end:to};
  });
  const unknown=[];
  for(const q of buckets){
    const s=stop(q.end);
    if(q.use==null){
      s.unknownHour=q.start;unknown.push([q.start,q.end]);
    }else{
      s.hour=q;s.range=q.bounds;
    }
  }
  stop(end);
  const ordered=[...stops.values()].sort((a,b)=>a.to-b.to);
  if(view){
    if(browsing){delete host.dataset.endEvent;host.dataset.endTime=new Date(end).toISOString();}
    else{host.dataset.endEvent=String(view.event);host.dataset.endTime=latest.source.captured_at;}
  }else{delete host.dataset.endEvent;delete host.dataset.endTime;}
  const message=status==='loading'?'Loading meter readings…':status==='unavailable'?'Meter history unavailable':
    data?.missing?.includes('daily')&&start<midnight?'Previous daily totals unavailable':
    source?.data?.missing?.includes('register')&&!samples.length?'Meter history unavailable':
    !buckets.some(q=>q.use!=null)?'No supported rate in this window':'';
  const missingHour=status==='ready'&&unknown.length===1?'Rate unknown '+clockSpan(...unknown[0],zone):'';
  $('day-history-status').textContent=[minutes<60?minutes+'-min averages':minutes/60+'-hour averages',view?.partialCoverage||browsing&&start<hourly.end-25*hourMs?'Partial daily total':'',
    buckets.some(q=>q.partial)?'Includes partial rates':'',missingHour,message||plottedThrough(ordered,zone)].filter(Boolean).join(' · ');
  drawDay([],start,zone,key,null,midnight,null,ordered,[],null,null,null,
    {series,extent,resets,edges});
}
let identity='', saved=null, lastRangeSource=null, generation=0, due=0, lastAttempt=0, pending=false, latest=null, recentWindow=null;
function showDay(){
  const host=$('day-curve');
  const source=latest?.source;
  if(!source){
    dayView=null;
    if(calendar){showSummary(null);return;}
    if(selection!=='today'){showRolling();return;}
    delete host.dataset.endEvent;delete host.dataset.endTime;
    $('day-history-status').textContent='';
    drawDay(null,null,null,null,'Waiting for a supported measurement');return;
  }
  const {value,lower,upper,day,zone,status,method}=latest;
  const stamp=Date.parse(source.captured_at), event=source.event_id;
  const numeric=v=>(typeof v==='number'||typeof v==='string'&&v.trim()!=='')&&Number.isFinite(Number(v))&&Number(v)>=0;
  const estimate=numeric(value)?Number(value):null;
  const tracksMeter=method==='nominal_meter_movement_v1';
  const bounds=numeric(lower)&&numeric(upper)&&Number(lower)<=Number(upper)&&
    (tracksMeter||estimate==null||Number(lower)<=estimate&&estimate<=Number(upper));
  if(estimate==null&&!bounds){
    dayView=null;
    if(selection!=='today'){showRolling();return;}
    delete host.dataset.endEvent;delete host.dataset.endTime;
    $('day-history-status').textContent='';
    drawDay(null,null,null,null,'No supported amount for this measurement');return;
  }
  const label=status==='stale'?'Stale':method==='observed_increments'||status==='partial_coverage'?'Partial coverage':
    method==='lower_bound_assumption_v1'?'Lower-bound assumption':'';
  const point=[stamp,estimate,bounds?Number(lower):null,bounds?Number(upper):null,event,label,latest.sameDailyBounds];
  const history=latest.historyCompatible&&saved?.day===day&&saved.zone===zone?saved:null;
  const periods=rolling?.compatibleWithDay&&(latest.sameDailyBounds||tracksMeter&&history)&&rolling.zone===zone&&
    (rolling.through.event_id<event&&Date.parse(rolling.through.captured_at)<stamp||
     rolling.through.event_id===event&&rolling.through.captured_at===source.captured_at&&rolling.through.source_sha256===source.source_sha256)?rolling:null;
  const loading=!history?.groups?.length && (pending || saved?.status==='loading');
  const reply=trackedReply?.event===event&&trackedReply?.measured_at===source.captured_at&&trackedReply.digest===source.source_sha256&&
    trackedReply.format===latest.movement?.format&&trackedReply.midnight===latest.movement?.midnight&&
    JSON.stringify(trackedReply.anchor)===JSON.stringify(latest.movement?.dial_from)?trackedReply:null;
  const key=JSON.stringify([identity,history?.revision,latest,recentWindow,periods?.key,loading,reply]);
  if(dayView?.key===key&&dayView.historyStatus===saved?.status){
    if(calendar){showSummary(dayView);return;}
    if(selection!=='today'){showRolling();return;}
    if(host.dataset.endEvent===String(event)&&activeSelection==='today')return;
  }
  const groups=history?.groups || [], last=groups.at(-1)?.at(-1);
  const recorded=last && method==='range_midpoint_v1' && history.last_digest===source.source_sha256 && history.last_captured_at===source.captured_at &&
    last.every((v,i)=>v===point[i]);
  const recordedGroups=recorded?groups:groups.map(g=>g.filter(p=>p[0]<stamp&&p[4]<event)).filter(g=>g.length);
  // A newer headline can extend the hourly preview without creating a fictitious recorder break.
  // Conflicting or out-of-order publications remain isolated until the recorder confirms them.
  if(!recorded&&last&&(last[0]>=stamp||last[4]>=event||stamp-last[0]>=660000))point[6]=false;
  const visible=recorded ? [...groups.slice(0,-1),[...groups.at(-1).slice(0,-1),point]] : [...recordedGroups,[point]];
  let coverage=tracksMeter?history?.capture_coverage:null;
  const partialCoverage=tracksMeter&&(!coverage||reply?.edges.length)?dialCoverage(latest.movement,event,stamp,estimate):null;
  if(partialCoverage&&reply){
    partialCoverage.edges=reply.edges;
    partialCoverage.gaps=partialCoverage.gaps.filter(([a,b])=>!reply.joins.some(j=>j[0]===a&&j[1]===b));
    // An independent recorder can also establish an interruption.
    for(const gap of coverage?.gaps||[])if(!partialCoverage.gaps.some(([a,b])=>a===gap[0]&&b===gap[1]))partialCoverage.gaps.push(gap);
    partialCoverage.gaps.sort((a,b)=>a[0]-b[0]);
  }
  const dialFrom=latest.movement?.dial_from, tail=latest.movement?.points?.at(-1);
  if(coverage&&dialFrom&&tail?.[2]===event&&tail[0]===stamp&&tail[1]===estimate&&
     dialFrom[0]<=coverage.through[0]&&dialFrom[1]<=coverage.through[1]&&
     coverage.through[0]<event&&coverage.through[1]<stamp){
    coverage={...coverage,through:[event,stamp]};
  }
  const dialGaps=tracksMeter?latest.movement?.dial_gaps:null;
  let evidenceGaps=coverage?.gaps||[];
  if(!partialCoverage&&Array.isArray(dialGaps)&&dialGaps.length&&dialGaps.every(g=>
    Array.isArray(g)&&g.length===2&&g.every(Number.isSafeInteger)&&g[0]<g[1])){
    const combined=[];
    for(const [start,end] of [...evidenceGaps,...dialGaps].sort((a,b)=>a[0]-b[0])){
      const prior=combined.at(-1);
      if(prior&&start<=prior[1])prior[1]=Math.max(prior[1],end);
      else combined.push([start,end]);
    }
    evidenceGaps=combined;
    if(coverage)coverage={...coverage,gaps:combined};
  }
  if(partialCoverage){
    coverage=partialCoverage;
    evidenceGaps=partialCoverage.gaps;
  }
  const gaps=tracksMeter?evidenceGaps.filter(([a,b])=>a<stamp&&b>a).map(([a,b])=>[a,Math.min(b,stamp)]):recordedGroups.slice(1).map((group,i)=>[recordedGroups[i].at(-1)[0],group[0][0]]);
  let movement=null, midnight=history?.midnight, handoff=null;
  if(tracksMeter){
    const archive=latest.movement, tail=archive?.points?.at(-1);
    if(tail?.[2]===event&&tail[0]===stamp&&tail[1]===estimate){
      const prefix=history?.meter_prefix, first=archive.points[0];
      if(prefix?.points?.length && prefix.anchor?.every((v,i)=>v===first[i]) && prefix.anchor.length===3 &&
          prefix.points.at(-1)[0]<first[0] && prefix.points.at(-1)[2]<first[2]){
        movement=prefix.points.concat(archive.points);
        if(prefix.offset)handoff=first[0];
      }else movement=archive.points;
      midnight=midnight??archive.midnight;
    }else movement=[[stamp,estimate,event,0]];
  }
  if(partialCoverage?.edges&&movement===latest.movement.points){
    const extra=[];
    for(const e of partialCoverage.edges){
      if(!Array.isArray(e.point)||e.point.length!==4)continue;
      const i=movement.findIndex(p=>p[2]===e.start[0]&&p[0]===e.start[1]),a=movement[i],b=movement[i+1];
      const [t,value,id,group]=e.point;
      if(a&&b&&b[2]===e.until?.[0]&&b[0]===e.until[1]&&t===e.end[1]&&id===e.end[0]&&
         a[0]<t&&t<b[0]&&a[2]<id&&id<b[2]&&a[1]<=value&&value<=b[1]&&Number.isSafeInteger(group))
        extra.push(e.point);
    }
    if(extra.length){
      const all=[...movement,...extra].sort((a,b)=>a[2]-b[2]);
      if(dialCoverage({...latest.movement,points:all},event,stamp,estimate)){
        movement=all;
        partialCoverage.extra=new Set(extra.map(p=>p[2]));
      }
    }
  }
  dayView={visible,midnight,stamp,event,zone,day,key,gaps,movement,coverage,partialCoverage,historyStatus:saved?.status};
  if(calendar){showSummary(dayView);return;}
  if(selection!=='today'){showRolling();return;}
  activeSelection='today';host.dataset.endEvent=String(event);host.dataset.endTime=source.captured_at;
  $('day-history-status').textContent=[handoff!=null?'Estimate basis changed at '+clock(handoff,zone):
    partialCoverage&&dialFrom[1]>midnight?'Coverage starts at '+clock(dialFrom[1],zone):'',
    latest.savedOnly?'Last saved · '+clock(stamp,zone):saved?.status==='unavailable'?'Saved history · refresh delayed':''].filter(Boolean).join(' · ');
  const hourly=new Map();
  const exactMs=t=>!/[1-9]/.test((/\.(\d+)/.exec(t)?.[1]||'').slice(3));
  for(const b of periods?.periods?.['24']?.bins||[]){
    const range=pair(b.lower,b.upper);
    // Clock bins start on exact local hours; the two outer partials may have microseconds.
    if(range&&exactMs(b.start)&&(b.end===source.captured_at||exactMs(b.end))){
      hourly.set(Date.parse(b.start),{end:Date.parse(b.end),range});
    }
  }
  const firstShown=partialCoverage?.first[1]??midnight??stamp;
  drawDay(visible,firstShown,zone,key,loading?'loading':null,midnight,recentWindow,null,gaps,hourly,movement,coverage);

}
async function day(daily,headline,recent){
  if(calendar?.pinned&&headline?.source&&Date.parse(headline.source.captured_at)!==calendar.end){
    if(calendar.data?.registerProfile?.points.length)showSummary(dayView);
    return;
  }
  const key=headline?.source&&daily?.before&&daily.after&&daily.through&&daily.day===headline.day&&daily.timezone===headline.zone ? JSON.stringify([daily.day,daily.timezone,daily.through.camera,daily.through.format_id,
    daily.before.source_sha256,daily.after.source_sha256,daily.before.event_id,daily.before.captured_at,daily.after.event_id,daily.after.captured_at]) : '';
  const sameSaved=!!headline?.source&&lastRangeSource?.day===headline.day&&lastRangeSource.zone===headline.zone&&
    lastRangeSource.event===headline.source.event_id&&lastRangeSource.time===headline.source.captured_at&&lastRangeSource.digest===headline.source.source_sha256;
  if((key&&key!==identity)||(!key&&!headline?.source)){
    identity=key;generation++;saved=null;pending=false;due=0;lastRangeSource=null;
    $('day-history-status').textContent='';
  }
  if(key)lastRangeSource={day:daily.day,zone:daily.timezone,event:daily.through.event_id,time:daily.through.captured_at,digest:daily.through.source_sha256};
  latest=headline && {...headline,savedOnly:daily?.historical_only===true,historyCompatible:Boolean(key)||sameSaved,sameDailyBounds:Boolean(key) && (headline.method==='nominal_meter_movement_v1' || headline.method==='range_midpoint_v1' && !['stale','partial_coverage'].includes(headline.status)) &&
    daily?.status!=='stale' && daily.through.event_id===headline.source.event_id && daily.through.source_sha256===headline.source.source_sha256 &&
    daily.through.captured_at===headline.source.captured_at};
  if(calendar&&(calendar.status==='loading'||calendar.data?.registerProfile?.points.length)){showDay();return;}
  requestTracked(headline);
  recentWindow=null;
  // Accept the other published range only when its final source is also the
  // headline's exact event. Preserve microsecond ordering at slot boundaries.
  if(headline?.source&&recent?.through?.event_id===headline.source.event_id&&recent.through.source_sha256===headline.source.source_sha256&&
     recent.through.captured_at===headline.source.captured_at&&recent.timezone===headline.zone&&
     recent.hour?.through?.event_id===recent.through.event_id&&recent.hour.through.source_sha256===recent.through.source_sha256&&
     recent.hour.through.captured_at===recent.through.captured_at&&recent.hour.lower!=null&&recent.hour.upper!=null&&
     String(recent.hour.lower).trim()&&String(recent.hour.upper).trim()){
    const ms=s=>Date.parse(s)+Number((/\.(\d+)/.exec(s)?.[1]||'').padEnd(6,'0').slice(3,6))/1000;
    const fields=[recent.hour,...recent.quarters].map(q=>({start:ms(q.start.captured_at),end:ms(q.through.captured_at),low:Number(q.lower),high:Number(q.upper)}));
    if(fields.every(q=>Number.isFinite(q.low)&&Number.isFinite(q.high)&&q.low>=0&&q.low<=q.high&&q.start<q.end)){
      // The chart endpoint represents the same measured instant, including its
      // fractional millisecond. Use its plotted coordinate for this comparison.
      for(const q of fields)if(q.end===fields[0].end)q.end=Date.parse(headline.source.captured_at);
      recentWindow=fields;
    }
  }
  const newerCoverage=selection==='today' && saved?.capture_coverage && saved.status==='ready' &&
    headline?.movement?.points?.at(-1)?.[2]>saved.capture_coverage.through[0] && Date.now()-lastAttempt>=30000;
  if(!key||pending||Date.now()<due&&!newerCoverage){showDay();return;}
  lastAttempt=Date.now();
  const current=generation;pending=true; showDay();
  try{
    const res=await fetch('api/gas-trend',{cache:'no-store',signal:AbortSignal.timeout(6000)});
    if(!res.ok)throw Error('history');
    const data=await res.json();
    if(current!==generation)return;
    if(JSON.stringify(data.identity)===key && Array.isArray(data.groups)&&(data.groups.length||!saved?.groups?.length)){
      saved={...data,revision:Date.now()};
    }else saved={...saved,status:data.status==='loading'?'loading':'unavailable'};
    due=Date.now()+(data.refreshing||data.status==='loading'?3000:data.status==='ready'?120000:30000);
  }catch{
    if(current!==generation)return;
    saved={...saved,status:'unavailable'};due=Date.now()+30000;
  }finally{
    if(current===generation){pending=false;showDay();}
  }
}

// Bound changes in the saved daily total at both edges of each rolling interval.
// An interval extending before this calendar day has no same-day baseline.
function dailyWindow(view,hours){
  const end=view.stamp,start=end-hours*3600000,minutes=hours===1?15:hours===6?30:60;
  const points=view.visible.flat().filter(p=>p[2]!=null&&p[3]!=null&&(p[5]!=='Partial coverage'||p[6]===true));
  if(!points.length||view.midnight==null)return null;
  const times=points.map(p=>p[0]),lower=[],upper=[];
  for(let i=0;i<points.length;i++)lower[i]=Math.max(i?lower[i-1]:0,points[i][2]);
  for(let i=points.length-1;i>=0;i--)upper[i]=Math.min(upper[i+1]??Infinity,points[i][3]);
  function boundary(t){
    if(t===view.midnight)return [0,0];
    if(t<view.midnight||t<times[0]||t>times.at(-1))return null;
    let l=0,r=times.length;
    while(l<r){const i=(l+r)>>1;if(times[i]<t)l=i+1;else r=i;}
    // Recorder timestamps are millisecond-truncated; only the final publication is exact.
    const low=t===end&&times[l]===t?lower[l]:lower[l-1]??0;
    return low<=upper[l]?[low,upper[l]]:null;
  }
  const delta=(a,b)=>a&&b&&a[0]<=b[1]?[Math.max(0,cents(b[0],'floor')-cents(a[1],'ceil'))/100,
    (cents(b[1],'ceil')-cents(a[0],'floor'))/100]:null;
  const cuts=[start],step=minutes*60000;
  // Local minute alignment also handles half-hour DST transitions.
  let t=start+(step-((start+offsetAt(start,view.zone))%step));
  while(t<end){
    const remainder=(t+offsetAt(t,view.zone))%step;
    if(!remainder)cuts.push(t);
    t+=step-remainder;
  }
  cuts.push(end);
  const origin=boundary(start),bins=[];
  let left=origin;
  for(let i=1;i<cuts.length;i++){
    const right=boundary(cuts[i]),use=delta(left,right),total=delta(origin,right);
    bins.push({start:cuts[i-1],end:cuts[i],lower:use?.[0],upper:use?.[1],total_lower:total?.[0],total_upper:total?.[1]});
    left=right;
  }
  return {start,end,minutes,bins};
}
const asTime=t=>typeof t==='number'?t:Date.parse(t);
const pair=(lo,hi)=>lo!=null&&hi!=null&&Number.isFinite(+lo)&&Number.isFinite(+hi)&&+lo>=0&&+lo<=+hi?[+lo,+hi]:null;
// When bounded intervals predate this capture session, show only the change
// between real measurements inside the selected window. A partial first hour
// has no implied opening value at the window boundary.
function showTrackedWindow(view,hours,key){
  const end=view.stamp,start=end-hours*3600000;
  const points=view.movement.filter(p=>p[0]>=start);
  const host=$('day-curve');
  if(points.length<2){
    delete host.dataset.endTime;delete host.dataset.endEvent;
    drawDay(null,null,null,null,'Only one saved reading in this window');
    return;
  }
  const first=points[0],movement=points.map(([t,value,event,group])=>
    [t,(Math.round(value*100)-Math.round(first[1]*100))/100,event,group]);
  const stops=movement.map(([to,value,id])=>({from:null,to,point:[to,value,null,null,id]}));
  const gaps=view.coverage.gaps.filter(([a,b])=>a<end&&b>first[0]);
  host.dataset.endTime=latest.source.captured_at;host.dataset.endEvent=String(view.event);
  $('day-history-status').textContent=number.format(movement.at(-1)[1])+' ft³ tracked · '+clockSpan(first[0],end,view.zone);
  drawDay([],start,view.zone,key,null,view.midnight,null,stops,gaps,null,movement,view.coverage);
}
let rollingDrawKey='';
function showRolling(){
  if(calendar){showSummary(dayView);return;}
  const host=$('day-curve'),hours=Number(selection);
  const selected=rolling?.periods?.[selection];
  const newerDay=selected&&rolling.compatibleWithDay&&rolling.notice==='Last saved'&&dayView?.stamp>asTime(selected.end)&&
    dayView.midnight!=null&&dayView.stamp-hours*3600000>=dayView.midnight;
  const key=JSON.stringify([selection,selected?rolling.key:null,selected?rolling.notice:null,dayView?.key]);
  if(key===rollingDrawKey)return;
  rollingDrawKey=key;activeSelection=selection;
  const lastEnd=selected?asTime(selected.end):null;
  const staleWindow=dayView&&lastEnd!=null&&
    (lastEnd<=dayView.stamp-hours*3600000||lastEnd<dayView.coverage?.first[1]);
  let period=staleWindow?null:selected;
  let useSaved=!!period;
  if(!period||newerDay){
    const current=dayView&&dailyWindow(dayView,hours);
    if(current&&(!period||current.bins.every(b=>pair(b.total_lower,b.total_upper)))){
      period=current;
      useSaved=false;
      // Only interval amounts share a baseline across shifted windows. A prefix
      // measured from the previous window's start cannot constrain today's prefix.
      if(selected&&rolling.compatibleWithDay){
        const matches=new Map(selected.bins.map(b=>[asTime(b.start),b]));
        for(const bin of period.bins){
          const other=matches.get(bin.start);
          if(!other||asTime(other.end)!==bin.end||!pair(other.lower,other.upper))continue;
          const lo=Math.max(bin.lower??0,+other.lower),hi=Math.min(bin.upper??Infinity,+other.upper);
          bin.lower=lo<=hi?lo:null;bin.upper=lo<=hi?hi:null;
        }
      }
    }
  }
  if(dayView?.movement&&dayView.partialCoverage&&!useSaved&&!period?.bins.some(b=>pair(b.total_lower,b.total_upper)||pair(b.lower,b.upper))){
    showTrackedWindow(dayView,hours,key);return;
  }
  const zone=useSaved?rolling.zone:dayView?.zone;
  if(!period?.bins?.length){
    delete host.dataset.endEvent;delete host.dataset.endTime;
    drawDay(null,null,null,null,'No saved readings for this window');return;
  }
  const start=asTime(period.start),end=asTime(period.end);
  const event=useSaved?rolling.through:latest.source;
  host.dataset.endTime=event.captured_at;host.dataset.endEvent=event.event_id;
  const lastSaved=useSaved&&rolling.notice==='Last saved';
  const status=useSaved?rolling.notice: start<dayView.midnight?'Partial':'';
  const date=lastSaved?new Intl.DateTimeFormat(undefined,{timeZone:zone,month:'short',day:'numeric'}).format(end):'';
  $('day-history-status').textContent=[status,date,clockSpan(start,end,zone)].filter(Boolean).join(' · ');
  const runs=[],stops=[];
  let run=null;
  for(const bin of period.bins){
    const from=asTime(bin.start),to=asTime(bin.end),range=pair(bin.lower,bin.upper),total=pair(bin.total_lower,bin.total_upper);
    const p=total?[to,(total[0]+total[1])/2,...total,to===end?event.event_id:null]:null;
    if(p){
      if(!run||!range){
        run=from===start&&range?[[start,0,0,0,null]]:[];
        runs.push(run);
      }
      run.push(p);
    }
    if(!p||!range)run=null;
    stops.push({from,to,point:p,range,low:bin.lower});
  }
  const gaps=dayView?.zone===zone?dayView.gaps.filter(([a,b])=>a<end&&b>start).map(([a,b])=>[Math.max(start,a),Math.min(end,b)]):[];
  drawDay(runs,start,zone,key,null,null,null,stops,gaps);
}
function period(selectionValue,data){
  const next=['1','6','12','24'].includes(selectionValue)?selectionValue:'today';
  const changed=selection!==next,previousKey=rolling?.key,wasCompatible=rolling?.compatibleWithDay;
  if(changed && browsing){
    const windows=periodWindows(browsing.hourly,browsing.anchor,next);
    const window=windows.find(w=>w.start<browsing.end && browsing.end<=w.end) || windows.at(-1);
    selectWindow(window,windows,browsing.hourly,browsing.anchor,next);
  }
  selection=next;rolling=data;
  if(changed)try{sessionStorage.setItem(scaleKey,next);}catch{}
  if(changed&&calendar?.status==='loading'&&!browsing)stageWindow(calendar);
  for(const button of $('gas-scales').querySelectorAll('[data-scale]'))
    button.setAttribute('aria-pressed',String(next===button.dataset.scale));
  if(changed)requestDetail();
  if(selection==='today'){
    if(changed||previousKey!==data?.key||wasCompatible!==data?.compatibleWithDay){rollingDrawKey='';showDay();}
  }else showRolling();
}
// The hourly snapshot contains up to 25 hours. Offer windows that actually
// intersect saved history. Pin the same snapshot while the reader browses.
function periodWindows(hourly,anchor,value){
  const {zone,midnight,data}=hourly;
  const close=completedTick(anchor,zone,rateMinutes(value));
  const starts=[...(data?.hours||[]).map(q=>q.start),...(data?.partialHours||[]).map(q=>q.start),...(data?.dailyHours||[]).map(p=>p[0]),
    ...(data?.offsets||[]).map(p=>p.time),...(data?.groups||[]).filter(g=>g.length).map(g=>g[0][0])];
  const earliest=Math.min(close,...starts);
  if(value==='today'){
    const opening=localOpening(anchor-1,zone);
    const days=[{start:opening,end:anchor}];
    for(let end=opening;end>earliest;){
      const start=localOpening(end-1,zone);
      days.push({start,end});
      end=start;
    }
    return days;
  }
  const span=Number(value)*hourMs,windows=[];
  for(let end=close;end>=earliest;end-=span)windows.push({start:end-span,end});
  return windows;
}
function selectWindow(chosen,windows,hourly,anchor,value){
  const old=browsing;
  visibleSummary=null;
  browsing=null;
  if(!chosen || hourly===calendar && chosen.end===windows[0].end && chosen.start===windows[0].start)return;
  let fine=null;
  if(rateMinutes(value)===10){
    const span=600000;
    const profile=hourly.data?.registerProfile;
    const known=new Set((profile?.rateIntervals??[]).filter(([a,b])=>b-a===span).map(([,b])=>b));
    if(!profile || Array.isArray(profile.rateIntervals) &&
       chartBoundaries(chosen.start,chosen.end,10,hourly.zone).some(t=>!known.has(t))){
      const previous=old?.fine??detail;
      fine=previous?.zone===hourly.zone && previous.status!=='unavailable' &&
        chosen.end<=previous.end && chosen.start-span>=completedTick(previous.end,hourly.zone,10)-2*hourMs
        ?previous:loadCalendar(chosen.end,hourly.zone,10);
    }
  }
  browsing={...chosen,hourly,anchor,fine,view:hourly===calendar?(old?old.view:dayView):null};
}
let navWindows=[],navKey='',navZone='';
function movePeriod(index,returnFocus=false){
  const chosen=navWindows[index];
  if(!chosen)return;
  selectWindow(chosen,navWindows,browsing?.hourly??calendar,browsing?.anchor??calendarStamp,selection);
  closePicker(returnFocus);
  if(!browsing)requestDetail();
  showSummary(dayView);
}
function windowLabel(w){
  const fmt=new Intl.DateTimeFormat(undefined,{timeZone:navZone,month:'short',day:'numeric'});
  if(fmt.format(w.start)!==fmt.format(w.end))
    return fmt.format(w.start)+' '+clock(w.start,navZone)+' – '+fmt.format(w.end)+' '+clock(w.end,navZone);
  return clockSpan(w.start,w.end,navZone);
}
function dateLabel(t){
  return new Intl.DateTimeFormat(undefined,{timeZone:navZone,weekday:'long',month:'short',day:'numeric'}).format(t);
}
function updateNavigation(hourly,start,end){
  const anchor=browsing?.anchor??calendarStamp;
  const windows=periodWindows(hourly,anchor,selection);
  const key=JSON.stringify([selection,start,end,hourly.zone,windows]);
  if(key===navKey&&!$('gas-period-row').hidden)return;
  navKey=key;navZone=hourly.zone;navWindows=windows;
  $('gas-jump').disabled=false;
  $('gas-period-row').hidden=false;
  const index=periodIndex();
  $('gas-previous').disabled=index>=windows.length-1;
  $('gas-next').disabled=!browsing||index===0;
  $('gas-latest').hidden=!browsing;
  $('gas-period-day').textContent=dateLabel(selection==='today'?start:end);
  $('gas-period-time').textContent=windowLabel({start,end});
}
function periodIndex(){
  return browsing?navWindows.findIndex(w=>w.start===browsing.start&&w.end===browsing.end):0;
}
function closePicker(returnFocus) {
  $('gas-period-picker').hidden = true;
  $('gas-jump').setAttribute('aria-expanded','false');
  if(returnFocus) $('gas-jump').focus();
}
function openPicker() {
  const index=periodIndex();
  const options = navWindows.map((w,i) => {
    const button = document.createElement('button');
    button.type = 'button';
    const differentDates=dateLabel(navWindows[0].end)!==dateLabel(navWindows.at(-1).end);
    const periodLabel=windowLabel(w);
    button.textContent=selection==='today'?dateLabel(w.start):
      differentDates&&dateLabel(w.start)===dateLabel(w.end)?dateLabel(w.end)+' · '+periodLabel:periodLabel;
    if(index===i) {
      button.setAttribute('aria-current','true');
      const check = document.createElement('span');
      check.setAttribute('aria-hidden','true');
      check.textContent='✓';
      button.append(check);
    }
    button.addEventListener('click',()=>{
      const next=i===0?0:navWindows.findIndex(period=>period.start===w.start&&period.end===w.end);
      if(next>=0)movePeriod(next,true);
    });
    return button;
  });
  $('gas-period-options').replaceChildren(...options);
  $('gas-period-picker').hidden = false;
  $('gas-jump').setAttribute('aria-expanded','true');
  const date=$('gas-history-date');
  const day=new Intl.DateTimeFormat('sv-SE',{timeZone:navZone,year:'numeric',month:'2-digit',day:'2-digit'});
  date.max=day.format(calendarStamp);
  date.value=day.format(browsing?.start??calendarStamp);
  options[index]?.focus();
}
function latestPeriod(){
  browsing=null;visibleSummary=null;navKey='';closePicker(true);
  requestDetail();showSummary(dayView);
}
$('gas-history-date').addEventListener('change',e=>{
  const day=e.target.value;
  if(!/^\d{4}-\d{2}-\d{2}$/.test(day)||day>e.target.max)return;
  if(day===e.target.max){latestPeriod();return;}
  const noon=Date.parse(day+'T12:00:00Z');
  if(!Number.isFinite(noon))return;
  const start=localOpening(noon-offsetAt(noon,navZone),navZone);
  const end=localOpening(start+36*hourMs,navZone);
  // The first photo after midnight brackets the selected day's closing tick.
  const hourly=loadCalendar(Math.min(end+11*60000,calendarStamp),navZone,60);
  const windows=periodWindows(hourly,end,selection);
  selectWindow(windows[0],windows,hourly,end,selection);
  closePicker(true);showSummary(dayView);
});
$('gas-scales').querySelectorAll('[data-scale]').forEach(button=>button.addEventListener('click',()=>{
  const select=$('usage-period');
  select.value=button.dataset.scale;
  select.dispatchEvent(new Event('change'));
}));
$('gas-previous').addEventListener('click',()=>movePeriod(periodIndex()+1));
$('gas-next').addEventListener('click',()=>movePeriod(periodIndex()-1));
$('gas-latest').addEventListener('click',latestPeriod);
$('gas-jump').addEventListener('click',()=>$('gas-period-picker').hidden ? openPicker() : closePicker(true));
document.addEventListener?.('pointerdown',e=>{if(!e.target.closest('.jump')) closePicker(false);});
document.addEventListener?.('focusin',e=>{if(!e.target.closest('.jump')) closePicker(false);});
const row = $('gas-period-row');
row.addEventListener('keydown',e=>{
  if(e.key==='Escape' && !$('gas-period-picker').hidden) {e.preventDefault();closePicker(true);return;}
  if(e.target.id==='gas-history-date')return;
  const n = e.target.closest('#gas-period-options button');
  if(n && ['ArrowUp','ArrowDown'].includes(e.key)) {
    e.preventDefault();
    (e.key==='ArrowUp'?n.previousElementSibling:n.nextElementSibling)?.focus();
  } else if(!n && ['ArrowLeft','ArrowRight'].includes(e.key)) {
    e.preventDefault();
    movePeriod(periodIndex()+(e.key==='ArrowLeft'?1:-1));
    $('gas-jump').focus();
  }
});

// Swipe on the date strip. Touching the plot still inspects readings.
let gesture = null, suppressClick = false;
row.addEventListener('pointerdown',e=>{
  suppressClick = false;
  if(e.isPrimary && e.pointerType==='touch' && !e.target.closest('#gas-period-picker'))
    gesture={id:e.pointerId,x:e.clientX,y:e.clientY};
});
row.addEventListener('pointercancel',()=>{gesture=null;});
row.addEventListener('pointerup',e=>{
  if(!gesture || gesture.id!==e.pointerId) return;
  const dx=e.clientX-gesture.x,dy=e.clientY-gesture.y;
  gesture=null;
  if(Math.abs(dx)<45 || Math.abs(dx)<Math.abs(dy)*1.5) return;
  suppressClick=true;
  movePeriod(periodIndex()+(dx>0?1:-1));
});
row.addEventListener('click',e=>{
  if(suppressClick) {suppressClick=false;e.preventDefault();e.stopImmediatePropagation();}
},true);

function registerHeadline(absolute,zone){
  const profile=cardCalendar?.data?.registerProfile;
  if(!profile?.registerHead||zone!==cardCalendar.zone)return null;
  const t=Date.parse(absolute?.measured_at),value=Number(absolute?.value_ft3);
  if(!Number.isFinite(t)||!Number.isFinite(value)||absolute.method!=='photo_anchored_fine_dial')return null;
  const last=profile.points.at(-1),base=profile.openings[localOpening(t,zone)];
  const [at,raw,event,digest,level]=profile.registerHead;
  if(!base||base[3]!==last[4]||t<at||value<raw||t===at&&(absolute.event_id!==event||absolute.source_sha256!==digest))return null;
  const next=level+(value-raw);
  if(next<base[0]||t>at&&(absolute.lower_ft3!=null&&next<Number(absolute.lower_ft3)||
    absolute.upper_ft3!=null&&next>Number(absolute.upper_ft3)))return null;
  return {total:next-base[0],partial:base[4],reconciled:Math.abs(next-value)>.011};
}
window.AIEdgeCharts={day,period,setCalendar,registerHeadline,get hourly(){return !!calendar;},
  get loadingWindow(){return calendar?.status==='loading'&&!calendar.historyStarted;}};
})();
