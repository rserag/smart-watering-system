export type Me = { authenticated: boolean; authMode: 'development' | 'google'; email?: string; name?: string; canControl?: boolean };
export type Zone = {
  id: number; name?: string | null; thresholds?: {startWateringPercent: number; stopWateringPercent: number} | null; raw: number; filteredRaw: number; moisturePercent: number; sensorValid: boolean;
  phase: string; relayOn: boolean; wateringOnMsThisCycle: number; fault: string | null; lastWateredAt: string | null;
  paused?: boolean; recoveryGeneration?: number;
};
export type SoilProbeLayer = {
  layer: number; address: number; moisturePercent: number | null; ageMs: number | null; fresh: boolean;
  status: string; okCount: number; errorCount: number; lastFrame?: string;
};
export type SoilProbe = {
  zoneId: number; drivingLayer: number; started: boolean; layers: SoilProbeLayer[];
  rxPin?: number; txPin?: number; dePin?: number; baud?: number;
};
export type Device = {
  id: string; online: boolean; firmwareVersion: string | null; bootId: string | null; schemaVersion: number;
  configRevision: number; automaticWateringEnabled: boolean; lastSeenAt: string; wifiRssi: number | null;
  telemetryReceivedAt?: string | null; telemetryBootId?: string | null; telemetryId?: number | null;
  mainTankLow: boolean | null; mainTankLastChangedAt: string | null; zones: Zone[];
  soilProbe?: SoilProbe | null;
  directTelegram: boolean; telegramDebugEnabled: boolean; telegramConfigured: boolean;
  telegramHourlySilent: boolean;
  telegramPendingMessages: number; telegramLastSendSucceeded: boolean;
  telegramWorkerRunning: boolean; telegramTimeReady: boolean; telegramLastFailureStage: string | null;
};
export type HistoryPoint = { timestamp: string; average: number; minimum: number; maximum: number; samples: number };
export type WateringEvent = { id: number; zoneId: number; startedAt: string; endedAt: string | null; durationMs: number | null; source: string; status: string };
export type TelegramDelivery = {
  eventId: string; deviceId: string; requestId: string | null; kind: string; status: string;
  updateSequence: number; attempt: number; pendingCount: number; httpStatus: number | null;
  errorStage: string | null; telegramErrorCode: number | null; telegramMessageId: number | null;
  updatedAt: string; sentAt: string | null;
};

export function telegramKind(value: string) {
  return ({ manual_debug: 'Manual debug', hourly_debug: 'Hourly debug', pump_started: 'Pump started', tank_low: 'Tank low', tank_restored: 'Tank restored', maximum_watering_fault: 'Watering limit reached', fault_cleared_paused: 'Fault cleared; channel paused', channel_resumed: 'Channel resumed' } as Record<string, string>)[value] ?? value;
}

export function supportsPausedRecovery(value: string | null) {
  if (!value || !/^\d+\.\d+\.\d+$/.test(value)) return false;
  const [major, minor] = value.split('.').map(Number);
  return major > 0 || minor >= 7;
}

export function telegramIssue(value: string) {
  return ({ controller_restart: 'Controller restarted' } as Record<string, string>)[value] ?? value;
}

export function supportsManualTelegramDebug(value: string | null) {
  if (!value) return false;
  const parts = value.split('.').map(Number);
  if (parts.some((part) => !Number.isInteger(part) || part < 0)) return false;
  const [major = 0, minor = 0, patch = 0] = parts;
  return major > 0 || minor > 5 || (minor === 5 && patch >= 1);
}

export function supportsHourlySilent(value: string | null) {
  if (!value || !/^\d+\.\d+\.\d+$/.test(value)) return false;
  const [major, minor] = value.split('.').map(Number);
  return major > 0 || minor >= 6;
}

export function formatTime(value: string | null) {
  if (!value) return '—';
  return new Intl.DateTimeFormat(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(new Date(value));
}

export function formatDuration(value: number | null) {
  if (value === null) return 'In progress';
  const totalSeconds = Math.round(value / 1000);
  return `${Math.floor(totalSeconds / 60)}m ${totalSeconds % 60}s`;
}

export function historyRange(period: string, to = new Date()) {
  const hours = period === '7d' ? 24 * 7 : period === '30d' ? 24 * 30 : 24;
  return { from: new Date(to.getTime() - hours * 3600_000), to, bucket: period === '30d' ? 7200 : period === '7d' ? 1800 : 300 };
}


export function zoneName(zone: Pick<Zone, 'id' | 'name'>) {
  return zone.name?.trim() || `Zone ${zone.id}`;
}

export async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`/api/${path}`, { ...init, credentials: 'include' });
  if (!response.ok) {
    let detail: unknown;
    try { detail = ((await response.json()) as { detail?: unknown }).detail; } catch { /* Use the status below. */ }
    throw new Error(response.status === 401 ? 'Your session has expired. Please sign in again.' : typeof detail === 'string' ? detail : `Unable to complete the request (${response.status}). Please try again.`);
  }
  return response.json() as Promise<T>;
}

// Sequence numbers order controller reports; timestamps break ties for server-side updates.
export function mergeDeliveries(...groups: TelegramDelivery[][]): TelegramDelivery[] {
  const latest = new Map<string, TelegramDelivery>();
  for (const delivery of groups.flat()) {
    const key = `${delivery.deviceId}/${delivery.eventId}`;
    const previous = latest.get(key);
    if (!previous || delivery.updateSequence > previous.updateSequence ||
        (delivery.updateSequence === previous.updateSequence && Date.parse(delivery.updatedAt) > Date.parse(previous.updatedAt))) {
      latest.set(key, delivery);
    }
  }
  return [...latest.values()].sort((a, b) => Date.parse(b.updatedAt) - Date.parse(a.updatedAt));
}
