"use client";

import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  ApiClientError,
  createEventApi,
  createIdempotencyKey,
  deleteEventApi,
  updateEventApi,
} from "@/lib/api";
import {
  COMMON_TIMEZONES,
  formatReadableRange,
  isoToLocalInputValue,
  localInputToRfc3339,
} from "@/lib/timezone";
import type {
  AlternativeSlot,
  NormalizedEvent,
  ScheduleConflictDetail,
} from "@/types/calendar";

export interface EditorDraft {
  mode: "create" | "edit";
  event?: NormalizedEvent;
  initialStartIso?: string;
  initialEndIso?: string;
}

interface EventEditorModalProps {
  draft: EditorDraft;
  calendarZone: string;
  actorRole: "member" | "readonly";
  onClose: () => void;
  onSuccess: (message: string) => Promise<void>;
  onReloadLatest: (eventId: string) => Promise<NormalizedEvent | null>;
}

export function EventEditorModal({
  draft,
  calendarZone,
  actorRole,
  onClose,
  onSuccess,
  onReloadLatest,
}: EventEditorModalProps) {
  const isEdit = draft.mode === "edit" && Boolean(draft.event);
  const existing = draft.event;
  const isReadOnly =
    actorRole === "readonly" || (isEdit && existing ? !existing.canEdit : false);

  const initialZone = existing?.timeZone || calendarZone;
  const [title, setTitle] = useState(existing?.title || "");
  const [timeZone, setTimeZone] = useState(initialZone);
  const [startLocal, setStartLocal] = useState(() =>
    existing
      ? existing.allDay
        ? `${existing.start}T09:00`
        : isoToLocalInputValue(existing.start, initialZone)
      : isoToLocalInputValue(draft.initialStartIso || new Date().toISOString(), initialZone)
  );
  const [endLocal, setEndLocal] = useState(() =>
    existing
      ? existing.allDay
        ? `${existing.start}T10:00`
        : isoToLocalInputValue(existing.end, initialZone)
      : isoToLocalInputValue(
          draft.initialEndIso || new Date(Date.now() + 3600000).toISOString(),
          initialZone
        )
  );
  const [description, setDescription] = useState(existing?.description || "");
  const [currentEtag, setCurrentEtag] = useState(existing?.etag || "");

  const [saving, setSaving] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [checkingStatus, setCheckingStatus] = useState(false);
  const [staleReloadNeeded, setStaleReloadNeeded] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [conflict, setConflict] = useState<ScheduleConflictDetail | null>(null);

  const saveBtnRef = useRef<HTMLButtonElement | null>(null);
  const titleInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!isReadOnly) {
      titleInputRef.current?.focus();
    }
  }, [isReadOnly]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !saving) {
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, saving]);

  // Live conversion preview into the shared calendar timezone when editing in another zone
  const conversionPreview = useMemo(() => {
    if (timeZone === calendarZone || !startLocal || !endLocal) {
      return null;
    }
    try {
      const s = localInputToRfc3339(startLocal, timeZone);
      const e = localInputToRfc3339(endLocal, timeZone);
      return formatReadableRange(s, e, calendarZone);
    } catch {
      return null;
    }
  }, [startLocal, endLocal, timeZone, calendarZone]);

  const handleSelectAlternative = (alt: AlternativeSlot) => {
    setTimeZone(alt.timeZone);
    setStartLocal(isoToLocalInputValue(alt.start, alt.timeZone));
    setEndLocal(isoToLocalInputValue(alt.end, alt.timeZone));
    setErrorMsg(null);
    // Keep draft intact and move focus to Save so user triggers a fresh recheck
    requestAnimationFrame(() => {
      saveBtnRef.current?.focus();
    });
  };

  const handleReloadEvent = async () => {
    if (!existing) return;
    setSaving(true);
    setErrorMsg(null);
    try {
      const fresh = await onReloadLatest(existing.id);
      if (!fresh) {
        setErrorMsg("This event was deleted externally.");
        return;
      }
      setTitle(fresh.title);
      setTimeZone(fresh.timeZone || calendarZone);
      setStartLocal(isoToLocalInputValue(fresh.start, fresh.timeZone || calendarZone));
      setEndLocal(isoToLocalInputValue(fresh.end, fresh.timeZone || calendarZone));
      setDescription(fresh.description || "");
      setCurrentEtag(fresh.etag);
      setStaleReloadNeeded(false);
    } finally {
      setSaving(false);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isReadOnly || saving) return;

    setErrorMsg(null);
    setConflict(null);
    setStaleReloadNeeded(false);

    let startIso: string;
    let endIso: string;
    try {
      startIso = localInputToRfc3339(startLocal, timeZone);
      endIso = localInputToRfc3339(endLocal, timeZone);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Invalid date or time.");
      return;
    }

    const cleanTitle = title.trim();
    if (!cleanTitle) {
      setErrorMsg("Event title is required.");
      return;
    }

    setSaving(true);
    const idempotencyKey = createIdempotencyKey();

    try {
      if (isEdit && existing) {
        const updated = await updateEventApi(
          existing.id,
          {
            title: cleanTitle,
            start: startIso,
            end: endIso,
            timeZone,
            description,
          },
          currentEtag,
          idempotencyKey
        );
        await onSuccess(`Updated "${updated.title}".`);
      } else {
        const created = await createEventApi(
          {
            title: cleanTitle,
            start: startIso,
            end: endIso,
            timeZone,
            description,
          },
          idempotencyKey
        );
        await onSuccess(`Scheduled "${created.title}".`);
      }
      onClose();
    } catch (err) {
      if (err instanceof ApiClientError) {
        if (err.status === 409 && err.conflict) {
          setConflict(err.conflict);
          setErrorMsg(null);
        } else if (err.status === 412) {
          setStaleReloadNeeded(true);
          setErrorMsg(
            "This event changed externally since you opened it. Reload the latest version before saving."
          );
        } else if (err.code === "UNRESOLVED_WRITE" || err.status === 503) {
          setCheckingStatus(true);
          setErrorMsg("Checking booking status… refreshing calendar before retrying.");
          try {
            await onSuccess("Refreshed calendar after uncertain write status.");
          } finally {
            setCheckingStatus(false);
          }
        } else {
          setErrorMsg(err.message);
        }
      } else {
        setErrorMsg("Network error while saving event. Your draft has been kept.");
      }
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async () => {
    if (!existing || isReadOnly || saving) return;
    setSaving(true);
    setErrorMsg(null);
    const idempotencyKey = createIdempotencyKey();
    try {
      await deleteEventApi(existing.id, currentEtag, idempotencyKey);
      await onSuccess(`Deleted "${existing.title}".`);
      onClose();
    } catch (err) {
      if (err instanceof ApiClientError) {
        if (err.status === 412) {
          setStaleReloadNeeded(true);
          setConfirmDelete(false);
          setErrorMsg("Event changed externally. Reload latest revision before deleting.");
        } else if (err.code === "UNRESOLVED_WRITE" || err.status === 503) {
          setCheckingStatus(true);
          setErrorMsg("Checking booking status… refreshing calendar.");
          try {
            await onSuccess("Refreshed calendar after uncertain delete status.");
          } finally {
            setCheckingStatus(false);
          }
        } else {
          setErrorMsg(err.message);
        }
      } else {
        setErrorMsg("Network error deleting event.");
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="editor-modal-title"
    >
      <div className="modal-card">
        <div className="modal-header">
          <div>
            <h2 id="editor-modal-title">
              {isReadOnly
                ? "Event Details (Read-Only)"
                : isEdit
                ? "Edit Event"
                : "New Shared Event"}
            </h2>
            {existing && (
              <div className="modal-meta">
                <span className="pill">{existing.ownerLabel}</span>
                <span className="pill subtle">Source: {existing.source}</span>
              </div>
            )}
          </div>
          <button
            type="button"
            className="btn-ghost"
            onClick={onClose}
            disabled={saving}
            aria-label="Close modal"
          >
            ✕
          </button>
        </div>

        <form onSubmit={handleSubmit} className="editor-form">
          <label className="field">
            <span>Title</span>
            <input
              ref={titleInputRef}
              type="text"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
              disabled={isReadOnly || saving}
              maxLength={200}
              placeholder="e.g., Design Sync"
              required
            />
          </label>

          <div className="field-row">
            <label className="field">
              <span>Start ({timeZone})</span>
              <input
                type="datetime-local"
                value={startLocal}
                onChange={(e) => setStartLocal(e.target.value)}
                disabled={isReadOnly || saving}
                required
              />
            </label>

            <label className="field">
              <span>End ({timeZone})</span>
              <input
                type="datetime-local"
                value={endLocal}
                onChange={(e) => setEndLocal(e.target.value)}
                disabled={isReadOnly || saving}
                required
              />
            </label>
          </div>

          <label className="field">
            <span>IANA Timezone</span>
            <select
              value={timeZone}
              onChange={(e) => setTimeZone(e.target.value)}
              disabled={isReadOnly || saving}
            >
              {COMMON_TIMEZONES.map((tz) => (
                <option key={tz} value={tz}>
                  {tz}
                </option>
              ))}
              {!COMMON_TIMEZONES.includes(timeZone as (typeof COMMON_TIMEZONES)[number]) && (
                <option value={timeZone}>{timeZone}</option>
              )}
            </select>
          </label>

          {conversionPreview && (
            <div className="conversion-preview">
              Shared calendar time: <strong>{conversionPreview}</strong>
            </div>
          )}

          <label className="field">
            <span>Description</span>
            <textarea
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              disabled={isReadOnly || saving}
              maxLength={2000}
              placeholder="Optional agenda or notes"
            />
          </label>

          {conflict && (
            <div className="conflict-panel" role="alert" aria-live="assertive">
              <div className="conflict-title">
                Schedule Conflict Detected
              </div>
              <p className="conflict-summary">
                Overlaps with{" "}
                <strong>{conflict.conflicts[0]?.ownerLabel || "another booking"}</strong>:{" "}
                {conflict.conflicts[0]
                  ? formatReadableRange(
                      conflict.conflicts[0].start,
                      conflict.conflicts[0].end,
                      calendarZone
                    )
                  : conflict.message}
              </p>

              {conflict.alternatives.length > 0 ? (
                <div className="alternatives-wrap">
                  <div className="alternatives-label">
                    Available same-day options (click to update draft, then Save):
                  </div>
                  <div className="alternatives-grid">
                    {conflict.alternatives.map((alt) => (
                      <button
                        key={`${alt.start}-${alt.end}`}
                        type="button"
                        className="btn-alternative"
                        onClick={() => handleSelectAlternative(alt)}
                      >
                        {formatReadableRange(alt.start, alt.end, alt.timeZone)}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <p className="no-alternatives">
                  No same-day open slots fit within working hours. Please pick another date.
                </p>
              )}
            </div>
          )}

          {errorMsg && (
            <div className="error-banner" role="alert">
              <span>{errorMsg}</span>
              {staleReloadNeeded && (
                <button
                  type="button"
                  className="btn-secondary small"
                  onClick={handleReloadEvent}
                  disabled={saving}
                >
                  Reload Latest
                </button>
              )}
            </div>
          )}

          {checkingStatus && (
            <div className="status-banner" role="status">
              Checking booking status…
            </div>
          )}

          <div className="modal-actions">
            {isEdit && !isReadOnly && (
              <div className="delete-group">
                {!confirmDelete ? (
                  <button
                    type="button"
                    className="btn-danger-outline"
                    onClick={() => setConfirmDelete(true)}
                    disabled={saving}
                  >
                    Delete
                  </button>
                ) : (
                  <>
                    <button
                      type="button"
                      className="btn-danger"
                      onClick={handleDelete}
                      disabled={saving}
                    >
                      {saving ? "Deleting…" : "Confirm Delete"}
                    </button>
                    <button
                      type="button"
                      className="btn-ghost"
                      onClick={() => setConfirmDelete(false)}
                      disabled={saving}
                    >
                      Keep
                    </button>
                  </>
                )}
              </div>
            )}

            <div className="primary-actions">
              <button
                type="button"
                className="btn-secondary"
                onClick={onClose}
                disabled={saving}
              >
                {isReadOnly ? "Close" : "Cancel"}
              </button>
              {!isReadOnly && (
                <button
                  ref={saveBtnRef}
                  type="submit"
                  className="btn-primary"
                  disabled={saving || staleReloadNeeded}
                >
                  {saving ? "Saving…" : isEdit ? "Save Changes" : "Book Event"}
                </button>
              )}
            </div>
          </div>
        </form>
      </div>
    </div>
  );
}
