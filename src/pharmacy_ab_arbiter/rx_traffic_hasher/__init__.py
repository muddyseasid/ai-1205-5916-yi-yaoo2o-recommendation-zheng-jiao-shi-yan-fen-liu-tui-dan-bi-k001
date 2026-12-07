"""SHA-256 salted orthogonal traffic bucket mapper."""

from .contracts import (
    BUCKET_UNIT_PATIENT,
    BUCKET_UNIT_PHARMACY,
    VALID_BUCKET_UNITS,
    BucketMappingResult,
    LayerBucketSpec,
    SlotRangeSpec,
    TrafficHashError,
    TrafficHashRequest,
)
from .service import RxTrafficHasherService

__all__ = [
    "BUCKET_UNIT_PATIENT",
    "BUCKET_UNIT_PHARMACY",
    "VALID_BUCKET_UNITS",
    "BucketMappingResult",
    "LayerBucketSpec",
    "RxTrafficHasherService",
    "SlotRangeSpec",
    "TrafficHashError",
    "TrafficHashRequest",
]
