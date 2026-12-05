import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useSearchParams } from 'react-router';
import { CityScene, type CityPlaybackState, type SceneStats } from './CityScene';
import { activityForCity, projectCity, type CityInstance } from './cityProjection';
import { UrbanDevelopment, type CityProposal } from './UrbanDevelopment';
import { CityControls } from './CityControls';
import './city.css';
import { normalizeCityCamera3d } from '../lib/cityCamera3d.js';
import type { ObserverViewState } from '../app/observerViewState';

type Props={envelope:unknown;snapshot:unknown;runId:string;tick:string;status:string;stale:boolean;loading:boolean;error:string;onFallback:()=>void;embedded?:boolean;visibleAgentIds?:number[];selectedAgentId?:number|null;onSelect?:(patch:any)=>void;onOpenEvidence?:()=>void;followId?:number|null;proposal?:CityProposal;observerState?:ObserverViewState;deltaOverlay?:Record<string,'improved'|'distressed'|'unchanged'>|null};
export default function CityViewport({envelope,snapshot,runId,tick,status,stale,loading,error,onFallback,embedded=false,visibleAgentIds,selectedAgentId,onSelect,onOpenEvidence,followId,proposal,observerState,deltaOverlay=null}:Props){
  const location=useLocation();
  const host=useRef<HTMLDivElement>(null),scene=useRef<CityScene|null>(null);
  const [params,setParams]=useSearchParams();
  const [graphicsError,setGraphicsError]=useState(''),[ready,setReady]=useState(false);
  const [layer,setLayer]=useState('all'),[region,setRegion]=useState('all'),[search,setSearch]=useState('');
  const preview=useCallback((proposal:CityProposal)=>scene.current?.preview(proposal),[]);
  const [stats,setStats]=useState<SceneStats|null>(null);
  const [playback,setPlayback]=useState<CityPlaybackState>({playing:false,speed:1,phase:'',movers:0,available:0,blocked:0,reduced:false});
  const pickRef=useRef<(key:string)=>void>(()=>{});
  const cameraChangeRef=useRef<(value:string)=>void>(()=>{});
  const displayState=embedded?observerState:undefined;
  const cameraBookmark=normalizeCityCamera3d(displayState?displayState.camera3d:params.get('camera3d'));
  cameraChangeRef.current=(value:string)=>{
    if(value===cameraBookmark&&!(displayState?displayState.follow:params.has('follow')))return;
    if(embedded&&onSelect){onSelect({camera3d:value,follow:null});return;}
    const next=new URLSearchParams(params);next.set('camera3d',value);next.delete('follow');setParams(next);
  };
  const parsed=useMemo(()=>{try{return {city:envelope?projectCity(envelope):null,error:''};}catch(e){return {city:null,error:e instanceof Error?e.message:'Invalid city data.'};}},[envelope]);
  const city=parsed.city;
  const firm=displayState?displayState.firm:params.get('firm');
  const place=displayState?displayState.place:params.get('place');
  const institution=displayState?displayState.institution:params.get('institution');
  const selectedType=embedded?(firm!=null?'firm':place!=null?'place':institution?.startsWith('bank:')?'bank':'agent'):params.get('cityType')||'agent';
  const selectedId=embedded?Number(firm||place||institution?.split(':')[1]||selectedAgentId):Number(params.get('cityEntity')||params.get('agent'));
  const selected=city?.instances.find(i=>i.entityType===selectedType&&i.entityId===selectedId)||null;
  const visible=useMemo(()=>city?.instances.filter(i=>(layer==='all'||i.entityType===layer)&&(region==='all'||String(i.regionId)===region)
    &&(!embedded||i.entityType!=='agent'||!visibleAgentIds||visibleAgentIds.includes(i.entityId))
    &&(!search||`${i.name} ${i.entityType} ${i.entityId}`.toLowerCase().includes(search.toLowerCase())))||[],[city,layer,region,search,embedded,visibleAgentIds]);
  const events=useMemo(()=>city?activityForCity(city,snapshot):[],[city,snapshot]);
  const historical=tick!=='live';
  const running=!historical&&!stale&&status==='running';
  pickRef.current=(key:string)=>{
    const item=city?.instances.find(i=>i.key===key);if(!item)return;
    if(embedded&&onSelect){onSelect(item.entityType==='bank'?{institution:`bank:${item.entityId}`}:{[item.entityType]:item.entityId});return;}
    const next=new URLSearchParams(params);next.set('cityType',item.entityType);next.set('cityEntity',String(item.entityId));
    if(item.entityType==='agent')next.set('agent',String(item.entityId));else next.delete('agent');
    setParams(next,{replace:true});
  };
  useEffect(()=>{
    if(!host.current)return;
    let instance:CityScene|undefined;
    try{
      instance=new CityScene(host.current,key=>pickRef.current(key),()=>setReady(true),setGraphicsError,value=>{
        setStats(previous=>previous&&previous.calls===value.calls&&previous.triangles===value.triangles&&previous.geometries===value.geometries&&previous.textures===value.textures?previous:value);
      },value=>cameraChangeRef.current(value),setPlayback);
      scene.current=instance;
    }catch(e){setGraphicsError('3D graphics are unavailable on this device. The 2D atlas remains available.');}
    return()=>{instance?.dispose();scene.current=null;};
  },[]);
  useEffect(()=>{if(city)scene.current?.update(city,visible,selected?.key||null,events,running,deltaOverlay);else scene.current?.clear();},[city,visible,selected?.key,events,running,deltaOverlay]);
  // Back can cancel an uncommitted router transition after the scene already
  // moved. Reapply on navigation even when the bookmark string is unchanged.
  useEffect(()=>{scene.current?.restoreCamera(cameraBookmark);},[cameraBookmark,ready,location]);
  useEffect(()=>{scene.current?.follow(followId&&selected?.entityType==='agent'&&selected.entityId===followId?selected.key:null);},[city,selected?.key,followId,ready,location]);
  useEffect(()=>{if(embedded)scene.current?.preview(proposal||null);},[embedded,proposal,ready]);
  const evidenceUrl=(item:CityInstance)=>{
    const scope=new URLSearchParams();if(params.get('fork'))scope.set('fork',params.get('fork')!);if(historical)scope.set('tick',tick);
    let path=item.entityType==='agent'?`people/${item.entityId}`:item.entityType==='firm'?`organizations/firm/${item.entityId}`:item.entityType==='bank'?`organizations/bank/${item.entityId}`:'world';
    if(item.entityType==='place')scope.set('place',String(item.entityId));
    return `/runs/${encodeURIComponent(runId)}/${path}?${scope}`;
  };
  const eventUrl=(id:number)=>{const q=new URLSearchParams();q.set('event',String(id));if(historical)q.set('tick',tick);if(params.get('fork'))q.set('fork',params.get('fork')!);return `/runs/${encodeURIComponent(runId)}/investigations?${q}`;};
  const failure=error||parsed.error||graphicsError;
  useEffect(()=>{scene.current?.allowPlayback(!failure&&!stale&&!loading);},[failure,stale,loading]);
  const persistCamera=()=>{const value=scene.current?.cameraState();if(value)cameraChangeRef.current(value);};
  const camera=(action:Parameters<CityScene['cameraAction']>[0])=>{scene.current?.cameraAction(action);persistCamera();};
  const focusSelection=()=>{if(selected){scene.current?.focus(selected.key);persistCamera();}};
  const playbackControls = <div className="city3d-playback" role="group" aria-label="3D recorded day playback">
      <div className="city3d-playback-controls">
        <button disabled={!ready||!!failure||stale||loading||!playback.movers} aria-pressed={playback.playing}
          onClick={()=>scene.current?.playback(!playback.playing)}>{playback.playing?'Pause recorded day':'Play recorded day'}</button>
        <button disabled={!ready||!!failure||!playback.available} onClick={()=>scene.current?.playback(false,playback.speed,true)}>Restart day</button>
        <label>Playback speed<select aria-label="Playback speed" value={playback.speed} onChange={e=>scene.current?.playback(playback.playing,Number(e.target.value))}>
          {[.5,1,2,4].map(speed=><option key={speed} value={speed}>{speed}×</option>)}</select></label>
        <span>{playback.movers?`${playback.phase} · ${playback.movers} moving citizens`:'No complete moving itineraries for this day'}</span>
      </div>
      <p>{playback.reduced?'Reduced motion: outside-place positions change in steps. ':'Citizens follow illustrative roads between recorded places. '}
        World time stays fixed. Incomplete itineraries stay still.
        {playback.blocked>0&&` ${playback.blocked} citizens have no safe road connection and stay still.`}</p>
    </div>;
  return <section className={'city3d'+(embedded?' city3d--embedded':'')} aria-label="Manyworld 3D city">
    {!embedded&&<header className="city3d-heading"><div><p>MANYWORLD / CITY 3D</p><h2>A city with an economy.</h2></div>
      <div className="city3d-state"><strong>{historical?'Historical':stale?'Stale':status||'Connecting'}</strong><span>Tick {city?.envelope.tick??'—'} · {city?.instances.filter(i=>i.entityType==='agent').length??0} visible agents</span></div></header>}
    {!embedded&&<div className="city3d-toolbar" role="group" aria-label="City layers">
      <label>Show<select value={layer} onChange={e=>setLayer(e.target.value)}><option value="all">Everything</option><option value="place">Places</option><option value="firm">Businesses</option><option value="agent">Citizens</option><option value="bank">Banks</option></select></label>
      <label>District<select value={region} onChange={e=>{setRegion(e.target.value);if(e.target.value!=="all")scene.current?.focusRegion(Number(e.target.value));else camera("reset");}}><option value="all">All regions</option>{city?.regions.map(r=><option key={r.id} value={r.id}>{r.name}</option>)}</select></label>
      <label className="city3d-search">Find an entity<input aria-label="Search city" value={search} onChange={e=>setSearch(e.target.value)} placeholder="Name or ID" maxLength={100}/></label>
      <button onClick={()=>{setSearch('');setRegion('all');setLayer('all');camera('reset');}}>Reset view</button>
      {city?.instances.some(i=>i.provenance==='derived')&&<button onClick={()=>scene.current?.fitVisible(true)}>Find unlocated entities</button>}
    </div>}
    {embedded&&<div className="city3d-district">
      <div className="city3d-district-heading"><span>District preview</span><strong>{historical?'Historical':stale?'Stale':status||'Connecting'} · Day {city?.envelope.tick??'—'}</strong></div>
      <p className="city3d-invitation">Follow a citizen through the recorded day, or select a building to inspect its evidence.</p>
      {!city?.instances.some(i=>i.provenance==='observed')&&<p className="city-capability-note">This run has no recorded place coordinates. Positions below are display slots. Use the activity feed to follow what agents did.</p>}
    </div>}
    {!embedded&&playbackControls}
    <div className="city3d-layout">
      <div className="city3d-field">
        <p className="city3d-gesture-help">Drag to move · Right-drag to rotate · Scroll or pinch to zoom</p>
        <div className="city3d-canvas" ref={host} data-testid="city-canvas" data-ready={ready?'true':'false'} aria-busy={!ready||loading}/>
        {(loading||!ready)&&!failure&&<div className="city3d-message" role="status">{loading?'Reading committed city state…':'Loading Blender city assets…'}</div>}
        {failure&&<div className="city3d-message" role="alert"><strong>{failure}</strong><button onClick={onFallback}>Use 2D atlas</button></div>}
        {!loading&&ready&&!failure&&!visible.length&&<div className="city3d-message" role="status">{city?.instances.length?'No entities match these filters.':'No city entities are available in this projection.'}</div>}
        {embedded&&playbackControls}
        <div className="city3d-camera" role="group" aria-label="Camera controls">
          <button onClick={()=>camera('in')} aria-label="Zoom in">+</button><button onClick={()=>camera('out')} aria-label="Zoom out">−</button>
          <button onClick={()=>camera('left')} aria-label="Rotate left">↶</button><button onClick={()=>camera('right')} aria-label="Rotate right">↷</button>
          <button onClick={()=>camera('north')} aria-label="Pan north">↑</button><button onClick={()=>camera('south')} aria-label="Pan south">↓</button>
          <button onClick={()=>camera('west')} aria-label="Pan west">←</button><button onClick={()=>camera('east')} aria-label="Pan east">→</button>
        </div>
        <div className="city3d-legend">{deltaOverlay?<><span><i className="city3d-blue"/>Selected</span><span><i className="city3d-green"/>Improved / survived</span><span><i className="city3d-red"/>Distressed / failed</span><span>Gray: unchanged across timelines</span></>:<><span><i className="city3d-blue"/>Selected</span><span><i className="city3d-green"/>Completed</span><span><i className="city3d-red"/>Rejected / cancelled</span><span>Amber: pending · Gray: recorded</span></>}</div>
        {embedded&&<div className="city3d-focus">
          <button disabled={!selected||!ready||Boolean(failure)} onClick={focusSelection}>Focus {selected?.name||'selection'}</button>
          {!!city?.regions.length&&<button onClick={()=>{scene.current?.focusRegion(city.regions[0].id);persistCamera();}}>District overview</button>}
          <button onClick={()=>camera('reset')}>Show all</button>
          {onOpenEvidence&&<button className="city3d-inspect" onClick={onOpenEvidence}>Selected evidence ↓</button>}
        </div>}
      </div>
      {!embedded&&<aside className="city3d-inspector" aria-label="City entity inspector">
        <p className="city3d-kicker">SELECT & EXPLORE</p>
        {selected?<><h3>{selected.name}</h3><p>{selected.entityType} #{selected.entityId} · {selected.kind.replaceAll('_',' ')}</p>
          <dl><div><dt>Location</dt><dd>{selected.provenance==='observed'?'Recorded place coordinates':'Derived display slot'}</dd></div>
          <div><dt>Region</dt><dd>{city?.regions.find(r=>r.id===selected.regionId)?.name||'Unassigned'}</dd></div>
          {selected.status&&<div><dt>Recorded status</dt><dd>{selected.status}</dd></div>}
          {selected.capacity!==null&&<div><dt>Place capacity</dt><dd>{selected.capacity}</dd></div>}
          <div><dt>Committed tick</dt><dd>{city?.envelope.tick}</dd></div></dl>
          {historical&&<p className="city3d-note">Name, category and region metadata may reflect current records; this is not a complete historical reconstruction.</p>}
          <button onClick={focusSelection}>Focus camera</button>
          <Link className="city3d-evidence" to={evidenceUrl(selected)}>Open {selected.entityType==='agent'?'agent':selected.entityType==='firm'?'business':selected.entityType==='bank'?'bank':'place'} evidence ↗</Link>
          {!!events.filter(e=>e.targets.includes(selected.key)).length&&<div className="city3d-outcomes"><h4>Committed outcomes at this tick</h4>{events.filter(e=>e.targets.includes(selected.key)).map(e=><Link key={e.id} to={eventUrl(e.id)}>{e.kind.replaceAll('_',' ')} · #{e.id}</Link>)}</div>}
        </>:<><h3>Follow a citizen.<br/>Inspect a business.</h3><p>Select a building or choose an entity below. Every selection leads back to the simulation’s records.</p></>}
        <label className="city3d-list-label" htmlFor="city-entity-select">Entities · {visible.length}</label>
        <select id="city-entity-select" size={7} value={selected?.key||''} onChange={e=>pickRef.current(e.target.value)}>
          {visible.map(i=><option key={i.key} value={i.key}>{i.entityType==='agent'?'●':i.entityType==='firm'?'▣':'⌂'} {i.name} · {i.entityType} {i.entityId}</option>)}
        </select>
        {!!city?.clusters.length&&<p className="city3d-note">Aggregated residents: {city.clusters.map(c=>`${c.name}: ${c.count}`).join(' · ')}. Individual locations are not exposed.</p>}
      </aside>}
    </div>
    <div className="city3d-notes">
      {embedded&&<p>Original Manyworld illustration · Selectable labels show a few landmarks; the keyboard explorer includes every visible entity.</p>}
      {city?.warnings.filter((_,index)=>historical||index<city.warnings.length-1).map(text=><p key={text}>{text}</p>)}
      <details><summary>Projection and rendering evidence</summary><p>Roads and outside-place waiting positions are illustrative routes between daily placements, not measured travel. Citizens avoid building footprints; unavailable routes stay still. Playback pauses when this tab is hidden. Character sizes and spacing are illustrative.</p><code>{city?.envelope.snapshot_version||'No snapshot'} · layout {city?.city_layout_version} · {stats?`${stats.calls} draw calls / ${stats.triangles.toLocaleString()} triangles / ${stats.geometries} geometries / ${stats.textures} textures`: 'Renderer initializing'}</code></details>
    </div>
    {!embedded&&<UrbanDevelopment runId={runId} tick={tick} fork={params.get('fork')} stale={stale} onPreview={preview}/>}
    {!embedded&&!historical&&<CityControls runId={runId} selectedAgentId={selected?.entityType==='agent'?selected.entityId:null} stale={stale}/>}
  </section>;
}
