export interface SessionContext {
  sessionEpoch: number;
  hasToken: boolean;
}

export interface RunMutationContext {
  sessionEpoch: number;
  runEpoch: number;
  runRef: string;
  targetId: string | null;
  targetRevision?: number | null;
}

export function isCurrentSession(origin: SessionContext, current: SessionContext): boolean {
  return origin.hasToken && current.hasToken && origin.sessionEpoch === current.sessionEpoch;
}

export function isCurrentRunMutation(
  origin: RunMutationContext,
  current: RunMutationContext,
  currentHasToken: boolean,
): boolean {
  return (
    currentHasToken &&
    origin.sessionEpoch === current.sessionEpoch &&
    origin.runEpoch === current.runEpoch &&
    origin.runRef === current.runRef &&
    origin.targetId === current.targetId &&
    (origin.targetRevision ?? null) === (current.targetRevision ?? null)
  );
}
