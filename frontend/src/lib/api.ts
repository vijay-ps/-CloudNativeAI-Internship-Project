import type {
  ApiErrorPayload,
  EventsListResponse,
  MeResponse,
  NormalizedEvent,
  ScheduleConflictDetail,
} from "@/types/calendar";

const API_BASE = "/api/backend";

export class ApiClientError extends Error {
  status: number;
  code: string;
  conflict?: ScheduleConflictDetail;
  requestId?: string;

  constructor(
    status: number,
    code: string,
    message: string,
    conflict?: ScheduleConflictDetail,
    requestId?: string
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.conflict = conflict;
    this.requestId = requestId;
  }
}

export function createIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `idem_${Date.now()}_${Math.random().toString(36).slice(2, 12)}`;
}

async function parseError(res: Response): Promise<ApiClientError> {
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }

  if (body && typeof body === "object") {
    const obj = body as Record<string, unknown>;
    if (obj.code === "SCHEDULE_CONFLICT") {
      const conflict = obj as unknown as ScheduleConflictDetail;
      return new ApiClientError(
        res.status,
        "SCHEDULE_CONFLICT",
        conflict.message,
        conflict,
        conflict.requestId
      );
    }
    const err = obj as unknown as ApiErrorPayload;
    return new ApiClientError(
      res.status,
      err.code || `HTTP_${res.status}`,
      err.message || `Request failed with status ${res.status}`,
      undefined,
      err.requestId
    );
  }
  return new ApiClientError(
    res.status,
    `HTTP_${res.status}`,
    `Request failed with status ${res.status}`
  );
}

export async function fetchMe(signal?: AbortSignal): Promise<MeResponse> {
  const res = await fetch(`${API_BASE}/me`, {
    method: "GET",
    credentials: "include",
    cache: "no-store",
    signal,
  });
  if (!res.ok) {
    throw await parseError(res);
  }
  return (await res.json()) as MeResponse;
}

export async function fetchEvents(
  params: { from: string; to: string; displayZone: string },
  signal?: AbortSignal
): Promise<EventsListResponse> {
  const qs = new URLSearchParams({
    from: params.from,
    to: params.to,
    displayZone: params.displayZone,
  });
  const res = await fetch(`${API_BASE}/events?${qs.toString()}`, {
    method: "GET",
    credentials: "include",
    cache: "no-store",
    signal,
  });
  if (!res.ok) {
    throw await parseError(res);
  }
  return (await res.json()) as EventsListResponse;
}

export async function createEventApi(
  payload: {
    title: string;
    start: string;
    end: string;
    timeZone: string;
    description: string;
  },
  idempotencyKey: string
): Promise<NormalizedEvent> {
  const res = await fetch(`${API_BASE}/events`, {
    method: "POST",
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw await parseError(res);
  }
  return (await res.json()) as NormalizedEvent;
}

export async function updateEventApi(
  eventId: string,
  payload: {
    title?: string;
    start?: string;
    end?: string;
    timeZone?: string;
    description?: string;
  },
  ifMatch: string,
  idempotencyKey: string
): Promise<NormalizedEvent> {
  const res = await fetch(`${API_BASE}/events/${encodeURIComponent(eventId)}`, {
    method: "PATCH",
    credentials: "include",
    headers: {
      "Content-Type": "application/json",
      "If-Match": ifMatch,
      "Idempotency-Key": idempotencyKey,
    },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw await parseError(res);
  }
  return (await res.json()) as NormalizedEvent;
}

export async function deleteEventApi(
  eventId: string,
  ifMatch: string,
  idempotencyKey: string
): Promise<void> {
  const res = await fetch(`${API_BASE}/events/${encodeURIComponent(eventId)}`, {
    method: "DELETE",
    credentials: "include",
    headers: {
      "If-Match": ifMatch,
      "Idempotency-Key": idempotencyKey,
    },
  });
  if (!res.ok) {
    throw await parseError(res);
  }
}

export async function startDemoSession(): Promise<void> {
  const res = await fetch(`${API_BASE}/auth/demo`, {
    method: "POST",
    credentials: "include",
  });
  if (!res.ok) {
    throw await parseError(res);
  }
}

export async function logoutApi(): Promise<void> {
  await fetch(`${API_BASE}/auth/logout`, {
    method: "POST",
    credentials: "include",
  });
}

export function getGoogleLoginHref(relink = false): string {
  const qs = relink ? "?relink=true" : "";
  return `${API_BASE}/auth/google/start${qs}`;
}
