"""Verify C4: reset cause capture and the Tier 1 boot counter.

The question this feature exists to answer: the production unit reboots
intermittently, correlated with switching mains loads on the same
circuit, and every restart currently looks identical. Three independent
signals are captured so the cause can be narrowed:

  - machine.reset_cause()      the port's interpretation
  - CHIP_RESET                 hardware's record; separates a supply
                               brownout (POR/BOD) from the RUN pin
  - scratch magic word         survives a warm reset but not a power
                               cut, so its absence confirms power loss

Imports main under the host-side stubs (F1). Each scenario sets the mem32
registers, then boots: resetInfo, bootNumber and the rest are populated by
boot(), which no longer runs at import (the __name__ guard), so this suite
calls it explicitly through load_and_boot().
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'main.py')
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)
import stubs

mem32 = stubs.mem32
Requests = stubs.Requests

results = []


def check(label, got, expected):
    ok = got == expected
    results.append(ok)
    print('%-4s %-52s got=%r' % ('ok' if ok else 'FAIL', label, got))


def load_and_boot():
    """Import main fresh and run boot(), the way a real start would.

    boot() reads the reset registers, configures hardware, loads state and
    sets bootNumber, all of which this suite inspects. WiFi is up (the stub
    default) so connect_wifi() returns at once and the startup send is a
    no-op through the Requests stub.
    """
    stubs.WLAN.connected = True
    m = stubs.load_firmware()
    m.boot()
    return m


def set_reset_cause(value):
    stubs.machine_reset_cause[0] = value


os.chdir(tempfile.mkdtemp())
Requests.raise_oserror = False

# Addresses under test, mirrored from main.py.
SCRATCH0 = 0x40058000 + 0x0c
MAGIC_ADDR = SCRATCH0 + 2 * 4
UNSTABLE_ADDR = SCRATCH0 + 3 * 4
CHIP_RESET = 0x40064000 + 0x08
WDT_REASON = 0x40058000 + 0x08

# --- 1. Cold boot: scratch registers hold garbage --------------------------
mem32.cells.clear()
mem32[MAGIC_ADDR] = 0xDEADBEEF          # not our magic
mem32[CHIP_RESET] = 1 << 8              # HAD_POR
set_reset_cause(1)                      # PWRON_RESET
m = load_and_boot()
info = m.resetInfo

check('cold boot is attempt 1', info['unstableBoots'], 1)
check('cold boot flagged as cold', info['warmBoot'], False)
check('cause name resolved', info['cause'], 'PWRON_RESET')
check('POR decoded from chip register', info['flags'], ['POR/BOD'])
check('magic word written for next boot', mem32[MAGIC_ADDR], 0x50444231)
check('attempt counter written to scratch', mem32[UNSTABLE_ADDR] & 0xFFFF, 1)

# --- 2. Warm boot: magic survived, so power was never lost -----------------
mem32[CHIP_RESET] = 1 << 16             # HAD_RUN
set_reset_cause(2)                      # HARD_RESET
m = load_and_boot()
info = m.resetInfo

check('warm boot increments the attempt counter', info['unstableBoots'], 2)
check('warm boot flagged as warm', info['warmBoot'], True)
check('RUN pin decoded', info['flags'], ['RUN'])
check('cause reported as hard reset', info['cause'], 'HARD_RESET')

m = load_and_boot()
check('attempts keep climbing', m.resetInfo['unstableBoots'], 3)

# --- 3. Power cut clears the scratch registers -----------------------------
# A real power-on reset zeroes them, which is exactly how we detect it
# independently of what reset_cause() claims.
mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
set_reset_cause(1)
m = load_and_boot()
info = m.resetInfo

check('power cut restarts the attempt count', info['unstableBoots'], 1)
check('power cut detected as cold', info['warmBoot'], False)

# --- 4. Watchdog reset, once B2 exists -------------------------------------
mem32[MAGIC_ADDR] = 0x50444231
mem32[UNSTABLE_ADDR] = 41
mem32[WDT_REASON] = 1                   # TIMER
mem32[CHIP_RESET] = 0
set_reset_cause(3)                      # WDT_RESET
m = load_and_boot()
info = m.resetInfo

check('watchdog cause identified', info['cause'], 'WDT_RESET')
check('watchdog reason captured', info['wdtReason'], 1)
check('watchdog reset counted as warm', info['warmBoot'], True)
check('attempts continued from scratch', info['unstableBoots'], 42)

# --- 4b. Verdicts, against real hardware observations ----------------------
# Values below are exactly what the bench unit reported.

mem32.cells.clear()
mem32[CHIP_RESET] = 0x00000100          # observed on a power-on boot
set_reset_cause(3)                      # reset_cause said WDT_RESET, wrong
m = load_and_boot()
check('power-on verdict ignores a wrong cause',
      m.resets.reset_verdict(m.resetInfo), 'power')

mem32.cells.clear()
mem32[CHIP_RESET] = 0x00010000          # observed after pressing reset
set_reset_cause(1)                      # reset_cause said PWRON_RESET, wrong
m = load_and_boot()
check('RUN verdict ignores a wrong cause',
      m.resets.reset_verdict(m.resetInfo), 'run-pin')
check('RUN reset reads as cold', m.resetInfo['warmBoot'], False)

# Scratch intact means no hardware reset, so CHIP_RESET is stale.
mem32[MAGIC_ADDR] = 0x50444231
mem32[UNSTABLE_ADDR] = 7
mem32[CHIP_RESET] = 0x00000100          # left over from an earlier power-up
m = load_and_boot()
check('warm boot reports a warm reset',
      m.resets.reset_verdict(m.resetInfo), 'warm-reset')
check('warm boot does not misread stale POR as power',
      m.resets.reset_verdict(m.resetInfo) != 'power', True)
line = m.resets.format_reset_info(m.resetInfo)
check('stale chip flags are labelled', 'chip(stale)=' in line, True)
check('advisory cause is bracketed', '(cause=' in line, True)

mem32.cells.clear()
mem32[CHIP_RESET] = 0                   # no flags, no scratch
m = load_and_boot()
check('no evidence reads as unknown',
      m.resets.reset_verdict(m.resetInfo), 'unknown')

# A genuine watchdog bite is distinguishable from a soft reboot. Observed on
# the bench: wdt=0x1 (TIMER) for a real timeout during a slow request,
# wdt=0x2 (FORCE) for machine.reset().
mem32.cells.clear()
mem32[MAGIC_ADDR] = 0x50444231
mem32[WDT_REASON] = 0x1
mem32[CHIP_RESET] = 0
m = load_and_boot()
check('a TIMER bite reads as a watchdog reset',
      m.resets.reset_verdict(m.resetInfo), 'watchdog')

mem32[WDT_REASON] = 0x2
m = load_and_boot()
check('a FORCE reset does not', m.resets.reset_verdict(m.resetInfo), 'warm-reset')

# --- 5. The discriminator the production unit needs ------------------------
# Brownout and RUN-pin pickup must not look alike.
mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
set_reset_cause(1)
brownout = load_and_boot().resetInfo

mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 16
set_reset_cause(2)
runpin = load_and_boot().resetInfo

check('brownout and RUN pickup are distinguishable',
      brownout['flags'] != runpin['flags'], True)
check('brownout reads as supply', brownout['flags'], ['POR/BOD'])
check('RUN pickup reads as pin', runpin['flags'], ['RUN'])

# --- 6. Unknown cause codes degrade readably -------------------------------
set_reset_cause(99)
m = load_and_boot()
check('unknown cause is reported, not hidden',
      m.resetInfo['cause'], 'UNKNOWN_99')

# --- 7. Summary line is human-readable -------------------------------------
mem32.cells.clear()
mem32[CHIP_RESET] = (1 << 8) | (1 << 16)
set_reset_cause(1)
m = load_and_boot()
line = m.resets.format_reset_info(m.resetInfo)
# Both bits at once is not something hardware produces (confirmed on the
# bench that flags do not accumulate) but the formatter should cope.
check('summary names both flags', 'POR/BOD+RUN' in line, True)
check('summary carries the raw word', 'raw=0x00010100' in line, True)
check('summary reports boot number', 'boot #1' in line, True)

# --- 9. C5: the boot number is durable, the attempt counter is not ---------
import json as _json


def stable_boot(m):
    """Run the loop's stability gate as if BOOT_STABLE_MS had elapsed."""
    m.bootStableAt = -1
    m.mark_boot_stable()


mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
set_reset_cause(1)
try:
    os.remove('state.json')
except OSError:
    pass

m = load_and_boot()
check('first boot is number 1', m.bootNumber, 1)
check('no flash write before proving stable', os.path.exists('state.json'), False)
stable_boot(m)
check('stable boot is persisted', _json.load(open('state.json'))['boots'], 1)
check('attempt counter cleared once stable', mem32[UNSTABLE_ADDR] & 0xFFFF, 0)

# A power cycle clears the scratch area but must not lose the total.
mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
m = load_and_boot()
check('boot number survives a power cycle', m.bootNumber, 2)
check('verdict still reads power', m.resets.reset_verdict(m.resetInfo), 'power')
stable_boot(m)
check('total advanced to 2', _json.load(open('state.json'))['boots'], 2)

# A RUN reset likewise: this is what Tier 1 could not do.
mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 16
m = load_and_boot()
check('boot number survives a RUN reset', m.bootNumber, 3)

# A boot loop must never reach flash.
before = _json.load(open('state.json'))['writes']
for _ in range(20):
    mem32.cells.clear()
    mem32[CHIP_RESET] = 1 << 8
    load_and_boot()          # never reaches the stability gate, as a loop would
after = _json.load(open('state.json'))['writes']
check('twenty unstable boots wrote nothing', after, before)

# Repeated warm resets accumulate visibly.
mem32.cells.clear()
mem32[MAGIC_ADDR] = 0x50444231
mem32[UNSTABLE_ADDR] = 4
m = load_and_boot()
check('unstable attempts counted', m.resetInfo['unstableBoots'], 5)
check('summary flags the loop',
      'unstable=5' in m.resets.format_reset_info(m.resetInfo), True)

# Schema bump: a v1 file migrates and starts counting from zero.
open('state.json', 'w').write('{"v": 1, "chatId": -5, "epochAnchor": null, "writes": 9}')
mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
m = load_and_boot()
check('an older file migrates to the current version',
      m.persist.state['v'], m.persist.STATE_VERSION)
check('migration preserves chatId', m.persist.state['chatId'], -5)
check('absent boots field defaults to zero', m.persist.state['boots'], 0)

# --- 8. Diagnostics must never stop the boot -------------------------------
class ExplodingMem:
    def __getitem__(self, addr):
        raise RuntimeError('no such register')

    def __setitem__(self, addr, value):
        raise RuntimeError('no such register')


# Patch the stub module's mem32, since install() rebinds machine.mem32 from
# it on every load; swapping only sys.modules['machine'].mem32 would be undone
# by the next load_and_boot().
saved = stubs.mem32
stubs.mem32 = ExplodingMem()
try:
    m = load_and_boot()
    check('boot survives unreadable registers', m.doorBellInput is not None, True)
    check('reset info degrades rather than raising',
          m.resetInfo['cause'] is not None, True)
    check('unreadable registers give attempt count 0',
          m.resetInfo['unstableBoots'], 0)
finally:
    stubs.mem32 = saved

# --- 9. Watchdog breadcrumb (C9) -------------------------------------------
# Scratch 3 carries the unstable count in its low half and the phase in its
# high half. Each half must survive writes to the other, a bite must name the
# step it interrupted, and every blocking step must mark itself and then
# restore what it found.
def phase_now():
    return mem32[UNSTABLE_ADDR] >> 16


mem32.cells.clear()
mem32[CHIP_RESET] = 1 << 8
set_reset_cause(1)
m = load_and_boot()
r = m.resets
mem32[UNSTABLE_ADDR] = 2
r.mark_phase(r.PHASE_HTTP_POLL)
check('a phase keeps the unstable count', mem32[UNSTABLE_ADDR] & 0xFFFF, 2)
check('and lands in the high half', phase_now(), r.PHASE_HTTP_POLL)
check('mark_phase returns the phase it replaced',
      r.mark_phase(r.PHASE_LOOP), r.PHASE_HTTP_POLL)
r.clear_unstable_count()
check('clearing the count keeps the phase', mem32[UNSTABLE_ADDR], r.PHASE_LOOP << 16)

# A bite mid-poll: the next boot reads both halves and names the step.
mem32[MAGIC_ADDR] = 0x50444231
mem32[UNSTABLE_ADDR] = (r.PHASE_HTTP_POLL << 16) | 1
mem32[WDT_REASON] = 1                   # TIMER: a real bite
mem32[CHIP_RESET] = 0
set_reset_cause(3)
m = load_and_boot()
check('a warm boot reads the phase', m.resetInfo['phase'], r.PHASE_HTTP_POLL)
check('and the count without it', m.resetInfo['unstableBoots'], 2)
check('a watchdog verdict names the stalled step',
      'verdict=watchdog stalled=http_poll' in m.resets.format_reset_info(m.resetInfo), True)

# A deliberate reset (FORCE) with a phase left over says nothing about it.
mem32[UNSTABLE_ADDR] = r.PHASE_IDLE << 16
mem32[WDT_REASON] = 2
m = load_and_boot()
check('other verdicts carry no stalled field',
      'stalled=' in m.resets.format_reset_info(m.resetInfo), False)

# Each blocking step marks itself while it runs and restores the phase after.
seen = []


# A13: inside the request, httpc marks each step with the kind's own code,
# so a bite says which step stalled. Seen from the fake server as each step
# begins; the lookup is forgotten first so both requests make one.
stubs.Requests.observe = lambda step: seen.append(phase_now())
m.resets.mark_phase(r.PHASE_LOOP)
m.net.networkBackoffMs = 0
m.net.httpc.forget_address()
m.net.do_request('GET', 'u')
m.net.httpc.forget_address()
m.net.do_request('POST', 'u', {})
stubs.Requests.observe = None
check('a GET marks poll_ steps, a POST send_ steps',
      seen, [r.PHASE_POLL_DNS, r.PHASE_POLL_CONNECT, r.PHASE_POLL_TLS,
             r.PHASE_POLL_READ, r.PHASE_SEND_DNS, r.PHASE_SEND_CONNECT,
             r.PHASE_SEND_TLS, r.PHASE_SEND_READ])
check('the step phases are named for the report',
      [r.phase_name(c) for c in seen[:4]],
      ['poll_dns', 'poll_connect', 'poll_tls', 'poll_read'])
check('a request restores the phase it found', phase_now(), r.PHASE_LOOP)

# A bite inside a step reports the step, which is the point of the split.
mem32[MAGIC_ADDR] = 0x50444231
mem32[UNSTABLE_ADDR] = (r.PHASE_POLL_TLS << 16) | 1
mem32[WDT_REASON] = 1
mem32[CHIP_RESET] = 0
set_reset_cause(3)
m = load_and_boot()
check('a bite mid-handshake reads stalled=poll_tls',
      'verdict=watchdog stalled=poll_tls' in m.resets.format_reset_info(m.resetInfo), True)
r = m.resets
r.mark_phase(r.PHASE_LOOP)              # where the checks below start from


class PhaseNtp:
    timeout = None

    def time(self):
        seen.append(phase_now())
        return 770558400                # 2024-06-01, 2000 epoch


class PhaseOs:
    def rename(self, a, b):
        seen.append(phase_now())
        os.rename(a, b)

    def remove(self, path):
        os.remove(path)


del seen[:]
m.timesync.ntptime = PhaseNtp()
m.persist.os = PhaseOs()
m.timesync.sync_clock()
check('NTP runs as ntp, its flash write as flash',
      seen, [r.PHASE_NTP, r.PHASE_FLASH])
check('and both restore the phase they found', phase_now(), r.PHASE_LOOP)

savedConnect = stubs.WLAN.connect


def phase_connect(self, ssid, pw):
    seen.append(phase_now())
    savedConnect(self, ssid, pw)


del seen[:]
stubs.WLAN.connect = phase_connect
stubs.WLAN.connected = False
stubs.WLAN.connect_after = 1
try:
    m.net.connect_wifi()
finally:
    stubs.WLAN.connect = savedConnect
    stubs.WLAN.connected = True
    stubs.WLAN.connect_after = None
check('a WiFi join runs as wifi_join', seen, [r.PHASE_WIFI_JOIN])
check('and restores the phase on success', phase_now(), r.PHASE_LOOP)

del seen[:]
m.net.wlan.disconnect = lambda: seen.append(phase_now())
m.net.bounce_wifi()
check('a bounce disconnects as wifi_bounce, then restores',
      (seen, phase_now()), ([r.PHASE_WIFI_BOUNCE], r.PHASE_LOOP))

m.resets.mark_phase(r.PHASE_IDLE)
m.run_pass()
check('a loop pass runs as loop', phase_now(), r.PHASE_LOOP)
src = open(os.path.join(HERE, '..', 'main.py')).read()
runSrc = src[src.index('def run():'):src.index("if __name__ == '__main__':")]
check('the loop marks idle before its pause',
      runSrc.index('mark_phase(resets.PHASE_IDLE)') <
      runSrc.index('sleep_fed(config.loopDelay)'), True)

print()
print('%d/%d passed' % (sum(results), len(results)))
raise SystemExit(0 if all(results) else 1)
