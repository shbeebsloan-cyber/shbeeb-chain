#!/usr/bin/env python3
"""The coin site hands the escrow and the bridge exactly one request per connection, with the visitor's real address.

A pretend service on this machine writes down who each request seems to come from; a visitor sends several requests at once,
each naming an address of its own.  one_request_test.py [--front shbeeb-front.py]
"""
import argparse
import asyncio
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument("--front", default=os.path.join(HERE, "shbeeb-front.py"))
spec = importlib.util.spec_from_file_location("front", ap.parse_args().front)
front = importlib.util.module_from_spec(spec)
spec.loader.exec_module(front)
seen = []                               # (path, X-Forwarded-For, body) of every request the service gets


async def service(r, w):
    try:
        while True:
            head = (await r.readuntil(b"\r\n\r\n")).decode()
            lines = head.split("\r\n")
            h = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
            body = await r.readexactly(int(h.get("content-length", 0)))
            path = lines[0].split()[1]
            seen.append((path, h.get("x-forwarded-for"), body))
            if path.endswith("/live"):
                w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
                for i in range(3):
                    w.write(b"data: %d\n\n" % i)
                    await w.drain()
                    await asyncio.sleep(0.2)
                break
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await w.drain()
            if h.get("connection") == "close":
                break
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        w.close()


async def ask(port, data, later=b""):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    if later:
        await w.drain()
        await asyncio.sleep(0.3)
        w.write(later)
    out = b""
    try:
        while chunk := await asyncio.wait_for(r.read(1000), 2):
            out += chunk
    except asyncio.TimeoutError:            # kept open
        pass
    w.close()
    return out


async def main():
    up = await asyncio.start_server(service, "127.0.0.1", 0)
    addr = "127.0.0.1:%d" % up.sockets[0].getsockname()[1]
    front.ESCROW_UPSTREAM = front.BRIDGE_UPSTREAM = addr

    async def site(r, w):
        try:
            await front.serve_http(b"", r, w)
            await w.drain()
        except ConnectionError:            # as handle() does: the visitor left
            pass
        finally:
            w.close()
    s = await asyncio.start_server(site, "127.0.0.1", 0)
    port = s.sockets[0].getsockname()[1]
    bad = []

    def expect(what, want):
        if seen != want:
            bad.append(what)
        print(("ok  " if seen == want else "BAD ") + what + ("" if seen == want else f": the service got {seen[:4]}"))
        seen.clear()
    get = lambda p, ip: f"GET {p} HTTP/1.1\r\nHost: x\r\nX-Forwarded-For: {ip}\r\n\r\n".encode()  # noqa: E731
    for base in ("/api/b", "/api/e"):
        out = await ask(port, get(base + "/1", "1.1.1.1") + get(base + "/2", "2.2.2.2") + get(base + "/3", "3.3.3.3"))
        assert b"ok" in out, out
        expect(f"{base}: requests sent together: only the first arrives, as the real visitor", [(base + "/1", "127.0.0.1", b"")])
        post = f"POST {base}/new HTTP/1.1\r\nHost: x\r\nContent-Length: 6\r\n\r\nabc".encode()
        out = await ask(port, post, b"def" + get(base + "/2", "2.2.2.2"))
        expect(f"{base}: a body in two pieces arrives whole, and what follows it doesn't", [(base + "/new", "127.0.0.1", b"abcdef")])
        await ask(port, f"POST {base}/new HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n".encode() + get(base + "/2", "2.2.2.2"))
        expect(f"{base}: a request whose length can't be known is refused", [])
        await ask(port, f"POST {base}/new HTTP/1.1\r\nContent-Length: 0\r\nContent-Length: 50\r\n\r\n".encode() + get(base + "/2", "2.2.2.2"))
        expect(f"{base}: a request with two lengths is refused", [])
    out = await ask(port, get("/api/e/live", "1.1.1.1"))
    assert out.count(b"data:") == 3, out
    expect("live updates still arrive", [("/api/e/live", "127.0.0.1", b"")])
    if hasattr(front, "visitor_key"):
        k = front.visitor_key
        assert k("2001:db8:1:2:aaaa::1") == k("2001:db8:1:2:bbbb::2") != k("2001:db8:1:3::1") and k("9.8.7.6") == "9.8.7.6" == k("::ffff:9.8.7.6")
        print("ok  one IPv6 customer (a /64) is one visitor")
    else:
        bad.append("IPv6")
    print("PASS" if not bad else f"FAIL: {len(bad)}")
    raise SystemExit(bool(bad))


asyncio.run(main())
