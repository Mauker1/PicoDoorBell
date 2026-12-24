"""Verify B2: the watchdog is armed, and fed everywhere it needs to be.

The RP2040 watchdog tops out near 8.3 s, which is close to what one loop
pass can legitimately take: a Telegram round trip is 1-2 s measured, and a
worst-case pass can hold a send, a getUpdates and a flash sector erase. The
margin comes from feeding inside the blocking work rather than only at the
top of the loop.

The specific regression guarded here: any sleep longer than the timeout
resets the board. The 10 s grace period after an error was exactly that.

Imports main under the host-side stubs (F1). fresh() boots explicitly,
since boot() (which arms the watchdog and configures hardware) no longer
runs at import: the __name__ guard holds it back.
"""
import ast
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'main.py')
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
import stubs

events = stubs.events
mem32 = stubs.mem32
Requests = stubs.Requests
WDT = stubs.WDT
WLAN = stubs.WLAN
clock = stubs.clock

results = []


def check(label, got, expected):
    ok = got == expected
    results.append(ok)
    print('%-4s %-54s got=%r' % ('ok' if ok else 'FAIL', label, got))


def fresh():
    del events[:]
    del WDT.instances[:]
    mem32.cells.clear()
    WLAN.connected = True
    m = stubs.load_firmware()
    m.boot()
    return m


os.chdir(tempfile.mkdtemp())
Requests.raise_oserror = False

# --- 1. Armed once, with a safe timeout ------------------------------------
m = fresh()
check('exactly one watchdog created', len(WDT.instances), 1)
check('timeout below the 8.3 s ceiling', WDT.instances[0].timeout < 8300, True)
check('timeout leaves room for two round trips',
      WDT.instances[0].timeout >= 5000, True)
check('arming twice is a no-op', (m.wdt.arm_watchdog(), len(WDT.instances))[1], 1)

# --- 2. Fed around network work --------------------------------------------
# A handshake can run for seconds; the bite must not land mid-request.
m = fresh()
before = WDT.instances[0].feeds
m.net.do_request('GET', 'https://example.invalid/x')
check('a request feeds the watchdog', WDT.instances[0].feeds > before, True)

# Even a failing request must feed, or a flapping network kills the board.
Requests.raise_oserror = True
before = WDT.instances[0].feeds
m.net.do_request('GET', 'https://example.invalid/x')
check('a failed request still feeds', WDT.instances[0].feeds > before, True)
Requests.raise_oserror = False

# --- 3. The regression: long sleeps are sliced -----------------------------
# sleep(10) left whole would outlast an 8 s timeout and reset the board on
# every error, turning a transient fault into a reboot loop.
m = fresh()
before = WDT.instances[0].feeds
m.wdt.sleep_fed(10)
feeds = WDT.instances[0].feeds - before
check('a 10 s wait feeds many times', feeds >= 20, True)
check('feeds are spaced under the timeout',
      (10000 / feeds) < m.config.WDT_TIMEOUT_MS, True)

before = WDT.instances[0].feeds
m.wdt.sleep_fed(0.1)
check('a short wait still feeds', WDT.instances[0].feeds > before, True)

before = WDT.instances[0].feeds
m.wdt.sleep_fed(0)
check('a zero wait feeds once', WDT.instances[0].feeds - before, 1)

# --- 4. No unfed sleep long enough to bite ---------------------------------
# Static check: every time.sleep() left in the source must be short, since
# only sleep_fed() feeds. error_halt (its unfed fast blink is deliberate) and
# self_reset (one second, just before machine.reset) are the survivors.
# Scans every firmware module, not just main.py: the invariant is
# firmware-wide, and the E2 split moves code out of main one module at a time.
long_sleeps = []
for name in stubs.FIRMWARE_MODULES:
    path = os.path.join(HERE, '..', name + '.py')
    tree = ast.parse(open(path).read())
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'sleep'
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == 'time'):
            arg = node.args[0] if node.args else None
            if isinstance(arg, ast.Constant) and isinstance(arg.value, (int, float)):
                if arg.value * 1000 >= 8000:
                    long_sleeps.append((name, node.lineno, arg.value))
            elif not isinstance(arg, ast.Constant):
                long_sleeps.append((name, node.lineno, 'non-constant'))
check('no raw sleep can outlast the watchdog', long_sleeps, [])

# --- 4b. A dropped network must not become a reset -------------------------
# Observed on hardware, twice: WiFi vanished while a request was in flight,
# urequests blocked with no timeout, and the watchdog reset the board. Once
# during a send (losing the ring) and once during getUpdates.
m = fresh()
WLAN.connected = False
try:
    del events[:]
    outcome, status, body = m.net.do_request('GET', 'https://example.invalid/x')
    check('no socket is opened while WiFi is down', 'http_get' in events, False)
    check('it reports the request as skipped, not failed',
          outcome, m.net.REQUEST_SKIPPED)
finally:
    WLAN.connected = True

# A13: a stalled request ends at its deadline as a retry, and the watchdog
# is fed all the way through it. Before, urequests blocked in one call with a
# per-operation timeout and nothing fed the watchdog, so a slow handshake
# reset the board (stalled=http_poll on every unit from November).
m = fresh()
feedTimes = []
realFeed = m.wdt.feed_watchdog


def timedFeed():
    feedTimes.append(clock[0])
    realFeed()


m.wdt.feed_watchdog = timedFeed
Requests.stall_at = 'tls'
try:
    clock[0] = 1000
    m.net.networkBackoffMs = 0
    del events[:]
    outcome, status, body = m.net.do_request('GET', 'https://example.invalid/x')
    check('a stalled request is a retry, not a reset', outcome, m.net.REQUEST_RETRY)
    check('it gave up at the deadline',
          clock[0] - 1000 >= m.config.REQUEST_DEADLINE_MS, True)
    gaps = [b - a for a, b in zip(feedTimes, feedTimes[1:])]
    check('no gap between feeds comes near the watchdog',
          max(gaps) < m.config.WDT_TIMEOUT_MS // 4, True)
    check('the log names the step that stalled',
          any('deadline at tls' in line for line in m.applog.logLines), True)
finally:
    Requests.stall_at = None
    m.wdt.feed_watchdog = realFeed

# --- 4c. Reconnection must not hammer the driver ---------------------------
# A ten-minute outage previously issued ~200 connect() calls at three-second
# intervals. Afterwards the board associated (status 3, IP printed) but
# passed no traffic. Re-issuing while an attempt is in flight wedges the
# cyw43 stack.
m = fresh()
WLAN.connected = False
WLAN.connect_after = 3          # succeeds on the third attempt
del events[:]
clock[0] = 0


# sleep_fed does not advance the stub clock, so drive it from the poll.
real_sleep_fed = m.wdt.sleep_fed


def ticking_sleep(seconds):
    clock[0] += int(seconds * 1000)
    real_sleep_fed(seconds)


# net cannot import the layers above it; main wires the hooks at import.
check('net hooks are wired at import',
      (m.net.on_give_up is m.self_reset, m.net.on_wait is m.ringqueue.maybe_snapshot_queue),
      (True, True))

m.wdt.sleep_fed = ticking_sleep
# Count the wait hook while the connect blocks: it is how queued rings reach
# flash during a long outage (B6), and nothing else runs while it blocks.
waits = []
m.net.on_wait = lambda: waits.append(1)
m.net.connect_wifi()
m.net.on_wait = m.ringqueue.maybe_snapshot_queue
issued = events.count('wlan_connect')
check('one connect per attempt, not per poll', issued, 3)
check('it did connect in the end', WLAN.connected, True)
check('no reset was needed', 'machine_reset' in events, False)
check('a blocked connect keeps running the wait hook', len(waits) >= issued, True)

# Give up and reset rather than flail forever. Boot with WiFi up, since
# boot() itself calls connect_wifi() and would otherwise loop here.
WLAN.connected = True
m2 = fresh()
m2.wdt.sleep_fed = ticking_sleep
WLAN.connected = False
WLAN.connect_after = None
del events[:]
try:
    m2.net.connect_wifi()
except stubs.ResetCalled:
    pass
check('a hopeless outage ends in a reset', 'machine_reset' in events, True)
check('attempts are bounded',
      events.count('wlan_connect') <= m2.config.WIFI_MAX_ATTEMPTS, True)
check('the reset is marked as self-inflicted',
      mem32[0x40058000 + 0x0c + 4], m2.resets.SCRATCH_INTENT)
WLAN.connected = True

# --- 4d. An associated but dead stack must be detected ---------------------
# Reproduced on the bench: after the AP rejected the board for a few minutes
# it re-associated (status 3, IP printed) but every DNS lookup returned
# -2, indefinitely. B4's counter does not help; it only guards the
# connection phase, and once status reads 3 the reset path is unreachable.
WLAN.connected = True
m = fresh()
m.wdt.sleep_fed = lambda s: None
Requests.raise_oserror = True
del events[:]

m.net.lastNetworkSuccess = -m.config.NETWORK_DEAD_MS - 1000
for _ in range(3):
    # Backoff would otherwise skip most of these without attempting.
    m.net.networkBackoffMs = 0
    m.net.do_request('GET', 'https://example.invalid/x')
check('the first remedy is a bounce, not a reset',
      m.net.networkBounceRequested, True)
check('nothing was reset yet', 'machine_reset' in events, False)

# The bounce keeps the log, the queue and the uptime.
lines_before = len(m.applog.logLines)
m.wdt.sleep_fed = lambda s: None
m.net.bounce_wifi()
check('the bounce clears the request', m.net.networkBounceRequested, False)
check('and records that it was tried', m.net.networkBounced, True)
check('the log survives a bounce', len(m.applog.logLines) >= lines_before, True)

# Still failing after a bounce: now a reset is the only local action left.
try:
    m.net.lastNetworkSuccess = -m.config.NETWORK_DEAD_MS - 1000
    for _ in range(3):
        m.net.networkBackoffMs = 0
        m.net.do_request('GET', 'https://example.invalid/x')
    check('failures after a bounce end in a reset',
          'machine_reset' in events, True)
except stubs.ResetCalled:
    check('failures after a bounce end in a reset', True, True)
Requests.raise_oserror = False

# Recovery clears the escalation, so the next outage starts from a bounce.
m = fresh()
m.net.note_request_result(m.net.REQUEST_RETRY)
m.net.networkBounced = True
m.net.note_request_result(m.net.REQUEST_OK)
check('recovery resets the escalation', m.net.networkBounced, False)

# The trigger is elapsed time, not a failure count. Backoff stretches a count
# into an unpredictable duration: fifteen failures worked out at about twelve
# minutes, by which point the AP had deauthenticated the board and this path
# was unreachable.
m = fresh()
Requests.raise_oserror = True
m.net.lastNetworkSuccess = 0
clock[0] = m.config.NETWORK_DEAD_MS // 2
m.net.networkBackoffMs = 0
m.net.do_request('GET', 'https://example.invalid/x')
check('a short dead spell asks for nothing',
      m.net.networkBounceRequested, False)
clock[0] = m.config.NETWORK_DEAD_MS + 1000
m.net.networkBackoffMs = 0
m.net.do_request('GET', 'https://example.invalid/x')
check('a long one asks for a bounce', m.net.networkBounceRequested, True)
Requests.raise_oserror = False

# A reset reason survives the reset it describes, since the log does not.
m = fresh()
try:
    m.self_reset('testing', m.resets.REASON_WIFI)
except stubs.ResetCalled:
    pass
check('the reason is left in scratch 0',
      mem32[0x40058000 + 0x0c], m.resets.REASON_WIFI)

info = m.resets.read_reset_info()
check('and is read back on the next boot',
      info['resetReason'], 'WiFi unreachable')
check('then cleared', mem32[0x40058000 + 0x0c], 0)
check('and it reaches the summary',
      'reason=WiFi_unreachable' in m.resets.format_reset_info(info), True)

# Failures back off instead of retrying every pass.
m = fresh()
Requests.raise_oserror = True
m.net.note_request_result(m.net.REQUEST_RETRY)
first = m.net.networkBackoffMs
m.net.note_request_result(m.net.REQUEST_RETRY)
second = m.net.networkBackoffMs
check('backoff grows', second > first, True)
check('backoff is capped',
      m.config.NETWORK_BACKOFF_MAX_MS >= second, True)

del events[:]
outcome, status, body = m.net.do_request('GET', 'https://example.invalid/x')
check('a backed-off request is skipped, not attempted',
      'http_get' in events, False)
# A skip is not evidence of anything: it must not count toward the
# dead-network deadline, and must not be logged as a failure.
m.net.lastNetworkSuccess = -m.config.NETWORK_DEAD_MS - 1000
m.net.networkBounceRequested = False
outcome, status, body = m.net.do_request('GET', 'https://example.invalid/x')
check('a skipped request reports as skipped', outcome, m.net.REQUEST_SKIPPED)
check('and does not trigger the escalation',
      m.net.networkBounceRequested, False)
Requests.raise_oserror = False

# A Telegram error is not a transport failure and must not count.
m = fresh()
before = m.net.networkFailures
m.net.note_request_result(m.net.REQUEST_FATAL)
check('a 4xx does not count as a dead stack',
      m.net.networkFailures, before)

# Success clears the counter.
m = fresh()
m.net.note_request_result(m.net.REQUEST_RETRY)
m.net.note_request_result(m.net.REQUEST_OK)
check('success resets the failure count', m.net.networkFailures, 0)
check('and clears the backoff', m.net.networkBackoffMs, 0)

# --- 4e. A join in progress must not be interrupted ------------------------
# Observed on the bench: seven attempts over three and a half minutes on a
# network that was perfectly available. Status 2 means associated and
# awaiting DHCP; calling connect() again aborts that and starts over.
WLAN.connected = True
m = fresh()
m.wdt.sleep_fed = ticking_sleep
WLAN.connected = False
WLAN.status_code = 2          # joining, making progress
WLAN.connect_after = None
del events[:]
clock[0] = 0

# While the status reports progress, connect() must be re-issued on the
# longer allowance, not the stalled-attempt interval.
WLAN.connect_after = 200      # never succeeds within the window under test
check('progress states are recognised',
      2 in m.net.WIFI_PROGRESS_STATES, True)
check('a stalled attempt retries sooner than a progressing one',
      m.config.WIFI_REISSUE_MS < m.config.WIFI_PROGRESS_MAX_MS, True)
check('but not so soon that it hammers the driver',
      m.config.WIFI_REISSUE_MS >= 5000, True)
check('status 2 is named, not printed raw',
      m.net.wifi_status_name(2), 'awaiting IP')
check('-3 is not called a wrong password',
      m.net.wifi_status_name(-3), 'auth rejected')

# A terminal status does retry at the shorter interval.
WLAN.status_code = -2         # no AP found
WLAN.connect_after = 3
del events[:]
clock[0] = 0
m.net.connect_wifi()
check('a terminal status still retries', events.count('wlan_connect'), 3)
WLAN.status_code = 0
WLAN.connected = True

# --- 5. The flash write is covered -----------------------------------------
# A sector erase stalls the CPU with interrupts disabled.
m = fresh()
m.bootStableAt = -1
before = WDT.instances[0].feeds
m.mark_boot_stable()
check('the boot write feeds afterwards', WDT.instances[0].feeds > before, True)

# --- 6. A missing watchdog must not stop the device ------------------------
# An unguarded device still answers the door; one that refuses to boot does not.
WDT.available = False
try:
    m = fresh()
    check('boot survives an unavailable watchdog',
          m.doorBellInput is not None, True)
    check('wdt stays None', m.wdt.wdt, None)
    check('feeding a missing watchdog is harmless',
          (m.wdt.feed_watchdog(), True)[1], True)
    check('sleep_fed still works without one',
          (m.wdt.sleep_fed(0.1), True)[1], True)
finally:
    WDT.available = True

print()
print('%d/%d passed' % (sum(results), len(results)))
raise SystemExit(0 if all(results) else 1)
