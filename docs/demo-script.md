# Split-Screen Demo Script (4m 45s)

## Screen Layout
- **Left Half**: **Claude Desktop** connected to `https://shared-calendar-mcp.vercel.app/mcp` via `mcp_server/stdio_bridge.py` using voice input (Claude Desktop mic or Windows Voice Typing `Win+H`)
- **Top Right**: Official Google Calendar (`https://calendar.google.com`) showing the **Shared Scheduler Demo** calendar
- **Bottom Right**: Deployed Vercel Next.js Calendar UI (`https://shared-calendar-web-alpha.vercel.app`) — strictly manual calendar & conflict UI

---

## Timeline

- **0:00 – 0:25 | Surface & Identity Verification**
  - Show all three panes and point out the shared calendar name (`Shared Scheduler Demo`) and timezone (`Asia/Kolkata`).
  - Point out Claude Desktop connected as **User A** (ask *"Who am I?"* via `whoami`) and User A's browser badge in the Vercel UI.

- **0:25 – 1:15 | User A Voice Add & Edit**
  - Focus Claude Desktop, press the mic / `Win+H`, and dictate:
    > *"Schedule a 1-hour Architecture Review today at 2:00 PM IST."*
  - Wait for confirmation, then dictate:
    > *"Move my Architecture Review to 2:30 PM IST today."*
  - Show **Architecture Review (14:30–15:30 IST)** appear in both Official Google Calendar (top-right) and the Vercel UI (bottom-right) on the automatic 5-second refresh.

- **1:15 – 2:20 | User B Cross-User Conflict & Two-Turn Voice Resolution**
  - Switch Claude Desktop to **User B** (swap `.env.user_a` -> `.env.user_b` in `claude_desktop_config.json` and reopen Claude) and confirm via `whoami`.
  - Press `Win+H` and dictate:
    > *"Schedule a 1-hour Design Sync today from 2:00 PM to 3:00 PM IST."*
  - Claude invokes `create_event`, receives `409 SCHEDULE_CONFLICT`, and responds:
    > *"14:00–15:00 overlaps with User A's 14:30–15:30 booking. I can offer 13:30–14:30 or 15:30–16:30 IST."*
  - Dictate the second option:
    > *"Book the 3:30 to 4:30 PM slot."*
  - Claude submits the preserved draft with the chosen interval and confirms creation. Show both right panes reflect **Design Sync (15:30–16:30 IST)**.

- **2:20 – 3:05 | User B Voice Move & Delete**
  - Dictate:
    > *"Move my Design Sync to 4:30 PM today."*
  - Show the event move to `16:30–17:30 IST` on both right panes.
  - Dictate:
    > *"Cancel my Design Sync today."*
  - Show the event disappear from Google Calendar and the Vercel UI.

- **3:05 – 4:00 | Manual Web Conflict & Live Google Calendar Sync**
  - In the Vercel UI (bottom-right, signed in as User B), drag-select `14:00–15:00` and click **Book Event**.
  - Point out the yellow conflict panel displaying **User A**, the overlapping range, and clickable same-day alternatives; click one alternative to show the draft update and focus move to Save, then cancel or save cleanly.
  - In Official Google Calendar (top-right), make a small edit to an event (or add a quick block) and show it automatically surface in the Vercel UI within one 5-second poll cycle.

- **4:00 – 4:45 | User A Cleanup & Wrap-Up**
  - Switch back to User A's Gemini terminal and dictate:
    > *"Delete my Architecture Review today."*
  - Show both right panes clear cleanly. Briefly mention the `README.md`, 19 automated pytest checks + Next.js CI checks, and reviewer access guide.
