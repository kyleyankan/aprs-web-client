"""GET /metrics: this station's figures in the text format Prometheus scrapes.

What is in it is described in docs/metrics.md and built in app/services/metrics.py.  Reading it
changes nothing and transmits nothing.  If API_KEY is set it is needed here too, as it is for
/api/v1.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api.deps import get_station
from app.api.v1 import require_key
from app.services.metrics import CONTENT_TYPE
from app.services.station import AprsStation


def _guard(request: Request, key: Annotated[str | None, Query()] = None) -> None:
    require_key(request, key)


router = APIRouter(tags=["metrics"], dependencies=[Depends(_guard)])


@router.get("/metrics", response_class=Response)
async def metrics(request: Request, station: Annotated[AprsStation, Depends(get_station)]) -> Response:
    text = await station.metrics.text(station, getattr(request.app.state, "build", ""))
    return Response(text, media_type=CONTENT_TYPE)
