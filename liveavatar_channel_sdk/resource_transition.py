"""Data model for renderer video resource transitions."""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ResourceTransitionData:
    """Details for the ``scene.resourceTransition`` event.

    The platform sends this event when the renderer is about to switch video
    resources. The WebSocket session that delivers the event scopes the stream.

    Attributes:
        previous_resource_id: Required stable business resource ID that is being
            switched away from. This is not a URL, file path, or display name.
        next_resource_id: Required stable business resource ID that the renderer
            is about to switch to.
        message: Optional human-readable context from the platform. Do not use it
            for branching; use the two resource ID fields instead.
        next_duration_ms: Optional positive signed int64 integer milliseconds
            (1 to 9223372036854775807) for the next complete resource's total
            duration, not remaining playback time. The wire field is
            ``nextDurationMs`` and is omitted when unknown. Missing or invalid
            values are exposed as None; events with valid required fields are
            delivered.
    """

    previous_resource_id: str
    next_resource_id: str
    message: str | None = None
    next_duration_ms: Optional[int] = None

    def __post_init__(self) -> None:
        """Normalize invalid optional duration values to None."""
        value = self.next_duration_ms
        if type(value) is not int or not 0 < value <= 2**63 - 1:
            object.__setattr__(self, "next_duration_ms", None)

    def has_required_resource_ids(self) -> bool:
        """Return whether both authoritative resource IDs are present.

        Empty or whitespace-only strings are treated as missing because callers
        cannot safely distinguish them from real resource IDs.
        """
        return bool(self.previous_resource_id and self.previous_resource_id.strip()) and bool(
            self.next_resource_id and self.next_resource_id.strip()
        )
