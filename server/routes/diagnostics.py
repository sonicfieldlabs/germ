from __future__ import annotations

from fastapi import APIRouter

from server.diagnostics import environment_report
from server.registry import registry, settings


router = APIRouter()


@router.get("/diagnostics")
def diagnostics() -> dict:
    from akousma.resource_admission import admission_status
    from server.harvest import active, guard
    with guard:
        processing = {key: "cancelling" if event.is_set() else "running" for key,event in active.items()}
    return {**environment_report(settings, registry), 'admission': admission_status(), "processing": processing}

