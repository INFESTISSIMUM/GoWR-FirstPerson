# God of War Ragnarök — first-person camera mod

> **Note:** this is the working log of the whole reverse-engineering effort. It mentions exploration scripts from earlier sessions (`spin.py`, `probe.py`, `hwbp2.py`, ...) that are not included in this repository; the mod itself is `tools/fp.py`.

Goal: render the game from Kratos' head (eye), keeping normal third-person controls.

Status: **working first-person camera, toggleable, cutscene-safe, character-swap-safe.**
The camera is now hooked into the game's own per-frame camera tick, so it holds the head for
the frame that is drawn. Residual: a few milliseconds of timing slack (the joint palette
refreshes at 25 Hz), trimmable in game with numpad +/−. The character's own head geometry
cannot be hidden (see "Hiding the head" below).

## Render-time hook (current design, 2026-12-03)

Everything below about the spin writer is history. The shipping mod patches one instruction
and runs no thread.

| Fact | Value |
|---|---|
| Camera tick | `GoWR.exe+0x5078E0`… (the function that calls the rig update, the damping, then builds and copies the matrix) |
| Final matrix copy | `0x140508403`…`0x14050841A` writes the finished 4x4 to `cam+0xEC0` |
| **Hook site** | `0x14050841E` — `movss xmm0,[rsp+0x60]` (6 bytes) immediately after that copy |
| Return | `0x140508424` — the game's own fov conversion then `[cam+0xC20]` |
| Render camera | `[cam+0x880]` and `[cam+0x888]` exist but are **not** what the renderer reads; poking their matrices changes nothing on screen |
| `cam+0xF50` | per-tick copy of `cam+0xEF0`; writing it changes nothing either |
| Joint palette | refreshes **25.5 Hz** (39–42 ms), 2–4 mm steps while idle |

Lessons from getting this wrong, all verified in game:

- `0x1405078D0` (`movups [rbp+0xEF0], xmm10` publish) and `0x1405076B0` (rig → pivot →
  `FUN_140771680` matrix build) have **no direct callers and never execute in gameplay**.
  Hooking them yields 0 hits. Always verify a hook with a hit counter before believing it.
- A thread that rewrites `cam+0xEF0` from outside loses: the tick rewrites the matrix at
  `0x50841A` every frame. Writes from the *tick* survive; that is the whole design.
- `FUN_140771680` builds only the rotation and stores `(0,0,0,1)` at `[rdi+0x30]`; the
  position comes later, in the tick, so hooking after the builder is still too early.
- The joint data is a 25 Hz pose; the body moves every frame. Following the joint's world
  position lags by up to a tick and the error grows with speed. `cam+0x8E0` (camera target)
  is **not** the body either — it has its own motion, and adding its delta makes the camera
  drift away from the head. Interpolating between the last two joint poses and letting the
  player trim the sample within the tick is the only thing that held up in testing.

### Hiding the head (failed)

Scanned the heap for every palette holding a joint at the head and measured each joint's
update rate: two candidates (Atreus' 151-joint rig and a 1083-joint scene palette), both
20–23 Hz, none at frame rate. Zeroing the basis of the skull cluster (39 and 34 bones) in
each, held at ~250 Hz for 2 s, changed **nothing** on screen. The skinned pose is not in
these palettes; without RenderDoc on this build (blocked, see below) there is no route to
it, and the engine's near plane is baked into a transient projection buffer. Practical
answer: put the eye slightly in front of the face.

## Recon

| Fact | Value |
|---|---|
| Install | Steam (app 2322010) |
| Build | 1.0.668.5700, `GoWR.exe` 46.6 MB, imagebase `0x140000000`, load base `0x7FF65C6C0000` |
| Engine | Sony Santa Monica in-house; DX12; data in `exec\wad` |
| Anti-cheat | none (single player) |
| Saves | `%USERPROFILE%\Saved Games\God of War Ragnarök\72565399\GOWRSAVE0..19` (backed up) |

## Camera model (build 1.0.668.5700)

`CAM = [GoWR.exe+0x4025928]` — active camera object.

| Offset | Meaning |
|---|---|
| `+0x0EC0` | camera-to-world 4×4 (rows: right, up, back, position) |
| `+0x0EF0` | camera position (row 3) — **what the renderer uses** |
| `+0x0EE0` | camera "back" vector (forward = -back) |
| `+0x0BF0` | look-at pivot (Vec4) — identical to `+0x0E40`/`+0x11F0`/`+0x12C0` |
| `+0x0E90`, `+0x1DE0` | pivot + 0.25 m (head-height copy) |
| `+0x0C08` / `+0x0C0C` / `+0x0C10` | rig read-outs: distance (1.96), yaw°, pitch° |
| `+0x0C20` | fov° (73.7), 1.75, 11.0 |
| `+0x0000…` | vtable; `+0x38` → rig object |

Camera update function: `GoWR.exe+0x5076B0` computes the pivot (`0x8E0 + yaw offset`),
stores it to `+0xBF0`, then calls `0x140771680` to build the 4×4 written to `+0x0EC0`.
Another path writes the matrix at `GoWR.exe+0x5056F0` (`movups [rbp+0xEF0], xmm10`).

## What works

`tools/spin.py` injects a thread into `GoWR.exe` that sets the camera position to
`pivot + up + back*along`, writing only when the game has overwritten it (~700 writes/s).
This **does** produce first-person — the renderer reads `+0x0EF0`.

    python spin.py start            # inject (idle)
    python spin.py eye 0.35 0.0     # up (m), along (m)
    python spin.py on / off
    python spin.py stop             # thread exits
    python hotkey.py                # F9 toggle

Tuned: `up = 0.28`, `along = -0.30` (0.30 m in front of the pivot) = eye just in front of the face.
Lead/velocity extrapolation was tried and made it worse; gain left at 0.

## Known limitation

The pivot is the game's **smoothed** camera target, not the character:
- standing: on the character (FP looks correct);
- walking: lags ~1 m behind him (the "camera not locked" symptom);
- aim/scripted cameras (e.g. Atreus' bow tutorial): the pivot is an aim point up to 8 m away.

The unsmoothed character transform is not reachable by pattern scanning: the camera update
runs through vtable dispatch (`call qword ptr [rax+0x38]`, no direct callers), and the
follow point at `+0x8E0` is already smoothed. Next step would be a decompiler session
(Ghidra/IDA) on `0x1405076B0`'s caller chain to find the entity → follow-point smoothing.

Rejected/verified dead ends:
- writing `cam+0xEF0` from outside: lost the race (game rewrites it each frame);
- code-cave hook on the store at `+0x5056F0`: runs, guard passes, but the value is
  overwritten before render — the in-process spin writer is required;
- rig params `+0xC00..+0xC28`: read-only outputs, writing them does nothing;
- `rig+0x3E8` via `cam+0x38`: jitters violently, not the body;
- hardware breakpoints: work (caught the store at `+0x5056F8`), but a bad detach kills the game.
  **Confirmed fatal 2026-12-02**: `hwbp2.py abs:<anchor> w 6` reported "armed 98/98
  threads / detached cleanly", got zero hits, and GoWR.exe died anyway (crash dump
  `GoWR.exe.<pid>.dmp` in the game folder). Do not use breakpoints on this build;
  everything below is static (Ghidra) or read-only memory walking;.
- **near-clip plane: not addressable.** No projection matrix anywhere in the camera object or
  in ±32 MB of heap around it (`projscan.py`), no near-clip candidate in the camera struct
  (`ncprobe.py test` held 5.0 at `+0xA60 +0xD70 +0x1DD0 +0x99C +0x1A2C` — diff ≈ snow noise,
  nothing clipped), and the render path only carries fov: `cam+0xC20` → render cam
  `[cam+0x888]+0x1A0` → params `[[cam+0x888]+0x180]+0xEC` (setter `GoWR.exe+0x692330`).
  Near/far are constants inside the per-frame projection build, consumed into a transient
  buffer — nothing persistent to write, so no near clip without a Ghidra session + hook.

## Camera chain (Ghidra, build 1.0.668.5700)

Ghidra 12.2 + JDK 25, run headless on a project holding GoWR.exe.
Full auto-analysis of the 30 MB `.text` is too slow (>20 min, 7 GB heap, OOM risk); use
`-noanalysis` + the PE `.pdata` table (133,845 entries) for exact function bounds and
decompile on demand — `scripts/Target.java`, ~20 s per round trip. Ghidra's image base is
0x140000000, the same numbering as the RVAs in this log.

Camera update `GoWR.exe+0x5076B0`:

    desired = cam+0x8E0 + cam+0xE60 * dt            // dt = 0.0167419
    pivot   = FUN_140509050(desired, pivot_prev=cam+0xBF0, yaw_matrix)
    cam+0xBF0 = pivot;  FUN_140771680(cam+0xEC0, pivot)   // build view matrix

- `FUN_140509050` **is** the lag: per-axis asymmetric exponential damping in camera space
  (slow when the target closes in, fast when it runs away). Rates live at
  `cam+0xE70..0xE84` and are recomputed every frame by `FUN_1405746E0` from a config
  struct, so writing them from outside loses the race (measured: the game's value lands
  between our writes). No snap without a hook.
- `cam+0x8E0` is the unsmoothed desired point and a materially better anchor:
  `python spin.py anchor 0x8E0` (now the default). While walking, pivot and desired
  separate by up to 1.3 m; idle, they agree exactly.
- `cam+0x8E0` itself is written by `FUN_140e8a780` from `param_2+0x7BE0`, where `param_2`
  is the player object (found live by scanning for the camera pointer it holds at
  `+0x6650`; anchor vec4 sits at `obj+0x7BD8`). It is the game's own camera target
  (chest-ish), so the camera tracks the body, not the head — the remaining error under
  head-lock. True head-lock needs the character skeleton.
- Engine strings hint at the systems worth attacking next: `CameraTargets`,
  `CameraSmoothing`, `SCR_ForceAttachment`, `attachment_name`, `kHead`.

## The character rig (head lock)

Joint transforms are 48-byte records: three basis rows of four floats, translation in the
4th slot of each row (`m[3], m[7], m[11]`). A rig is a long run of those whose three rows
are unit and mutually perpendicular. The player's is ~320-345 records, allocated ~1.3 GB
away from the player object and **not reachable by pointer from it** (2 levels walked).

- Found by structure scan (`tools/rig.py find_palette`), constrained to 200..450 joints —
smaller runs are fragments, ~895-joint runs are scene-wide render palettes that are *not*
the player.
- Head = topmost joint, at palette-relative index ~322; absolute address in one session
  was `0x1EDE6300CB0`. Identification is by proximity to the camera anchor (`cam+0x8E0`),
  so it is a heuristic: if another character sits closer, the wrong rig is chosen.
- Tracking is per-joint-address, cached in the state file (`head_addr`, `palette`,
  `head_idx`, `palette_n`) so later runs skip the ~60 s memory scan.
- `HeadTracker` publishes `head - anchor` at 90 Hz into `ST_HEADD` in the writer state; the
  shellcode adds it to the anchor before the eye offsets.
- Numpad 5 toggles head/body lock.
- **The 60 fps cap was most of the perceived stutter.** With the game unlocked to the
  display's refresh rate the view is smooth (user-confirmed 2026-12-02). At 60 fps there
  are only 3 rendered frames per animation tick, so any camera smoothing shows as judder.
  Ask about refresh rate before chasing smoothing again.

Open issue: the anchor is not a fixed body point (it drifts forward/sideways in combat), so
"nearest palette" and "head in the anchor cylinder" both misfire under combat. Identifying
the head without a body-relative reference needs either the joint hierarchy or a
verified pointer chain from the creature, not yet found.

## RenderDoc attempt (blocked)

Goal was to find the buffer the renderer skins the character from, since zeroing every
joint palette we can reach changes nothing on screen.

- RenderDoc 1.47 (portable build).
- **Injection works**: GoWR relaunches itself via `steam.exe`, which loses the hook.
  Writing `steam_appid.txt` (2322010) into the game folder stops the hand-off and the game
  launches where RenderDoc put it — `renderdoc.dll` then appears in the module list.
- `qrenderdoc` will not start on this machine at all (no window, no log, `--python` never
  runs even a trivial script), so its scripting API is unavailable.
- The capture hotkey is inert in a headless-launched instance: F12 / Print Screen / F11
  sent to the focused window all do nothing. Probably exclusive fullscreen; windowed mode
  was the next thing to try.
- Target control listens on **port 38920**. The wire format was recovered from the v1.47
  source (`renderdoc/core/target_control.cpp`, `serialise/serialiser.{h,cpp}`): frames are
  `[uint32 chunkId][uint32 length][payload]`, handshake is chunk 2 with
  `[uint32 version=9][rdcstr client][bool force]`, trigger is chunk 6 with `[uint32
  frames]`, and `rdcstr` is `uint32 length` + bytes (no terminator). The target accepts the
  TCP connection then closes it without replying for every encoding tried, including the
  streaming-mode variant where the length field is written as zero — so the framing is
  still not right. Not worth more time until the GUI path is available.

## Packaging and stale threads

The exe is PyInstaller `build/GoWR-FirstPerson.spec` (onefile, keystone bundled),
zipped with the README into `GoWR-FirstPerson.zip`.

- Every run leaks its 4 KB cave (never freed), so the fixed allocation hints eventually
  run out and `VirtualAllocEx` fails. `start()` now falls back to a NULL hint, letting
  Windows place the cave anywhere.
- `spin.stop_all()` walks the target's threads, reads each start address
  (`NtQueryInformationThread`), and sets `STOP` in any cave-owned thread outside the
  module. `gowr_fp.py` calls it on startup, so a second console can never fight the
  first — this was the cause of "the keybinds stopped working".

## Injector gotchas (learned the hard way, twice with real crashes)

- **keystone mis-encodes `mov r64, [rip+disp]`**: it emits the absolute address truncated
  to 32 bits instead of the displacement, so the instruction reads from garbage
  (`0x7FF646D8072F` in the crash dump) and the game dies with `0xC0000005` at that
  instruction. Use `lea r, [rip…]` then load through the register. `spin.verify_blob()`
  disassembles the blob before injection and refuses any rip-relative operand that does
  not land inside the cave or the module.
- Read the head joint **inside** the injected loop. Publishing `head - anchor` from a 90 Hz
  Python thread while the writer runs at ~700 Hz steps the view visibly ("very jittery");
  with the read in the loop the camera-to-head distance is constant to 0.1 mm.
- Rig selection: accept only 200..450-joint runs within 1.0 m of the anchor and an
  identified head within 1.2 m of it. Falling back to a bigger run picks the 895-joint
  scene palette and the camera follows the wrong thing.

## Tools

| Tool | Purpose |
|---|---|
| `tools/winmem.py` | process memory RW, window, screenshots, input |
| `tools/probe.py` | camera/player probe, struct dumps |
| `tools/scan*.py`, `cameras.py`, `ptrs.py` | discovery scans |
| `tools/fp.py` | **the mod** — writer, rig finder, predictor, keys; verified in game 2026-12-02 |
| `tools/cleanup.py` | list/stop injected writer threads left by earlier runs |
| `tools/hwbp2.py` | hardware-breakpoint probe (safe detach) |
| `tools/sitetest.py` | patch a candidate store with a "sky" value to test liveness |

## Near clip found (2026-12-03, static analysis of GoWR.exe on disk)

The earlier "near clip not addressable" was wrong: it only searched the camera object.
- Script binding `GetNearClip` (`0x140C3E410`) reads `[view(0)]+0x2C8`; `GetFarClip` +0x2CC.
  `view(i)` = `[GoWR.exe+0x4032280 + i*8]` (`0x140540D70`).
- `FUN_14053be80` (per-frame view setup) copies the lens' near/far pair into the view:
  `0x14053C4D7 movsd xmm0,[rsi+0x20]` / `0x14053C4DC movsd [rdi+0x2C8],xmm0`
  (rdi = view, rsi = lens+0x3C). `FUN_140540db0` then builds the projection from
  `+0x2C8/+0x2CC` (+0x2D0..+0x2DC = frustum extents).
- Hook #2 replaces the 5-byte load at `0x14053C4D7`, and for view 0 only does
  `maxss xmm0,[near]` while first person is on. **r11 is live there** (epilogue
  `mov rsp,r11`) — the cave uses rax only. Hit counter `S_NEARHITS`; the game's own value
  is mirrored to `S_NEARGAME` and printed at startup.
- Not yet verified in game (written without the game running).

## Jitter hypothesis (to test with `fp.py diag`)

The palette's measured rate scales with frame rate (20 Hz at 60 fps, 25 Hz at ~75 fps) —
i.e. it changes every 3rd frame. That points to a 3-deep per-frame ring of pose buffers,
not a fixed 25 Hz animation tick. The old scanner skipped write-combined memory
(`prot & 0x400`) and regions > 96 MB, so the other two buffers would never have been seen.
`diag` logs the head joint and anchor per frame from inside the camera hook (rdtsc
timestamps, ring at cave+0xA00) and scans the whole process, WC memory included, for
joint records on the head with their update rates.

### Correction (same day, verified in game)

The `0x14053C4D7` hook was the wrong place: it fires ~100x/s but only for two side views
(near +5.0), never view 0. View near/far are stored **negated** (-0.1 / -25000).
A one-second store probe over every `[reg+0x2C8]` writer found the real one:
`0x14073231C movss [rbx+0x2C8],xmm0` in `FUN_1407322d0`, once per frame. It reads
`[obj+0x900]` and, when that is negative (gameplay), the **global default near at
`GoWR.exe+0x253BDBC` (0.1; far default 4000 at +4)**. Writing that global moves view 0's
near within a frame and the game never rewrites it. The mod now just sets it — no hook.
Crash on the way: a probe at `0x140540DB0` clobbered rax (the stolen `mov rax,rsp` is
needed by the next instruction). Byte-pattern site lists were off by one on 8/19 sites
(F2/F3 prefixes) — always re-derive boundaries by disassembling from the function start.

## Jitter: cause found and root lock (2026-12-03, measured in game)

- `diag` frame log (cave, rdtsc): the head joint changes on **exactly every 3rd frame**
  (134/134 gaps) at ~50 fps. Not a fixed 25 Hz tick - the palette is refreshed every
  3rd frame. Other "faster" copies near the head were transient scratch (positions jump
  metres between frames).
- `rootscan.py` (whole-process scan, page-batched sampler, cache `dumps/rootcands.json`):
  ~216 rigid 4x4 transforms on the body update **every frame**; 80 of them are upright.
  The most-copied upright one sits 1.47 m under Atreus' head joint = the root. All copies
  live in ordinary private heap regions <= 64 MB (one 10.5 MB region held most).
- Camera hook now (when `S_ROOT` != 0): base = root.row3(now) + (head - root) captured on
  the frame the palette head changes (`S_HPREV`/`S_ROFF`), + eye offsets. Registers free
  at the hook: rax rcx rdx xmm1-5 (the fov call after the return reads only xmm0).
- `RootLock` thread: scans <=64 MB regions (~6.6 GB) for upright 4x4 under the head,
  verifies per-frame updates + travel-with-head while the player moves, picks the
  position most copies agree on, drops back to head interpolation if it drifts.

## Root lock tuned (2026-12-03) - owner: "THIS IS PERFECT"

- Snapping after the first root lock = the head-root offset stepping every 3rd frame.
  Fixed in the cave by blending the offset over the measured update period
  (`S_OFFA`/`S_K`/`S_N`, continuity from the current value, `S_FRESH` on (re)lock).
- Lag while sprinting: `posedelay.py` showed the chosen root copy trails the pose by
  ~3 frames (another copy group by ~2), and a replay of the cave on the recording put the
  camera within 0.4 cm median / 5 cm p95 of the pose track - i.e. the *pose data* trails
  the drawn body. Fix: lead along the root's per-frame velocity, `S_RPREV`/`S_LEADV`,
  default **2.0 frames**, +/- adjust (0.5) while root lock is on, saved per character as
  `rlead`. Owner needed no adjustment.
- Closing the console with X now runs cleanup (SetConsoleCtrlHandler); `rig.closing`
  stops the tracker re-applying our near plane after it is restored.
- Root search height window widened to 0.95..2.45 m below the head for Kratos.

## Release 2026-12-03

Owner-tuned defaults baked into `DEFAULT_CHARS` (Kratos h2.0: up -0.12, along -0.13,
near 0.16, fov 105; Atreus h1.6: up -0.11, along -0.14, near 0.09, fov 105; rlead 2.0).
Numpad 5 now resets to these. `remove` also restores the near plane. Shareable zip:
`GoWR-FirstPerson-2026-12-03.zip` (exe + README only, no personal state).
- Kratos default up -0.08, forward 0.16 (owner, final). Root search: only plain private RW regions
  (prot 0x04, MEM_PRIVATE; the 4 GB of write-combined 0x404 memory never holds it),
  ordered by address distance to the joint palette, last root region first, verified in
  batches. Live: first candidates incl. the locked copy in 1.1 s (was ~40-60 s).
- Cutscene fov fix: the fov override sat on the shared `orig` path, so it stayed on in
  cutscenes and with first person toggled off. Now applied only on the live path; the cave
  also tests the game's gameplay flag (`[cam+0x93C] & 0x100`) itself, so position and fov
  hand back on the first cutscene frame instead of after the tracker's ~50 ms poll.
- Scripted moment vs cutscene: the camera object is identical (only cam+0x93C bit 0x100
  drops in both; `camrec.py`). `.data` snapshots (`datasnap.py`, 0.04 s each) found the
  game mode dword **GoWR.exe+0x24C2900**: 1 in play and through a scripted gate, 6 in a
  cutscene. Code at 0x140377A6D / 0x140378170 saves it to +0x377FF84 and sets 6 when the
  byte flag +0x377FFB7 turns on, restores it when off (6 lingers briefly after the
  cutscene's fade - harmless, the gameplay bit is set again by then). Rule (cave +
  `in_gameplay`): first person if bit set, or bit clear and mode == 1.
- Slow character switch (Kratos <-> Atreus, cutscene or save load): (1) the old rig's head
  sat > 4 m from the new anchor, which the tracker treats as a scripted camera and waited
  **15 s** before refitting - now 2 s; (2) `find_rig` scanned ~3.5 GB (9.8 s standalone).
  Both characters' palettes live in the same 33.6 MB heap region all session, so it now
  takes a `hint` (current/last palette), searches nearest-first and stops at the first
  region with hits; full search only if none has a head. Live: 0.22 s.
- Forced crouch-walk after a cutscene: "rig not found" until standing. `geometric_head`
  wants the topmost joint 0.10-1.10 m above the anchor in a 30 cm column; crouched, the
  head is at/below the anchor. Fallback (only if strict finds nothing): 55 cm column,
  -0.70..+1.10 m, and only if >= 20 joints stand around the point (a body, not a prop).
  Failed searches now print why (nearest joint, joints near the axis, highest of them).
- Wrong bone (chest) after the crouch fix: a **151-joint copy of Atreus without head bones**
  (0x...DCF60, right after the 1083-joint scene palette) stands where he is; its top joint
  is +0.09 m (just under strict's 0.10) so strict failed on it first and the crouch rule
  took its neck. Now: `search()` tries strict over all nearby palettes, then the crouch
  rule, and among passing palettes picks the **highest head**; a crouch-rule pick is
  `provisional` and `recheck()` looks for a strict head every second in the background
  (swaps without dropping the camera). Removed the cached-palette shortcut (re-picked on
  the cached palette alone). Live after the fix: 1083/274 (Atreus' known head).
- Still wrong after that: stuck on 1083/**831**, 1.2 m from the body, while strict now
  gave 274. The pick was made while the anchor (camera target) was off the body in the
  scripted crouch, passed strict, so it was not provisional and never re-checked; root
  lock dropped (head-root mismatch). Now `recheck()` runs every second while locked:
  provisional -> first proper head; otherwise switch only in plain gameplay (bit 0x100)
  when the proper head is > 30 cm from the tracked joint on 2 consecutive checks. Picks
  made outside plain gameplay are provisional. Dry run on the stuck state: 831 -> 274.
- Owner decision: drop the crouch/scripted head handling (fallback rule, highest-head
  selection, every-second recheck) - it picked wrong bones. Head finding is back to the
  strict rule + cached palette as before; kept: hinted region-first find_rig, 2 s refit
  wait, game-mode cutscene rule. Known: a forced crouch-walk right after a cutscene may
  show "rig not found" until the character stands up.
- Head by remembered index (`KNOWN_HEADS` {1083: 274 Atreus, 895: 278 Kratos}, plus learned
  ones in state "heads"): each character's own palette keeps the head at a fixed index,
  the palette's topmost joint. `find_known()` runs first in `find()`: accepts the index if
  the joint is among the palette's 5 highest and within 1.5 m (horizontal) of the anchor.
  Learned when a geometric pick in plain gameplay is the palette's top joint. Live Kratos:
  895/278 in 0.29 s. (Tried a "face cluster" rule: the densest cluster is hundreds of
  unused bones parked at the palette's base - dropped.)
- Cold start (no hint): `find_rig(stop_sizes=known)` stops at the first region with a
  known-size skeleton near the body: 13.9 s -> 5.3 s; with a hint 0.3 s.
- INCIDENT: a dry run stubbed json.dump but `open(STATE, "w")` had already truncated
  state.json - owner settings wiped, restored from values read earlier the same day.
  All writes now go through `_save_state` (temp file + os.replace); reads via `_state()`.
- New launch picked 320-joint body copy / bone 41: the anchor was ~1.07 m+ off Kratos'
  head (combat drift), so 895/278 failed the 1.5 m check. Now 2.5 m, nearest valid known
  head wins. Cold start sorts the 32 MiB heap regions first (all palettes seen live in
  one; 10 such regions of 3377): cold pick 5.3 s -> 0.31 s, hinted 0.23 s.

## Look lock in interactions (investigated, parked by owner 2026-12-03)

Opening a chest: gameplay bit stays on and mode stays 1 - no flag marks it. `lookrec.py`
(camera object + low-level mouse hook) shows the game damps mouse look (5-10 deg per 0.5 s
for heavy mouse movement) then effectively locks it (2-3 deg), and pans the camera itself
in between (24-29 deg with no mouse). Free look normally ~1.4 deg per mouse unit.
Plan if resumed: read signed mouse deltas in the mod, calibrate gain/sign in free play,
accumulate (expected - actual) rotation only while the mouse moves, ease it back to zero
when the game responds normally, apply as a yaw/pitch rotation of the basis rows in the
cave. Needs a calibration recording with signed deltas (current recorder stores |dx|,|dy|).
