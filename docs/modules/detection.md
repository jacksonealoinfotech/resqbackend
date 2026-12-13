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
    --base-model yolo11n.pt --epochs 50
```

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
| `ACCIDENT_CONF_THRESHOLD` | `0.5` | Minimum box confidence for a frame to count as positive |
| `DETECTION_SAMPLE_FPS` | `5` | Frames analysed per second of video (frame stride = video fps ÷ this) |
| `DETECTION_EVENT_GAP_SECONDS` | `1.0` | Positive frames closer than this form one event |
| `DETECTION_MIN_HITS` | `2` | Positive frames an event needs (suppresses one-frame flickers) |
| `DETECTION_IMAGE_SIZE` | `640` | Inference image size (match training `--imgsz`) |
| `DETECTION_DEVICE` | *(auto)* | `cpu`, `mps` (Apple Silicon) or `0` (CUDA) |
| `DETECTION_SAVE_ANNOTATED` | `false` | Upload a video of the sampled frames with boxes drawn |
| `DETECTION_MAX_CONCURRENT_JOBS` | `1` | Concurrent videos per API process; extra jobs wait as `pending` |
| `DETECTION_JOB_TIMEOUT_SECONDS` | `3600` | An unfinished job older than this may be restarted |

## 3. How a video is judged

1. The video is streamed from Cloudinary (or read from `uploads/` for local storage) to a temporary
   file, so it is never held in memory. The temp file is always deleted.
2. OpenCV reads it frame by frame. Frames between samples are skipped with `grab()`, which avoids a
   full decode. Each sampled frame goes through the model.
3. A sampled frame is **positive** when an accident-class box scores at least `ACCIDENT_CONF_THRESHOLD`.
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

### `POST /api/v1/videos/{videoId}/detect`

- `202`: run queued: `{"data": {...result, "detectionStatus": "pending"}, "message": "..."}`
- `200`: a run for this video is already `pending`/`processing`; it is returned unchanged
- `503 MODEL_UNAVAILABLE`: no valid weights are installed on the server

Starting a new run replaces the video's previous result.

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

## 5. MongoDB: `accident_detections`

One document per video (unique index `video_id`), plus an index on `(user_id, created_at)`.
Fields: `video_id`, `user_id`, `detection_status`, `accident_detected`, `confidence_score`,
`accident_timestamps[]`, `processed_video_path`, `processed_video_key`, `progress`,
`error_message`, `warnings`, `model_name`, `model_source`, `confidence_threshold`, `sample_fps`,
`video_duration_seconds`, `frames_analyzed`, `run_id`, `created_at`, `updated_at`, `started_at`,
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
