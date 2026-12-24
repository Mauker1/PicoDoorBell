"""Verify A13: our own HTTPS client, one deadline for the whole request.

urequests did the lookup, the connect, the TLS handshake and the read in one
blocking call, with a timeout per socket operation and no watchdog feed
until it returned, so one slow request reset the board. httpc runs the steps
separately on a non-blocking socket, feeds the watchdog between short waits,
and gives up at one deadline, naming the step.

The fake server behind the stubbed socket, ssl and select modules is driven
through stubs.Requests (see its docstring). A stall advances the stub clock
by each poll's timeout, so deadlines arrive in simulated time.

What this cannot show: MicroPython 1.23's own non-blocking TLS behaviour.
The client accepts both forms of "would block" (None and EAGAIN) and the
fake exercises both, but the first board run is the real test.
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
import stubs

events = stubs.events
Requests = stubs.Requests
Response = stubs.Response
WLAN = stubs.WLAN
clock = stubs.clock

results = []


def check(label, got, expected):
    ok = got == expected
    results.append(ok)
    print('%-4s %-56s got=%r' % ('ok' if ok else 'FAIL', label, got))


os.chdir(tempfile.mkdtemp())
WLAN.connected = True
Requests.reset()
m = stubs.load_firmware()
h = m.net.httpc
r = m.resets
URL = 'https://api.telegram.org/botTOKEN/getUpdates?offset=5'
PHASES = m.net.POLL_PHASES
DEADLINE = m.config.REQUEST_DEADLINE_MS
CACHE = m.config.DNS_CACHE_MS
CAP = m.config.RESPONSE_MAX_BYTES


def fresh_server():
    Requests.reset()
    h.forget_address()
    clock[0] = 1000
    del events[:]


def get(url=URL, body=None, method='GET'):
    return h.request(method, url, body, DEADLINE, PHASES, CACHE, CAP)


def failure(**kw):
    """Run a request expected to fail; return (errno, message)."""
    try:
        get(**kw)
    except OSError as e:
        return (e.args[0], e.args[1] if len(e.args) > 1 else '')
    return None


# --- 1. Building the request ------------------------------------------------
check('a URL splits into host and path',
      h.split_url(URL), ('api.telegram.org', '/botTOKEN/getUpdates?offset=5'))
check('a bare host gets the root path', h.split_url('https://x.example'),
      ('x.example', '/'))
check('a GET is HTTP/1.0 with Host and Connection: close',
      h.build_request('GET', 'h.example', '/p?q=1', None),
      b'GET /p?q=1 HTTP/1.0\r\nHost: h.example\r\nConnection: close\r\n\r\n')
body = json.dumps({'chat_id': '-1001', 'text': 'T\u00fcr'}).encode()
post = h.build_request('POST', 'h.example', '/send', body)
check('a POST carries its JSON body and type',
      post.endswith(b'\r\n\r\n' + body) and
      b'Content-Type: application/json\r\n' in post, True)
check('Content-Length counts bytes, not characters',
      b'Content-Length: ' + str(len(body)).encode() + b'\r\n' in post, True)

# --- 2. A normal request ----------------------------------------------------
fresh_server()
Response.payload_override = {'ok': True, 'result': [{'update_id': 7}]}
status, raw = get()
check('it returns the status', status, 200)
check('and the body, whole', json.loads(raw),
      {'ok': True, 'result': [{'update_id': 7}]})
check('the request reached the server as built', Requests.sent,
      [h.build_request('GET', 'api.telegram.org',
                       '/botTOKEN/getUpdates?offset=5', None)])
check('TLS names the host and defers the handshake',
      Requests.wrapped, ('api.telegram.org', False))
check('the socket is closed', Requests.open_sockets, 0)
check('a 4xx is a status, not an exception',
      (fresh_server(), setattr(Requests, 'status', 400), get()[0])[2], 400)

# --- 3. Non-blocking behaviour ----------------------------------------------
# Every write and read first says "would block" (None, then EAGAIN), and a
# write takes at most 7 bytes: the request must still go out whole.
fresh_server()
Requests.block_first = True
Requests.write_limit = 7
status, raw = get()
check('"would block" and partial writes are waited out', status, 200)
check('every byte of the request was sent', Requests.sent,
      [h.build_request('GET', 'api.telegram.org',
                       '/botTOKEN/getUpdates?offset=5', None)])

# --- 4. The deadline, at each step ------------------------------------------
for step in ('connect', 'tls', 'read'):
    fresh_server()
    feeds = []
    realFeed = m.wdt.feed_watchdog
    m.wdt.feed_watchdog = lambda: feeds.append(clock[0])
    Requests.stall_at = step
    try:
        got = failure()
    finally:
        m.wdt.feed_watchdog = realFeed
    elapsed = clock[0] - 1000
    check('a stall at %s ends as ETIMEDOUT naming it' % step, got,
          (h.ETIMEDOUT, 'deadline at ' + step))
    check('  at the deadline, not long after',
          DEADLINE <= elapsed <= DEADLINE + h.WAIT_SLICE_MS, True)
    gaps = [b - a for a, b in zip(feeds, feeds[1:])]
    check('  feeding the watchdog every slice',
          len(feeds) >= DEADLINE // h.WAIT_SLICE_MS and
          max(gaps) <= h.WAIT_SLICE_MS, True)
    check('  and closing the socket', Requests.open_sockets, 0)

# The phase found on entry comes back, on success and on failure.
fresh_server()
r.mark_phase(r.PHASE_HTTP_POLL)
get()
check('the phase found is restored after a success',
      stubs.mem32[r.SCRATCH_SHARED_ADDR] >> 16, r.PHASE_HTTP_POLL)
Requests.stall_at = 'read'
failure()
check('and after a timeout', stubs.mem32[r.SCRATCH_SHARED_ADDR] >> 16,
      r.PHASE_HTTP_POLL)

# --- 5. Reading the reply ---------------------------------------------------
def head(length):
    return b'HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n' % length


fresh_server()
Requests.raw_reply = head(2) + b'{}junk'
check('reading stops at Content-Length', get()[1], b'{}')
fresh_server()
Requests.raw_reply = head(2) + b'{}'
Requests.hold_open = True
check('and does not wait for the server to close', get()[1], b'{}')
fresh_server()
Requests.raw_reply = b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"a":1}'
check('without one it reads to the close', get()[1], b'{"a":1}')
fresh_server()
Requests.raw_reply = b'HTTP/1.1 200 OK\r\n\r\n{"a":1}'
Requests.eof_error = True
check("mbedTLS's end-of-stream error ends the reply", get()[1], b'{"a":1}')
fresh_server()
Requests.raw_reply = head(9) + b'{}'
check('a reply cut short fails', failure(), (h.EIO, 'reply cut short'))
fresh_server()
Requests.raw_reply = (b'HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n'
                      b'2\r\n{}\r\n0\r\n\r\n')
check('a chunked reply is refused', failure(), (h.EIO, 'chunked reply'))
fresh_server()
Requests.raw_reply = b'HTTP/1.1 OK\r\n\r\n{}'
check('a malformed status line fails', failure(), (h.EIO, 'malformed reply'))
fresh_server()
Requests.raw_reply = b''
check('no reply at all fails', failure(), (h.EIO, 'no HTTP reply'))
fresh_server()
Requests.raw_reply = head(CAP) + b'x' * CAP
check('an oversized reply is refused', failure()[0], h.EFBIG)
check('  and its socket closed too', Requests.open_sockets, 0)

# --- 6. The address cache ---------------------------------------------------
fresh_server()
get()
get()
check('a second request reuses the address', Requests.lookups, 1)
clock[0] += CACHE
get()
check('an expired address is looked up again', Requests.lookups, 2)
Requests.stall_at = 'tls'
failure()
Requests.stall_at = None
get()
check('any failure drops the address', Requests.lookups, 3)
fresh_server()
Requests.raise_oserror = True
check('a failed lookup is an OSError', failure()[0], -2)
check('  and leaves nothing open', Requests.open_sockets, 0)

# --- 7. Through net.do_request ----------------------------------------------
fresh_server()
m.net.networkBackoffMs = 0
outcome, status, body = m.net.do_request('POST', 'https://api.telegram.org/x',
                                         {'chat_id': '-1001', 'text': 'T\u00fcr'})
check('do_request decodes the JSON reply',
      (outcome, status, body), (m.net.REQUEST_OK, 200, {'ok': True, 'result': []}))
sentBody = Requests.sent[0].split(b'\r\n\r\n', 1)[1]
check('and sends its payload as JSON', json.loads(sentBody),
      {'chat_id': '-1001', 'text': 'T\u00fcr'})
fresh_server()
Requests.raw_reply = b'HTTP/1.1 502 Bad Gateway\r\nContent-Length: 4\r\n\r\nnope'
m.net.networkBackoffMs = 0
outcome, status, body = m.net.do_request('GET', URL)
check('a body that is not JSON decodes to None',
      (outcome, status, body), (m.net.REQUEST_RETRY, 502, None))
fresh_server()
Requests.stall_at = 'connect'
m.net.networkBackoffMs = 0
failuresBefore = m.net.networkFailures
outcome, status, body = m.net.do_request('GET', URL)
check('a deadline counts as a network failure',
      (outcome, m.net.networkFailures - failuresBefore), (m.net.REQUEST_RETRY, 1))
Requests.reset()

print()
print('%d/%d passed' % (sum(results), len(results)))
raise SystemExit(0 if all(results) else 1)
