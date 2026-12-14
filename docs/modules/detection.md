# Module – AI Accident Detection

Runs a YOLO object detector, **fine-tuned on a road-accident dataset**, over a user's uploaded
video and stores whether an accident occurred, when, and how confident the model was.

> A standard pretrained YOLO checkpoint (`yolov8n.pt`, `yolo11n.pt`, …) is trained on COCO: it
> detects cars, trucks and people, but has **no accident class**. Those weights are used only as the
> starting point for fine-tuning. The API refuses to load any checkpoint whose class names do not
> include one listed in `ACCIDENT_CLASS_NAMES`, and answers `503 MODEL_UNAVAILABLE` instead of ever
> producing made-up results.

## Code layout

| File | Responsibility |
|---|---|
| `app/modules/detection/model.py` | Loads the weights once per process (from the app lifespan), validates the accident class, thread-safe inference |
| `app/modules/detection/processor.py` | OpenCV frame-by-frame reading, frame sampling, event grouping, optional annotated video |
| `app/modules/detection/service.py` | Run lifecycle, video download from storage, background job, persistence |
| `app/modules/detection/repository.py` | `accident_detections` collection and indexes |
| `app/modules/detection/router.py` | `POST /videos/{id}/detect`, `GET /videos/{id}/results` |
| `scripts/train_accident_model.py` | Fine-tunes YOLO on an accident dataset and installs the weights |

Ownership checks reuse `VideoService.get` and authentication reuses `require_active_user`.

## 1. Getting model weights (required once)

There is no widely trusted, documented accident checkpoint to download, so you train one. The
weights then have a known dataset, known metrics and a provenance file.

### Pick a dataset

Accident datasets in YOLO format are published on [Roboflow Universe](https://universe.roboflow.com/search?q=accident%20detection),
for example:

- <https://universe.roboflow.com/snegha/accident-detection-model-ndiln>
- <https://universe.roboflow.com/dhamzyy/crash-detection-0qbaa>
- <https://universe.roboflow.com/t5-capstone/accident-detection-hsivv>

Open the page and check three things: the **class names** (you need the exact accident label), the
**license**, and the **version number** (Dataset tab). The workspace and project slugs are the two
parts of the URL after `universe.roboflow.com/`.

### Train (Google Colab GPU recommended; CPU works but is very slow)

```bash
pip install -r requirements-train.txt
export ROBOFLOW_API_KEY=...        # app.roboflow.com → Settings → API keys; never commit it
python scripts/train_accident_model.py \
    --roboflow-workspace snegha \
    --roboflow-project accident-detection-model-ndiln \
    --roboflow-version 1 \
    --base-model yolo11s.pt --epochs 100 \
    --background-dir path/to/normal_traffic_frames
```

`--background-dir` adds images of normal traffic (no accident) to the training split with empty
label files. Without such negatives the model learns "close-up car = accident" and flags almost
every road video. Validate a new model on whole non-accident videos, not only on the dataset's
validation images.

On Colab, run the same commands in a GPU runtime, then download `models/accident_yolo.pt` and
`models/accident_yolo.json` into this repository's `models/` folder.

If you already have a dataset in Ultralytics YOLO format (Kaggle, your own labels, and so on):

```bash
python scripts/train_accident_model.py --data path/to/data.yaml --dataset-source "<dataset URL>"
```

The script writes:

- `models/accident_yolo.pt`: the weights (git-ignored)
- `models/accident_yolo.json`: model card with the dataset URL, base model, classes, validation
  mAP50, mAP50-95, precision, recall and training date

It prints the class names at the end. Put the accident class name(s) into `ACCIDENT_CLASS_NAMES`
and restart the API. Check the log line `accident_model_loaded`, which shows the classes and source.

## 2. Configuration (`.env`)

| Variable | Default | Meaning |
|---|---|---|
| `ACCIDENT_MODEL_PATH` | `models/accident_yolo.pt` | Weights file |
| `ACCIDENT_CLASS_NAMES` | `accident` | Comma-separated class names that mean "accident" (case-insensitive) |
| `NON_ACCIDENT_CLASS_NAMES` | `non accident` | Class names that mean "no accident": an accident box overlapping (IoU ≥ 0.5) a more confident box of these classes is discarded. Empty disables it |
| `ACCIDENT_CONF_THRESHOLD` | `0.7` | Minimum box confidence for a frame to count as positive |
| `DETECTION_SAMPLE_FPS` | `5` | Frames analysed per second of video (frame stride = video fps ÷ this) |
| `DETECTION_EVENT_GAP_SECONDS` | `1.0` | Positive frames closer than this form one event |
| `DETECTION_MIN_HITS` | `5` | Positive frames an event needs (suppresses one-frame flickers) |
| `DETECTION_IMAGE_SIZE` | `640` | Inference image size (match training `--imgsz`) |
| `DETECTION_DEVICE` | *(auto)* | `cpu`, `mps` (Apple Silicon) or `0` (CUDA) |
| `DETECTION_SAVE_ANNOTATED` | `false` | Upload a video of the sampled frames with boxes drawn |
| `DETECTION_MAX_CONCURRENT_JOBS` | `1` | Concurrent videos per API process; extra jobs wait as `pending` |
| `DETECTION_JOB_TIMEOUT_SECONDS` | `3600` | An unfinished job older than this may be restarted |
| `DEFAULT_ACCIDENT_LATITUDE` | `13.0827` | Latitude stored for every detected accident (Chennai) |
| `DEFAULT_ACCIDENT_LONGITUDE` | `80.2707` | Longitude stored for every detected accident |
| `DEFAULT_ACCIDENT_LOCATION_NAME` | `Chennai, Tamil Nadu, India` | Place name shown with the marker |

## 3. How a video is judged

1. The video is streamed from Cloudinary (or read from `uploads/` for local storage) to a temporary
   file, so it is never held in memory. The temp file is always deleted.
2. OpenCV reads it frame by frame. Frames between samples are skipped with `grab()`, which avoids a
   full decode. Each sampled frame goes through the model.
3. A sampled frame is **positive** when an accident-class box scores at least `ACCIDENT_CONF_THRESHOLD`
   and is not vetoed by an overlapping, more confident non-accident box.
4. Positive frames are merged into **events** (`startSeconds`, `endSeconds`, `peakSeconds`,
   `confidence` = peak, `frameHits`). Events with fewer than `DETECTION_MIN_HITS` frames are dropped.
5. `accidentDetected` is true when at least one event remains. `confidenceScore` is the strongest
   event's peak confidence. If there are no events, it is the highest accident score the model gave
   any sampled frame, which shows how close the video came to being flagged.

Corrupted or unsupported files, empty downloads, unreadable frames and model inference errors all
set the status to `failed` with a user-readable `errorMessage`. Decoding problems that do not stop
the analysis are listed in `warnings`.

## 4. API contract (for the React app)

Both endpoints require `Authorization: Bearer <access token>` and only work on the caller's own
videos (`403` otherwise, `404` if the video does not exist).

Admins can upload and check a video using the same detector:

1. `POST /api/v1/admin/videos/upload` with multipart field `file` (optional `description`).
2. `POST /api/v1/admin/videos/{videoId}/detect` to queue analysis; pass `?force=true` to replace a
   completed result.
3. Poll `GET /api/v1/admin/videos/{videoId}/results` until `detectionStatus` is `completed` or
   `failed`.

All three endpoints require an active admin token. Detection still requires trained accident model
weights to be installed on the API server; without them the detect endpoint responds with
`503 MODEL_UNAVAILABLE`.

### `POST /api/v1/videos/{videoId}/detect`

- `202`: run queued: `{"data": {...result, "detectionStatus": "pending"}, "message": "..."}`
- `200`: nothing started. The video already has a **completed** result (the saved record is
  returned as is), or a run is `pending`/`processing`
- `503 MODEL_UNAVAILABLE`: no valid weights are installed on the server

A completed result is the permanent record. `POST …/detect?force=true` re-runs it and replaces it.
Failed runs can always be retried without `force`.

### `GET /api/v1/videos/{videoId}/results`

- `200`: the latest result
- `404`: the video has never been checked

```json
{
  "data": {
    "id": "…", "videoId": "…", "userId": "…",
    "detectionStatus": "completed",
    "progress": 1.0,
    "accidentDetected": true,
    "confidenceScore": 0.91,
    "accidentTimestamps": [
      {"startSeconds": 12.4, "endSeconds": 14.0, "peakSeconds": 13.2, "confidence": 0.91, "frameHits": 9}
    ],
    "processedVideoPath": null,
    "location": {
      "latitude": 13.0827, "longitude": 80.2707,
      "name": "Chennai, Tamil Nadu, India", "source": "default"
    },
    "errorMessage": null,
    "warnings": [],
    "modelName": "accident_yolo.pt",
    "confidenceThreshold": 0.5,
    "sampleFps": 5.0,
    "videoDurationSeconds": 31.2,
    "framesAnalyzed": 156,
    "createdAt": "…", "startedAt": "…", "completedAt": "…"
  }
}
```

### Suggested "Check for Accidents" flow

```js
await api.post(`/videos/${id}/detect`);           // 202, or 200 if already running
let result;
do {
  await new Promise((r) => setTimeout(r, 3000));
  result = (await api.get(`/videos/${id}/results`)).data.data;
  setProgress(result.progress);                    // 0..1 while processing
} while (result.detectionStatus === "pending" || result.detectionStatus === "processing");
// completed → result.accidentDetected / accidentTimestamps / confidenceScore
// failed    → result.errorMessage
```

On page load, `GET /results` shows any previously saved result. A `404` means "not checked yet".

### `GET /api/v1/detections`

The caller's detection results across all their videos, newest first, paginated, with `video`
details. Filters: `status`, `accidentDetected`, `videoId`, `fromDate`, `toDate`, `sort=newest|oldest`,
`page`, `pageSize`. It is always limited to the caller's own videos.

### `GET /api/v1/detections/dashboard`

Everything for the user's dashboard in one call. Query: `recentLimit` (1–20, default 5),
`days` (1–90, default 7), `tz` (IANA time zone for the daily buckets, default `Asia/Kolkata`;
unknown zones return 400).

```json
{
  "data": {
    "summary": {
      "totalVideos": 4, "uncheckedVideos": 1, "totalChecks": 3,
      "completed": 2, "failed": 0, "ongoing": 1,
      "accidentsDetected": 1, "noAccidents": 1, "accidentEvents": 1,
      "highestConfidence": 0.91, "lastCompletedAt": "…"
    },
    "recentCompleted": [ /* full results + video, newest first */ ],
    "recentAccidents": [ /* completed results with accidentDetected=true */ ],
    "ongoing":         [ /* pending/processing, with progress */ ],
    "accidentLocations": [ /* map markers, same shape as the admin map (max 100) */ ],
    "activity": [ {"date": "2026-12-07", "checks": 0, "accidents": 0}, … ],
    "timezone": "Asia/Kolkata"
  }
}
```

`activity` always has one entry per day (oldest first, today last), including days with no
checks, so a chart can plot it directly. `accidentEvents` counts individual accident time ranges
across all videos. `highestConfidence` covers only results where an accident was detected.

### `GET /api/v1/detections/map`

Latitude/longitude of **every detected accident from all users**, newest first, for the user map.
Query: `mine=true` (only the caller's own), `fromDate`, `toDate`, `limit` (1–1000, default 1000).

```json
{
  "data": {
    "total": 2,
    "locations": [
      {"id": "…", "latitude": 13.0827, "longitude": 80.2707,
       "locationName": "Chennai, Tamil Nadu, India", "locationSource": "default",
       "confidenceScore": 0.91, "accidentCount": 1, "detectedAt": "…",
       "isMine": true, "videoId": "…"}
    ]
  }
}
```

Other users' accidents are anonymous (`videoId: null`, no uploader). `total` is the full count,
which may exceed the number of `locations` returned when `limit` applies. While every accident uses
the default Chennai location, all markers sit on the same point, so use marker clustering
(e.g. `react-leaflet-cluster`) or show the count.

### `GET /api/v1/detections/ongoing`

The caller's checks that are still `pending` (waiting for a free slot) or `processing`, oldest
first, paginated (`page`, `pageSize`). Each item is a result plus `video` (`id`, `filename`, `url`,
`uploadedAt`) and `progress` (0–1). Poll it to show a "Checking…" list. Items leave the list
when they finish.

### Location

Every **detected** accident is stored with the configured default location (Chennai), because
videos do not carry GPS data yet. `location.source` is `"default"` so the UI can label it
"approximate". Results without an accident have `location: null`. In MongoDB the location is a
GeoJSON point (`{"type": "Point", "coordinates": [lng, lat]}`) with a `2dsphere` index, ready for
"near" queries when real coordinates are added (`source: "gps"`).

### Admin dashboard (`ADMIN` role, admin portal token)

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/admin/detections/dashboard` | Whole admin dashboard in one call (see below) |
| `GET /api/v1/admin/detections` | Admin detection list screen (see below) |
| `GET /api/v1/admin/detections/stats` | `{total, pending, processing, completed, failed, accidents, noAccidents, users}` for dashboard tiles |
| `GET /api/v1/admin/detections/map?limit=500` | Accident markers: `detectionId`, `videoId`, `latitude`, `longitude`, `locationName`, `locationSource`, `confidenceScore`, `accidentCount`, `firstAccidentSeconds`, `detectedAt`, `videoFilename`, `reportedBy` (max 1000) |
| `GET /api/v1/admin/detections/ongoing` | All users' `pending`/`processing` checks, oldest first, with `video` and `user`; optional `userId`, `page`, `pageSize` |
| `GET /api/v1/admin/detections/{detectionId}` | One result in full (404 if unknown) |

#### `GET /api/v1/admin/detections` (detection list screen)

Query: `page`, `pageSize`, `status`, `accidentDetected`, `userId`, `videoId`, `fromDate`, `toDate`,
`search` (video filename, uploader name/email/phone, or a detection/video/user id; case-insensitive),
`sort` = `newest` (default) | `oldest` | `confidence` (highest first).

Each item is the full result (`detectionStatus`, `progress`, `accidentDetected`, `confidenceScore`,
`accidentTimestamps`, `location`, `processedVideoPath`, `errorMessage`, `warnings`, model parameters,
`createdAt`/`startedAt`/`completedAt`) plus:

| Field | Content |
|---|---|
| `video` | `id`, `filename`, `url`, `uploadedAt`, `contentType`, `sizeBytes`, `description` (null if the video was deleted) |
| `user` | Uploader: `id`, `fullName`, `email`, `phone`, `role`, `accountStatus` |
| `accidentCount`, `firstAccidentSeconds` | Number of accident events and when the first one starts |
| `processingSeconds` | Time from start to completion of the run |
| `alerts` | `sent`, `read`, `lastSentAt` for the notifications this accident produced (null if none) |

For the header tiles, call `GET /api/v1/admin/detections/stats` with the same filters.

#### `GET /api/v1/admin/detections/dashboard`

Query: `recentLimit` (1–20, default 5), `days` (1–90, default 7), `tz` (default `Asia/Kolkata`).

| Field | Content |
|---|---|
| `summary` | `totalUsers` (non-admin accounts), `activeUsers` (ran ≥1 check), `usersWithAccidents`, `totalVideos`, `uncheckedVideos`, `totalChecks`, `pending`, `processing`, `ongoing`, `completed`, `failed`, `accidentsDetected`, `noAccidents`, `accidentEvents`, `accidentRate` (accidents ÷ completed), `highestConfidence`, `lastCompletedAt` |
| `model` | AI model health: `available`, `reason` (why it is unavailable), `name`, `classes`, `accidentClasses`, `dataset`, `baseModel`, `trainedAt`, `validationMetrics` (mAP50, mAP50-95, precision, recall), `device`, `confidenceThreshold`, `sampleFps` |
| `recentAccidents`, `recentCompleted`, `recentFailed` | Full results with `video` and `user`, newest first (`recentFailed` shows `errorMessage`) |
| `ongoing` | All users' pending/processing checks, oldest first, with `progress` |
| `topReporters` | `userId`, `fullName`, `email`, `checks`, `accidents`, `lastCheckAt`; most accidents first |
| `accidentLocations` | Latest 100 map markers (use `/admin/detections/map` for more) |
| `detections` | One page of the full detection list, same items as `GET /admin/detections`. `page`, `pageSize`, `status`, `accidentDetected`, `userId`, `videoId`, `fromDate`, `toDate`, `search` and `sort` apply only to this list |
| `activity` | One entry per day: `date`, `checks`, `accidents`, `failed` |

The list, stats and map endpoints share these filters: `status` (`pending|processing|completed|failed`),
`accidentDetected` (`true|false`), `userId`, `videoId`, `fromDate`, `toDate` (ISO date-times, on
the detection's creation time). The list also takes `page`, `pageSize` and `sort=newest|oldest`.

## 5. MongoDB: `accident_detections`

One document per video (unique index `video_id`), plus indexes on `(user_id, created_at)`,
`created_at`, `(accident_detected, created_at)` and a `2dsphere` index on `location`.
Fields: `video_id`, `user_id`, `detection_status`, `accident_detected`, `confidence_score`,
`accident_timestamps[]`, `processed_video_path`, `processed_video_key`, `progress`,
`error_message`, `warnings`, `model_name`, `model_source`, `confidence_threshold`, `sample_fps`,
`video_duration_seconds`, `frames_analyzed`, `location`, `location_name`, `location_source`, `run_id`, `created_at`, `updated_at`, `started_at`,
`completed_at`.

## 6. Limitations

- **Accuracy depends on the dataset.** Most public sets label single images of crashed vehicles, so
  the model recognises the *visual aftermath* of a crash in a frame. It does not reason about motion.
  Report the validation metrics from the model card, and test on your own traffic videos before
  trusting the results.
- Jobs run inside the API process (FastAPI background tasks). Each uvicorn worker loads its own copy
  of the model; the Dockerfile's `--workers 4` therefore means four copies in memory. A job running
  when the server stops stays `processing` until `DETECTION_JOB_TIMEOUT_SECONDS` passes, after which
  a new `POST /detect` restarts it. For heavy use, move jobs to a queue worker.
- Deleting a video does not yet delete its detection document or annotated video.
- The annotated video contains only the sampled frames (at `DETECTION_SAMPLE_FPS`), so it is short
  and lightweight. It is uploaded through the existing storage adapter.
