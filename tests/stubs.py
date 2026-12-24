"""Host-side fakes for the hardware modules the firmware imports (F1).

The firmware (main.py and, since the E2 split, net.py and the other modules)
imports machine, network, rp2, socket, ssl, select, ubinascii, time, gc,
board and secrets, none of which exist under CPython (or, for socket, ssl and
select, not in the non-blocking MicroPython shape httpc relies on). This module provides stand-ins
faithful enough that the firmware's logic runs on a host, so the suites can
`import main` (see the __name__ guard at the foot of main.py) instead of
AST-stripping the loop and exec-ing the source.

install() must run before `import main`, since the import binds these modules
at the top of the file. load_firmware() wraps the whole dance: install the
stubs, drop any previous copy from the module cache, import fresh, return the
module.

The fakes double as test instruments: `events` records calls in order, `clock`
drives ticks_ms, Requests / WLAN / WDT expose flags the suites flip to force
error paths. Requests is the switchboard of a fake Telegram server behind the
fake socket, ssl and select modules (A13). These were previously embedded in test_boot.py and shared by
slicing its source; that coupling is what F1 removes.
"""
import sys
import time as _real_time

events = []
# ticks_ms source. A list so tests can advance time by assigning clock[0].
clock = [0]
# What machine.reset_cause() reports. A list for the same reason.
machine_reset_cause = [1]   # PWRON_RESET by default


class _Mod:
    """A bare module-like object: attributes from keyword arguments."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


class Pin:
    IN = 'IN'
    OUT = 'OUT'
    PULL_DOWN = 'PULL_DOWN'
    IRQ_RISING = 1
    IRQ_FALLING = 2

    def __init__(self, ident, mode=None, pull=None):
        self.ident = ident
        self.handler = None
        self._level = 0
        # Ordered record of level changes, so a test can see the pattern a
        # pin was driven through (used for the LED state machine, G1).
        self.levels = []
        events.append('pin_%s' % ident)

    def irq(self, handler=None, trigger=None):
        self.handler = handler
        self.trigger = trigger

    def on(self):
        self._level = 1
        self.levels.append(1)

    def off(self):
        self._level = 0
        self.levels.append(0)

    def value(self, level=None):
        if level is None:
            return self._level
        self._level = level
        self.levels.append(level)

    def edge(self, level):
        """Drive the pin and fire its interrupt, as the hardware would."""
        self._level = level
        if self.handler is not None:
            self.handler(self)


class WLAN:
    connected = True
    fail_connect = False
    connect_after = None     # succeed after this many connect() calls
    status_code = 0          # what to report while not connected
    pm_set = None

    def __init__(self, iface=None):
        pass

    def active(self, on):
        events.append('wlan_active')

    def status(self, what=None):
        if what == 'rssi':
            return -50
        return 3 if WLAN.connected else WLAN.status_code

    def connect(self, ssid, pw):
        events.append('wlan_connect')
        if WLAN.connect_after is not None:
            WLAN.connect_after -= 1
            if WLAN.connect_after <= 0:
                WLAN.connected = True
                WLAN.connect_after = None

    def disconnect(self):
        events.append('wlan_disconnect')

    def ifconfig(self):
        return ('192.0.2.10', '255.255.255.0', '192.0.2.1', '192.0.2.1')

    def config(self, *args, **kwargs):
        if 'pm' in kwargs:
            WLAN.pm_set = kwargs['pm']
            return None
        return b'\xde\xad\xbe\xef\x00\x01'


class WDT:
    """Records arming and feeding; never actually bites."""
    instances = []
    available = True

    def __init__(self, timeout=None):
        if not WDT.available:
            raise ValueError('WDT unavailable')
        self.timeout = timeout
        self.feeds = 0
        WDT.instances.append(self)
        events.append('wdt_armed')

    def feed(self):
        self.feeds += 1
        events.append('wdt_fed')


class Mem32:
    """Emulates machine.mem32 as a sparse address space."""

    def __init__(self):
        self.cells = {}

    def __getitem__(self, addr):
        return self.cells.get(addr, 0)

    def __setitem__(self, addr, value):
        self.cells[addr] = value & 0xFFFFFFFF


mem32 = Mem32()


class Response:
    """What the fake server answers: a status and a JSON payload."""
    payload_override = None

    def __init__(self, status=200, payload=None):
        if payload is None and Response.payload_override is not None:
            payload = Response.payload_override
        self.status_code = status
        self._payload = payload if payload is not None else {
            'ok': True, 'result': []}

    def json(self):
        return self._payload

    def encode(self):
        """The whole HTTP reply, as the server would send it."""
        import json as _json
        body = _json.dumps(self._payload).encode()
        return (b'HTTP/1.1 %d X\r\nContent-Type: application/json\r\n'
                b'Content-Length: %d\r\nConnection: close\r\n\r\n'
                % (self.status_code, len(body))) + body


class Requests:
    """Switchboard for the fake server behind socket, ssl and select (A13).

    The name survives from the urequests stub, so suites that only flip
    raise_oserror or Response.payload_override need not change. Class
    attributes, like the other stubs; reset() puts them back.

    raise_oserror  the lookup and the connect fail, as on a dead network
                   (both, since httpc caches the address)
    status         HTTP status of the reply
    raw_reply      bytes to send instead of a Response (malformed replies)
    stall_at       'connect', 'tls' or 'read': that step never progresses,
                   and each poll() advances the clock by its timeout, so the
                   deadline arrives in simulated time
    block_first    every write and read reports "would block" once first,
                   alternating None and OSError(EAGAIN), to drive the waits
    write_limit    most bytes one write() accepts (partial writes)
    eof_error      end the reply with mbedTLS's end-of-stream error instead
                   of b''
    hold_open      after the reply, keep the connection open (reads would
                   block) instead of closing it
    observe        callback(step) at each step: 'dns', 'connect', 'tls',
                   'read' (phase checks)
    lookups        getaddrinfo calls; sent: request bytes, one per request
    """
    raise_oserror = False
    status = 200
    raw_reply = None
    stall_at = None
    block_first = False
    write_limit = None
    eof_error = False
    hold_open = False
    observe = None
    lookups = 0
    sent = []
    open_sockets = 0

    @staticmethod
    def reset():
        Requests.raise_oserror = False
        Requests.status = 200
        Requests.raw_reply = None
        Requests.stall_at = None
        Requests.block_first = False
        Requests.write_limit = None
        Requests.eof_error = False
        Requests.hold_open = False
        Requests.observe = None
        Requests.lookups = 0
        Requests.sent = []
        Requests.open_sockets = 0
        Response.payload_override = None

    @staticmethod
    def _see(step):
        if Requests.observe is not None:
            Requests.observe(step)


EAGAIN_ERROR = OSError(11, 'EAGAIN')


def _getaddrinfo(host, port, family=0, socktype=0):
    Requests.lookups += 1
    events.append('dns_lookup')
    Requests._see('dns')
    if Requests.raise_oserror:
        raise OSError(-2, 'DNS lookup failed')
    return [(2, 1, 0, '', ('149.154.167.220', port))]


class FakeSocket:
    """A TCP socket to the fake server. Non-blocking connect, as on lwIP."""

    def __init__(self, family=2, socktype=1, proto=0):
        self.connecting = False
        self.connected = False
        self.closed = False
        self.method = None
        self.request = b''
        self.reply = None
        self.at = 0
        self.blockNext = True
        self.blockCount = 0
        Requests.open_sockets += 1

    def setblocking(self, flag):
        self.blocking = flag

    def connect(self, addr):
        Requests._see('connect')
        if Requests.raise_oserror:
            raise OSError(113, 'EHOSTUNREACH')
        self.connecting = True
        raise OSError(115, 'EINPROGRESS')

    def close(self):
        if self.closed:
            return
        self.closed = True
        Requests.open_sockets -= 1
        if self.method is not None:
            events.append('http_close')

    def _maybe_block(self):
        if Requests.block_first and self.blockNext:
            self.blockNext = False
            self.blockCount += 1
            if self.blockCount % 2:
                return 'none'
            return 'raise'
        self.blockNext = True
        return None

    # The TLS side: ssl.wrap_socket hands back this object's wrapper below.
    def tls_write(self, data):
        if Requests.stall_at == 'tls':
            return None
        block = self._maybe_block()
        if block == 'none':
            return None
        if block == 'raise':
            raise EAGAIN_ERROR
        data = bytes(data)
        if Requests.write_limit:
            data = data[:Requests.write_limit]
        if not self.request:
            Requests._see('tls')
        self.request += data
        if self.method is None:
            self.method = 'POST' if self.request.startswith(b'POST') else 'GET'
            events.append('http_post' if self.method == 'POST' else 'http_get')
        return len(data)

    def tls_read(self, n):
        if Requests.stall_at == 'read':
            return None
        block = self._maybe_block()
        if block == 'none':
            return None
        if block == 'raise':
            raise EAGAIN_ERROR
        if self.reply is None:
            Requests._see('read')
            Requests.sent.append(self.request)
            if Requests.raw_reply is not None:
                self.reply = Requests.raw_reply
            else:
                self.reply = Response(Requests.status).encode()
        chunk = self.reply[self.at:self.at + n]
        self.at += len(chunk)
        if not chunk and Requests.hold_open:
            return None
        if not chunk and Requests.eof_error:
            raise OSError(-29312, 'MBEDTLS_ERR_SSL_CONN_EOF')
        return chunk


class FakeTls:
    def __init__(self, sock, server_hostname=None):
        self.sock = sock
        self.server_hostname = server_hostname

    def setblocking(self, flag):
        self.sock.setblocking(flag)

    def write(self, data):
        return self.sock.tls_write(data)

    def read(self, n):
        return self.sock.tls_read(n)

    def close(self):
        self.sock.close()


def _wrap_socket(sock, server_hostname=None, do_handshake=True):
    Requests.wrapped = (server_hostname, do_handshake)
    return FakeTls(sock, server_hostname)


POLLIN = 1
POLLOUT = 4
POLLERR = 8
POLLHUP = 16


class FakePoll:
    """select.poll() over the fake sockets. Stalls advance the clock."""

    def __init__(self):
        self.entries = {}

    def register(self, obj, mask=POLLIN | POLLOUT):
        self.entries[id(obj)] = (obj, mask)

    def modify(self, obj, mask):
        self.entries[id(obj)] = (obj, mask)

    def unregister(self, obj):
        self.entries.pop(id(obj), None)

    def poll(self, timeout=-1):
        ready = []
        for obj, mask in self.entries.values():
            sock = obj.sock if isinstance(obj, FakeTls) else obj
            if sock.connecting and not sock.connected:
                if Requests.stall_at == 'connect':
                    continue
                sock.connected = True
                ready.append((obj, POLLOUT & mask))
            elif Requests.stall_at in ('tls', 'read'):
                continue
            elif (Requests.hold_open and sock.reply is not None and
                    sock.at >= len(sock.reply)):
                continue
            else:
                ready.append((obj, mask))
        if not ready and timeout > 0:
            clock[0] += timeout
        return ready


class ResetCalled(Exception):
    """machine.reset() does not return on hardware; neither does the stub."""


def _fake_reset():
    events.append('machine_reset')
    raise ResetCalled()


def _ticks_ms():
    return clock[0]


def _ticks_diff(a, b):
    return a - b


def _ticks_add(a, b):
    return a + b


class _Gc:
    """CPython's gc has no mem_free/mem_alloc; MicroPython's does."""

    def __init__(self):
        import gc as _real
        self._real = _real

    def collect(self):
        return self._real.collect()

    def mem_free(self):
        return 178480

    def mem_alloc(self):
        return 85000


class Ntptime:
    """Controllable ntptime stub.

    next_epoch is returned by time() in the MicroPython 2000 epoch, as the
    real module does. raise_exc makes time() raise, standing in for a lost
    packet or dead server. calls counts invocations so a suite can assert
    that a guard skipped the network entirely.
    """
    next_epoch = 0
    raise_exc = False
    timeout = None
    calls = 0

    @staticmethod
    def time():
        Ntptime.calls += 1
        if Ntptime.raise_exc:
            raise OSError('simulated NTP failure')
        return Ntptime.next_epoch


def install():
    """Install every stub into sys.modules. Run before importing main."""
    sys.modules['gc'] = _Gc()
    sys.modules['rp2'] = _Mod(country=lambda c: events.append('country'))
    sys.modules['network'] = _Mod(WLAN=WLAN, STA_IF='STA_IF',
                                  STAT_IDLE=0, STAT_CONNECTING=1,
                                  STAT_WRONG_PASSWORD=-3,
                                  STAT_NO_AP_FOUND=-2,
                                  STAT_CONNECT_FAIL=-1, STAT_GOT_IP=3)
    sys.modules['machine'] = _Mod(Pin=Pin, mem32=mem32, WDT=WDT,
                                  reset=_fake_reset,
                                  reset_cause=lambda: machine_reset_cause[0],
                                  PWRON_RESET=1, HARD_RESET=2, WDT_RESET=3,
                                  DEEPSLEEP_RESET=4, SOFT_RESET=5)
    sys.modules['ubinascii'] = _Mod(
        hexlify=lambda b, sep=None: b':'.join(b'%02x' % c for c in b))
    sys.modules['socket'] = _Mod(getaddrinfo=_getaddrinfo, socket=FakeSocket,
                                 SOCK_STREAM=1, AF_INET=2)
    sys.modules['ssl'] = _Mod(wrap_socket=_wrap_socket)
    sys.modules['select'] = _Mod(poll=FakePoll, POLLIN=POLLIN, POLLOUT=POLLOUT,
                                 POLLERR=POLLERR, POLLHUP=POLLHUP)
    sys.modules['ntptime'] = Ntptime()
    sys.modules['board'] = _Mod(doorBellPin=16)
    WLAN.pm_set = None
    sys.modules['secrets'] = _Mod(secrets={
        'ssid': 'net', 'pw': 'pw', 'botToken': 'TOKEN',
        'telegramDmUid': '-1001',
    })
    # gmtime is needed by C1's format_timestamp and is absent from a pure
    # ticks stub. MicroPython's epoch is 2000-01-01; the host's is
    # 1970-01-01, so shift by the difference to keep the two consistent.
    # _real_time is captured at module import, before any install() has
    # replaced sys.modules['time'] with this stub: importing time here
    # instead would, on the second install, wrap the stub's own gmtime and
    # add the epoch offset twice.
    _epoch_2000 = 946684800

    def _gmtime(secs):
        return _real_time.gmtime(secs + _epoch_2000)

    sys.modules['time'] = _Mod(sleep=lambda s: None,
                               sleep_ms=lambda ms: None,
                               ticks_ms=_ticks_ms,
                               ticks_diff=_ticks_diff,
                               ticks_add=_ticks_add,
                               gmtime=_gmtime)


def load_firmware():
    """Install stubs and import main fresh, returning the module.

    Drops any cached copy first so each call re-runs main.py's top level
    against the current stub state, the same isolation the old exec-based
    loader gave by building a new namespace each time.

    The E2 split introduced firmware submodules (wdt, led, and more to
    come) that hold mutable module globals. Those must be dropped too, or a
    global set in one test (an armed watchdog, a clock anchor) would leak
    into the next through sys.modules. Config and the pure leaves have no
    mutable state, but dropping them is harmless and keeps this simple:
    clear every first-party firmware module, then let main re-import them.
    """
    install()
    for name in FIRMWARE_MODULES:
        sys.modules.pop(name, None)
    import main
    return main


# First-party firmware modules that main imports. Dropped before each load so
# their module-level state starts fresh. Extend as the E2 split adds modules.
FIRMWARE_MODULES = ('main', 'config', 'wdt', 'clockmod', 'led', 'applog',
                    'persist', 'resets', 'httpc', 'net', 'timesync',
                    'ringqueue', 'telegram', 'doorbell')
