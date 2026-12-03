export const COMMON_TIMEZONES = [
  "Asia/Kolkata",
  "UTC",
  "America/New_York",
  "America/Los_Angeles",
  "Europe/London",
  "Europe/Berlin",
  "Asia/Singapore",
  "Asia/Tokyo",
  "Australia/Sydney",
] as const;

/**
 * Compute the UTC offset string ("+05:30", "-04:00", "+00:00") for a given
 * Date instant in an IANA timeZone using Intl.DateTimeFormat.
 */
export function getOffsetForZone(date: Date, timeZone: string): string {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone,
    timeZoneName: "longOffset",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(date);

  const tzPart = parts.find((p) => p.type === "timeZoneName")?.value || "GMT+00:00";
  if (tzPart === "GMT" || tzPart === "UTC") {
    return "+00:00";
  }
  const match = tzPart.match(/GMT([+-]\d{2}:\d{2})/);
  if (match) {
    return match[1];
  }
  const shortMatch = tzPart.match(/GMT([+-]\d{1,2})/);
  if (shortMatch) {
    const sign = shortMatch[1][0];
    const hrs = shortMatch[1].slice(1).padStart(2, "0");
    return `${sign}${hrs}:00`;
  }
  return "+00:00";
}

/**
 * Format an ISO instant string into "YYYY-MM-DDTHH:mm" in a target IANA timeZone
 * for `<input type="datetime-local" />`.
 */
export function isoToLocalInputValue(isoInstant: string, timeZone: string): string {
  const date = new Date(isoInstant);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).formatToParts(date);

  const get = (type: string) => parts.find((p) => p.type === type)?.value || "00";
  const hour = get("hour") === "24" ? "00" : get("hour");
  return `${get("year")}-${get("month")}-${get("day")}T${hour}:${get("minute")}`;
}

/**
 * Convert a wall-time string ("YYYY-MM-DDTHH:mm") interpreted in `timeZone`
 * into an explicit RFC3339 timestamp with the exact zone offset.
 */
export function localInputToRfc3339(localValue: string, timeZone: string): string {
  const trimmed = localValue.trim();
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(trimmed)) {
    throw new Error("Please enter a valid date and time.");
  }

  // Iteratively resolve the exact offset for the wall time in the target IANA zone.
  const [datePart, timePart] = trimmed.split("T");
  const [y, m, d] = datePart.split("-").map(Number);
  const [hh, mm] = timePart.split(":").map(Number);

  // Initial guess in UTC, then refine offset twice to converge across DST boundaries
  let guessUtcMs = Date.UTC(y, m - 1, d, hh, mm, 0);
  let offset = getOffsetForZone(new Date(guessUtcMs), timeZone);
  for (let i = 0; i < 2; i += 1) {
    const sign = offset[0] === "-" ? -1 : 1;
    const [oh, om] = offset.slice(1).split(":").map(Number);
    const offsetMs = sign * (oh * 60 + om) * 60 * 1000;
    guessUtcMs = Date.UTC(y, m - 1, d, hh, mm, 0) - offsetMs;
    offset = getOffsetForZone(new Date(guessUtcMs), timeZone);
  }

  // Verify the resolved instant actually formats back to the same wall clock (catches DST gaps)
  const roundTrip = isoToLocalInputValue(new Date(guessUtcMs).toISOString(), timeZone);
  if (roundTrip !== trimmed) {
    throw new Error(`Time ${trimmed} does not exist in ${timeZone}.`);
  }

  return `${trimmed}:00${offset}`;
}

export function formatReadableRange(
  startIso: string,
  endIso: string,
  timeZone: string
): string {
  const s = new Date(startIso);
  const e = new Date(endIso);
  if (Number.isNaN(s.getTime()) || Number.isNaN(e.getTime())) {
    return `${startIso} - ${endIso}`;
  }
  const dayFmt = new Intl.DateTimeFormat("en-IN", {
    timeZone,
    weekday: "short",
    month: "short",
    day: "numeric",
  });
  const timeFmt = new Intl.DateTimeFormat("en-IN", {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  return `${dayFmt.format(s)}, ${timeFmt.format(s)}–${timeFmt.format(e)} (${timeZone})`;
}

export function formatTimeShort(iso: string, timeZone: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return iso;
  }
  return new Intl.DateTimeFormat("en-IN", {
    timeZone,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(d);
}
