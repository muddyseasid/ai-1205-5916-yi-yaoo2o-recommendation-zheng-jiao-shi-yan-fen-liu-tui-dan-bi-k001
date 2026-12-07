"""Chi-square SRM goodness-of-fit detector and Welford variance guardrail."""

from .contracts import (
    BucketObservation,
    SrmInspectionReport,
    SrmInspectionRequest,
    WelfordSummary,
)
from .service import SrmChiInspectorService

__all__ = [
    "BucketObservation",
    "SrmChiInspectorService",
    "SrmInspectionReport",
    "SrmInspectionRequest",
    "WelfordSummary",
]
