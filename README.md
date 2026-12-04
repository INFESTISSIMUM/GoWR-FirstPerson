# God of War Ragnarök — First-Person Camera

Puts the camera in the head of whoever you control (Kratos or Atreus) so you play in first
person, while the game itself stays third-person. The character's own head is cut away so it
never blocks the view. Toggle it with one key; it steps aside on its own for cutscenes and
scripted cameras.

## Requirements

- God of War Ragnarök on PC (Steam), **build 1.0.668.5700**.
- Windows 10/11, 64-bit.
- The tool checks the game's code before touching anything and refuses to run on another build.

## Run

Download `GoWR-FirstPerson.zip` from the **Releases** page and unzip it anywhere.

1. Launch the game and **load a save** (you must be in gameplay, not the menu).
2. Run `GoWR-FirstPerson.exe` and leave its console window open while you play.
   It prints `first person ON` within a few seconds.
3. **Walk a few steps.** Within a few seconds it prints `ROOT LOCK on` — from then on
   the camera is locked to the body every frame (before that it works, but trails slightly
   when you sprint).
4. Close the console window (or press Ctrl+C in it) to put the game back exactly as it was.

Nothing is installed and no game file is modified; the changes live only in the running
game's memory. Restarting the game also clears them.

## Controls (numpad, NumLock on)

| Key | Action |
|---|---|
| 8 / 2 | eye up / down (1 cm) |
| 4 / 6 | eye left / right (1 cm) |
| 9 / 3 | eye forward / back (1 cm) |
| / | near clip +1 cm (Ctrl + / = −1 cm). Raise it until the head, hair and eyes disappear |
| 7 / 1 | field of view ±5° |
| + / − | lead: how far the camera runs ahead along the body's motion (0.5 frame steps, default 2) |
| 5 | reset this character to its defaults |
| * | first person on / off |
| 0 / . | step the tracked bone (debugging only) |

Every change is saved immediately, **per character** (told apart by body height), and
reloaded whenever that character is picked up again — including after a cutscene hand-over.

Defaults, tuned in game:

| | eye up | eye forward | near clip | fov |
|---|---|---|---|---|
| Kratos | −0.08 m | 0.16 m | 0.16 m | 105° |
| Atreus | −0.11 m | 0.14 m | 0.09 m | 105° |

Settings file: `%LOCALAPPDATA%\GoWR-FirstPerson\state.json` (delete it to start fresh).

## How it works (short)

- **Camera:** one instruction in the game's camera update is redirected into a small block of
  code that runs on the game's own thread, right after the game builds the view and before it
  is drawn, and moves the eye to the head.
- **Smooth lock:** the character's pose data is refreshed only every 3rd frame, but the body
  is moved every frame by a root transform. The camera rides that per-frame root, adds the
  head's offset from the latest pose (blended across the frames in between), and leads a
  little along the body's motion because the pose data trails what is drawn.
- **Head hidden:** the game's default near clip plane (normally 0.10 m) is raised while first
  person is on, so everything closer than that to the eye — the inside of the head — is not
  drawn. It goes back to the game's value in cutscenes, when toggled off, and on exit.
- **Cutscenes:** the camera hands back to the game — position and field of view — on the
  first frame of a cinematic, and first person resumes when it ends. Short scripted gameplay
  moments (squeezing through a gap, ducking under a gate) stay in first person: the game
  keeps its gameplay mode for those and only switches mode for real cutscenes.

## Known limitations

- **Shaking the camera hard** can briefly show a sliver of the head.
- **A very high near clip** also cuts away the axe or hands when they come right up to the
  eye. Use the lowest value that hides the head.
- **Root lock needs a few steps of movement** after starting or after a cutscene; until then
  the camera uses the older head tracking. After a character switch the new character is
  picked up within a couple of seconds.
- **Aim cameras** may still suspend first person.
- Tied to game build 1.0.668.5700; a game update will need a new version of the tool.
- Single-player only.

## Troubleshooting

- **Nothing happens.** NumLock is off, or the game is in a menu. Load a save.
- **`camera not found`.** Still on the menu or a loading screen.
- **`unexpected code at hook site`.** The game was updated; this version does not support it.
- **No `ROOT LOCK on`.** Walk or run for a few seconds in open ground.
- **Leftovers after a crash of the tool.** Run `GoWR-FirstPerson.exe remove`, or restart the
  game.

## Building from source

Requires Python 3.12 on Windows.

```
pip install -r requirements.txt
python tools\fp.py                  # run the mod straight from source
python -m PyInstaller build\GoWR-FirstPerson.spec --noconfirm --distpath dist --workpath build\tmp
```

`tools/fp.py` is the whole mod. The other scripts in `tools/` are read-only diagnostics used
while developing it (they record camera state, frame timing and memory layout into `dumps/`).
`MODLOG.md` is the full reverse-engineering log: addresses, how each one was found, and the
dead ends.

## What this repository contains

Only original code and notes. No game files, game code, assets or memory dumps are included.
The mod refers to locations inside `GoWR.exe` by address, and carries the few original
instruction bytes at its two patch sites so it can verify the game build and restore them.

## Credits and licence

Made by the repository owner with AI assistance (DeepSeek and Claude) for the code and the
reverse engineering.

Licensed under the GNU General Public License v2.0 — see `LICENSE`. The packaged exe bundles
Python, NumPy, Capstone (BSD) and Keystone (GPL-2.0).

Not affiliated with or endorsed by Sony Interactive Entertainment or Santa Monica Studio.
God of War is a trademark of Sony Interactive Entertainment.

