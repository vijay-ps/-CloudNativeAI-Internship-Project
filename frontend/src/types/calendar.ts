export interface NormalizedEvent {
  id: string;
  title: string;
  start: string;
  end: string;
  timeZone: string;
  description: string;
  ownerLabel: string;
  source: "web" | "mcp" | "google" | "unknown";
  etag: string;
  allDay: boolean;
  canEdit: boolean;
}

export interface EventsListResponse {
  events: NormalizedEvent[];
  calendarId: string;
  calendarName: string;
  calendarZone: string;
  displayZone: string;
  fetchedAt: string;
}

export interface MeResponse {
  sub: string;
  email: string;
  displayName: string;
  role: "member" | "readonly";
  calendarId: string;
  calendarName: string;
  calendarZone: string;
  currentLocalDateTime: string;
  needsRelink: boolean;
}

export interface ConflictEntry {
  eventId: string;
  ownerLabel: string;
  start: string;
  end: string;
}

export interface AlternativeSlot {
  start: string;
  end: string;
  timeZone: string;
}

export interface ScheduleConflictDetail {
  code: "SCHEDULE_CONFLICT";
  message: string;
  conflicts: ConflictEntry[];
  alternatives: AlternativeSlot[];
  requestedInterval: {
    start: string;
    end: string;
    timeZone: string;
  };
  requestId: string;
}

export interface ApiErrorPayload {
  code: string;
  message: string;
  requestId?: string;
}
