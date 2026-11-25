import { useCallback, useMemo, useRef } from "react";
import { useLocation, useSearchParams } from "react-router";
import { apiRouting } from "../hostedRouting.js";
import {
  commonObserverParamsFromState as commonObserverParamsFromStateCore,
  commonObserverSearchParams as commonObserverSearchParamsCore,
  parseObserverViewState as parseObserverViewStateCore,
  patchObserverViewState as patchObserverViewStateCore,
  projectionScopeParams as projectionScopeParamsCore,
} from "./observerViewStateCore.js";

export type ObserverViewState = {
  fork: string | null;
  tick: string;
  event: number | null;
  city: string | null;
  layer: string;
  q: string;
  activeOnly: boolean;
  activity: string;
  actor: number | null;
  agent: number | null;
  follow: number | null;
  firm: number | null;
  household: number | null;
  institution: string | null;
  camera: { x: number; y: number; zoom: number } | null;
  camera3d: string | null;
  place: number | null;
  project: string | null;
  population: "core" | "all" | "clusters";
  view: "atlas" | "diorama" | "recorded" | "list" | "3d";
};

export type ObserverViewPatch = Partial<{
  fork: string | null;
  tick: string | null;
  event: number | null;
  layer: string | null;
  q: string | null;
  activeOnly: boolean;
  activity: string | null;
  actor: number | null;
  agent: number | null;
  follow: number | null;
  firm: number | null;
  household: number | null;
  institution: string | null;
  camera: { x: number; y: number; zoom: number } | null;
  camera3d: string | null;
  place: number | null;
  project: string | null;
  population: "core" | "all" | "clusters" | null;
  view: "atlas" | "diorama" | "recorded" | "list" | "3d" | null;
}>;

export function parseObserverViewState(params: URLSearchParams): ObserverViewState {
  return parseObserverViewStateCore(params) as ObserverViewState;
}

export function patchObserverViewState(
  params: URLSearchParams,
  patch: ObserverViewPatch,
): URLSearchParams {
  return patchObserverViewStateCore(params, patch);
}

export function commonObserverSearchParams(params: URLSearchParams): URLSearchParams {
  return commonObserverSearchParamsCore(params);
}

export function commonObserverParamsFromState(
  state: Pick<ObserverViewState, "fork" | "tick" | "event"> & Partial<Pick<ObserverViewState, "city">>,
): URLSearchParams {
  return commonObserverParamsFromStateCore(state);
}

export function projectionScopeParams(
  state: Pick<ObserverViewState, "tick" | "fork">,
): URLSearchParams {
  return projectionScopeParamsCore(state);
}

export function useObserverViewState(): [
  ObserverViewState,
  (patch: ObserverViewPatch, options?: { replace?: boolean; onlyIfCurrent?: boolean }) => void,
] {
  const [params, setParams] = useSearchParams();
  const location = useLocation();
  const renderedLocation = useRef(location);
  const search = params.toString();
  if (renderedLocation.current !== location) {
    renderedLocation.current = location;
  }
  const state = useMemo(() => parseObserverViewState(params), [params]);
  const patch = useCallback((
    update: ObserverViewPatch,
    options: { replace?: boolean; onlyIfCurrent?: boolean } = {},
  ) => {
    // A completed request can trigger selection repair while a newer browser
    // navigation is still waiting for React to render. That older view must
    // not restore its URL. Interactive updates (including an ongoing drag)
    // continue to accumulate against the latest pending parameters.
    const hosted = apiRouting().hosted;
    if (!hosted && window.location.pathname !== location.pathname) return;
    // Router navigation updates browser history before its deferred render.
    // An intermediate render or another hook instance can still hold older
    // params, so compose interactive updates against the current browser URL
    // in local mode or the in-memory router location in hosted mode.
    const currentParams = hosted
      ? new URLSearchParams(location.search)
      : new URLSearchParams(window.location.search);
    if (options.onlyIfCurrent) {
      if (renderedLocation.current !== location) return;
      if (currentParams.toString() !== search) return;
    }
    const next = patchObserverViewState(currentParams, update);
    setParams(next, { replace: options.replace });
  }, [location, search, setParams]);
  return [state, patch];
}
