"""Build-time proof that uvicorn serves HTTP with the compiled extras (httptools, uvloop).

A stub ASGI app: the real one needs a database and a scheduler. Run with the image venv
interpreter (`.venv/bin/python -I`); exits non-zero on any failure or timeout.
"""

import sys
import threading
import time
import urllib.request

import uvicorn


async def app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"ok"})


def main() -> int:
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, http="httptools", loop="uvloop", lifespan="off", log_level="warning"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                print("uvicorn did not start", file=sys.stderr)
                return 1
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=10) as resp:
            status, body = resp.status, resp.read()
        if status != 200 or body != b"ok":
            print(f"unexpected response: {status} {body!r}", file=sys.stderr)
            return 1
        print(f"uvicorn ok on port {port}: httptools + uvloop")
        return 0
    finally:
        server.should_exit = True
        thread.join(timeout=10)


if __name__ == "__main__":
    sys.exit(main())
