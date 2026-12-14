"""Catalogue of real-time events. The frontend maps `resource` to the pages it must refresh."""

from enum import StrEnum


class Resource(StrEnum):
    VIDEOS = "videos"
    DETECTIONS = "detections"
    USERS = "users"
    RESPONDERS = "responders"
    CAMERAS = "cameras"
    INCIDENTS = "incidents"
    NOTIFICATIONS = "notifications"


class RealtimeEvent(StrEnum):
    """`<resource>.<action>`. Values are part of the frontend contract: do not rename."""

    VIDEO_UPLOADED = "video.uploaded"
    VIDEO_DELETED = "video.deleted"

    DETECTION_QUEUED = "detection.queued"
    DETECTION_PROCESSING = "detection.processing"
    DETECTION_PROGRESS = "detection.progress"
    DETECTION_COMPLETED = "detection.completed"
    DETECTION_FAILED = "detection.failed"

    USER_REGISTERED = "user.registered"
    USER_UPDATED = "user.updated"
    USER_BLOCKED = "user.blocked"
    USER_UNBLOCKED = "user.unblocked"
    USER_PASSWORD_RESET = "user.password_reset"  # noqa: S105 (event name)

    RESPONDER_APPLIED = "responder.applied"
    RESPONDER_APPROVED = "responder.approved"
    RESPONDER_REJECTED = "responder.rejected"

    CAMERA_LINKED = "camera.linked"
    CAMERA_UPDATED = "camera.updated"
    CAMERA_UNLINKED = "camera.unlinked"
    CAMERA_STATUS = "camera.status"  # online / offline / error transitions only

    INCIDENT_DETECTED = "incident.detected"  # live camera accident
    INCIDENT_UPDATED = "incident.updated"

    NOTIFICATION_CREATED = "notification.created"

    @property
    def resource(self) -> Resource:
        return {
            "video": Resource.VIDEOS,
            "detection": Resource.DETECTIONS,
            "user": Resource.USERS,
            "responder": Resource.RESPONDERS,
            "camera": Resource.CAMERAS,
            "incident": Resource.INCIDENTS,
            "notification": Resource.NOTIFICATIONS,
        }[self.value.split(".", 1)[0]]

    @property
    def action(self) -> str:
        return self.value.split(".", 1)[1]
