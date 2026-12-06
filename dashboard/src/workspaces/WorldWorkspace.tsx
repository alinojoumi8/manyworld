import { lazy, Suspense, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link, useNavigate, useSearchParams } from 'react-router';
import { projectionApi, workspaceApi } from '../app/api';
import { cityActivityMarkers, cityRuntimeMatches, loadCityConversations, loadCityProjection } from '../app/cityProjection.js';
import { cityEvidenceParams, cityWorkspaceHref } from '../app/cityNavigation.js';
import { useHostedSession } from '../app/hostedContext';
import { parseObserverViewState } from '../app/observerViewState';
import { CivicCity } from '../components/CivicCity';
import { useModalFocus } from '../components/useModalFocus';
import { CityActivityPanel, useCityActivity } from '../city/CityActivityPanel';
import { UrbanDevelopment, type CityProposal } from '../city/UrbanDevelopment';
import { CityControls } from '../city/CityControls';
import { useWorkspaceProjection } from './workspaceShared';
import { unsealingVaultSummary } from './unsealingVaultModel.js';
import { normalizeDeltaOverlay } from './multiverseDiffModel.js';
import '../city/city-workspace.css';
import '../city/city-district.css';
import './multiverse-diff.css';

const CityViewport = lazy(() => import('../city/CityViewport'));
const TERMINAL = new Set(['completed','failed','finished','halted','stopped']);
const PANELS = [
  ['economy','Economy'],
  ['people','People'],['organizations','Businesses & banks'],['markets','Markets'],
  ['politics-law','Law & civic life'],['news-communications','Conversations & news'],
  ['investigations','Evidence'],
  ['multiverse','Multiverse'],
  ['season','Season'],
];

function CityDetailPanel({title,children,onClose}:{title:string;children:ReactNode;onClose:()=>void}) {
  const ref=useModalFocus({onEscape:onClose});
  return <div className="city-panel-backdrop" onMouseDown={e=>{if(e.currentTarget===e.target)onClose();}}>
    <section className="city-detail-panel" role="dialog" aria-modal="true" aria-label={title+' in City'} ref={ref} tabIndex={-1}>
      <header className="city-panel-heading"><div><p className="world-os-kicker">City details</p><h2>{title}</h2></div><button onClick={onClose}>Back to City · Esc</button></header>
      {children}
    </section>
  </div>;
}

export function WorldWorkspace({panel,children}:{panel?:string;children?:ReactNode}) {
  const hostedSession=useHostedSession();
  const hosted=Boolean(hostedSession);
  const projection=useWorkspaceProjection('workspace.world','/api/v2/workspaces/world');
  const {observerState,runId}=projection;
  // Detail routes have their own view/filter parameters. Keep the underlying
  // City on its bookmark so opening a panel does not dispose the 3D renderer.
  const cityState=useMemo(()=>panel?{
    ...parseObserverViewState(new URLSearchParams(observerState.city||'')),
    fork:observerState.fork,tick:observerState.tick,event:observerState.event,
  }:observerState,[panel,observerState]);
  const updateCity=useCallback<typeof projection.setObserverState>((...args)=>{
    if(!panel)projection.setObserverState(...args);
  },[panel,projection.setObserverState]);
  const navigate=useNavigate();
  const [params,setParams]=useSearchParams();
  useEffect(()=>{if(!panel&&params.has('region')){const next=new URLSearchParams(params);next.delete('region');setParams(next,{replace:true});}},[panel,params,setParams]);
  const [proposal,setProposal]=useState<CityProposal>(null);
  const tick=observerState.tick;
  // Snapshots describe the last committed day. Current clock state can change
  // before the next snapshot commits, so never use snapshot status for Live.
  const liveClock=tick==='live'&&!observerState.fork;
  const clock=useQuery({
    queryKey:['city-run-status',runId],
    queryFn:({signal})=>workspaceApi<{run_id:string;status:string;running:boolean}>('/api/run/status',{signal}),
    enabled:liveClock,retry:false,refetchInterval:1000,
  });
  const city=useQuery({
    queryKey:['world-os',runId,observerState.fork,'world-city',tick,cityState.population],
    queryFn:({signal})=>loadCityProjection({...cityState,runId},path=>projectionApi(path,signal)),
    retry:false,
    refetchInterval:query=>tick==='live'&&!TERMINAL.has(String(query.state.data?.overview.data.summary?.status||'').toLowerCase())?3000:false,
  });
  const frame=!city.error?city.data?.envelope:null;
  const summary=city.data?.overview.data.summary;
  const status=liveClock
    ? (!clock.isError&&clock.data?.run_id===runId ? (clock.data.running?'running':clock.data.status) : 'unavailable')
    : summary?.status;
  const activity=useCityActivity(frame,!city.error?city.data?.activity:null);
  const markers=cityActivityMarkers(activity.data);
  const conversations=useQuery({
    queryKey:['world-os',runId,observerState.fork,'city-conversations',frame?.snapshot_version],
    queryFn:({signal})=>loadCityConversations(frame,path=>projectionApi(path,signal)),
    enabled:cityState.view==='recorded'&&Boolean(frame),retry:false,
  });
  const commSummary=useQuery({
    queryKey:['world-os',runId,observerState.fork,'communications-summary',frame?.tick??tick],
    queryFn:({signal})=>{
      const q=new URLSearchParams({tick:frame?String(frame.tick):tick});
      if(observerState.fork)q.set('fork_id',observerState.fork);
      return projectionApi<any>(`/api/v2/communications/summary?${q}`,signal);
    },
    enabled:Boolean(frame),retry:false,
  });
  const vaultSummary=unsealingVaultSummary(commSummary.data?.data);
  const diffBase=params.get('diffBase')||'';
  const diffBranch=params.get('diffBranch')||'';
  const diffTick=params.get('diffTick')||'live';
  const overlayRequested=params.get('deltaOverlay')==='1'&&Boolean(diffBase&&diffBranch&&diffBase!==diffBranch);
  const branchDiff=useQuery({
    queryKey:['world-os',runId,observerState.fork,'city-delta-overlay',diffBase,diffBranch,diffTick,diffTick==='live'?frame?.tick:null],
    queryFn:({signal})=>{
      const q=new URLSearchParams({base_run_id:diffBase,branch_run_id:diffBranch,tick:diffTick});
      if(observerState.fork)q.set('fork_id',observerState.fork);
      return projectionApi<any>(`/api/v2/branches/diff?${q}`,signal);
    },
    enabled:overlayRequested,retry:false,refetchOnWindowFocus:false,
  });
  const matchedDiffData=useMemo(()=>{
    if(!overlayRequested||branchDiff.isFetching||branchDiff.isError)return null;
    const d=branchDiff.data?.data;
    if(!d||d.base?.run_id!==diffBase||d.branch?.run_id!==diffBranch)return null;
    return d;
  },[overlayRequested,branchDiff.isFetching,branchDiff.isError,branchDiff.data,diffBase,diffBranch]);
  const activeDelta=useMemo(
    ()=>matchedDiffData?normalizeDeltaOverlay(matchedDiffData):null,
    [matchedDiffData],
  );
  const frameMatchesDelta=Boolean(
    activeDelta&&frame&&matchedDiffData
    &&Number(frame.tick)===Number(matchedDiffData.compare_tick)
    &&(frame.run_id===matchedDiffData.base?.run_id||frame.run_id===matchedDiffData.branch?.run_id),
  );
  const clearDeltaOverlay=()=>{
    const next=new URLSearchParams(params);
    next.delete('deltaOverlay');next.delete('diffBase');next.delete('diffBranch');next.delete('diffTick');
    setParams(next,{replace:true});
  };
  const multiverseOverlayHref=()=>{
    const q=new URLSearchParams();
    if(observerState.fork)q.set('fork',observerState.fork);
    if(diffBase)q.set('diffBase',diffBase);
    if(diffBranch)q.set('diffBranch',diffBranch);
    if(diffTick&&diffTick!=='live')q.set('diffTick',diffTick);
    return '/runs/'+encodeURIComponent(runId)+'/multiverse?'+q;
  };
  const pollRuntime=!hosted&&tick==='live'&&cityState.view!=='recorded'&&Boolean(frame)&&!TERMINAL.has(String(summary?.status));
  const runtime=useQuery({
    queryKey:['llm-runtime',runId,observerState.fork],
    queryFn:({signal})=>workspaceApi<any>('/api/llm/runtime',{signal}),
    enabled:pollRuntime,retry:false,refetchInterval:pollRuntime?2000:false,
  });
  const currentRuntime=pollRuntime&&!runtime.error&&cityRuntimeMatches(runtime.data,frame,tick)?runtime.data:null;
  const stale=city.isError||(tick==='live'&&projection.transport.status!=='live');
  const href=(path:string)=>'/runs/'+encodeURIComponent(runId)+'/'+path+'?'+cityEvidenceParams(observerState);
  // Dismiss the modal with its URL change; a deferred transition can otherwise
  // leave the inert City and focus trap mounted after history already moved.
  const closePanel=()=>navigate(cityWorkspaceHref(runId,observerState),{flushSync:true});
  const actorScope=activity.category!=='all'||activity.actor
    ? (activity.data?.data.actor_activity||[]).map((row:any)=>row.agent_id) : null;
  return <section className="world-os-world-workspace city-home">
    <div inert={panel?true:undefined} aria-hidden={panel?true:undefined}>
    <nav className="city-context-actions" aria-label="Explore City details">
      {PANELS.map(([path,label])=><Link key={path} to={href(path)}>{label}</Link>)}
      {vaultSummary.enabled&&<Link className="city-vault-pill" to={href('news-communications')+'#unsealing-vault'} title={vaultSummary.countdownText}>
        <span className="city-vault-pill__dot" aria-hidden="true"/>
        Vault: {vaultSummary.sealedCount} sealed · {vaultSummary.unsealedCount} unsealed
      </Link>}
    </nav>
    {overlayRequested&&branchDiff.isError&&<aside className="city-delta-banner" role="alert" aria-label="3D City Delta Overlay error">
      <div>
        <strong>3D City Delta Overlay unavailable</strong> · {branchDiff.error instanceof Error?branchDiff.error.message:'Branch diff request failed.'}
      </div>
      <div className="city-delta-banner__actions">
        <button type="button" onClick={()=>branchDiff.refetch()}>Retry</button>
        <Link to={multiverseOverlayHref()}>Back to Multiverse Diff</Link>
        <button type="button" onClick={clearDeltaOverlay}>Clear overlay</button>
      </div>
    </aside>}
    {activeDelta&&<aside className="city-delta-banner" role="status" aria-label="3D City Delta Overlay">
      <div>
        <strong>3D City Delta Overlay</strong> · {activeDelta.label}
        {!frameMatchesDelta&&frame&&matchedDiffData&&<span> (City at Day {frame.tick}; aligning to Day {matchedDiffData.compare_tick})</span>}
        <div className="city-delta-banner__counts">
          <span className="improved">● {activeDelta.counts.improved} improved</span>
          <span className="distressed">● {activeDelta.counts.distressed} distressed</span>
          <span className="unchanged">● {activeDelta.counts.unchanged} unchanged</span>
        </div>
      </div>
      <div className="city-delta-banner__actions">
        {!frameMatchesDelta&&matchedDiffData&&<button type="button" onClick={()=>updateCity({tick:String(matchedDiffData.compare_tick)})}>Jump city to Day {matchedDiffData.compare_tick}</button>}
        <Link to={multiverseOverlayHref()}>Back to Multiverse Diff</Link>
        <button type="button" onClick={clearDeltaOverlay}>Clear overlay</button>
      </div>
    </aside>}
    <div className={'city-stage'+(cityState.view==='3d'?' city-stage--district':'')}>
      <CivicCity
        agents={frame?city.data?.agents:[]} firms={frame?city.data?.firms:[]} events={markers}
        map={frame?city.data?.map:null} frame={frame} civic={frame?city.data?.civic:null}
        runtime={currentRuntime} runId={runId} tick={tick} phase={summary?.phase} status={status}
        loading={city.isLoading} error={city.error instanceof Error?city.error.message:''}
        connected={projection.transport.status==='live'} historical={tick!=='live'}
        variant="world-os" observerState={cityState} onObserverStateChange={updateCity} suspendSelectionRepair={Boolean(panel)}
        hideActivityDock hideObservations={hosted} activityActorIds={actorScope} activityDay={activity.data?.data}
        recordedAvailable={Boolean(city.data?.map.presence?.length)}
        conversations={!conversations.error&&conversations.data?.mapSnapshot===frame?.snapshot_version?conversations.data?.data:null}
        conversationsLoading={conversations.isLoading} conversationsError={conversations.error instanceof Error?conversations.error.message:''}
        lineage={frame?{semantics:frame.semantics_version,projection:frame.projection_version,policy:frame.policy_version}:null}
        render3d={({visibleAgents,selected,onOpenEvidence}:any)=><Suspense fallback={<p role="status">Loading 3D city…</p>}>
          <CityViewport embedded envelope={frame} snapshot={activity.data} runId={runId} tick={tick}
            status={status||''} stale={stale} loading={city.isLoading}
            error={city.error instanceof Error?city.error.message:''} visibleAgentIds={visibleAgents.map((a:any)=>Number(a.id))}
            selectedAgentId={selected?.id??null} onSelect={updateCity} onOpenEvidence={onOpenEvidence} followId={cityState.follow} proposal={proposal} observerState={cityState}
            deltaOverlay={frameMatchesDelta?activeDelta?.map||null:null}
            onFallback={()=>updateCity({view:'atlas'})}/>
        </Suspense>}
      />
      <CityActivityPanel activity={activity} runId={runId} tick={tick} onSelect={projection.setObserverState}/>
    </div>
    {!hosted&&<details className="city-secondary"><summary>Construction & citizen actions</summary>
      <UrbanDevelopment runId={runId} tick={tick} fork={observerState.fork} stale={stale} onPreview={setProposal}/>
      {tick==='live'?<CityControls showClock={false} runId={runId} selectedAgentId={observerState.agent} stale={stale}/>:<p>Historical inspection is read-only. Return to Live to use citizen actions.</p>}
    </details>}
    {!hosted&&<details className="city-secondary"><summary>Provider diagnostics</summary>
      {tick!=='live'?<p>Current provider activity is unavailable in historical views.</p>:runtime.error?<p role="alert">Runtime telemetry is unavailable.</p>:currentRuntime?<>
        <p>{currentRuntime.global.in_flight} calls in flight · {currentRuntime.global.queue_depth} queued. These are live provider requests, separate from recorded agent actions.</p>
        {(currentRuntime.providers||[]).map((lane:any)=><p key={lane.provider}>{lane.provider}: {lane.in_flight}/{lane.capacity} active · {lane.queue_depth} queued · {lane.failures} failures</p>)}
      </>:<p>{TERMINAL.has(String(summary?.status))?'This run has ended. Current provider activity is unavailable.':runtime.data?"Runtime telemetry does not match this city's run and fork context.":'Live provider telemetry is unavailable for this frame.'}</p>}
    </details>}
    </div>
    {panel&&<CityDetailPanel title={panel} onClose={closePanel}>{children}</CityDetailPanel>}
  </section>;
}
