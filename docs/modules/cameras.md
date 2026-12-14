# Module – Cameras, Live Monitoring and Notifications

Users link IP cameras to their account, and admins can link cameras for any user. While a camera
is monitored, the backend reads its live stream and runs the trained accident model
(`models/accident_yolo.pt`, see `detection.md`) on the frames. When an accident is confirmed, it
stores an **incident** with a snapshot and alerts the camera owner and every admin. The alert is
saved as an in-app notification and also pushed over the WebSocket.

- Code: `app/modules/cameras/` (streams, monitor, supervisor, service, router) and
  `app/modules/notifications/`
- Collections: `cameras`, `camera_incidents`, `notifications` (deleted automatically after 90 days),
  `service_leases`

## How a live accident is detected

1. The **supervisor** starts with the API. Every 5 s it compares the cameras that have monitoring
   on with the monitors it is running. It starts and stops monitors to match, and restarts a
   monitor when the stream URL changes.
2. Each **monitor** is one background thread per camera. It connects with OpenCV/FFmpeg (open and
   read timeouts are `CAMERA_OPEN_TIMEOUT_SECONDS`) and reads frames continuously, so the stream
   never lags behind. It runs the model on `CAMERA_SAMPLE_FPS` frames per second.
3. **Confirmation:** an incident is raised only when at least `CAMERA_MIN_HITS` sampled frames
   inside `CAMERA_WINDOW_SECONDS` reach `ACCIDENT_CONFIDENCE_THRESHOLD`. With the defaults that is
   3 frames inside 3 s at 2 fps, so a single noisy frame never triggers an alert.
4. **Cooldown:** after an alert the camera stays quiet for `CAMERA_ALERT_COOLDOWN_SECONDS`
   (default 120 s), so one crash produces one alert and not hundreds. The cooldown also holds
   across server restarts.
5. **On an incident:**
   - the incident is stored with its confidence, frame hits, location and a JPEG snapshot of the
     strongest frame, with the boxes drawn on it;
   - the camera's `incidentCount` and `lastIncidentAt` are updated;
   - `incident.detected` is pushed to all admins and to the owner;
   - a `camera_accident` notification is stored for the owner and for each active admin.
6. If the stream drops, the camera goes `offline` and the monitor reconnects with back-off, up to
   `CAMERA_RECONNECT_MAX_SECONDS`.

**Location:** the incident uses the camera's latitude and longitude when they are set. Otherwise it
falls back to the default Chennai location, and `location.source` is then `"default"`.

**Multiple workers:** only one API process runs the monitors at a time. This is enforced by a
lease in MongoDB that lasts 30 s and is renewed every 5 s. If that process dies, another one
takes over within about 30 s. Redis is not needed for this, though it is still needed to fan
WebSocket events out across workers (see `realtime.md`).

### Camera `status`

| Status | Meaning |
|---|---|
| `idle` | Monitoring is switched off |
| `connecting` | Monitoring was just switched on, or the monitor is reconnecting |
| `online` | Frames are arriving. A heartbeat is sent every 10 s, and the camera is shown as `offline` after 45 s with no heartbeat |
| `offline` | The stream cannot be reached, or it stopped sending frames |
| `error` | The camera cannot be monitored (bad URL, or over `CAMERA_MAX_MONITORED`). See `statusMessage` |
| `waiting_model` | No accident model is installed on the server |

## User endpoints (`/api/v1/cameras`, any signed-in user, own cameras only)

| Method & path | Purpose |
|---|---|
| `GET /cameras/summary` | Counts: `total` linked, `monitoring`, `online`, `offline`, `error`, `idle`, `incidentsTotal`, `incidentsOpen`, `incidentsToday`, `monitoringAvailable` |
| `POST /cameras/test` `{streamUrl}` | Try a URL before linking it. Returns `reachable`, `width`, `height`, `fps`, `latencyMs` and `error` |
| `GET /cameras?page&pageSize&search` | My cameras |
| `POST /cameras` | Link a camera (201) |
| `GET /cameras/{id}` | One camera |
| `PATCH /cameras/{id}` | Edit `name`, `streamUrl`, location or `monitoringEnabled`. Send `clearLocation: true` to remove the location |
| `POST /cameras/{id}/start` / `stop` | Turn live monitoring on or off |
| `DELETE /cameras/{id}` | Unlink the camera. Its incidents are kept |
| `GET /cameras/incidents?cameraId&status&fromDate&toDate&page&pageSize` | Accidents detected on my cameras, newest first |
| `GET /cameras/incidents/{id}` | One incident |
| `GET /cameras/incidents/{id}/snapshot` | The JPEG snapshot |
| `PATCH /cameras/incidents/{id}` `{status, note?}` | Set the status to `acknowledged`, `resolved` or `false_alarm` |

Link request:

```json
{
  "name": "Anna Salai Junction",
  "streamUrl": "rtsp://admin:pass@192.168.1.20:554/stream1",
  "latitude": 13.0604,
  "longitude": 80.2496,
  "locationName": "Anna Salai, Chennai",
  "monitoringEnabled": true
}
```

`latitude` and `longitude` are optional, but they must be sent together. Accepted URL schemes are
`rtsp`, `rtsps`, `http` and `https` (MJPEG, HLS and similar).

**Stream credentials are never returned.** Responses show `rtsp://admin:****@…`. To keep the
current URL when editing, leave `streamUrl` out of the PATCH body.

Another user's camera or incident returns **403**.

## Admin endpoints (`/api/v1/admin/cameras`, ADMIN only)

These are the same endpoints, but they cover all cameras and every response includes an `owner`
object (`id`, `fullName`, `email`).

| Extra | Purpose |
|---|---|
| `POST /admin/cameras` with `ownerId` | Link a camera for a user. Leave `ownerId` out to link it to the admin. The owner sees and controls it like their own, and `linkedBy` records the admin |
| `GET /admin/cameras?ownerId&monitoring=true|false&search` | Filter cameras |
| `GET /admin/cameras/summary` | System-wide counts, plus `owners` (how many users have cameras) |
| `GET /admin/cameras/incidents?ownerId&cameraId&status&fromDate&toDate` | All incidents |

## Notifications (`/api/v1/notifications`, any signed-in user)

| Method & path | Purpose |
|---|---|
| `GET /notifications?unreadOnly=true&page&pageSize` | My notifications, newest first |
| `GET /notifications/unread-count` | `{unread}` for the bell badge |
| `PATCH /notifications/{id}/read` | Mark one as read |
| `PATCH /notifications/read-all` | Mark all as read |
| `DELETE /notifications/{id}` | Delete one |

Types:
- `camera_accident`: `data` has `incidentId`, `cameraId`, `confidence`, `latitude`,
  `longitude`.
- `video_accident`: an uploaded video's detection found an accident. `data` has `videoId` and
  `detectionId`.

Both types go to the owner and all active admins.

## Frontend notes

- **Live alerts:** connect the user app to `/ws/user` and the admin console to `/ws/admin`. On
  `incident.detected`, show a toast or banner and refetch the incidents list. On
  `notification.created`, refetch the unread count.
- **Snapshots** need the `Authorization` header, so a plain `<img src>` will not work. Fetch the
  image as a blob instead:
  ```ts
  const res = await api.get(incident.snapshotPath, { responseType: "blob" });
  setSrc(URL.createObjectURL(res.data));
  ```
- `snapshotPath` is a full API path (`/api/v1/cameras/incidents/{id}/snapshot`), so use it as is.

## Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `CAMERA_MONITORING_ENABLED` | `true` | Run the supervisor in this deployment |
| `CAMERA_SAMPLE_FPS` | `2` | Frames analysed per second per camera |
| `CAMERA_WINDOW_SECONDS` / `CAMERA_MIN_HITS` | `3` / `4` | How many hits, within how many seconds, confirm an accident |
| `CAMERA_ALERT_COOLDOWN_SECONDS` | `120` | Quiet period after an alert |
| `CAMERA_MAX_MONITORED` | `8` | The most cameras monitored at once. Cameras over the limit get status `error` |
| `CAMERA_OPEN_TIMEOUT_SECONDS` | `10` | Timeout for connecting and reading |
| `CAMERA_RECONNECT_MAX_SECONDS` | `60` | Longest back-off between reconnects |
| `CAMERA_ALLOW_FILE_SOURCES` | `false` | Allow local video file paths as "cameras", for demos. Refused in production |

CPU cost grows with `cameras × CAMERA_SAMPLE_FPS`. On a laptop CPU, yolo11n handles about 8
cameras at 2 fps comfortably.

## Demo without a real CCTV camera

- **Phone as a camera:** install an IP camera app on an Android phone (for example "IP Webcam"),
  start the server, and link `http://<phone-ip>:8080/video`. The phone and the backend must be on
  the same Wi-Fi network.
- **Recorded crash clip:** set `CAMERA_ALLOW_FILE_SOURCES=true` in `.env` (development only) and
  link the absolute path of a video file, such as `/Users/me/clips/crash.mp4`. The file loops at
  real-time speed, exactly like a live feed.

## Limitations

- Camera incidents are not yet shown on the `/detections/map` endpoints, which cover uploaded
  videos only. Use `/cameras/incidents` for camera incident locations.
- Notifications are in-app only (stored, plus the socket). There is no email, SMS or push yet.
- The model is the same as the one used for uploaded videos, so its accuracy (mAP50 ≈ 0.84) and
  its blind spots apply here too. Treat alerts as "needs a human look", and use `false_alarm` to
  record mistakes.
