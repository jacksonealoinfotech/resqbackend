# Module – Real-time Feed (WebSocket)

One global socket per frontend. The backend pushes a small event whenever data changes,
and the frontend refetches the affected pages through the normal REST API.

- Admin console: `ws://<host>/api/v1/ws/admin` (`wss://` in production). Active ADMIN accounts
  only. Receives every event.
- User app: `ws://<host>/api/v1/ws/user`. Active non-admin accounts (users and responders) only.
  Receives only events about the user's own data: their videos, detections, cameras, camera
  incidents, notifications, and their own account (`user.updated` when they or an admin edit the
  profile, `user.password_reset`, `responder.approved` / `responder.rejected`). Same protocol,
  close codes and React provider as the admin feed: only the URL differs.
- Code: `app/api/v1/endpoints/realtime.py` (endpoint), `app/infrastructure/realtime/` (hub, events)

## Protocol (JSON text frames)

| Direction | Message |
|---|---|
| client → server, within 10 s of connecting | `{"type": "auth", "token": "<access token>"}` |
| server → client | `{"type": "ready", "user": {"id", "fullName"}, "events": [ …all event names… ]}` |
| server → client | `{"type": "event", "event": "detection.completed", "resource": "detections", "action": "completed", "id": "<entity id>", "data": {…}, "at": "<ISO time>"}` |
| server → client, every 25 s | `{"type": "ping"}` (ignore it) |
| client → server, optional | `{"type": "ping"}` → `{"type": "pong"}` |

The token goes in the first message, not the URL, so it never appears in proxy or access logs.
Each endpoint accepts only its own audience (see above). The account is re-checked every 25 s,
and a blocked account is disconnected immediately with 4403.

### Close codes

| Code | Meaning | Frontend action |
|---|---|---|
| 4401 | Missing, invalid or expired token | Refresh the token (`POST /auth/refresh`), reconnect |
| 4403 | Wrong role for this endpoint, inactive, or blocked while connected | Sign out |
| 4400 | First message was not valid JSON | Fix the client |
| 4408 | No auth message within 10 s | Reconnect |
| 4008 | Client too slow to read events | Reconnect and refetch |
| 1008 | Page origin not in `ALLOWED_CORS_ORIGINS` | Configuration problem |
| 1001 / 1006 | Server restart or network drop | Reconnect with back-off |

## Events → pages to refresh

| `resource` | Events | Typical pages |
|---|---|---|
| `videos` | `video.uploaded`, `video.deleted` | Videos list, dashboard |
| `detections` | `detection.queued`, `detection.processing`, `detection.progress`, `detection.completed`, `detection.failed` | Detections list/detail, ongoing list, dashboard, map |
| `users` | `user.registered`, `user.updated`, `user.blocked`, `user.unblocked`, `user.password_reset` | Users list/detail, dashboard |
| `responders` | `responder.applied`, `responder.approved`, `responder.rejected` | Responder approvals, users |
| `cameras` | `camera.linked`, `camera.updated`, `camera.unlinked`, `camera.status` | Cameras list/detail, camera summary |
| `incidents` | `incident.detected`, `incident.updated` | Live incidents list, alert banner/toast, dashboard |
| `notifications` | `notification.created` | Bell badge (`GET /notifications/unread-count`), inbox |

### User app: what to refresh

| Event | Refresh |
|---|---|
| `video.*`, `detection.*` | My videos list (Detect / View details button), my detections, dashboard, map |
| `camera.*`, `incident.*` | My cameras, live incidents |
| `notification.created` | Bell badge, inbox |
| `user.updated` | Profile (`GET /users/me`) |
| `user.password_reset` | Sign out: the password was changed by an admin |
| `responder.approved` / `responder.rejected` | Profile and role-dependent navigation |

`user.blocked` is never delivered: a blocked user's socket is closed with 4403 instead.

`incident.detected` is the live camera accident alert. It goes to every admin and to the camera
owner. `notification.created` goes only to the person the notification is for, on both
endpoints.

`id` is the changed entity: the detection id for `detection.*`, the video id for `video.*`, and
the user id for `user.*` and `responder.*`. `data` carries a short summary (for example
`detection.*` has `detectionId`, `videoId`, `userId`, `status`, `progress`, `accidentDetected`,
`confidenceScore`) so a toast can be shown without a request. Pages still refetch the full data.

`detection.progress` arrives about every 5 % while a video is processed. Update a progress bar
from `data.progress` instead of refetching on every one.

## React: one global hook

```jsx
// src/realtime/AdminSocketProvider.jsx
import { createContext, useContext, useEffect, useRef } from "react";

const SocketContext = createContext(null);
const WS_URL = import.meta.env.VITE_API_WS_URL ?? "ws://localhost:8000/api/v1/ws/admin";

export function AdminSocketProvider({ getAccessToken, refreshAccessToken, onSignOut, children }) {
  const listeners = useRef(new Set());

  useEffect(() => {
    let socket, retry = 0, timer, stopped = false;

    const connect = () => {
      socket = new WebSocket(WS_URL);
      socket.onopen = () => socket.send(JSON.stringify({ type: "auth", token: getAccessToken() }));
      socket.onmessage = (e) => {
        const msg = JSON.parse(e.data);
        if (msg.type === "ready") retry = 0;
        if (msg.type === "event") listeners.current.forEach((fn) => fn(msg));
      };
      socket.onclose = async (e) => {
        if (stopped) return;
        if (e.code === 4403) return onSignOut();
        if (e.code === 4401) await refreshAccessToken().catch(onSignOut);
        timer = setTimeout(connect, Math.min(1000 * 2 ** retry++, 30000)); // back-off
      };
    };
    connect();
    return () => { stopped = true; clearTimeout(timer); socket?.close(); };
  }, []);

  const subscribe = (fn) => { listeners.current.add(fn); return () => listeners.current.delete(fn); };
  return <SocketContext.Provider value={subscribe}>{children}</SocketContext.Provider>;
}

/** Refetch when any of the given resources change, e.g. useRealtime(["detections"], reload). */
export function useRealtime(resources, onChange) {
  const subscribe = useContext(SocketContext);
  useEffect(
    () => subscribe((msg) => {
      if (msg.event === "detection.progress") return;      // handle separately if needed
      if (resources.includes(msg.resource)) onChange(msg);
    }),
    [subscribe, resources.join(","), onChange],
  );
}
```

On a page: `useRealtime(["detections"], () => refetch())`. With React Query:
`useRealtime(["users"], () => queryClient.invalidateQueries({ queryKey: ["users"] }))`.

## Running more than one server process

Without Redis, an event reaches only the sockets connected to the process that made the change.
That is correct for `make dev` (one process). The Dockerfile starts **4 workers**, so for
production set `REDIS_ENABLED=true` and `REDIS_URL`. Every process then publishes to the Redis
channel `saferoad:realtime:admin` and delivers to its own sockets, so all admins see every event.
No other change is needed.

## Guarantees and limits

- Publishing never fails the API request that changed data. A notification error is only logged.
- Events are **notifications, not a log**. Events sent while a browser is disconnected are not
  replayed, so refetch the current page after reconnecting.
- Each socket has a 256-message buffer. A client that stops reading is disconnected (4008) rather
  than growing server memory.
