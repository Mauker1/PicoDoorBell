####################################################################################
# A13: a small HTTPS client with a total deadline.
#
# urequests does the lookup, the connect, the TLS handshake and the read in one
# blocking call, with its timeout applying to each socket operation rather than
# to the request. One slow handshake or a lost packet and its retransmission
# could carry a single request past the 8 s watchdog, and nothing could feed it
# until the call returned. From November that was the commonest reset on every
# unit (`stalled=http_poll`).
#
# This client runs the same request as separate steps on a non-blocking socket.
# Every wait is a short poll() slice followed by a watchdog feed, and the whole
# request shares one deadline. A slow request therefore ends as an OSError the
# caller can retry, not as a reset, and each step marks its own phase, so the
# C9 breadcrumb (and the timeout message) says which step was slow.
#
# Mechanism only: the deadline, the cache lifetime, the size cap and the phase
# codes come from the caller (net.do_request), which keeps the policy. Imports
# wdt and resets, both leaves.
#
# What it speaks: HTTPS on port 443, HTTP/1.0 with Connection: close (as
# urequests did), GET and POST with a JSON body. A reply must carry a
# Content-Length or end at the close; chunked replies are refused, since
# HTTP/1.0 should never get one.
#
# What it cannot bound: getaddrinfo blocks inside lwIP with no timeout. The
# address is cached so the lookup is rare; the watchdog is fed just before it.
#
# Certificates are not verified, the same as urequests did before it.
####################################################################################

import socket
import ssl
import select
import time
import wdt
import resets

# errno values. Fixed on the port; naming them here saves importing errno.
EIO = 5
EAGAIN = 11
EFBIG = 27
ETIMEDOUT = 110
EINPROGRESS = 115
WOULD_BLOCK = (EAGAIN, EINPROGRESS)

# mbedTLS errors that mean the peer closed the stream: a plain end of stream,
# and close_notify. Read as end of reply, not as a failure.
TLS_EOF_ERRORS = (-29312, -30848)

# The steps of one request, in order. The caller passes one phase code per
# step, so a GET and a POST leave different breadcrumbs.
STEP_DNS = 0
STEP_CONNECT = 1
STEP_TLS = 2       # the handshake, completed inside the first write, and the request
STEP_READ = 3
STEP_NAMES = ('dns', 'connect', 'tls', 'read')

HTTPS_PORT = 443
WAIT_SLICE_MS = 50     # longest wait between watchdog feeds
READ_CHUNK = 512

# The step the last failed request was in, an index into STEP_NAMES, or
# None. Read by the caller after an OSError (C12 counts late requests).
failedStep = None

# The last address looked up. One host is all the firmware talks to.
cachedHost = None
cachedInfo = None
cachedAt = 0

def split_url(url):
    """'https://host/path?query' -> ('host', '/path?query')."""
    if url.startswith('https://'):
        url = url[8:]
    slash = url.find('/')
    if slash < 0:
        return url, '/'
    return url[:slash], url[slash:]

def forget_address():
    """Drop the cached address, so the next request looks it up again."""
    global cachedHost, cachedInfo
    cachedHost = None
    cachedInfo = None

def resolve(host, cacheMs):
    """getaddrinfo, at most once per cacheMs for the same host.

    lwIP keeps its own cache by the record's TTL, but a miss there blocks
    with no timeout, and a gateway restart at night turned that into watchdog
    bites. Keeping the address ourselves makes the lookup rare; any failure
    later in a request drops it (forget_address), so a stale address costs one
    failed attempt at most.
    """
    global cachedHost, cachedInfo, cachedAt
    if (cachedInfo is not None and cachedHost == host and
            time.ticks_diff(time.ticks_ms(), cachedAt) < cacheMs):
        return cachedInfo
    # The one wait nothing here can interrupt: give it a full watchdog period.
    wdt.feed_watchdog()
    info = socket.getaddrinfo(host, HTTPS_PORT, 0, socket.SOCK_STREAM)[0]
    cachedHost = host
    cachedInfo = info
    cachedAt = time.ticks_ms()
    return info

def would_block(e):
    return bool(e.args) and e.args[0] in WOULD_BLOCK

def timeout_error(step):
    return OSError(ETIMEDOUT, 'deadline at ' + STEP_NAMES[step])

def check_deadline(deadline, step):
    if time.ticks_diff(deadline, time.ticks_ms()) <= 0:
        raise timeout_error(step)

def wait(poller, deadline, step):
    """Wait for the socket, at most one slice, then feed the watchdog.

    Returns the poll result. Raises the step's timeout once the deadline has
    passed.
    """
    remaining = time.ticks_diff(deadline, time.ticks_ms())
    if remaining <= 0:
        raise timeout_error(step)
    ready = poller.poll(min(remaining, WAIT_SLICE_MS))
    wdt.feed_watchdog()
    return ready

def build_request(method, host, path, body):
    """The request bytes. body is bytes (JSON) or None."""
    head = (method + ' ' + path + ' HTTP/1.0\r\nHost: ' + host +
            '\r\nConnection: close\r\n')
    if body is not None:
        head += ('Content-Type: application/json\r\nContent-Length: ' +
                 str(len(body)) + '\r\n')
    data = (head + '\r\n').encode()
    if body is not None:
        data += body
    return data

def parse_head(head):
    """(status, contentLength or None) from the reply's head, as bytes.

    Raises OSError on anything that is not a usable HTTP reply, so the caller
    sees one kind of failure.
    """
    try:
        lines = head.decode().split('\r\n')
        status = int(lines[0].split(' ')[1])
        length = None
        for line in lines[1:]:
            colon = line.find(':')
            if colon < 0:
                continue
            name = line[:colon].strip().lower()
            value = line[colon + 1:].strip()
            if name == 'content-length':
                length = int(value)
            elif name == 'transfer-encoding' and 'chunked' in value.lower():
                raise OSError(EIO, 'chunked reply')
    except (ValueError, IndexError, UnicodeError):
        raise OSError(EIO, 'malformed reply')
    return status, length

def connect(info, deadline):
    """A non-blocking socket, connected. Closes it on failure."""
    sock = socket.socket(info[0], info[1], info[2])
    try:
        sock.setblocking(False)
        try:
            sock.connect(info[-1])
        except OSError as e:
            if not would_block(e):
                raise
        poller = select.poll()
        poller.register(sock, select.POLLOUT)
        while True:
            for entry in wait(poller, deadline, STEP_CONNECT):
                flags = entry[1]
                if flags & (select.POLLERR | select.POLLHUP):
                    raise OSError(EIO, 'connect failed')
                if flags & select.POLLOUT:
                    poller.unregister(sock)
                    return sock
    except BaseException:
        sock.close()
        raise

def send_all(sock, poller, data, deadline):
    """Write every byte. The deferred TLS handshake runs inside these writes."""
    view = memoryview(data)
    sent = 0
    while sent < len(data):
        try:
            count = sock.write(view[sent:])
        except OSError as e:
            if not would_block(e):
                raise
            count = None
        if count:
            sent += count
            check_deadline(deadline, STEP_TLS)
            continue
        if wait(poller, deadline, STEP_TLS):
            # Ready yet the write would block: the handshake wants to read,
            # and a writable socket wakes poll at once. Do not spin.
            time.sleep_ms(5)

def read_reply(sock, poller, deadline, maxBytes):
    """(status, body bytes). Stops at Content-Length, or at the close."""
    data = b''
    bodyAt = -1
    status = 0
    length = None
    while True:
        try:
            chunk = sock.read(READ_CHUNK)
        except OSError as e:
            if would_block(e):
                chunk = None
            elif e.args and e.args[0] in TLS_EOF_ERRORS:
                chunk = b''
            else:
                raise
        if chunk is None:
            wait(poller, deadline, STEP_READ)
            continue
        if not chunk:
            break
        data += chunk
        if len(data) > maxBytes:
            raise OSError(EFBIG, 'reply over ' + str(maxBytes) + ' bytes')
        if bodyAt < 0:
            end = data.find(b'\r\n\r\n')
            if end >= 0:
                bodyAt = end + 4
                status, length = parse_head(data[:end])
        if length is not None and len(data) - bodyAt >= length:
            break
        check_deadline(deadline, STEP_READ)
    if bodyAt < 0:
        raise OSError(EIO, 'no HTTP reply')
    body = data[bodyAt:]
    if length is not None:
        if len(body) < length:
            raise OSError(EIO, 'reply cut short')
        body = body[:length]
    return status, body

def request(method, url, body, deadlineMs, phases, cacheMs, maxBytes):
    """One HTTPS request under one deadline. Returns (status, body bytes).

    phases holds one resets phase code per step (dns, connect, tls, read);
    each step marks its own, and the phase found on entry is restored on the
    way out. Raises OSError for every transport failure, timeouts included
    (errno ETIMEDOUT, 'deadline at <step>'), and leaves the step it failed in
    as failedStep. The socket is closed on every path, and any failure after
    the lookup drops the cached address.
    """
    global failedStep
    host, path = split_url(url)
    deadline = time.ticks_add(time.ticks_ms(), deadlineMs)
    sock = None
    step = STEP_DNS
    previousPhase = resets.mark_phase(phases[STEP_DNS])
    try:
        info = resolve(host, cacheMs)
        check_deadline(deadline, STEP_DNS)
        step = STEP_CONNECT
        resets.mark_phase(phases[STEP_CONNECT])
        sock = connect(info, deadline)
        step = STEP_TLS
        resets.mark_phase(phases[STEP_TLS])
        sock = ssl.wrap_socket(sock, server_hostname=host, do_handshake=False)
        try:
            sock.setblocking(False)
        except AttributeError:
            # Wrapping a non-blocking socket keeps it non-blocking anyway.
            pass
        poller = select.poll()
        poller.register(sock, select.POLLIN | select.POLLOUT)
        send_all(sock, poller, build_request(method, host, path, body), deadline)
        step = STEP_READ
        resets.mark_phase(phases[STEP_READ])
        poller.modify(sock, select.POLLIN)
        return read_reply(sock, poller, deadline, maxBytes)
    except OSError:
        failedStep = step
        forget_address()
        raise
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        resets.mark_phase(previousPhase)
