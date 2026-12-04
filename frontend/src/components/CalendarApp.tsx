"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import FullCalendar from "@fullcalendar/react";
import timeGridPlugin from "@fullcalendar/timegrid";
import interactionPlugin from "@fullcalendar/interaction";
import luxon3Plugin from "@fullcalendar/luxon3";
import type { DatesSetArg, DateSelectArg, EventClickArg } from "@fullcalendar/core";
import {
  ApiClientError,
  fetchEvents,
  fetchMe,
  getGoogleLoginHref,
  logoutApi,
  startDemoSession,
} from "@/lib/api";
import { formatTimeShort } from "@/lib/timezone";
import { EditorDraft, EventEditorModal } from "@/components/EventEditorModal";
import type { MeResponse, NormalizedEvent } from "@/types/calendar";

const BASE_POLL_MS = Number(process.env.NEXT_PUBLIC_POLL_INTERVAL_MS || 5000);
const DEFAULT_TZ = process.env.NEXT_PUBLIC_CALENDAR_TIME_ZONE || "Asia/Kolkata";

function ownerColor(ownerLabel: string, canEdit: boolean): {
  bg: string;
  border: string;
  text: string;
} {
  const lower = ownerLabel.toLowerCase();
  if (lower.includes("user a")) {
    return { bg: "#0f766e", border: "#115e59", text: "#ffffff" };
  }
  if (lower.includes("user b")) {
    return { bg: "#1d4ed8", border: "#1e40af", text: "#ffffff" };
  }
  if (!canEdit || lower.includes("external")) {
    return { bg: "#475569", border: "#334155", text: "#ffffff" };
  }
  return { bg: "#7c3aed", border: "#6d28d9", text: "#ffffff" };
}

export function CalendarApp() {
  const calendarRef = useRef<FullCalendar | null>(null);
  const activeFetchAbortRef = useRef<AbortController | null>(null);

  const [me, setMe] = useState<MeResponse | null>(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [demoLoading, setDemoLoading] = useState(false);

  const [viewType, setViewType] = useState<"timeGridWeek" | "timeGridDay">("timeGridDay");
  const [range, setRange] = useState<{ from: string; to: string } | null>(null);
  const [rangeTitle, setRangeTitle] = useState<string>("");

  const [events, setEvents] = useState<NormalizedEvent[]>([]);
  const [fetchedAt, setFetchedAt] = useState<string | null>(null);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [staleReason, setStaleReason] = useState<string | null>(null);
  const [backoffMs, setBackoffMs] = useState<number>(BASE_POLL_MS);
  const [announcement, setAnnouncement] = useState<string>("");
  const [editorDraft, setEditorDraft] = useState<EditorDraft | null>(null);

  const calendarZone = me?.calendarZone || DEFAULT_TZ;
  const calendarName =
    me?.calendarName || process.env.NEXT_PUBLIC_APP_NAME || "Shared Scheduler Demo";

  // Check current session on mount
  const loadSession = useCallback(async () => {
    try {
      const profile = await fetchMe();
      setMe(profile);
      setAuthError(null);
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) {
        setMe(null);
        setAuthError(null);
      } else {
        setAuthError(err instanceof Error ? err.message : "Unable to load session.");
      }
    } finally {
      setAuthChecked(true);
    }
  }, []);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const oauthErr = params.get("auth_error");
    if (oauthErr) {
      setAuthError(
        oauthErr === "access_denied"
          ? "Google sign-in was cancelled."
          : `Google sign-in failed (${oauthErr}).`
      );
      window.history.replaceState({}, "", window.location.pathname);
    }
    void loadSession();
  }, [loadSession]);

  // Range-keyed fetch with abort-on-supersede and 429/503 backoff
  const loadEvents = useCallback(
    async (targetRange: { from: string; to: string } | null, announceText?: string) => {
      if (!me || !targetRange) return;

      activeFetchAbortRef.current?.abort();
      const controller = new AbortController();
      activeFetchAbortRef.current = controller;

      setIsRefreshing(true);
      try {
        const res = await fetchEvents(
          {
            from: targetRange.from,
            to: targetRange.to,
            displayZone: calendarZone,
          },
          controller.signal
        );
        setEvents(res.events);
        setFetchedAt(res.fetchedAt);
        setStaleReason(null);
        setBackoffMs(BASE_POLL_MS);
        if (announceText) {
          setAnnouncement(announceText);
        }
      } catch (err) {
        if ((err as Error).name === "AbortError") {
          return;
        }
        if (err instanceof ApiClientError) {
          if (err.code === "GOOGLE_RELINK_REQUIRED") {
            setMe((prev) => (prev ? { ...prev, needsRelink: true } : prev));
            setStaleReason("Google authorization expired. Click Relink Google to resume.");
          } else if (err.status === 401) {
            setMe(null);
          } else if (err.status === 429 || err.status === 503) {
            setBackoffMs((prev) => Math.min(prev * 2, 30000));
            setStaleReason("Upstream calendar busy; showing cached view and backing off.");
          } else {
            setStaleReason(`Sync warning: ${err.message}`);
          }
        } else {
          setStaleReason("Offline or network issue; showing cached events.");
        }
      } finally {
        if (activeFetchAbortRef.current === controller) {
          setIsRefreshing(false);
        }
      }
    },
    [me, calendarZone]
  );

  // Trigger fetch whenever visible range changes
  useEffect(() => {
    if (me && range) {
      void loadEvents(range);
    }
  }, [me, range, loadEvents]);

  // 5-second active-visible polling + window focus revalidation
  useEffect(() => {
    if (!me || !range) return;

    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        void loadEvents(range);
      }
    }, backoffMs);

    const onFocus = () => {
      if (document.visibilityState === "visible") {
        void loadEvents(range);
      }
    };
    window.addEventListener("focus", onFocus);
    document.addEventListener("visibilitychange", onFocus);

    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", onFocus);
      document.removeEventListener("visibilitychange", onFocus);
    };
  }, [me, range, backoffMs, loadEvents]);

  const handleDatesSet = useCallback((arg: DatesSetArg) => {
    setRangeTitle(arg.view.title);
    setRange({
      from: arg.start.toISOString(),
      to: arg.end.toISOString(),
    });
  }, []);

  const handleSelectRange = useCallback(
    (arg: DateSelectArg) => {
      if (!me || me.role === "readonly") return;
      setEditorDraft({
        mode: "create",
        initialStartIso: arg.start.toISOString(),
        initialEndIso: arg.end.toISOString(),
      });
    },
    [me]
  );

  const handleEventClick = useCallback(
    (arg: EventClickArg) => {
      const found = events.find((ev) => ev.id === arg.event.id);
      if (!found) return;
      setEditorDraft({
        mode: "edit",
        event: found,
      });
    },
    [events]
  );

  const handleReloadLatestEvent = useCallback(
    async (eventId: string): Promise<NormalizedEvent | null> => {
      if (!me || !range) return null;
      const res = await fetchEvents({
        from: range.from,
        to: range.to,
        displayZone: calendarZone,
      });
      setEvents(res.events);
      setFetchedAt(res.fetchedAt);
      return res.events.find((e) => e.id === eventId) || null;
    },
    [me, range, calendarZone]
  );

  const handleSignOut = async () => {
    await logoutApi();
    setMe(null);
    setEvents([]);
  };

  const fullCalendarEvents = useMemo(
    () =>
      events.map((ev) => {
        const colors = ownerColor(ev.ownerLabel, ev.canEdit);
        return {
          id: ev.id,
          title: `${ev.title} (${ev.ownerLabel})`,
          start: ev.start,
          end: ev.end,
          allDay: ev.allDay,
          backgroundColor: colors.bg,
          borderColor: colors.border,
          textColor: colors.text,
          extendedProps: { raw: ev },
        };
      }),
    [events]
  );

  if (!authChecked) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <h1>{calendarName}</h1>
          <p>Checking session…</p>
        </div>
      </main>
    );
  }

  if (!me) {
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <div className="badge-tz">Timezone: {DEFAULT_TZ}</div>
          <h1>{calendarName}</h1>
          <p className="auth-subtitle">
            Sign in with your approved Google account to view and manually schedule on the
            shared calendar.
          </p>
          {authError && (
            <div className="error-banner" role="alert">
              {authError}
            </div>
          )}
          <a className="btn-primary auth-btn" href={getGoogleLoginHref(false)}>
            Sign in with Google
          </a>
          <button
            type="button"
            className="btn-secondary auth-btn"
            style={{ marginTop: "10px" }}
            disabled={demoLoading}
            onClick={async () => {
              setDemoLoading(true);
              setAuthError(null);
              try {
                await startDemoSession();
                await loadSession();
              } catch (err) {
                setAuthError(
                  err instanceof Error ? err.message : "Unable to start demo session."
                );
              } finally {
                setDemoLoading(false);
              }
            }}
          >
            {demoLoading ? "Opening Read-Only Demo…" : "View as Demo Reviewer (Read-Only)"}
          </button>
          <p className="auth-footnote">
            Strictly a manual shared calendar &mdash; natural-language and voice scheduling run
            via Claude Desktop / Gemini MCP.
          </p>
        </div>
      </main>
    );
  }

  return (
    <div className="app-shell">
      {/* Top Bar */}
      <header className="top-bar">
        <div className="brand-group">
          <h1 className="cal-title">{calendarName}</h1>
          <span className="pill tz-pill" title="Shared Calendar Timezone">
            {calendarZone}
          </span>
          <span
            className={`pill user-pill ${
              me.displayName.toLowerCase().includes("user b") ? "user-b" : "user-a"
            }`}
          >
            {me.displayName} ({me.role === "readonly" ? "Read-Only" : "Member"})
          </span>
        </div>

        <div className="controls-group">
          <div className="nav-buttons" role="group" aria-label="Calendar navigation">
            <button
              type="button"
              className="btn-secondary small"
              onClick={() => calendarRef.current?.getApi().prev()}
              aria-label="Previous"
            >
              ‹
            </button>
            <button
              type="button"
              className="btn-secondary small"
              onClick={() => calendarRef.current?.getApi().today()}
            >
              Today
            </button>
            <button
              type="button"
              className="btn-secondary small"
              onClick={() => calendarRef.current?.getApi().next()}
              aria-label="Next"
            >
              ›
            </button>
          </div>

          <span className="range-label">{rangeTitle}</span>

          <div className="view-toggle" role="group" aria-label="Calendar view">
            <button
              type="button"
              className={`btn-secondary small ${viewType === "timeGridDay" ? "active" : ""}`}
              onClick={() => {
                setViewType("timeGridDay");
                calendarRef.current?.getApi().changeView("timeGridDay");
              }}
            >
              Day
            </button>
            <button
              type="button"
              className={`btn-secondary small ${viewType === "timeGridWeek" ? "active" : ""}`}
              onClick={() => {
                setViewType("timeGridWeek");
                calendarRef.current?.getApi().changeView("timeGridWeek");
              }}
            >
              Week
            </button>
          </div>

          {me.role === "member" && (
            <button
              type="button"
              className="btn-primary small"
              onClick={() => {
                const start = new Date();
                start.setMinutes(0, 0, 0);
                start.setHours(start.getHours() + 1);
                const end = new Date(start.getTime() + 60 * 60 * 1000);
                setEditorDraft({
                  mode: "create",
                  initialStartIso: start.toISOString(),
                  initialEndIso: end.toISOString(),
                });
              }}
            >
              + Add Event
            </button>
          )}

          <button
            type="button"
            className="btn-secondary small"
            onClick={() => void loadEvents(range, "Calendar refreshed.")}
            disabled={isRefreshing}
          >
            {isRefreshing ? "Syncing…" : "Refresh"}
          </button>

          <button
            type="button"
            className="btn-ghost small"
            onClick={() => void handleSignOut()}
          >
            Sign out
          </button>
        </div>
      </header>

      {/* Status / Relink Banners */}
      <div className="status-strip">
        <div className="sync-info">
          <span className={`sync-dot ${staleReason ? "stale" : "live"}`} />
          <span>
            {fetchedAt
              ? `Last synced: ${formatTimeShort(fetchedAt, calendarZone)} (${calendarZone})`
              : "Connecting…"}
          </span>
        </div>

        <div className="legend">
          <span className="legend-item user-a-dot">User A</span>
          <span className="legend-item user-b-dot">User B</span>
          <span className="legend-item ext-dot">External / Read-only</span>
        </div>
      </div>

      {me.needsRelink && (
        <div className="relink-banner" role="alert">
          <span>Google Calendar grant expired or revoked.</span>
          <a className="btn-primary small" href={getGoogleLoginHref(true)}>
            Relink Google Account
          </a>
        </div>
      )}

      {staleReason && !me.needsRelink && (
        <div className="stale-banner" role="status">
          {staleReason}
        </div>
      )}

      <div className="sr-only" aria-live="polite">
        {announcement}
      </div>

      {/* Calendar Grid */}
      <main className="calendar-container">
        <FullCalendar
          ref={calendarRef}
          plugins={[timeGridPlugin, interactionPlugin, luxon3Plugin]}
          initialView="timeGridDay"
          headerToolbar={false}
          timeZone={calendarZone}
          allDaySlot={true}
          nowIndicator={true}
          selectable={me.role === "member"}
          selectMirror={true}
          editable={false}
          slotMinTime="07:00:00"
          slotMaxTime="21:00:00"
          slotDuration="00:30:00"
          height="100%"
          events={fullCalendarEvents}
          datesSet={handleDatesSet}
          select={handleSelectRange}
          eventClick={handleEventClick}
        />
      </main>

      {editorDraft && (
        <EventEditorModal
          draft={editorDraft}
          calendarZone={calendarZone}
          actorRole={me.role}
          onClose={() => setEditorDraft(null)}
          onSuccess={async (msg) => {
            await loadEvents(range, msg);
          }}
          onReloadLatest={handleReloadLatestEvent}
        />
      )}
    </div>
  );
}
