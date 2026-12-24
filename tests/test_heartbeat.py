"""Verify C3: the device reports in on its own.

Before this, the only sign of life was a per-minute console print that
said nothing, so silence and death looked identical. Worse, the figure
that matters most (free memory, the only way to prove the socket-leak
fix) could only be read by killing the run to reach a REPL, which the
watchdog then reset out from under you.

Imports main under the host-side stubs (F1).
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'main.py')
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
import stubs

clock = stubs.clock
mem32 = stubs.mem32
WLAN = stubs.WLAN

results = []


def check(label, got, expected):
    ok = got == expected
    results.append(ok)
    print('%-4s %-54s got=%r' % ('ok' if ok else 'FAIL', label, got))


sent = []


def fresh():
    del sent[:]
    mem32.cells.clear()
    WLAN.connected = True
    clock[0] = 1000
    m = stubs.load_firmware()
    # boot() no longer runs at import (the __name__ guard), so the input
    # registered by setup_hardware() is absent unless we ask for it. The
    # heartbeat's input_summary() needs it to report a Doorbell line.
    m.setup_hardware()
    m.telegram.send_message = lambda chat, msg: (sent.append(msg),
                                        (m.net.REQUEST_OK, 200, {}))[1]
    return m


os.chdir(tempfile.mkdtemp())

# --- 1. The report carries what only uptime can show -----------------------
m = fresh()
m.uptimeSeconds = 90061          # 1d 1h 1m
text = m.heartbeat_text()

check('it says it is alive', 'Still here.' in text, True)
check('it names the firmware right after',
      text.split('\n')[1], 'Firmware: ' + m.VERSION)
check('uptime is human readable', '1d 1h 1m' in text, True)
check('free memory is reported', 'Free memory:' in text, True)
check('the boot number is reported', 'Boot: #' in text, True)
check('the input counters are included', 'Doorbell:' in text, True)
check('the queue depth is included', 'queue:' in text, True)
check('flash writes are included', 'Flash writes:' in text, True)
check('it fits one Telegram message', len(text) <= 4096, True)

# --- 2. Uptime formatting ---------------------------------------------------
check('minutes only under an hour', m.format_uptime(600), '10m')
check('hours and minutes under a day', m.format_uptime(7260), '2h 1m')
check('days once past one', m.format_uptime(180000), '2d 2h 0m')

# The clock line is format_uptime's other caller, with a ticks difference in
# milliseconds. A12 changed the unit; a missed conversion would read
# '(synced 3d 11h 20m ago)' five minutes after a sync.
m = fresh()
savedEpoch = stubs.Ntptime.next_epoch
stubs.Ntptime.next_epoch = 770558400   # 2024-06-01 12:00:00 UTC, 2000 epoch
m.timesync.sync_clock()
stubs.Ntptime.next_epoch = savedEpoch
clock[0] += 300000
check('the clock line counts minutes since the sync',
      '(synced 5m ago)' in m.clock_status(), True)

# --- 3. It fires on schedule, not before ------------------------------------
m = fresh()
m.lastHeartbeat = 0
clock[0] = m.config.HEARTBEAT_MS - 1000
check('nothing before the interval elapses', m.maybe_heartbeat(), False)
clock[0] = m.config.HEARTBEAT_MS + 1000
check('then it reports', m.maybe_heartbeat(), True)
check('via the retrying slot, not a bare send',
      m.pendingAnnouncement is not None, True)
check('and the send itself has not happened yet', len(sent), 0)

m.flush_announcement()
check('the flush delivers it', len(sent), 1)
check('and it is the heartbeat', 'Still here.' in sent[0], True)

# --- 4. A failed heartbeat is retried, not lost -----------------------------
# A missing "still alive" message is precisely what a dead device looks like.
m = fresh()
m.lastHeartbeat = 0
clock[0] = m.config.HEARTBEAT_MS + 1000
m.maybe_heartbeat()
m.telegram.send_message = lambda chat, msg: (m.net.REQUEST_RETRY, 0, None)
m.flush_announcement()
check('a failed heartbeat is kept', m.pendingAnnouncement is not None, True)

# --- 5. A startup report outranks a heartbeat -------------------------------
m = fresh()
m.pendingAnnouncement = 'boot report'
m.lastHeartbeat = 0
clock[0] = m.config.HEARTBEAT_MS + 1000
check('the heartbeat yields', m.maybe_heartbeat(), False)
check('the boot report is untouched',
      m.pendingAnnouncement, 'boot report')
clock[0] += m.config.HEARTBEAT_MS + 1000
m.pendingAnnouncement = None
check('and the next one goes out', m.maybe_heartbeat(), True)

# --- 6. /status asks for the same thing on demand ---------------------------
# This is what makes the memory figure readable without killing the run.
m = fresh()
m.telegram.read_message('chat')
check('status is a known command', m.config.statusCommand, '/status')

# The command table routes a real getUpdates body. main fills it at import:
# /status is main's handler (it needs the heartbeat), /log is telegram's own.
stubs.Response.payload_override = {'ok': True, 'result': [
    {'update_id': 41, 'channel_post': {'text': '/status'}}]}
m = fresh()
m.telegram.read_message('chat')
check('/status answers with the heartbeat',
      len(sent) == 1 and sent[0].startswith('Still here.'), True)
check('the update offset moves past what was handled', m.telegram.updateId, 42)
stubs.Response.payload_override = {'ok': True, 'result': [
    {'update_id': 42, 'channel_post': {'text': '/log'}}]}
m = fresh()
m.applog.append_to_log('marker line')
m.telegram.read_message('chat')
check('/log answers with the log', any('marker line' in x for x in sent), True)
stubs.Response.payload_override = None
check('telegram is set up from secrets',
      (m.telegram.chatId, m.telegram.getURL.endswith('/botTOKEN/getUpdates')),
      ('-1001', True))

# --- 7. The per-minute console print is gone --------------------------------
src = open(SRC).read()
check('no per-minute console noise',
      "print('Checking for new messages...')" in src, False)
check('but it is still in the log for timelines',
      "append_to_log('Checking for new messages')" in src, True)


# --- C12. Late requests -------------------------------------------------------
# On 1.0.0-3 a request that hits its deadline is a retry, not a reset, so it
# no longer reaches Telegram on its own. The heartbeat counts them by step
# and lists the last few by time, to check against the network's logs.
import calendar
Requests = stubs.Requests
URL = 'https://api.telegram.org/botTOKEN/getUpdates'


def late_request(step):
    Requests.stall_at = step
    try:
        m.net.networkBackoffMs = 0
        m.net.do_request('GET', URL)
    finally:
        Requests.stall_at = None


m = fresh()
lines = m.heartbeat_text().split('\n')
check('a quiet board reports none, so a clean run shows', 'Late requests: 0' in lines, True)
check('the line sits after WiFi and before the clock',
      [l.split(':')[0] for l in lines[5:8]], ['WiFi', 'Late requests', 'Clock'])

late_request('tls')
check('a deadline is counted under its step', m.net.lateCounts, [0, 0, 1, 0])
text = m.heartbeat_text()
check('before the clock syncs it is listed by age',
      'Late requests: 1 (tls 1); last 0m ago tls' in text, True)

Requests.raise_oserror = True
m.net.networkBackoffMs = 0
m.net.do_request('GET', URL)
Requests.raise_oserror = False
check('a failure that is not a deadline is not counted', sum(m.net.lateCounts), 1)

unix = calendar.timegm((2026, 12, 24, 7, 5, 12, 0, 0, 0))
m.clockmod.set_anchor(unix - m.config.EPOCH_2000_OFFSET)
late_request('read')
text = m.heartbeat_text()
# The deadline took 10 s of stub clock, so it was logged at 07:05:22.
check('once synced, by date and time',
      'Late requests: 2 (tls 1, read 1); last ' in text and
      text.split('; last ')[1].split('\n')[0].endswith('12-24 07:05:22 read'), True)

for _ in range(m.config.LATE_RECENT_MAX):
    late_request('connect')
check('the count keeps every one', sum(m.net.lateCounts),
      2 + m.config.LATE_RECENT_MAX)
check('the list keeps only the last few', len(m.net.lateRecent),
      m.config.LATE_RECENT_MAX)
check('newest last', m.net.lateRecent[-1][2], m.net.httpc.STEP_CONNECT)
m.net.record_late(None)
check('an unknown step is ignored', sum(m.net.lateCounts),
      2 + m.config.LATE_RECENT_MAX)
Requests.reset()

print()
print('%d/%d passed' % (sum(results), len(results)))
raise SystemExit(0 if all(results) else 1)
