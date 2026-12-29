"""ASGI admission control before FastAPI buffers and parses JSON."""

from starlette.responses import JSONResponse


class BodyTooLarge(Exception):
    pass


class RequestLimits:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        path = scope["path"].rstrip("/")
        root = scope.get("root_path", "").rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        if not path.startswith("/v1/"):
            await self.app(scope, receive, send)
            return
        state = scope["app"].state
        limit = state.max_request_bytes
        slots = state.import_slots if path == "/v1/import_call" else None

        async def reject(status, code, detail, **extra):
            headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
            if status == 429:
                headers["Retry-After"] = "1"
            await JSONResponse({"detail": detail, "code": code, **extra}, status, headers)(
                scope, receive, send
            )

        async def too_large():
            await reject(
                413,
                "request_too_large",
                f"Лимит тела HTTP-запроса: {limit} байт",
                max_request_bytes=limit,
            )

        for name, value in scope["headers"]:
            if name == b"content-length":
                # Compare decimal strings so very long declarations never reach int().
                length = value.strip().lstrip(b"0") or b"0"
                maximum = str(limit).encode()
                if length.isdigit() and (len(length), length) > (len(maximum), maximum):
                    await too_large()
                    return

        if slots is not None and slots.locked():
            await reject(429, "import_busy", "Все слоты импорта заняты. Повторите тот же запрос.")
            return

        # FastAPI may catch receive exceptions and emit a 400. Replace that response at
        # the ASGI boundary instead of buffering a second copy or draining the oversized body.
        size = 0
        exceeded = False

        async def limited_receive():
            nonlocal size, exceeded
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > limit:
                    exceeded = True
                    raise BodyTooLarge
            return message

        async def guarded_send(message):
            if not exceeded:
                await send(message)

        if slots is not None:
            await slots.acquire()
        try:
            await self.app(scope, limited_receive, guarded_send)
        except BodyTooLarge:
            pass
        finally:
            if slots is not None:
                slots.release()
        if exceeded:
            await too_large()
