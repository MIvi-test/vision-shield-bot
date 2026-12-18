"""Socket-level support for the pinned Uvicorn HTTP implementation."""

from emulator_models import MaxError
from fastapi import Request, Response


def disconnect(request: Request) -> Response:
    # ASGI has no portable close-before-headers message. The pinned Uvicorn
    # HTTP cycle owns the transport behind its bound receive method.
    cycle = getattr(request.receive, "__self__", None)
    transport = getattr(cycle, "transport", None)
    if transport is None:
        raise MaxError(501, "transport.unsupported", "Use the Uvicorn socket server")
    transport.abort()
    return Response(status_code=204)
