# WhiteBoard

WhiteBoard is a resizable SDL2/OpenGL pixel-brush drawing application. Documents
use the `.wb` extension and are SQLite databases containing board metadata, brush
strokes, and their board-coordinate points.

## Run

Python 3.10+, SDL2, and an OpenGL 3.3-compatible GPU/driver are required.
Install the Python dependencies and start the app:

```powershell
python -m pip install -r requirements.txt
python main.py
python main.py "C:\path\to\drawing.wb"
```

The app loads defaults from `config.json` (or another file passed with
`--config`). A missing document is created using the configured board dimensions;
existing documents retain their stored dimensions and content.

## Controls

- Left mouse button: draw on the board
- Hold right mouse button and drag: erase the topmost stroke touched; the eraser
  stays locked to it until it is removed or split
- Middle mouse button + drag: pan
- Mouse wheel: zoom at the cursor
- Click the lower-right navigator: move the view to that board region
- `Z`: delete the most recently added stroke
- `R`: rewind the latest reversible application event
- `C`: open/close Cursor Studio
- `1`, `2`, `3`: select the first three configured pen presets
- `-` / `+`: decrease or increase brush size
- `B`: toggle round/square brush
- `Ctrl+S`: save; `Esc`: close

## Architecture

- `main.py`: process entry point only
- `whiteboard/domain`: SDL-independent board, brush, and stroke rules
- `whiteboard/persistence`: SQLite `.wb` document repository
- `whiteboard/ui`: OpenGL rendering plus SDL2 window/input integration
- `whiteboard/app.py`: event-loop orchestration and adapter wiring
- `whiteboard/config.py` plus `config.json`: validated application defaults

The application flow is `SDL input -> app orchestration -> domain model ->
SQLite repository`; the OpenGL renderer reads the model and maps board coordinates
to the current viewport. The domain never imports SDL2, OpenGL, or SQLite. Each
stroke contains its ordered path pieces and brush settings, and the renderer joins
those pieces into one continuous mesh. Later pen changes do not alter existing marks.
The repository stores board dimensions/background, ordered strokes, and ordered
points, plus application state and the persistent event history, in one transaction
per save. The navigator is an overview of the entire
bounded board and indicates the current viewport; zoom and pan affect only the
view, never stored drawing coordinates. OpenGL 3.3 shaders and vertex buffers batch
saved stroke geometry for GPU rendering; board geometry is re-uploaded only after
a committed stroke changes the board. Cursor Studio edits isolated cursor art and
stores it in the document's application state, never on the drawing board.

Window startup mode, dimensions, board bounds, brush presets and limits, zoom
limits, navigator size, toolbar height, and UI palette are loaded from
`config.json`. The stroke deleter radius is configured in board pixels under
`stroke_deleter.radius`. An erase that cuts through a stroke creates separate
strokes on either side and releases the current target. Invalid or incomplete
settings are reported at startup rather than silently replaced.

## Custom cursors

Press `C` to open Cursor Studio. The studio edits a separate transparent
32x32-pixel cursor image, so its marks never touch the main board. The hotspot is
the exact center pixel `(16, 16)`, treated as coordinate `(0, 0)`; artwork is
positioned around that fixed point, and the hotspot stays under the mouse pointer.
The image is enlarged for drawing. Left-drag draws with the current brush, right-
drag erases, `Z` removes the last mark, and `C` or `Esc` returns to the board.
Press `1` through `7` in the studio to select which cursor state to edit. `Ctrl+S`
saves the cursor artwork in the `.wb` document, and `R` rewinds its latest edit.
The cursor drawing brush starts at one pixel; `-` and `+` change its size.
`8`, `9`, and `0` select the first three configured pen colors while in the studio.
Custom images are used while the pointer is inside WhiteBoard; the OS cursor is
restored when the app exits. A system cursor remains as fallback until artwork is
drawn for a state.

The seven included cursor states are:

1. **Pen ready** — pointer is over the drawable board with no button held.
2. **Drawing** — left mouse button is drawing a stroke.
3. **Erasing** — right mouse button is erasing a stroke.
4. **Panning** — middle mouse button is moving the board view.
5. **Navigator** — pointer is over the board overview.
6. **Interface** — pointer is over the toolbar or another interface control.
7. **Outside board** — pointer is not over the drawable board.

## Rewind history

Each `.wb` document persists a parent/child event tree in SQLite. Its levels are:

0. `application_opened`: the initial board and application-state snapshot
1. `application_session_opened`: the snapshot at the start of an app session
2. An interaction group, such as a drawing gesture, erase gesture, pan, zoom,
   brush change, stroke deletion, navigator recenter, or window resize
3. Reversible changes within a group, including stroke points, board mutations,
   and brush/view/window state changes

Press `R` to undo the deepest eligible reversible event. `Document.rewind` also
accepts an explicit `decomposition_level`: level 3 rewinds one change, level 2
reverts the latest complete interaction group, and levels 1 and 0 restore the
corresponding session or application snapshot. Rewinding removes that event and
its later descendants, so the saved document reflects the earlier state. Board
edits, in-progress strokes, brush settings, custom cursor artwork, pan/zoom, and
window dimensions/mode are included. Rendering, hover, idle polling, and focus changes that do not alter
persisted state are not journaled. Physical input state (pointer position, held
buttons, and an active pan/eraser gesture) resets on restart; the durable view and
any board edits made by those gestures remain saved.

## Performance criteria and benchmark

Run the scripted end-to-end workload with `python -m whiteboard.performance.benchmark`.
It creates a temporary `.wb` document, synthesizes the configured number of
mouse-like point samples, saves/reopens the document, builds brush geometry,
exercises zoom/pan, then renders on a hidden OpenGL window. It reports wall time
per phase, cached-frame p50/p95/p99, GPU timer-query frame times, GPU/driver
identity, and pass/fail against the configured budgets. Add
`--output performance-results.json` to save the JSON report.

The default workload is 20 strokes x 256 points on the configured board, rendered
for 120 cached frames. Acceptance budgets include configuration load <=100 ms,
document create <=250 ms, OpenGL context <=1 s, renderer setup <=500 ms, input
assembly <=100 ms, geometry build <=250 ms, GPU upload <=100 ms, 100 pan/zoom
operations <=5 ms, SQLite save/reopen <=500 ms, p95 frame wall time <=16.7 ms
(60 FPS), p95 GPU time <=12 ms, one disk erase <=10 ms p95, and a swept eraser
gesture <=25 ms p95. Eraser timings use 50 trials against 20 strokes of 256
points each and report p50/p95/p99/maximum. Change workload sizes and budgets under
`performance` in `config.json`. Compare reports only on the same machine, driver,
resolution, and power mode; GPU timer queries measure GPU command execution,
while frame wall time includes Python submission and driver synchronization.
The benchmark primes the timer-query path before collecting cached-frame
statistics; its warm-up cost is reported separately and is not included in the
frame percentiles.

The measured compute stages are: configuration/document startup (CPU + disk),
input-equivalent board point assembly and stroke tessellation (CPU), initial GPU
buffer upload (CPU-to-GPU transfer), cached drawing of the canvas and navigator
(GPU timer queries, alongside CPU-inclusive frame wall time), zoom/pan math (CPU),
stroke selection/clipping and swept-disk erasure (CPU), and document save/reopen
(CPU + disk). GPU utilization percentage is not inferred from frame time; it is
driver-dependent and requires platform-specific telemetry.
Stroke geometry is generated in one pass per point/segment using GPU-ready
triangles; round endpoints and sharp joins use caps, rather than repeatedly
stamping along every segment's length.
