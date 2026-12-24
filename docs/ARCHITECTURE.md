# PicoDoorBell: Architecture

How the firmware works and why it is built this way.

Scope: this document describes **what exists**. `ROADMAP.md` describes what is
planned. The `README.md` is the build guide (hardware, wiring and Telegram
setup) and should stay free of internals.

---

## Measured baselines

From the bench unit at v1.23.0, after boot with WiFi connected:

| Measurement | Value |
| --- | --- |
| `gc.mem_free()` | **159,968 bytes** on the current build |
| Filesystem | 4096-byte blocks, 212 total, 202 free (~830 KB free) |
| Ring signal (terminal 04) | Idle at ground, 5 V DC for ~2 s, clean square wave |
| Telegram round trip | 1-2 s, detection to delivery |

The memory figure is the reference for the leak watch: `do_request` closes every
socket in a `finally` and collects afterwards, and the proof that this is
sufficient is free memory staying flat over days rather than any single reading.

> **Compare like with like.** An earlier build read 178,480. The drop is not a
> leak: `main.py` grew from roughly 1,000 lines to 1,720, and MicroPython holds
> compiled bytecode in RAM. A baseline is only meaningful against the same build,
> which is also the first real datum for costing the E2 module split.

### Free memory falls for the first two hours, then should not

The log is a list of separate string objects, so it costs RAM as it fills:
roughly 33 characters plus per-object overhead, call it 50-60 bytes a line. Going
from an empty log to the 120-line cap is therefore about **6-7 KB**, and it is
spent gradually over the first two hours of uptime.

Measured on the bench: 159,968 bytes at 2 minutes with a 3-line log, 153,984 at
71 minutes with 96 lines. The 5,984-byte drop is very close to what 93 new lines
predicts.

**The log caps at 120 lines, so the decline must stop.** ✅ Confirmed:

| Uptime | Free memory | Rate since previous |
| --- | --- | --- |
| 2 min | 159,968 | - |
| 71 min | 153,984 | −86.7 B/min |
| 181 min | 153,184 | −7.3 B/min |
| 360 min | 153,264 | +0.4 B/min |
| 720 min | **153,264** | **0** |

Identical to the byte across six hours of continuous polling. The 7.3 B/min at
three hours was the tail of the log filling, not a trend.

**This verifies the socket-leak fix.** Closing the response in a `finally` and
collecting after every request is sufficient; free memory holds over six hours of
polling once the log stops growing. It was the last open question from the
original review, and it could not have been answered without the heartbeat: every
attempt to read the figure by hand ended the run that was producing it.

---

## Target platform

| | Production | Bench |
| --- | --- | --- |
| Board | Pico W | Pico W |
| MicroPython | v1.23.0 (2024-06-02) | v1.23.0 |
| Power | Direct USB, no battery | Battery module on VSYS, jumper-switchable to direct USB |
| Reset | Push button on the carrier board **and** an external button on wires via connector | Push button soldered to the board only |
| Doorbell input | GP16 | **GP18** |
| Chat target | Telegram channel | Separate bot and channel |

### The bench unit cannot model the reboot fault

Production reboots intermittently and the cause is unresolved. The two remaining
candidates are supply sag and RUN-pin pickup, and **the bench unit is immune to
both by construction**:

- *Supply sag*: the battery on VSYS is exactly the dip-absorbing buffer that
  production lacks. The bench is immune to this one.
- *RUN pickup*: the bench is **less exposed, not immune**. Both boards have a
  button soldered to the carrier, so both have a RUN net. Production's fans out
  further, to a second button on wires through a connector.

A bench unit running cleanly for weeks therefore says little about the reboots.
**The bench validates firmware; reboot diagnosis happens on production.** This is
the main argument for promoting C4 to the production unit rather than waiting for
a long clean bench run.

### Consequences for the RUN investigation

Production's RUN net reaches two buttons and a connector. Disconnecting the
external cable leaves the on-board button and its trace attached, so that
elimination test is **partial**, not complete.

Two buttons on one net also doubles the exposure to a degrading tactile switch. A
contaminated switch can close spontaneously with no mechanical provocation, which
knock-testing would not reveal.

The bisection, once C4 reports a cause:

| C4 says | Conclusion | Next step |
| --- | --- | --- |
| `chip=RUN` | Fault is on the RUN net | External cable already out; next lift the on-board button |
| `chip=POR/BOD` | RUN net exonerated | Supply: swap the USB adapter, check the circuit load |

It also means G6 (RUN noise immunity) cannot be validated on the bench: the
capacitor can be fitted, but there is no fault there to suppress.

Both boards run the same version. The bench unit was matched to production
rather than the reverse: production is the instrument for the reboot
investigation, and reflashing it would reset a baseline that has not yet been
collected.

v1.23.0 is deliberately behind the current release. See `ROADMAP.md` section K
for why, and for the `machine.mem_backup()` conflict to check before any
upgrade.

The `ujson`/`uos` import fallbacks stay regardless. v1.23.0 provides both names,
but the project targets other people's boards too, and MicroPython only exposed
the u-prefixed names before v1.20.

---

## Design principle

The failure mode this firmware exists to avoid is **silent failure**: a device
that boots, runs, looks healthy, and quietly stops notifying. A doorbell that
loudly refuses to start is a nuisance; a doorbell that appears fine and drops
presses is worse, because nobody investigates.

Every design decision below follows from that. Where there is a choice between
failing loudly and degrading quietly, this codebase fails loudly.

---

## State tiers

Persisted values are split into four tiers by **how often they are written**.
The tier is not a suggestion: it determines whether a value may touch flash at
all, and getting it wrong destroys hardware.

| Tier | Medium | Survives | Cost per write | Contents |
| --- | --- | --- | --- | --- |
| **0** | RAM | nothing | free | Rolling log, alert counters, live event queue |
| **1** | Watchdog scratch registers | soft reset and watchdog only; **any** hardware reset clears them, RUN included | free | Magic word, unstable-boot count |
| **2** | Flash (`state.json`) | everything | one 4 KB sector erase | `chatId`, `epochAnchor`, `writes` |
| **3** | Flash (`state.json`) | everything | one 4 KB sector erase | Undelivered rings, written only after an outage passes five minutes |

### The rule

> **Never write flash on a timer. Only on a real state transition.**

Everything else in this section is a consequence of that one rule.

There is one deliberate exception. Each NTP resync, every `NTP_RESYNC_MS` (12
hours), refreshes the coarse `epochAnchor` copy through `set_clock_anchor()`.
Bounded at two writes a day, it is negligible for wear and keeps restored ring
aging fresh. The steady state wear model is two writes per boot (stable boot
counter plus first sync) plus one per 12 hours of uptime.

### Why the tiers exist

Flash endurance on the Pico W is about **write frequency, not write size**. The
board carries 2 MB of QSPI NOR (W25Q16-class) with 4 KB erase sectors and
roughly 100,000 program/erase cycles per sector. A 40-byte state file and a
4 KB one cost exactly the same, because the erase granularity is a sector
either way.

Pessimistic floor, assuming no wear levelling and every write landing on the
same sector:

| Write pattern | Sector lifetime |
| --- | --- |
| 1 write per press, 20 presses/day | ~13 years |
| 10 writes/day | ~27 years |
| **1 write/minute** | **~69 days** |
| 1 write/second | ~28 hours |

Event-driven writes are free. Scheduled writes are lethal. There is no middle
ground worth reasoning about, which is why the rule is absolute rather than a
budget.

Real figures should be better than the table: MicroPython's RP2 port uses
littlefs2, which does *dynamic* wear levelling: allocating from a rotating
pointer across free blocks rather than rewriting in place. Treat that as
headroom, not permission. littlefs does not do *static* levelling, so blocks
holding rarely-changed data never rotate into the pool and the metadata pair
stays comparatively hot.

### Why this matters more than the price of a Pico

Worn NOR flash does not fail cleanly. It begins failing **writes** while reads
still succeed. The result is a device that boots, runs, looks healthy, and
silently stops persisting state: the exact failure class this firmware is
built to eliminate. Replacing a cheap board is easy; noticing you need to is
not.

### Choosing a tier for a new value

Ask, in order:

1. **Does it need to survive anything?** No → **Tier 0**. This is the default
   and most values belong here. The log, counters and the live queue are all
   Tier 0.
2. **Does it only need to survive a soft reboot or watchdog bite?** → **Tier 1**.
   Free, zero wear, 32 bytes total. Note that *any* hardware reset clears these,
   RUN included, confirmed on hardware, so they do not survive as much as the
   name suggests.
3. **Does it change rarely, a handful of times in the device's life?** →
   **Tier 2**. A chat ID that changes on supergroup migration qualifies. A
   "last doorbell press" timestamp does **not**; it would be one write per
   press forever.
4. **Does it change often but only needs persisting under rare conditions?** →
   **Tier 3**. The event queue lives in RAM and is snapshotted only when an
   outage runs long or a deliberate reset is imminent.

If a value seems to need Tier 2 but changes on a schedule, the answer is not a
faster flash write: it is to keep it in RAM and persist only the transition
that actually matters.

---

## Tier 2: `state.json`

### Schema

```json
{
  "v": 3,
  "chatId": null,
  "epochAnchor": null,
  "writes": 0,
  "boots": 0,
  "queue": []
}
```

| Field | Purpose |
| --- | --- |
| `v` | Schema version. Drives migration and downgrade safety. |
| `chatId` | Overrides the configured chat after a supergroup migration. |
| `epochAnchor` | Wall-clock epoch at the last NTP sync (C1). Coarse: a fallback for aging rings recovered after a reset, not the live clock, which lives in RAM. |
| `writes` | Monotonic write counter. Makes wear observable rather than theoretical. |
| `boots` | Count of **stable** boots. See below. |
| `queue` | Undelivered rings persisted across a reset (B6, Tier 3). Written only once an outage has already run for minutes. |

### API

```python
persist.load()                          # boot only: read flash into the in-RAM mirror
persist.state_get(key, fallback=None)   # read from the in-RAM mirror
persist.state_set(key, value)           # write only if the value actually changed
```

All of this lives in `persist.py` (E2). `load()` is the only place the mirror is
rebound; nothing outside the module assigns it, and its one dependency is
`applog`.

`state_set` compares against the in-RAM mirror before writing. Because that
mirror is loaded from flash and only mutated through `state_set`, the
comparison **is** the read-before-write check. Setting an unchanged value costs
no erase, so callers may set defensively: `state_set('chatId', x)` on every
API error is safe.

### Atomicity

Writes go to `state.json.tmp`, then `os.rename()` over the target. Rename is
atomic under littlefs, so a power cut leaves either the old copy or the new
one, never a half-written file.

A stale `state.json.tmp` found at boot means power was lost mid-write. The
rename never happened, so `state.json` is still the last good copy; the scrap
is discarded and logged.

> **Filesystem confirmed.** `os.statvfs('/')` on the bench unit at v1.23.0 returns
> 4096-byte blocks, 212 total, 202 free: a block size matching the flash sector,
> characteristic of littlefs2, which the rp2 port has defaulted to for many
> releases. The atomic-rename guarantee holds.
>
> Strong inference rather than proof. The decisive test, if ever needed, is case
> sensitivity: littlefs distinguishes `AAA` from `aaa`, FAT does not.

### Failure policy

| Situation | Result | Writes | Reasoning |
| --- | --- | --- | --- |
| No file | Defaults | enabled | First boot |
| Invalid JSON | Defaults | enabled | Garbage carries nothing worth protecting |
| Valid JSON, wrong shape | Defaults | enabled | Same: nothing to preserve |
| `v` > `STATE_VERSION` | Defaults | **disabled** | Written by newer firmware after a rollback; the data may matter |
| `v` ≤ `STATE_VERSION` | Migrated | enabled | Missing keys filled from defaults |

Read-only mode exists for exactly one case: a rollback must not clobber state
belonging to a newer build. Everything else stays writable so a single bad file
cannot permanently wedge persistence.

### Adding a field

1. Add it to `default_state()` with a safe default.
2. Bump `STATE_VERSION`.
3. Add a migration step in `migrate_state()`, oldest first.

Fields absent from an older file are filled from defaults automatically, so a
purely additive change often needs no migration body, but still bump the
version, so a downgraded build recognises the file as newer and leaves it
alone.

---

## Board definitions

Pin assignments live in `board.py` on the device, copied from one of the
per-revision files in `boards/`:

| File | Board |
| --- | --- |
| `boards/board_v1_2.py` | Production carrier, revision V1.2: doorbell input on GP16 |
| `boards/board_prototype.py` | Bench prototype: doorbell input on GP18 |

`main.py` holds **no pin defaults**. It imports `board`, checks every name in
`REQUIRED_BOARD_PINS` is present, and raises otherwise.

### Why it refuses to start

A board whose pins are undefined cannot watch the doorbell. Booting into
something that looks alive but is not is precisely the silent failure this
firmware exists to eliminate, so an incomplete install stops at import with a
message naming what is missing.

This costs the LED as a signal: the failure happens before `setup_hardware()`
runs, so the only output is on serial. That is the right trade: the situation only
arises during installation, when a console is attached anyway.

### Why there are no defaults in `main.py`

A default plus an override would leave a pin number in `main.py` that is
authoritative on one board and dead on another. One source of truth is the point;
a fallback would reintroduce the ambiguity the file exists to remove.

### Adding a revision

Add `boards/board_<revision>.py` and copy it to the device as `board.py`. Keeping
superseded revisions in the repo documents the hardware history and keeps older
boards runnable on current firmware. Name files by **revision**, not by role -
"prototype" and "production" describe jobs that move between boards, while a
revision number does not.

---

## Boot sequence

`boot()` runs three stages in a fixed order. Only the first is fatal.

| Stage | Function | On failure |
| --- | --- | --- |
| 0. Diagnosis | `resets.read_reset_info()` | Cannot fail; every read is guarded |
| 1. Hardware | `setup_hardware()` | `error_halt()`: fast LED blink, forever |
| 2. Flash | `persist.load()` | Log, fall back to defaults, continue |
| 3. Network | `connect_wifi()` + `announce_startup()` | Log, continue; the main loop retries |

### Why the order matters

Previously `connect_wifi()` ran at module scope, outside any `try`, and sent the
startup message immediately after association: precisely when DNS is least
likely to be ready. If that send raised, the script died before
`machine.Pin(16)` was ever reached. The doorbell input was never configured and
the device was dead until someone power-cycled it, with no watchdog to notice.

Configuring pins first means a network problem can never stop the board from
watching the button. Once B1 lands, presses arriving during a network outage
are latched by the IRQ and delivered when the link returns.

### Fatal versus recoverable

Only stage 1 is fatal, and in practice it fails only on a bad pin number: a
configuration error a human must fix. `error_halt()` therefore blinks rather
than resetting: a reset loop would hide the fault. When B2 adds the watchdog,
this becomes a deliberate escalation point.

Stages 2 and 3 are recoverable by construction. Missing or unusable state falls
back to defaults; missing network is the main loop's problem.

### `wlan.active(True)` lives in `setup_hardware()`

Not an accident of ordering. On the Pico W the onboard LED hangs off the CYW43
wireless chip, so `machine.Pin('LED')` is unusable until the interface is
powered up. Hardware setup therefore has to activate the interface even though
connecting is a later stage.

### Connection and notification are separate

`connect_wifi()` connects. `announce_startup()` notifies. They used to be one
function, which meant a transport failure looked like a connection failure and
took the boot down with it. Callers now decide whether to announce: the main
loop does so after a reconnect, `boot()` after the first connect.

---

## Tier 1: reset diagnosis

The production unit reboots intermittently, correlated with switching mains
loads on the same circuit. The cause is unresolved. Every restart used to look
identical, a startup message in Telegram, which conflates a supply brownout, a
spurious hard reset, and a firmware crash.

Three signals are read at boot. Bench testing then established that only two of
them are worth believing.

| Signal | Verdict it supports | Status |
| --- | --- | --- |
| `CHIP_RESET` register | `POR/BOD` = supply, `RUN` = pin pulled low | ✅ Confirmed on hardware |
| Scratch magic word | Present = no hardware reset occurred | ✅ Confirmed on hardware |
| `machine.reset_cause()` | - | ❌ **Unreliable on rp2. Advisory only.** |
| `WATCHDOG_REASON` | - | ❌ Polluted by the bootrom. Advisory only. |

### `reset_cause()` cannot be trusted here

The RP2040 bootrom uses the watchdog to launch the application, so
`WATCHDOG_REASON` carries the TIMER bit through an ordinary startup and
`machine.reset_cause()` reports it as a watchdog reset.

Observed on the bench unit, same board, minutes apart:

| Actual event | `reset_cause()` said | `CHIP_RESET` said |
| --- | --- | --- |
| Soft reboot after a power-up | `WDT_RESET` | `0x00000100`: POR ✅ |
| RUN pin pressed | `PWRON_RESET` | `0x00010000`: RUN ✅ |

Wrong both times, in different directions. Both values are still logged, in
brackets, because they cost nothing and occasionally corroborate, but nothing
branches on them. Reading three independent signals is what made this visible;
a single-source implementation would have reported confident nonsense.

### Verified register behaviour

- **`POR/BOD` is bit 8, `RUN` is bit 16.** Confirmed against real resets.
- **The flags do not accumulate.** A RUN reset following a power-up reads
  `0x00010000`, not `0x00010100`. Each reset reports only its own cause, so
  `CHIP_RESET` never needs clearing.
- **Any hardware reset clears the scratch area, RUN included**, not only power
  loss, as first assumed.

That last point yields the decision rule:

| Scratch | Meaning |
| --- | --- |
| Cleared (`cold`) | A real hardware reset happened: trust `CHIP_RESET` |
| Intact (`warm`) | No hardware reset: soft reboot, or a watchdog bite once B2 lands. **`CHIP_RESET` is stale**, and is labelled `chip(stale)=` in the log |

### Confirmed boot matrix

Every path verified on the bench unit:

| Event | `raw` | Flags | Scratch | Verdict | `reset_cause()` said |
| --- | --- | --- | --- | --- | --- |
| Power cycle | `0x00000100` | `POR/BOD` | cleared, `boot #1` | `power` | `PWRON_RESET` ✅ |
| RUN pin pressed | `0x00010000` | `RUN` | cleared, `boot #1` | `run-pin` | `PWRON_RESET` ❌ |
| Soft reboot (first run) | `0x00000100` stale | stale | cleared, `boot #1` | `power` ⚠️ | `WDT_RESET` ❌ |
| Soft reboot (counter live) | `0x00000100` stale | stale | survives, `boot #2` | `warm-reset` | `PWRON_RESET` ❌ |

`reset_cause()` was wrong in three of four events, in two different directions.

> ⚠️ The third row is the one ambiguous case: on the very first run of new
> firmware the magic word has never been written, so a soft reboot is
> indistinguishable from a power-on and reads as `power`. It resolves itself from
> the next boot onward, and only ever affects the first boot after a flash.

> Because any hardware reset clears the scratch area, a boot counter kept there
> reported `boot #1` after every power cycle and every RUN reset: useless for a
> reboot investigation that is entirely about power and RUN events. The running
> total therefore lives in flash; see *Counting boots* below.

### Telling a watchdog bite from a soft reboot

`WATCHDOG_REASON` bit 0 is TIMER, an actual timeout; bit 1 is FORCE, which
`machine.reset()` uses. Observed on the bench: `wdt=0x1` when the watchdog fired
during a slow request, `wdt=0x2` for a deliberate reset.

Only trusted on a **warm** boot. The bootrom sets TIMER during an ordinary cold
start, which is what made `reset_cause()` unreliable in the first place.

### Nothing is dropped because a send failed

Three things now survive a failed transmission, on the same rule: **discard only
on confirmation.**

| What | Held in | Retried by |
| --- | --- | --- |
| Rings | `queue` | `flush_queue()` |
| Startup and reconnect notices | `pendingAnnouncement` | `flush_announcement()` |
| The log | `logLines` | `print_log()` |

The announcement matters more than it looks: it carries the reset diagnosis, so
losing it to a momentary outage would quietly cost the reboot investigation its
data. It was previously sent once and forgotten: a regression that surfaced when
the backlog fetch below started arming the backoff before it.

### The update backlog is discarded at boot

`updateId` lives in RAM, so every reset restarts it at zero and `getUpdates`
replays whatever Telegram has been holding: re-executing commands sent up to 24
hours earlier. Observed: a `/log` answered again after every reboot.

`discard_update_backlog()` fetches with `offset=-1` and acknowledges the last
update, clearing everything before it. It runs before the startup announcement,
so a reset cannot replay yesterday's commands.

### Counting boots

Two counters, in different tiers, answering different questions.

| Counter | Tier | Question |
| --- | --- | --- |
| `boots` in `state.json` | 2 | How many times has this device come up and stayed up? |
| Unstable count, scratch 3 | 1 | How many attempts since the last one that stuck? |

The total has to be in flash because Tier 1 does not survive the resets under
investigation. The write is safe because it happens **once per boot, and only
after the device has been up for 60 seconds**.

That gate is doing real work. A boot loop resetting every five seconds would be
17,000 writes a day and a dead sector inside a week: the "never write on a
timer" rule broken by accident rather than design. A looping device never reaches
60 seconds, so it never writes at all.

The consequence is that `boots` counts *stable* boots, not attempts. That is the
more useful number, and the attempts are not lost: the Tier 1 counter carries
them, costs nothing, and is cleared when a boot proves stable. A summary reading
`boot #47 unstable=5` says the device has come up cleanly 47 times and has failed
5 times since the last of them.

**The number is provisional until the gate fires.** A boot that never reaches 60
seconds is never recorded, so the next attempt claims the same number again, with
`unstable` climbing. Observed on the bench: a power-on boot soft-rebooted early
left `boots` at 2, and both attempts reported `boot #3`, the second with
`unstable=2`.

### Verdicts

| Verdict | Condition | Meaning |
| --- | --- | --- |
| `power` | cold + `POR/BOD` | Supply dropped, or first power-up |
| `run-pin` | cold + `RUN` | RUN pin pulled low |
| `watchdog` | warm + `WATCHDOG_REASON` bit 0 | A real timeout |
| `warm-reset` | warm, no TIMER bit | Soft reboot |

> **Reading these on production.** Nothing there interacts with the REPL, so
> spontaneous soft reboots do not occur: a `warm-reset` on the production unit
> would be unexplained and worth investigating. A genuine watchdog bite reports
> `watchdog`, and the firmware's own resets report `self-reset` with a reason,
> so all three are distinguishable.
>
> Bench boot counts are not comparable: every Ctrl-C increments the counter and
> reads `watchdog` on the next boot, since nothing feeds once the loop exits.
| `unknown` | cold, no flags | No evidence |

### Register map

| Address | Register | Use |
| --- | --- | --- |
| `0x40058008` | `WATCHDOG.REASON` | Watchdog verdict on a warm boot (TIMER or FORCE) |
| `0x4005800c` | `WATCHDOG.SCRATCH0` | Self-reset reason code |
| `0x40058010` | `WATCHDOG.SCRATCH1` | Self-reset marker `0x50444252` |
| `0x40058014` | `WATCHDOG.SCRATCH2` | Magic word `0x50444231` |
| `0x40058018` | `WATCHDOG.SCRATCH3` | Low half: unstable boot count. High half: phase breadcrumb (`C9`) |
| `0x40064008` | `VREG_AND_CHIP_RESET.CHIP_RESET` | Hardware reset record |

Scratch registers 4-7 carry the bootrom's reboot-to-BOOTSEL handshake, so only
0-3 are safe, and all four are in use.

### The phase breadcrumb

A watchdog bite takes the RAM log with it, so without help the one failure the
firmware cannot explain is the stall that caused it. Before each step that can block,
the firmware writes a phase code to the high half of scratch 3, and restores the
previous code afterwards; the next boot reads it and, on a `watchdog` verdict only,
reports it as `stalled=<phase>`.

| Code | Phase | Marked by |
| --- | --- | --- |
| 1 | `boot` | `resets.read_reset_info()`, after reading the old value |
| 2 | `loop` | `main.run_pass()`, at the start of every pass |
| 3 | `idle` | `main.run()`, before the pause between passes |
| 4 | `wifi_join` | `net.connect_wifi()` |
| 5 | `wifi_bounce` | `net.bounce_wifi()` |
| 6 | `http_send` | `net.do_request()`, POST (sendMessage) |
| 7 | `http_poll` | `net.do_request()`, GET (getUpdates) |
| 8 | `ntp` | `timesync.sync_clock()` |
| 9 | `flash` | `persist.save_state()` |
| 10 to 13 | `poll_dns`, `poll_connect`, `poll_tls`, `poll_read` | `httpc.request()`, each step of a GET (A13) |
| 14 to 17 | `send_dns`, `send_connect`, `send_tls`, `send_read` | `httpc.request()`, each step of a POST (A13) |

Inside a request, `http_poll` and `http_send` now cover only the work around
`httpc` (encoding the payload, decoding the reply); each step marks its own code,
chosen by `net` per request kind, so a bite reads `stalled=poll_tls` rather than
`stalled=http_poll`. `tls` covers the handshake and writing the request together,
because the deferred handshake completes inside the first write.

`mark_phase()` returns the code it replaced, which is how nested steps unwind: a
snapshot written to flash while a WiFi join waits goes back to `wifi_join`, not to
`loop`. It runs several times a pass, so it allocates nothing: the values are small
ints and the register address, above 2^30, is computed once at import. Sharing the
register with the unstable count costs a read-modify-write, and both directions are
tested.

### Why this had to land before the watchdog

Once B2 exists, a wedged network stack produces a reset that would be
indistinguishable from the existing mystery unless the cause is recorded first.

### Failure behaviour

`read_reset_info()` (in `resets.py`, a leaf that depends only on `machine`)
never raises. Every read is individually guarded and the
function returns a fully-populated dict regardless. Diagnostics must not be able
to stop the device booting; a board that will not start is worse than one that
cannot explain why it restarted.

---

## Doorbell input

The input is latched by interrupt. The main loop never reads the pin to decide
whether a ring happened; it only drains what the interrupt already recorded.

### Why polling failed

The old loop read the pin once a second, but the same loop made blocking TLS
calls of one to two seconds and slept five seconds after every press. A ring
landing in one of those windows was lost, and lost **silently**: the physical
chime still sounds, so nobody can report a notification that never arrived.

### Both edges, on purpose

The handler watches rising *and* falling edges, so the pulse width is recorded in
hardware.

The obvious alternative, latching the rising edge and re-reading the pin a moment
later to confirm it is still high, fails in exactly the case that matters. If
the loop was blocked in a handshake for four seconds, the 2 s pulse is long over
and the pin is back at ground. A real ring would be discarded as noise. Capturing
the falling edge means the width is known however late the loop gets there.

### Closing a pulse is provisional

A falling edge records the close, but does not settle it. If the line comes back
up within `DEBOUNCE_MS`, the close is cancelled and the **original rise time is
kept**. `process_input()` likewise refuses to judge a pulse until the line has
stayed low for a debounce window.

This is the part that took two attempts and two hardware runs to get right.

**First attempt:** one debounce window covering both edges. A tap shorter than
`DEBOUNCE_MS` had its falling edge swallowed, so the input stayed latched with no
width and sat there until the 15 s stuck timeout. On the bench, a very short tap
produced complete silence.

**Second attempt:** accept every falling edge immediately. That broke the case
that matters far more. Closing a contact chatters: high, low, high, low over a
few milliseconds before settling, so the *first* fall is part of the make, not
the release. The pulse closed 2 ms in, was judged a transient on those 2 ms, and
the genuine four-second press that followed was discarded. Observed on the bench
as `transient ignored, 2ms` for a long, deliberate press.

The mistaken assumption was that a falling edge means the release. With a
bouncing contact it usually does not.

Provisional closing handles both: chatter on the way in reopens the pulse and
preserves its true start, while a real short tap simply settles and is reported
as the transient it is.

### Interrupt discipline

The handler stamps two integers and returns. No allocation, no I/O, no logging -
MicroPython forbids allocation in an ISR. Input records are plain lists built once
at setup, because assigning to an existing list slot allocates nothing.

### Timings

| Constant | Value | Job |
| --- | --- | --- |
| `DEBOUNCE_MS` | 50 | Ignore contact and optocoupler noise |
| `MIN_PULSE_MS` | 150 | Below this it is a transient, not a visitor |
| `ALERT_LOCKOUT_MS` | 5000 | One alert per ring; must exceed the 2 s pulse |
| `STUCK_INPUT_MS` | 15000 | Held high this long is a fault, not a caller |

The old code used a single five-second `sleep` for all four jobs. They are
separate concerns with different right answers, and the sleep was also what
blocked the loop.

`MIN_PULSE_MS` earns its place beyond noise rejection: the reboot investigation
has not ruled out EMI coupling into this installation, and a bare edge trigger
would turn an injected transient into a phantom notification.

> **Do not tune this on bench data.** Widths measured by hand on a bench supply
> (114-357 ms for taps, 1001-8176 ms for presses) describe a wire being touched,
> not terminal 04. The open question is whether the TwinBus latches its own ~2 s
> signal regardless of how briefly the visitor presses, or tracks the button. If
> it tracks the button, a quick jab could produce a 300 ms pulse and a threshold
> raised to 400 ms would silently reject a real ring: the exact failure this
> project exists to prevent, reintroduced by tuning against the wrong signal.
>
> Settle it by jabbing the real doorbell as briefly as possible and reading the
> logged width. Until then 150 ms stands: above any plausible transient, below
> any plausible ring, and erring toward delivering.

### The log is a list of lines, not a growing string

`log += entry` reallocates the whole buffer on every append. A few hundred
appends during an outage means a few hundred multi-kilobyte allocations and
frees on a 264 KB heap, and TLS handshakes need large contiguous blocks, so the
symptom is **sends beginning to fail while everything small still works**.

That is what a ten-minute bench outage produced: hundreds of appends, then every
send failing, correlated with the log filling. `logLines` is bounded by count and
appends a short string each time; nothing large is reallocated.

> This is the leading explanation for that failure, not a proven one. The
> alternative, a cyw43 stack wedged by repeated `connect()` calls, is addressed
> separately under *Reconnection*. Both fixes are worth having; the next
> occurrence will show which mattered, because the errno is now printed.

It also drops the oldest line once full, where it used to refuse new entries and
print a notice on every call. That preserved the *least* recent events and buried
the console, which is backwards for diagnosis and cost a session.

### `/log` is chunked

Telegram caps a message at 4096 characters. The log was allowed to reach 10000,
so a full log was an unconditional 400, and the old code then cleared it anyway,
destroying exactly what had just failed to send.

`print_log()` now splits on line boundaries under the limit, sends each piece,
and clears only once every piece has landed. Observed on the bench: `/log` worked
early on and stopped once the log filled.

### Saying things out loud

`report()` prints and logs. Several events that only matter while someone is
watching, such as ring widths, rejected transients and the stability write, were written
to the in-memory log alone and were invisible on the console. `append_to_log()`
remains for things nobody needs to watch happen.

### Where the log lives

The buffer and its primitives (`logLines`, `append_to_log()`, `report()`,
`log_prefix()`, `reset_log()`) live in `applog.py`, which never sends and reads
nothing from `main`. Sending the log is `print_log()`'s job, in `telegram.py`, on the network
side, because chunking and clear-after-send are transport policy. A cleared
log is seeded with a header line the caller passes in (the WiFi status), and
the display offset is set once by `main` at import.

### Counting what polling would have lost

A missed ring is unobservable, so the firmware counts the cases instead. When a
pulse falls entirely between two passes of the main loop, no poll could have seen
it, and `IN_MISSED` increments. Reported in the heartbeat, this replaces an
estimate with a measurement.

### One input, structured for two

`inputs` is a list of records and G9 would add an entry, not a rewrite, but only
the doorbell is wired today.

---

## Heartbeat

The device reports in every six hours, and on demand via `/status`.

### Why

Its only sign of life used to be `Checking for new messages...` printed once a
minute: a line that says nothing, that nobody watches, and that made silence and
death indistinguishable. It is now log-only, so a long run's console shows events
rather than a metronome.

Free memory is the figure that matters most, because the socket-leak fix in
`do_request` can be proven no other way: a single reading says nothing, only a
flat trend over days does. Reading it by hand meant killing the run to reach a
REPL, which the watchdog then reset out from under you. The heartbeat removes
that trade entirely: a soak now measures itself.

### Contents

Firmware version, uptime, boot number and reset verdict, free memory, RSSI and IP,
late requests (C12), per-input counters (rings, transients, unpollable), queue depth
and drops, and the flash write count. Consecutive network failures and an undelivered announcement are
included only when non-zero, so an ordinary report stays short.

### Firmware version

`VERSION` in `main.py` (`C8`) names the build in three places: the heartbeat's second
line, the startup announcement (between the startup text and the reset summary), and
the first line `boot()` logs, before anything that can halt. It lives in `main` because
`main` is flashed on every deploy and composes both messages; no module needs it. The
numbering rule is in `docs/TESTING.md`.

### Uptime is accumulated, not derived

`ticks_ms` wraps at about 12.4 days and is ambiguous past half of that, so uptime
is summed from per-pass differences instead. That is wrap-safe for as long as the
device runs.

It is counted in whole seconds (`uptimeSeconds`), with the part below a second carried
to the next pass (`uptimeCarryMs`), so nothing drifts. A millisecond total would pass
2^30 at the same 12.4 days and stop being a small integer: MicroPython then keeps it
on the heap, which both units showed as a permanent 224-byte step in free memory
(`A12`). Seconds stay small for about 34 years.

### Delivery

Routed through `pendingAnnouncement`, so a failed heartbeat is retried rather
than dropped: a missing "still alive" message is exactly what a dead device
looks like. If that slot already holds a startup report, the heartbeat yields:
the boot diagnosis matters more, and the next one is only hours away.

---

## Wall clock

`ticks_ms` answers "how long since boot", never "what time is it", and it wraps
at roughly 12.4 days. A log line reading `3847221` tells an incident report
nothing, and the reboot investigation on the production unit is far easier to
correlate against real times than against relative ones. C1 adds a wall clock
from NTP.

### An anchor, not repeated polling

One NTP read captures an anchor: the epoch at a known `ticks_ms`. Any later
wall-clock time is then `anchor + elapsed`, where `elapsed` comes from
`ticks_diff` and is therefore wrap-safe. The derived clock outlives the raw
`ticks_ms` counter that feeds it: the counter wraps, but the difference across a
single pass never does, and the anchor is refreshed long before 12 days pass.

Polling NTP per event would be absurd, so the clock is read from the anchor
through `clock_now()`, which returns `None` while unsynced and never touches the
network.

### RAM is authoritative, flash is a coarse fallback

The live anchor is in RAM and decides whether the clock is live. The copy in
`state.json` (`epochAnchor`) exists only to age rings recovered from flash after
a reset, and is coarse by nature: the device may have been unpowered for hours
between the anchor being written and the next boot reading it. A restored ring's
time is therefore always tagged approximate, consistent with the existing honesty
that a restored ring cannot be precisely aged.

### The fallback is marked, never silent

Before the first sync, a log line carries a `t`-prefixed `ticks_ms` value, for
example `t3847221`. After the sync it carries a real timestamp. A relative stamp
can never be mistaken for an absolute one, and a log spanning a sync shows
exactly where real time began. This is the roadmap's "mark those entries as
such", made concrete.

### UTC, and why not local time

The device shows and logs **UTC**. This is a deliberate choice, not a missing
feature. NTP only ever yields UTC: the protocol has no concept of a timezone,
and converting to local time is always the client's responsibility. Doing that
conversion correctly means knowing daylight-saving rules, which differ by region
and change as governments legislate; the general answer is the IANA timezone
database, which is far too large for a part with 264 KB of RAM and no filesystem
room to spare.

The alternatives were weighed and rejected:

- A **fixed offset** cannot follow daylight saving, so it is silently an hour
  wrong for months of the year. That is worst in exactly the case the clock
  exists for, an offline history of when rings happened, where the timestamp is
  the whole point.
- A **hardcoded DST rule** (for example the EU's) would be correct here and
  wrong for anyone in another zone. This is an open MIT project whose README
  documents other people's deployments, and baking one region's rule into shared
  firmware cuts against the same instinct as the per-revision `board.py`
  abstraction itself.

UTC sidesteps all of it: one unambiguous instant, identical everywhere, correct
for every user, needing no maintenance and never drifting. The cost is a mental
offset when reading one's own logs, which for a diagnostic history read
deliberately rather than glanced at is a small price.

`utcOffset` (seconds, optional, defaulting to 0) survives as an escape hatch for
a fixed-offset install that wants one, read exactly as `wifiPowerSave` is and
applied at display time only so the stored anchor stays UTC. Every rendered
timestamp is tagged with the offset it used (for example `+0000`), so a
non-default choice is visible rather than silent. A portable DST-aware variant
remains possible as a later item, where the per-zone rule problem can be designed
properly rather than bolted on.

### Never fatal

NTP sync is best effort, exactly like `announce_startup`. A device with no clock
still answers the door. The blocking UDP call is bracketed by watchdog feeds with
a low socket timeout so it cannot approach the 8 s ceiling, an epoch below a 2020
sanity floor is rejected rather than anchored (a stalled read that returns 0 must
not date every ring to the epoch), and any exception leaves the previous anchor
untouched: a stale clock beats no clock, and the heartbeat reports the age of the
last sync so drift is visible.

### Where the time surfaces

| Site | Behaviour |
| --- | --- |
| Boot | Synced after `connect_wifi()`, before `announce_startup()`, so the startup message and its reset diagnosis carry a real time |
| Main loop | `timesync.maybe_resync_clock()` takes the first sync as soon as the link allows, then resyncs on a timer; each resync refreshes the flash `epochAnchor` copy, the one timed write (see *The rule*) |
| Log lines | Real timestamp once synced, `t`-marked ticks before |
| Delivered rings | The ring's wall-clock time when known, tagged approximate when restored, the old relative wording when no epoch exists |
| Heartbeat | A `Clock:` line: the current time and how long since the last sync, or `unsynced` |

---

## Undelivered rings

A ring detected during a network outage used to be logged and then lost. Observed
on the bench: `Doorbell ring, 202ms`, then `WiFi is disconnected.`, and no message
ever arrived: detected, measured, counted, and gone, with no crash and no error.

Rings now wait in a queue until Telegram confirms delivery.

### Nothing leaves the queue unconfirmed

`process_input()` used to send and forget. It now enqueues, and `flush_queue()`
removes an entry only on `REQUEST_OK`. A retryable failure leaves it in place; a
`REQUEST_FATAL` drops it, because retrying will not help and one undeliverable
ring must not block every ring behind it.

### RAM first

The queue exists to survive a *network* outage, which RAM covers completely.
Flash only helps across a reset, so it is written **only once an outage has
already run for five minutes**: long enough that a reset in the middle is a real
possibility. A brief outage never writes at all.

| Constant | Value | Purpose |
| --- | --- | --- |
| `QUEUE_MAX` | 20 | A long outage must not exhaust RAM |
| `QUEUE_SNAPSHOT_AFTER_MS` | 300000 | Only persist an outage this old |
| `QUEUE_SNAPSHOT_MIN_MS` | 300000 | And never more often than this |
| `QUEUE_FLUSH_PER_PASS` | 3 | Bound the work in one loop pass |

`state_set()` compares before writing, so a snapshot whose contents have not
changed costs nothing.

### Overflow drops the oldest

At `QUEUE_MAX` the oldest entry goes. A visitor from an hour ago matters less than
the one at the door now, and the count is reported so the loss is visible.

### A restored ring cannot be aged

`ticks_ms` restarts at zero on reset, so a ring recovered from flash has no
knowable age. It is delivered marked `(queued before a restart)` rather than with
a fabricated time. A ring delayed *without* a reset does carry its real delay:
`(delayed 90s)`.

The `Q_EPOCH` field carries the ring's wall-clock time once C1's clock is live
(see [Wall clock](#wall-clock)), and `None` before the first sync. A restored
ring's epoch is coarse, so it is shown tagged approximate; a ring with no epoch
at all keeps the old relative wording. The field needed no schema change when C1
landed: it was reserved from the start.

---

## Reconnection

One `connect()` is issued and given time to work before another is tried: a
stalled attempt is reissued after `WIFI_REISSUE_MS` (10 seconds), while a join
that is visibly progressing gets up to `WIFI_PROGRESS_MAX_MS` (20 seconds). After
`WIFI_MAX_ATTEMPTS` (30) the board resets itself, so a hopeless outage ends in a
reset after roughly five to ten minutes, depending on how far each attempt got.

All of this lives in `net.py` (E2): the radio, the link, `do_request` and its
backoff, and wedged-stack detection. The request itself runs in `httpc.py` (A13;
see *HTTP request layer*). Two things it must trigger live above it,
so `main` injects them as hooks at import: `net.on_give_up`, which is
`self_reset()` (it snapshots the ring queue before resetting), and
`net.on_wait`, which is `ringqueue.maybe_snapshot_queue()`, run on every pass while a
connect blocks. Both start as `None`, so an unwired hook fails loudly instead
of silently skipping a reset or a snapshot.

### WiFi power save is off

The CYW43439 defaults to sleeping between beacons, which adds latency and drops
packets: the standard explanation for the timeouts an always-on device sees.
`wlan.config(pm=...)` disables it, applied before connecting since the setting
affects the association.

Both units are mains-powered, so there is no reason to keep it. `board.py` may
set `wifiPowerSave = True` to opt back in; it is read with a default rather than
required, so existing installs keep working. The future battery build is the one
case that wants it on, where the tradeoff inverts and a few dropped packets cost
less than the current draw.

Failure to set the mode is logged, not fatal. An unconfigurable radio still
answers the door.

### Never interrupt a join in progress

`wlan.status()` distinguishes a stalled attempt from one that is working:

| Code | Meaning | Re-issue? |
| --- | --- | --- |
| `1`, `2` | Joining, or associated and awaiting DHCP | **No**: wait up to 20 s |
| `0`, `-1`, `-2`, `-3` | Idle, link failed, no AP, auth rejected | Yes, after 10 s |
| `3` | Connected | Done |

Observed on the bench: **seven attempts over three and a half minutes on a
network that was perfectly available.** Every re-issue aborted a DHCP exchange
that was already under way and started it again. A slower version of the same
mistake as the three-second loop below.

The two intervals must stay ordered: a **dead** attempt should retry sooner than
a **live** one. Setting the allowance to 20 s while stalled retries waited 30 s
inverted that, and a test caught it.

> **Twenty seconds, not sixty.** The first attempt at this used a 60 s
> allowance. On a bench network where DHCP was stalling, that meant a full
> minute of dead time per attempt for no benefit: association plus DHCP
> completes in a few seconds when it is going to complete at all.

MicroPython exposes no `STAT_` constant for 2, and names `-3`
`STAT_WRONG_PASSWORD` even though cyw43 reports it for any association
rejection: MAC filtering or an AP block included. Both were misleading in the
logs, so the firmware carries its own names.

### Why not just retry

The previous loop called `wlan.connect()` every three seconds for as long as the
network was down. A ten-minute bench outage issued around 200 of them, and
afterwards the board **associated but passed no traffic**: `wlan.status()`
returned 3, the IP printed, and every send failed. Re-issuing a connect while one
is already in flight is a known way to wedge the cyw43 stack.

A wedged stack is also why the attempt count ends in a reset rather than more
retrying. Resetting cannot fix an absent router, but by that point an absent
router is no longer the likeliest explanation, and a reset is the only thing that
clears a wedged driver.

### Associated but dead

`wlan.status()` reporting a connection is not evidence that traffic flows.
Reproduced on the bench: after the AP rejected the board for a few minutes, it
re-associated (status 3, IP printed) and every DNS lookup then returned `-2`,
indefinitely. The same signature had appeared once before after a ten-minute
outage.

B4's attempt counter does not help. It only guards the connection phase, and
once status reads 3 the reset path is out of reach. **A stack that claims to be
up and passes nothing is worse than one that admits it is down, because nothing
notices.**

`note_request_result()` counts consecutive transport failures. A `REQUEST_FATAL`
does not count: Telegram answered, so the link is fine. Failures also back off,
doubling from 5 s to a 60 s cap; without it a long outage burns hundreds of DNS
lookups an hour and floods the log.

The backoff is shared across every request, since they all go to the same host.
A queued ring failing on each loop pass therefore keeps re-arming it, and the
once-a-minute `getUpdates` is usually skipped before it opens a socket. The
failure line states the delay, so a quiet console is not mistaken for a quiet
network.

A skipped request returns `REQUEST_SKIPPED`, not `REQUEST_RETRY`. It was
previously indistinguishable from a transport failure, which produced log entries
like `getUpdates failed: status=0` for requests that never happened, and let a
single outage count twice toward the dead-network deadline. **A request that was
never attempted is evidence of nothing.**

### The remedy escalates

| Time since the last successful request, while associated | Action |
| --- | --- |
| `NETWORK_DEAD_MS` (5 min) | **Bounce the link**: `disconnect()`, then reconnect |
| Another `NETWORK_DEAD_MS` after that | **Reset** |

> **Five minutes, and deliberately generous.** An associated-but-dead link
> recovered on its own after about seven minutes on the bench, with no
> intervention: a wedged driver does not do that, so the cause was upstream.
> Bouncing at two minutes would have discarded a working association several
> minutes before the network returned, and reassociating on that router took 28
> attempts. Nothing is lost by waiting, because the queue holds the ring, while
> acting early can make recovery slower.

> **Elapsed time, not a failure count.** The first version counted fifteen
> consecutive failures. Backoff stretches a count into an unpredictable
> duration: fifteen worked out at roughly twelve minutes, and on the bench the
> AP deauthenticated the board long before that, which made
> `is_wifi_connected()` false and left the whole detection path unreachable. A
> deadline says what was meant.

The bounce comes first because the firmware **cannot tell a wedged local stack
from an upstream block**. A router that filters a device while leaving
association and DHCP intact produces an identical symptom, and that is exactly
what happened during testing, which is why the wedged-stack reading here is
uncertain. Resetting cannot fix an upstream block; repeating it every few minutes
through an ISP outage would be pure churn, and each reset destroys the RAM log.

A bounce keeps the log, the queued rings and the uptime. Only if it fails to help
is a reset the remaining local action.

The bounce is *requested* from `note_request_result()` and performed by the main
loop, because that function runs deep inside a request and reconnecting from
there would be re-entrant.

> **Three explanations, and two falsified.** Heap fragmentation from the growing
> log string was first: it predicted the failure would stop once the log became a
> list, and it did not. A wedged cyw43 stack was second: it predicted the state
> would persist until something cleared it, and instead the link recovered on its
> own after roughly seven minutes. What remains is an upstream block: the router
> holding a device restriction for some time after it is lifted.
>
> The escalation stays, because a genuinely wedged stack is still possible and the
> bounce is cheap. But the thresholds are set on the assumption that patience is
> usually the right answer.

### The reset reason outlives the reset

The RAM log does not survive a reset, which is worst exactly when resets repeat:
an AP that keeps rejecting the board produces a reset every few minutes, and each
one destroys the log explaining why.

`self_reset()` therefore writes a short code to scratch 0, and the next boot
reports it: `reason=WiFi_unreachable` or `reason=network_dead_after_a_bounce` in
the summary. One fact, carried across, at no cost in flash.

### Self-inflicted resets are marked

`self_reset()` writes a marker to scratch 1 before resetting, so the next boot
reports `verdict=self-reset` rather than `warm-reset`. Both writes go through
`resets.mark_intended_reset(code)`, reason first and marker last, so an
interrupted pair reads as unintended rather than carrying a wrong reason. Without it, the firmware's
own reset would be indistinguishable from a watchdog bite: both are warm with no
`CHIP_RESET` flags, and would pollute the reboot dataset.

It also snapshots the queue first, so undelivered rings survive. That is why
`self_reset()` stays in `main` while the scratch layout lives in `resets.py`:
the snapshot belongs to the ring queue, above it.

> **Unverified:** scratch 0 and 1 are believed unused by the port. Only 4-7 are
> documented as taken by the bootrom.

### The queue is persisted during an outage

`connect_wifi()` blocks the main loop for the whole outage, so
`maybe_snapshot_queue()` is called from inside its wait, through the
`net.on_wait` hook. Otherwise the queue
would never reach flash during the one situation it exists for.

---

## LED indicator

The onboard LED is the only local feedback the device has, so it must never
lie. It once did: the main loop's error handler turned the LED on right after
`wlan.disconnect()`, leaving the "connected" light lit on a board that was in
fact offline until the next reconnect (G1).

The fix is a single source of truth. The steady state lives in `ledState` and
is rendered by `set_led_state()`; nothing else sets a level directly.

| State | Meaning | At rest |
| --- | --- | --- |
| `LED_OFF` | idle, or disconnected | solid off |
| `LED_CONNECTING` | a join is under way | poll-driven blink |
| `LED_CONNECTED` | associated | solid on |
| `LED_ERROR` | fatal setup fault | fast blink, forever |

Discrete events are short bursts that restore the steady state when they
finish, so a blink never leaves the LED at the wrong resting level: three
flashes confirm a connection, a quick double-blink (`led_alert()`) marks a
delivered ring, once per flush rather than once per ring.

Three constraints shape the mechanism. There is no spare timer wired to the
LED and it hangs off the CYW43 chip, so there is no interrupt-driven pattern:
steady states are solid levels, and the connecting blink is driven by the
connect loop, which already polls every `WIFI_POLL_MS` and toggles once per
pass for a roughly 1 Hz flash at no cost. Blink bursts feed the watchdog
through `sleep_fed`, so a pattern cannot outlast the timeout. And `error_halt`
keeps an unfed fast blink on purpose: a fatal fault should let the watchdog
escalate, not be held off forever, so it is the one LED path that does not go
through the fed helper.

Every LED call is wrapped so a failure is swallowed: the indicator is
feedback, never a reason to fail an operation.

---

## Watchdog

`machine.WDT` at 8000 ms, armed during boot. **An RP2040 watchdog cannot be
disarmed once started.**

### The margin is thin, and bought deliberately

The chip's ceiling is roughly 8.3 s. Measured worst case for one loop pass:

| Step | Worst case |
| --- | --- |
| `send_message` after a ring | 2 s |
| `read_message` on the 60 s tick | 2 s |
| Flash sector erase at the stability gate | ~0.3 s |
| `loopDelay` | 1 s |

That fits, but not by enough to trust on a bad day. So the watchdog is fed from
**inside** the blocking work: before and after every request, after the flash
write, and in slices during every wait: rather than only at the top of the loop.

**B1 was a prerequisite.** With its 5 s post-press sleep still in place, a ring
followed by a `getUpdates` could pass nine seconds with no feed, and the watchdog
would have reset the board during ordinary operation.

### `sleep_fed()`

Any wait longer than the timeout resets the board. The 10 s grace period after an
error was exactly that: left as a single `time.sleep(10)`, arming the watchdog
would have turned every transient fault into a reboot. `sleep_fed()` breaks waits
into 500 ms slices and feeds between them.

A test walks the AST and fails if any raw `time.sleep()` with a constant argument
of 8 s or more survives. The short ones that remain: LED blinks, and
`error_halt()`: are either brief or run before the watchdog is armed.

### When it is armed

After hardware and state are up, before networking. Two reasons:

- A wedged cyw43 stack is the failure this chiefly exists for, so the network
  phase must be covered.
- Not earlier, because `error_halt()` blinks forever by design. A watchdog there
  would convert a visible configuration fault into a silent reset loop.

`connect_wifi()` feeds while retrying, so a genuinely unreachable router does not
cause a reset: resetting would not fix it. The watchdog is for a wedged stack,
not an absent network.

### If the watchdog cannot be created

Logged, and boot continues. An unguarded device still answers the door; one that
refuses to start does not.

### Consequence on the bench

Ctrl-C leaves the main loop, so nothing feeds, and the board resets a few seconds
later. That is correct in service (an exited loop is a dead doorbell) but it
means development interruptions now produce a reset, reported as `watchdog` on
the next boot: a real timeout, since nothing feeds once the loop has exited.
The firmware says so on the way out.

---

## HTTP request layer

All network calls go through one function, `net.do_request()`, and it hands the
request itself to `httpc.request()`. This is an enforced invariant, not a
convention: nothing else opens a socket, and no response object escapes.

```python
outcome, status, body = do_request(method, url, payload=None)
```

`do_request` never raises for network or HTTP-level failures. Callers branch on
`outcome` instead of unwinding.

### Outcomes

| Outcome | Meaning | Caller should |
| --- | --- | --- |
| `REQUEST_OK` | 2xx, body decoded | proceed |
| `REQUEST_RETRY` | Network fault, 5xx, the deadline, or no response at all | retry with backoff |
| `REQUEST_RATE_LIMIT` | 429 | wait `retry_after(body)` seconds, then retry |
| `REQUEST_FATAL` | Other 4xx | log and give up; retrying will not help |
| `REQUEST_SKIPPED` | Never attempted: backoff, or the link is down | wait; this is evidence of nothing |

### One deadline for the whole request (A13)

`urequests` did the lookup, the connect, the TLS handshake and the read in one
blocking call. Its timeout applied **per socket operation**, so each step got
its own 5 s, and nothing could feed the watchdog until the call returned. One
slow handshake, or a lost packet and its retransmission, carried a request past
the 8 s watchdog: from November that was the commonest reset on every unit
(`stalled=http_poll`).

`httpc.py` runs the same request as separate steps on a **non-blocking** socket:

| Step | What happens | Phase (GET / POST) |
| --- | --- | --- |
| `dns` | `getaddrinfo`, unless the address is cached | `poll_dns` / `send_dns` |
| `connect` | non-blocking connect, then poll for writable | `poll_connect` / `send_connect` |
| `tls` | wrap with the handshake deferred, then write the request; the handshake completes inside those writes, as MicroPython's own asyncio does it | `poll_tls` / `send_tls` |
| `read` | read the reply, stopping at `Content-Length` or the close | `poll_read` / `send_read` |

Every wait is a `select.poll()` of at most `WAIT_SLICE_MS` (50 ms) followed by a
watchdog feed, and the whole request shares one deadline,
`REQUEST_DEADLINE_MS` (10 s). When it passes, the request raises
`OSError(ETIMEDOUT, 'deadline at <step>')`, which `do_request` turns into
`REQUEST_RETRY` and logs, so a slow request is a retry, not a reset, and the log
still says where it stuck.

Because the waits feed the watchdog, the deadline **no longer has to sit under
it**. It is policy: how long one attempt may take before it counts as a failure.
Ten seconds is several times a normal round trip (1 to 2 s measured) and bounds
the worst pass. "Would block" arrives either as `None` from `write()` or
`read()`, or as `OSError(EAGAIN)`; both are waited out. When the socket is
writable but the handshake wants to read, poll returns at once, so that wait
sleeps 5 ms rather than spin.

Mechanism and policy split as elsewhere: `httpc` takes the deadline, the cache
lifetime, the size cap and the four phase codes from `do_request`, and imports
only `wdt` and `resets`, both leaves.

### Late requests are counted (C12)

A request that hits the deadline is no longer a reset, so Telegram no longer records it.
`httpc` leaves the step a failed request was in as `failedStep`, and `do_request` counts
deadline failures per step (`net.lateCounts`) and keeps the last `LATE_RECENT_MAX` (5)
with their wall-clock time (`net.lateRecent`). The heartbeat shows them as one line:
`Late requests: 3 (tls 2, read 1); last 12-24 13:05:40 tls, ...`, or `Late requests: 0`.
Other failures are not counted there; the log and the backoff cover them. RAM only, per
boot.

### What it cannot bound: the lookup

`getaddrinfo` blocks inside lwIP with no timeout, and when the DNS server cannot
be reached (a gateway restart, at night) that wait can outlast the watchdog.
`httpc` keeps the looked-up address for `DNS_CACHE_MS` (30 minutes), so the
lookup is rare, and feeds the watchdog just before it. Any failure after the
lookup drops the address, so a stale one costs one failed attempt at most.
**This reduces the exposure; it does not remove it**, and a bite there reads
`stalled=poll_dns`.

### What it speaks

HTTPS on port 443, **HTTP/1.0 with `Connection: close`**, as `urequests` did.
GET, and POST with a JSON body (`Content-Type: application/json`,
`Content-Length` in bytes). A reply must carry a `Content-Length` or end at the
close; a chunked reply, which HTTP/1.0 should never get, is refused, and so is
one over `RESPONSE_MAX_BYTES` (16 KB; a `/log` echo is about 4 KB). mbedTLS's
end-of-stream errors at the close are read as the end of the reply.

Certificates are **not verified**, the same as with `urequests`; `D4` is the item.

### A dropped network must not become a reset

Two guards, because the failure was observed twice on hardware: WiFi vanished
while a request was in flight, `urequests` blocked with no timeout, and the
watchdog reset the board: once during a send, losing the ring, and once during
`getUpdates`.

1. **Pre-flight check.** `do_request` returns `REQUEST_SKIPPED` without opening
   a socket if `is_wifi_connected()` is false. Free, and it covers the common
   case where the network went away before the call.
2. **The deadline**, with the watchdog fed throughout (above). A network that
   disappears mid-request now ends the attempt at the deadline.

The watchdog remains the backstop, now for the lookup and for anything that
blocks inside one call (a single handshake step's arithmetic takes about a
second, well inside it).

### Why this shape

`urequests` **did not raise on 4xx**: it returned a response object carrying the
error status. Before this layer existed, every API failure was invisible: the
firmware printed `Doorbell pressed!` and carried on believing it had delivered
the notification. Status classification is what turns that into an observable
event, and `httpc` keeps the same contract: any status comes back as a status.

The second problem was socket lifetime: an exception while parsing leaked the
socket, the classic MicroPython slow death (works for days, then `ENOMEM`).
`httpc` closes the socket in a `finally` on every path, and `do_request` runs
`gc.collect()` after every request.

The body is decoded after the reply is read in full. Telegram answers JSON for
errors too, so this is also how error details are read.

---

## On-device files

| File | Purpose |
| --- | --- |
| `main.py` | Firmware: boot, the main loop, and the wiring between modules |
| `config.py`, `wdt.py`, `clockmod.py`, `led.py`, `applog.py`, `persist.py`, `resets.py`, `httpc.py`, `net.py`, `timesync.py`, `ringqueue.py`, `telegram.py`, `doorbell.py` | Firmware modules split out of `main.py` (E2), plus `httpc.py` (A13, from 1.0.0-3): fourteen files with `main.py`. All must be on the device; a missing one is an ImportError at boot. |
| `board.py` | Pin assignments for this board. Copied from `boards/` at install time. |
| `secrets.py` | Credentials and chat configuration. User-edited, never written by the firmware. |
| `state.json` | Tier 2 runtime state. Firmware-written, never user-edited. |
| `state.json.tmp` | Transient. Present only mid-write, or as a crash remnant. |

`secrets.py` and `state.json` are deliberately separate. Runtime state must
never be written into a file the user also edits by hand: that invites a merge
conflict on a microcontroller, and makes credential rotation destructive.

---

## Writing conventions

No em-dash or en-dash, **anywhere**: code, comments, docs, commit messages. Use a
comma, colon, semicolon, parentheses, or two sentences. A hyphen in a compound
word is fine.

The point is not the character but the construction. Substituting a spaced hyphen
for a dash keeps the habit and only changes its spelling, so a spaced hyphen in
prose counts as a violation too. `tools/check.py` enforces both.

`ROADMAP.md` item headings use a colon (`### C7: Title`) because
`check_roadmap.py` matches on that separator.

---

## Testing

`tests/test_state.py` exercises the persistence layer against a real
filesystem: 30 assertions covering first boot, write suppression, reboot
persistence, corrupt and non-dict payloads, newer-version files, stale temp
files and partial schemas. It runs under CPython with no board attached.

`tests/test_reset.py` covers reset diagnosis: cold versus warm boot, the counter
surviving a warm reset and restarting after a hardware one, stale-flag handling,
unknown cause codes, and the verdicts: using the exact values the bench unit
reported, including the two cases where `reset_cause()` disagreed with the
hardware. 35 assertions.

`tests/test_boot.py` runs `main.py` under stub hardware modules and asserts the
boot ordering: that the doorbell pin is configured before any network call, and
that a failing startup send no longer prevents it. The baseline firmware fails
this test: it dies with `OSError` and never reaches `machine.Pin(16)`.

Every suite imports the firmware for real, through `stubs.load_firmware()`,
which installs the hardware stubs and reloads every module in
`FIRMWARE_MODULES`, so no test sees another's state. The `__name__` guard at the
foot of `main.py` keeps `boot()` and `run()` from firing on import; a suite calls
`boot()` itself when it needs one, and `test_boot.py` drives real loop passes
through `run_pass()`. The earlier approach, extracting functions by AST and
stripping the trailing loop, is gone.