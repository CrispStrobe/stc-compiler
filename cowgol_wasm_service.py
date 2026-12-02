"""Dedicated HTTP service for Cowgol application Wasm profiles."""

from threading import BoundedSemaphore

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from cowgol_wasm_build import SOURCE_COMMIT, TARGETS, configured

if __package__:
    from .app import CompileReq, _guarded_build
else:
    from app import CompileReq, _guarded_build


app = FastAPI(title="Brickwright Cowgol Wasm compiler", openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["Content-Type"])

# The VPS runs other applications. One SDK compile is enough for this endpoint.
compiler_slot = BoundedSemaphore()
MAX_REQUEST_BYTES = 2 * 1024 * 1024


@app.get("/health")
def health():
    sdk = configured()
    if sdk is None:
        return JSONResponse({"ok": False, "targets": []}, status_code=503)
    return {"ok": True, "targets": list(TARGETS), "compiler_commit": SOURCE_COMMIT, "compiler_version": sdk.sdk_version}


@app.post("/compile")
async def compile_source(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            return JSONResponse({"success": False, "stage": "source", "error": "Cowgol request is too large."},
                                status_code=413)
        body.extend(chunk)
    try:
        req = CompileReq.model_validate_json(body)
    except ValidationError:
        return JSONResponse({"success": False, "stage": "source", "error": "Invalid Cowgol compiler request."},
                            status_code=422)
    return await run_in_threadpool(compile_request, req, request)


def compile_request(req, request):
    if (req.language.lower() != "cowgol" or req.target not in TARGETS or req.format != "wasm"):
        return JSONResponse({"success": False, "stage": "target",
                             "error": "Select a Cowgol WebAssembly profile."}, status_code=400)
    if not compiler_slot.acquire(blocking=False):
        return JSONResponse({"success": False, "stage": "busy", "error": "The Cowgol compiler is busy."},
                            status_code=503)
    try:
        return _guarded_build(req, request)
    finally:
        compiler_slot.release()
