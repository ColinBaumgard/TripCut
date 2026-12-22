# tripcut: development notes (handover)

Read this first when starting a new session. It captures the goal, what the user has, what was decided, what is built, and what comes next.

## Goal

The user filmed one long trip and wants to turn the footage into a film. They do not want automatic editing first. They want a tool that:

1. Connects every video from all cameras into one timeline **sorted by recording date**.
2. Lets them **select the pieces they find interesting** (mark in/out points).
3. Later: arrange the selections and export a film.

Automatic "best moments" scoring and beat-synced cutting were discussed and explicitly deferred. Selection is the user's job; the tool's job is to make browsing and selecting fast.

## The footage

- **Trip:** April 2025 to October 2025 (about 7 months, one trip).
- **Volume:** about 200 GB, probably on an external drive. Mostly Fuji at about 1 GB/min, so roughly 3 hours or more of footage in total.
- **Cameras:**
  - Fujifilm X-H1. 4K 24p, H.264, about 139 Mbps, 24-bit PCM audio. File names `DSCFxxxx.MOV`.
  - iPhone 12 Pro (the user first said iPhone 11, then corrected it). 1080p 30p H.264. File names `IMG_xxxx.MOV`. Carries GPS.
  - GoPro (model unknown; firmware HD5.02.02.70.00). 4K 23.976p H.264. File names `GOPRxxxx.MP4`, with `GPxxxxxx` chapters for long takes. **No GPS** in the full original (telemetry has only ACCL/GYRO), so no map for GoPro clips.
- **Colour encodings** (found 2026-12-20 by probing the whole library): Fuji BT.601 full range; GoPro BT.709 full range; iPhone three kinds: HEVC Display P3 (500 clips), H.264 BT.709 (237), **HEVC 10-bit HLG, i.e. HDR (131 clips, 78 of the 111 iPhone selections)**. ffmpeg and the browser both convert matrix and range by themselves; P3 and HLG need `normal_colour`.
- **Sample files** the user uploaded (short, trimmed): `DSCF0259.MOV`, `IMG_2490.MOV`, `GOPR5674_1.mp4`, and one full-length original, `GOPR5695.MP4`. They may no longer be present in a new session.
- The user said they **already tried making proxies** (format and settings not yet known; ask).

## Date findings (important)

- **iPhone:** the container `creation_time` (2025-10-05) is the export date, not the capture date. The correct one is `com.apple.quicktime.creationdate` (2025-08-12). tripcut prefers the Apple tag.
- **Fuji:** `creation_time` 2025-05-07 fits the trip.
- **GoPro:** the trimmed sample `GOPR5674_1.mp4` says 2026-03-09 (after the trip), but the full original `GOPR5695.MP4` says 2025-07-29. So trimmed or re-exported copies carry wrong dates. Originals are fine.
- Cameras write local clock time, not true UTC, so cross-camera ordering can be off by hours. A per-camera offset fixes it.
- Within one camera, file numbers are a reliable order even if the clock is wrong. A clock reset mid-trip shows as dates jumping backwards while file numbers keep rising.

## Environment (the user's machine)

- Windows 11, i7-1370P with Intel Iris Xe (Quick Sync works), NVIDIA RTX A500 (NVENC does **not** work: the driver is too old for this ffmpeg build).
- Python 3.12 and ffmpeg 9.1 were installed with winget (2026-12-16). A shell opened before that needs its PATH refreshed.
- Footage drive `E:`. Real trip originals: `E:\media\fuji\videos`, `E:\media\gopro\mp4`, `E:\media\iphone_07\video` (~1,471 files). **Test footage: `E:\media\tripcut`** (110 clips, ~46 min, until 2026-12-16; the user has since copied more in: ~1,480 files). Test project: `E:\tripcut_test` — **the user works in it** (marks, seen, junk); Claude must not open it. Claude tests on a copy, `E:\tripcut_devtest` (refresh with `robocopy E:\tripcut_test E:\tripcut_devtest /E /XD tmp /XF tripcut.lock`), on port 8766. Headless Edge is driven through the DevTools protocol from PowerShell for UI tests. Never scan all of `E:\media`: it holds ~8,600 videos including converted copies with wrong dates.
- This folder is on OneDrive, so project folders (which hold GBs of proxies) must live elsewhere, e.g. on `E:`.

## What exists (milestones 1 to 9)

**New interface (from 2026-12-21, plan agreed with the user).** Steps: 1. one player (done), 2. top bar and menu (done), 3. one **Film** screen instead of Selections + Timeline (done), 4. words, keys, right-click menu, help for the current screen. Where older notes below speak of "trimming" and "film preview", they are one player now. "Browse clips", "Selections list" / "Timeline tab" and "GPS track tab" below are now **Clips**, **Film** and **Map**. The version from before is `older versions/tripcut_2026-12-21_before_new_gui.py` (same project files).
- **Player modes** (`PL.mode`): `browse` = a clip from Clips; `film` = a piece of the film with everything over it, stopped (`openEdit`) or playing (`playFilmFrom`); `edit` = a selection by itself: a clip on top, one hidden by the rating filter, or one without a proxy yet (`inFilm` decides).
- `PL.go` = goes on at the end of the piece, else stops there (`PL.ended`; Space starts it again). `PL.eye` = as in the film, else only the clip with its full sound. The end counts only when the playhead passes it (`PL.pt`), so you can play on after it to find a new out point; outside the piece (`offPiece`) nothing of the film shows or sounds. Stopped: no fades to black.
- Panel on the right (`#pside`, `drawSide`, `sideTab`): Cut, Look, Sound, Text, On top (cards: the card, On top). A click on a clip on top chooses it (`PL.tsel`, `topClick`), a double-click opens it; Esc comes back to the clip below (`PL.back`).
- Top bar: the places, background work in a few words (`#jobs`, details in the menu `#jobsd`), Undo, Export, ⚙ Menu (`#gmenu`).
- **Film screen** (`VIEW` = `browse`, `film`, `gps`; `#filmview` fills the window): toolbar (`renderBar`), the selections as a list or as pictures (`FVIEW`, `renderSel`, `selRowHtml` / `cardRow` / `titleRow` / `picTile`; they scroll), the selected piece or the several selected (`tlInfo`, `showMany`), the timeline (`renderTl`; can be hidden, `tlHide`). The view and the hidden timeline are remembered in the browser.
- One selection for both halves: `selectRow` / `rowClick` / `showMany` mark it above and on the timeline, `scrollSel` brings it into view in the half you did not click. Ctrl / Shift + click works on the timeline too, and dragging one of several selected pieces there moves them all.
- `relist()` draws the Film screen again. It draws only the rows whose html changed (`ROWS`), map and title pictures only when in sight (`thumbIO`), and works the order out once (`ORD1`, `once`): 60 ms for 541 rows (484 ms before, list alone). While the player is open it only updates `SELLIST` and `TL`; the screen is drawn when the player closes. While an edge is dragged only the timeline is drawn.
- Keys are the same for both halves. `0` clears the rating everywhere; the whole film on the timeline is `Z` now. First zoom of a long film: 12 pixels per second, so that pieces can be read.


`tripcut.py`, a single file, standard library only, needs ffmpeg/ffprobe on PATH:

```
python tripcut.py                                   # start page: open or create a project
python tripcut.py --project E:\tripcut_test         # open (or create) a project
python tripcut.py --project E:\p E:\media\fuji\videos E:\media\gopro\mp4   # ...and add footage folders
```

Opens http://127.0.0.1:8765.

**Change after milestone 8 (2026-12-20, user request): map cards go from the clip before to the clip after**
- New card animation `clips` (default for new cards, project setting `map_new`, written on each new card). Start = where the selection before it ends, end = where the selection after it starts, along the track (`cardEnds`, `endPos`, `cardInfo` with `way`). Neighbours are the selections shown with the current rating filter; title cards, other map cards and clips on top are skipped.
- No track near a clip's time: the position the camera saved in the clip, joined by a straight line. A position picked by hand replaces the end. Without a clip before or after: just the position.
- With automatic time the date shown is that of the clip after. It also works backwards in time, if the film order does.
- Existing cards keep what they did: a card without its own `anim` still follows `map_anim` (travel from the previous map card).

**Change (2026-12-20, user request): several rows selected in the Selections list**
- `Ctrl`+click, `Shift`+click, `Ctrl+A`, `Esc`. `SELM` holds the selected ids, `selRow` is still the last one clicked; `many()` is empty unless at least two are selected. A bar at the bottom shows what can be done.
- Found while testing it, and fixed for every save: Windows sometimes refuses to replace `selections.json` while another program has it open (`patiently` retries for 5 s), and the server only queued 5 waiting connections (now 128). Ratings, dates, sound and speed of many rows go as one request (`updates`), all or none.
- Delete, rating, date, sound, speed, take off, reorder (keys and drag) act on all of them through `bulk`: one step to undo, and the list is drawn once at the end. Everything else acts on `selRow`. Not in the Timeline.

**Change (2026-12-20, user request): where a map card's zoom starts**
- Two more values of `zoom` (card) / `map_zoom` (project default): `region` = from the area around the way (2.5 levels wider than its end, never wider than the trip), `view` = from a view you frame on the map.
- The view is `{lat, lon, z}`: middle and zoom level for a picture 1280 wide (`tidy_view`), on the card (`view`) or for all cards (`map_view`). Framed in the GPS track tab inside a 16:9 box (`pickView`, `useView`). Where the zoom ends has not changed.
- `frame` (user request) = the same framed view, but the card stays on it without zoom, exactly as framed (`GV.how` while framing).
- The view the zoom ends on stays in the picture the whole time (user request): `zoomBetween` moves the edges straight from the first view to the last, and `holding` widens a start view that does not hold the last one.

**Change (2026-12-20, user request): map cards on top**
- A map card can have `over` like a selection (same fields and rules: crossfade, one right after the other, tails, always one at a time). Only selections can be under; title cards stay in the film.
- Its way and date are worked out as if it came right after the clip below (`cardList`). It has no sound. The rating filter never hides it.
- Ways in: `B` -> *+ New map card* (or a card of the film) in the picker, drag up in the Timeline, `B` on a map card (over the end of the clip before it, `endFit`).
- Preview: drawn on `#pmap2` over the video (`mapTop`; `topNext` fetches its map images beforehand). Export: `tops` entries of kind `card`; a tail is a card piece with `cut` (s already shown) and `full`.

**Change (2026-12-20, user request): a map card can start where the last one ended**
- Card movement `last` (*Shows*, also available for new cards in Project & folders): from the end of the map card before it in the film (`lastEnd`) to the clip after, or to the end you picked. It is worked out each time, so it follows when that card changes. With no map card before: from the clip before.
- Also a button while picking the start on the map.

**Change (2026-12-20, user request): the picked start and end are moments of the track**
- A click on the track stores the time you were there: card fields `t0` (start) and `t1` (end, or the only position), UTC seconds. The card follows the GPX between them, and its date is the one of the end (unless you set its time yourself).
- Several passages at that place (`passagesAt`, trip dates only): the banner lists them, the likely one marked (`Enter`). A long stay counts as leaving it for a start, arriving for an end.
- More than 30 screen pixels from the track: only the place is kept (`lat` / `lon`, `lat0` / `lon0`) and the way is a straight line, as below. Cards picked before this change keep their straight line until you pick again.

**Change after milestone 8 (2026-12-20, user request): start and end of a map card picked on the map**
- Card fields `lat0` / `lon0` (start) beside `lat` / `lon` (end, or the only position); null = worked out. `Shift+M` adds a card and asks for both (two clicks, `GV.what` = start / end / both, saved as one step); the editor has Start, End and both.
- A picked start works with "clip before to clip after" and "previous map card"; picking one on a card that only shows a position turns it into a way. With a picked point at either end the way is a straight line, not the track (`info.go`, `manual`).

**Change after milestone 8 (2026-12-20, user request): versions and backups** (so that work on the selections is never lost)
- **💾 Versions** in the header: save a version (with a name), go back to one, export a copy (browser download), import a file, delete.
- One JSON file per version in the project's `versions` folder: `{tripcut: "version", saved, t, name, auto, project, sel, proj}`. `sel` is all of selections.json; `proj` is the trip dates, date corrections and settings. Not in it: footage folders, proxy settings, music files, GPS track.
- Automatic versions: when the project opens, then after a change at most every 15 minutes (`AUTO_VERSION_S`), never two with the same content. After two days only the last automatic one of each day is kept (`thin_versions`); named ones always stay.
- Going back first saves what there is now ("before going back"), so it can be undone (Ctrl+Z, or go back again). Files are checked before use (`read_version`).
- Clips are known by "folder short name/path": in another project the footage folder needs the same short name, else the page says how many selections have no clip (they are kept).
- A damaged selections.json used to open as an empty project, and the next change would have overwritten it. Now the newest version is used and the damaged file is kept beside it; without a version the project does not open and nothing is changed (`read_selections`). selections.json and project.json are also flushed to disk at each save.
- Tested on a copy of the user's real selections (501 + 13 cards, identical after a round trip) and in headless Edge.

**Stabilization (2026-12-21, decided with the user: a slider per selection; mostly for shots on the boat)**
- 🎯 Stabilize 0–100 next to the colour sliders (mark field `stab`, None = off); 🎯 Stabilize in the several-rows bar puts all at 50 or off. Hold C compares.
- **Measuring:** once per selection (± `STAB_PAD` 2 s), in the background worker before strips and proxies, on the proxy at 720p: `vidstabdetect` gives a few hundred local movements per frame, `stab_motion` finds the shift and turn most of them agree on (what moves by itself is outvoted). Kept in `stab/<clip id>.json`; about 2–3 s per selection of 4–8 s. The exporter measures what is still missing.
- **Smoothing:** `stab_fix` (server, one place): local straight-line fit over 0.1–2 s, so pans stay; one zoom per selection that hides the edges, at most 2 + 20 % x strength (12% at 50); where more would be needed it corrects less, gradually. The rest of a clip on top uses the whole selection's path (`stabSrc`, plan field `stab: {k, a, b}`).
- **Preview:** live. The page gets the corrections from `/api/stab?id&k` and the shader that also does the grading moves the picture; the frame showing comes from `requestVideoFrameCallback`.
- **Export:** `vidstabtransform` with our own numbers (old file format, absolute, no smoothing of its own), on the clip's own frames before the film's frame rate, at up to 1.5x the film's size. Cache keys change only for stabilized pieces (`STAB_VERSION`). Rendering takes about 40% longer for them.
- Found in testing: `framecrc` rounds times to whole frames by default, which put GoPro corrections one frame late (more shake than before): hence `-enc_time_base 1:90000`.
- Tested: synthetic shaky clips in headless Edge (wobble of the picture while playing 16–28 -> 3 levels, preview vs export 3 levels), 12 real selections by numbers (shake typically -60%, none worse).
- Limits: blur and wobble inside the picture (rolling shutter) stay; no horizon levelling; featureless water filling the frame cannot be measured (the text next to the slider says so); 1080p phone clips lose a little sharpness to the zoom.

**Milestone 9 (2026-12-20): grading**
- **Order of the colours:** camera match, then the selection's own adjustments, then the film look. `gradeOf(m)` in the page gives everything that shapes a selection's colours: `{m, a, l, k}` (match and adjustments as [brightness, warmth, contrast, saturation], -100..100; look; strength %), or null. Cards and text are never graded.
- **One place for the colour maths:** `gradeFn` in the page. `lutOf` fills a 33-point table with it. The preview applies the table with WebGL 2 on a canvas over each video (`#pgr`, `#pgr2`, `#pgr3`, drawn by `gradeTick` after each turn of the player's loop); for the export the page uploads the tables that are missing (`type=lut`) and ffmpeg applies them with `lut3d`. Bump `GRADE_VERSION` when the maths change. Tables are deleted after an export.
- **Film look** (🎞 Look): none, natural, warm, sea, pastel; settings `gr_look`, `gr_str`. Default: none, so existing films do not change.
- **Camera match:** `workMatch` compares up to 60 clips per camera with the Fuji clips filmed within 45 minutes, on the preview strips, and takes the median difference; settings `gr_on`, `gr_cams`. Only brightness, warmth and saturation: on the user's footage, contrast and tint did not carry over from one half of the days to the other. A correction is kept only if it brings the compared clips at least 5% closer, and a camera needs 15 such clips (with 7, the match fitted those and not the others): the user's non-HDR iPhone clips are therefore not matched. A phone's HDR clips count as a camera of their own (`camOf`).
- **Per selection:** `gr` on the mark; sliders while trimming, Auto (Q, `autoFor`: measures the strip inside the selection, only when pressed), Reset, Ctrl+C / Ctrl+V, hold C for before; on several rows as one step to undo.
- **HDR clips** (HLG / PQ) are converted to Rec.709 for strips, proxies and the export (`HDR_VF`). Libraries from before get the missing colour tags at the next scan; previews and proxies of HDR clips are made again in the background (`Project.stale`), the old ones work meanwhile. Display P3 clips are converted in the export; in the preview by a 2D canvas (WebGL does not do it).

**Change after milestone 8 (2026-12-20, agreed with the user): clips on top** (the user talks, the picture shows something else; full screen; cuts with an optional crossfade; built before grading)
- Mark field `over = {host, at, fade}`: the selection shows over selection `host` from second `at` of the host's clip, so it stays on the same words when the host is trimmed. It covers the host only. **If it is longer (user request, changed the same day), its rest plays after the host and the next piece starts when it ends**, so the film gets longer: the "tail".
- **Fixed 2026-12-21:** maps on top stood still in the export (every frame showed the end of the movement): the plan's yes/no `cut` was read as the seconds already shown of a tail. It is `nofade` now, and their cache key changed (`card on top 2`), so the old parts are made again.
- Tails: `tailsOf` makes a virtual piece (`id: 'tail:<top id>'`, `top`) from the last clip on top of each host when at least 0.2 s is left. Page lists of pieces never hold tails; `filmTimes` counts them (`T.tails`, `T.joins`), `withTails` puts them in for the film preview (`PL.seq`, `PL.tail`) and the export plan, where a tail is an ordinary clip after a cut; the next piece's transition starts from it. A tail has the sound of a normal piece unless a level was chosen. In the preview `#pv2` runs on until the first video shows the tail (`PL.hand`).
- **One right after the other (user request, same day):** `over.after` = another clip on top of the same host; this one starts when that one ends (`leadOf`, `topOff`), so there is never a gap, also after the host's end (several tails: `T.tails` holds a list per host). Set by `B` on a clip on top, by dragging near the end of another (`topSnap`), or with "⇥ Right after…". Putting one between two, taking off or deleting re-links the others (`freed`, `topsSet`: one undo step). `over.at` is only where it goes when the one before it is gone. Preview: `#pv2` and `#pv3` take turns (`topVid`, `topNext`). Export: two that touch are joined to the frame.
- **No flash of the clip below between two clips on top (fixed 2026-12-21):** the export placed them with a rounded decimal time, which ffmpeg cut down: at 24 or 30 fps about a third landed one frame early. Whole frames now; only the segments concerned are made again (`whole frames` in their key). A gap up to `TOP_GAP` (0.2 s) is closed in the export and the preview: the first one runs on until the next starts.
- One at a time: a later one cuts an earlier one short. A selection that has clips on top cannot itself go on top. If the host is deleted or junk, the selection is a normal piece again.
- Page: `allOrder` = everything, `filmOrder` = the pieces without the clips on top, `rowIds` = list rows (pieces, each followed by its clips on top), `topPlan` = where they play (same rules as `plan_segments`). `B` opens a picker (`topPick`), `Shift+B` takes off; in the Timeline drag a piece up / down (`TL.drag.up`, `TL.tdrag`).
- Player (user request, same day): the row `#plane` over the film strip shows the clips on top while trimming the selection below and in the film preview (`laneOf`, `drawLane`, `laneMove`, `laneUp`). It has the scale of the strip, so seconds of the clip below. Drag to move (Shift: ten times slower), edges to trim (`topEdge`, shared with the Timeline); the picture follows. "Starts here" puts the start at the playhead. It shows only when there is a clip on top.
- Sound: muted unless a level is chosen (F); then it is mixed in at the join (`sound_mix` `over`), and Feature ducks the music.
- Preview: a second video `#pv2` over the first, kept in step by `topTick`. Export: `put_tops` adds the parts to each segment (body or transition), `tops_graph` overlays them. The film's own fades go over them, a fade through black between pieces goes under them. Segments without clips on top keep their cache key.
- ffmpeg 9.1 loses `adelay` when the sound comes from a file that also has video; `asetpts=N/SR/TB` after it fixes that (songs get it too).
- The clip on top covers the texts of the selection below; its own text shows.
- Tested in headless Edge (picker, mouse, undo, preview within 0.1 s), with two exports of generated clips measured frame by frame, and with an export of copies of three real clips (4K Fuji, upright iPhone, GoPro). Not tested: split GoPro files on top.

**Fixes (2026-12-20, user report): date and place panel**
- Only the trip's track dates a clip (`tripDay`, `trackAt`, `passagesAt`): the trip track's days (GPS track tab, minus the days left out), within the trip dates at the top of Browse. Other trips in the GPX are no longer offered.
- The automatic trip range ignores junk clips and clips with a date warning, so one wrong date cannot add another trip.
- From the player, the panel dates the picture you are at (`GV.clip.at`, s into the clip), not the clip's first frame. `GV.clip.t` is still the clip's start.
- Save and Cancel go back to the same mode (Browse player, trimming, film preview), picture, waiting in point and picked range.
- A library refresh no longer wipes a date being typed; an incomplete date is refused. A proxy finishing no longer reopens a closed player. A player left before its video loaded no longer affects the next one (`PL.seekTo`, `PL.auto`, one `onloadedmetadata`).
- Placing a map card returns to the view it was started from.
- Tested in headless Edge on generated clips and a two-year made-up GPX (E: was not connected).

**Change after milestone 8 (2026-12-19, user request): speed of a selection in the film**
- Mark field `spd` (default 1, 0.1 to 8). `R` / `Shift+R` step through `SPEEDS` in the Selections list, Timeline, trimming and film preview; a menu and a free number under the player; a menu in the Timeline info line. Undoable.
- Units: `in`, `out` and the text times (`tx.from`, `tx.to`) are seconds of the clip, so text stays on the same moment; lengths, transitions, fades and music are seconds of the film (film = clip / speed). Conversions: page `itemLen`, `overlaysOf`, `setRate`; server `plan_segments`, `span_inputs`.
- Preview: `setRate` = viewing speed (L) x selection speed, the latter only inside the selection while trimming. Export: `setpts` for the picture, `atempo` for the sound (same pitch). Speed is in a segment's cache key only when it is not 1, so existing cached segments stay valid.
- Slow motion repeats frames (no frame interpolation); the page shows a "jerky" note when there are fewer recorded pictures per second than the film needs.
- Tested in headless Edge and with a real 1080p export of a generated clip (0.5x, 2x through a crossfade, 1x): picture within 0.06 s, sound switch and pitch, text times, total length. Not yet tried on the real footage (E: was not connected).

**Change after milestone 8 (2026-12-19, user request): a camera clock that changed during the trip** (the user suspects the GoPro)
- In the date panel (`W`), "Apply to: this camera from a clip on", with "starting at" = the first wrong clip (this clip or an earlier one). That clip and all later ones of the camera move; earlier ones do not. Several changes can be added per camera; they add up.
- `project.json`: `steps[device] = [{clip, num, raw, add}]`. A clip's date = own date + `offsets[device]` + the `add` of every step at or before it (`clock_offset`). "Later" is decided by file number, not date, because the clock itself may have jumped (`is_after`, page: `isAfter`; handles 9999 to 0001; falls back to the camera's dates).
- Clips dated one by one (overrides) keep their date when a step is added. "All clips of the camera" moves the base offset, keeps the steps, and still clears overrides.
- The camera card in Browse lists each change with a remove button (✕). Everything is undoable. `POST /api/fix` scope `after` + `from`; `POST /api/reset {device, step}` removes one.
- Corrects jumps. A clock that drifts gradually is only approximated, with several changes.
- Tested in headless Edge on generated GoPro-named clips whose clock jumps back 30 days (E: was not connected). Not yet tried on the real GoPro clips.

**Change after milestone 8 (2026-12-19, user request): date and place of one clip, with the map**
- `W` on a clip (grid or player), "📅 Date & place" in the player, or "Fix date" on a grid card opens the GPS track tab with a green panel for that clip (`GV.clip`, `startDate`, `renderDate`, `dateAt`, `saveDate`). Clicking the map lists every time the track was at that place (`passagesAt`); choose one, then fine-tune with the slider or type the local time. The panel also shows the clips just before and after. `Enter` saves, `Esc` cancels, `Ctrl+Z` undoes.
- Default moment: the clip's current time if it lies in the chosen visit; in a long stay, the same time of day if it fits; otherwise the closest approach. A click far from the track shows the distance and uses the nearest point of the track.
- Scope: only this clip (override, default) or all clips of the camera (clock offset). "Back to the camera's date" removes the override. Without a GPS track the date can still be typed.
- Only the date is stored; the place follows from the track at that date.
- `POST /api/fix {id, t (UTC s), scope: clip|after|device}`; `POST /api/reset {clip}` or `{device, to?}` (`to` = earlier state, for undo). Both return `undo`.
- Bug fixed on the way (`scan`): a folder added at the instant a scan was ending could be ignored, leaving its clips out until the next scan.
- Tested in headless Edge on a temporary project with generated clips and a made-up GPX (E: was not connected). Not yet tried on the real track.

**Change after milestone 8 (2026-12-19, user request): a star is an automatic range; ranges can be edited from Browse**
- `S` now adds an ordinary range (`kind: 'range'`, in = moment - `star_before`, out = moment + `star_after`, snapped to frames). Older marks with `kind: 'star'` stay in `selections.json` as they are and are shown and edited exactly like ranges (no separate star look or ★ count any more).
- Player opened from Browse: every range's edges can be dragged on the strip (handles show under the mouse). Clicking a range in the list under the video selects it (`PL.pick`, white handles): `I` / `O` then move its in / out point, `Shift+I` starts a new range, `Esc` or a second click lets go. With nothing selected, `I` then `O` makes a new range as before. A newly made range is not selected by itself, so `I` never moves it by surprise.
- Tested in headless Edge on a temporary project with generated clips (the E: drive was not connected): S, edge drag with the mouse, I/O with and without a selected range, Shift+I, Esc, undo of everything, an old star mark, trimming from Selections.

**Milestone 8: sound and music** (decided with the user: songs on a music row in the Timeline, each starting at a piece; camera sound per selection as Feature / Background / Mute plus a fine slider; the music ducks under Feature selections; songs from a project music folder; loudness normalised at export)
- **Camera sound per selection** (mark fields `snd`: null = the film default `snd_def`, or feature / bg / mute; `vol` 0–2): `F` cycles Feature → Background → Mute (Selections list, Timeline, trimming, film preview); 🔊 Sound + a volume slider under the player while trimming; the level shows on list rows (button), Timeline pieces (icon; Feature pieces get an orange top line) and in the Timeline info line. Background plays at `snd_bg` (default 35%).
- **Music** (`music` in `selections.json`: file, `at` = id of the piece it starts at, `shift` s after that piece's start, `skip` s into the song, `len` 0 = until it ends or the next song takes over, `vol`): files from `<project>\music` (mp3, m4a, aac, wav, flac, ogg, opus; `GET /api/music` lists them with their length via ffprobe; `/music/<name>` serves them with byte ranges; `GET /api/music/peaks` gives 10 loudness values per second, cached in `waves/m_*.json`; `POST /api/music/reveal` opens the folder). Timeline: "+ Music 🎵" lists the songs and adds one at the selected piece; a music row under the pieces (two lanes, so overlapping ends can be grabbed) shows each song with its waveform scaled by its volume, fades and ducking. Drag a song to move it (it re-anchors to the piece under its start, so it stays with that piece when you reorder), its left edge to start later in the song, its right edge to stop it earlier; Del removes; undo for all. Deleting a piece moves its songs to the next piece.
- **Rules** (`music_plan` on the server = `musicPlan` in the page): a song plays until it ends, until its `len`, or until the next song starts + `mus_fade` (crossfade, default 1.5 s). It fades in only where it starts partway into the song or crosses from another song (a song from its start comes in as written), fades out when trimmed, and fades with the film at its start and end. Ducking (`duckZones` / `musGainAt`): the whole music bus goes down to `mus_duck` (25%) under Feature selections, ramping over `mus_ramp` (0.6 s) before and after. Music volume `mus_vol` (80%). If a song's piece is hidden by the rating filter, it starts at the next piece shown.
- **Export:** the sound is mixed when the segments are joined (`sound_mix`, `mix_graph`), so changing sound settings never re-renders the picture: camera sound times a per-piece gain (one `volume` expression, ramped across overlapping transitions), the songs (`-ss`/`-t` inputs, fades, `adelay`, each padded to the film's length), `amix`, the ducking expression, then two-pass `loudnorm` to −14 LUFS / −1.5 dBTP, linear (`mus_norm`; off = `alimiter` against clipping). Filter graphs go in a script file (`-/filter_complex`).
- **Long films (fixed 2026-12-21):** with 415 pieces the volume formula, one long sum, was nested too deep for ffmpeg ("Cannot allocate memory" while measuring the loudness). `cam_curve` now makes a lookup by time (neighbours at the same level merged, `balanced`), the ducking a balanced sum; tested with 3,000 pieces. This also removed a 10 ms jump to full volume at some cuts between quieter pieces.
- **Preview:** the film preview plays the songs on `<audio>` elements kept in step with the film time (resynced when more than 0.35 s off, held while the next piece loads), with fades, crossfades and ducking; camera sound at its level (capped at 100%; above that and the loudness pass are export only).
- **🎨 Style → Sound:** default level, Background level, music volume, duck level and ramp, song fades, loudness on/off.
- Tested on devtest with two generated test songs (tones, so each can be measured inside the mix) on the first 7 pieces: 689 frames, −14.0 LUFS integrated, −1.5 dBFS peak; song A fades in over 1 s, dips by about 10 dB under the Feature piece and crossfades out over 1.5 s as song B comes in; song B plays to the film's fade-out; a 150% Background piece got gain 0.525. Re-export with cached segments: 4.5 s. No music + loudness off: works (−27 LUFS, which is why loudness is on by default). Preview: ducking (0.80 → 0.20), Background 0.35 / Feature 1.0, both songs crossfading at the right film time. Real mouse drags: move, left edge, right edge, undo.
- Found in testing: ffmpeg's `amix` sometimes (about 1 run in 8 under load) dropped a song that was still playing when another input ended. Fixed by padding every song to the film's length; 12 of 12 runs under load and 3 of 3 exports then correct.

**Milestone 7: timeline, title cards, text, transitions, one style** (decided with the user: a new Timeline tab next to Selections; all transitions available, sound fading most important; title cards on black; the current clean box as the starting style, adjustable)
- **Timeline tab** (`renderTl`): the film (same order and rating filter as Selections) as pieces as wide as they play, with thumbnails from the preview strips. Rows above show 📅 date captions and 💬 text where they appear; marks between pieces show the transition (blue = set on that piece). Drag a piece to reorder (drop line), drag its edges to trim (cards: right edge = length), wheel / + - 0 zoom, ← → select, Shift+← → move, Enter edit, P play from there, Del, M map card, H title card. All with undo. T now cycles Browse → Selections → Timeline.
- **Title cards** (`type: 'title'` in `selections.json` cards, ids `ttl…`): title + subtitle centred on black, text fading in and out (`drawTitleCard`), length 1–30 s (default 4). H adds one after the selected piece, or at the start of the film when nothing is selected (opening title). Edited in the player like map cards.
- **Text over a selection** (`tx` on the mark: text, sub, pos bottom / center / top, from / to in s from the in point, to = 0: to the end). Edited under the player while trimming (💬 Text, Starts here / Ends here / Whole). At the bottom it sits above the date caption when both show. Text and captions fade in and out over 0.3 s (only where they start or end inside the selection).
- **Transitions** (`tr` on a mark or card = the transition into it from the piece before; null = the film default): cut, crossfade, fade through black, wipe, slide; 0.1–5 s. Overlapping ones (crossfade, wipe, slide) shorten the film; every transition is fitted so both pieces keep a part of their own (`tr_frames` on the server = `trJoin` in the page: at most length / 2.2 of either piece, under 2 frames becomes a cut).
- **Sound:** cuts fade out and in (`snd_fade`, default 0.25 s); crossfades, wipes and slides crossfade the sound (equal power, `acrossfade qsin`); fades through black dip it with the picture; the film fades in and out from black with sound (`fade_in` 1 s, `fade_out` 1.5 s).
- **🎨 Style** dialog (header and Timeline): font (system and installed Windows fonts), size, text and second-line colour, box colour and opacity (0 = no box, soft shadow), with a live preview; the default transition and length, film fades, sound fade at cuts. Stored in project settings (`st_*`, `tr_*`, `fade_*`, `snd_fade`) and used by every text: date captions, text, title cards, map card labels (`drawBox`).
- **Preview:** the film preview plays transitions: the outgoing picture is kept as a still (`#ptrc`) and crossfaded / wiped / slid over the next piece; fades through black and the film fades use a black layer; the volume follows the same fades as the export. Text and captions are drawn in the film's 16:9 frame, so the preview matches the export (also for vertical clips).
- **Export (version 2):** segments are now the body of each piece plus one segment per overlapping transition (`xfade` + `acrossfade` of the end of one piece and the start of the next, card frames included). Fades to black and sound fades are inside the bodies. Text images are keyed by text, position and style. Tested: title card → crossfade → clip with caption + text → crossfade → fade through black → wipe → slide → cut, end fade: 636 frames as computed by the page, sound continuous (no gaps, smooth rises), re-export reused all 11 segments.
- Fixed on the way: the white outline of the sailed track on map cards was not drawn (a comment had swallowed the code).

**Milestone 6: export the finished film** (decided with the user: available at any time; the settings are parameters; defaults 1080p, 24 fps, H.264, blurred fill for vertical clips)
- 🎬 Export film (or E) opens a dialog: resolution 1080p / 4K, 24 / 25 / 30 fps, H.264 / H.265 (hvc1 tag for Apple), quality high / medium / small (CRF 18/21/24 for x264), encoder CPU or Intel Quick Sync (works on this PC), vertical clips blurred fill / black bars / crop, rating filter, file name. Settings are saved in the project (`exp_*`).
- The film is the Selections list in its order (`filmOrder`), with the chosen rating filter; map cards always go in. Date captions follow the same rules as the preview (automatic on each day's first selection of the exported film, or your D choice).
- The page draws what only it can draw at the film's size: caption PNGs (`drawLabel`) and every map card frame as JPEG (`drawMapCard`, redrawn until no map image is missing; at most 30 s per frame). It uploads them to `POST /api/export/asset` (image/png or image/jpeg, only names the plan asked for). Then `POST /api/export/start`.
- The server cuts each piece from the originals (`-ss` before the input, re-encoded so frame-accurate, conformed to the chosen fps, 0.02 s audio fades against clicks, silent track for clips without sound), one segment per selection or card in `export_cache/`, then joins them with the concat demuxer (video copied, audio re-encoded once). Output: `exports/<name>.mp4`.
- Each segment's file name is a hash of everything that shapes it (settings, clip signature, in/out, caption text, card contents and track), so re-exporting reuses unchanged segments: an unchanged 5-piece test film re-exported in 4 s, and changing one caption re-rendered one segment. The cache keeps only the last exported film's segments.
- **Speed (2026-12-21, user request):** two segments are rendered at a time (`EXPORT_JOBS`, `Exporter.render_all`), and 4K H.264 clips (Fuji, GoPro) are decoded on the graphics chip (`HW_DECODE`, `hw_decode`: d3d11va, Windows only). If ffmpeg reports anything while the graphics chip decodes, that segment is made again on the CPU; after 3 of those the export stops trying it. iPhone clips stay on the CPU (quicker there; HDR ones came out slightly different). Measured on real clips: 1.5x faster with short 3 s pieces, 1.7x with 6 s pieces, 1.3x with the CPU encoder; three at a time brought only 5% more, decoding on the NVIDIA chip was slower. Picture and sound are identical to before, so finished segments stay valid.
- Known: a selection late in a split GoPro recording (`GOPR` + `GPnn` files) renders very slowly, because ffmpeg reads the recording from its start.
- Progress (piece, %, time left) in the dialog and the jobs line; Stop kills ffmpeg and keeps finished segments; when done: ▶ Watch (served from `/export/<name>.mp4`) and Show in folder. Proxy generation pauses during the export and resumes after.
- Tested: 1080p24 H.264 CPU (Fuji with caption, map card, GoPro, iPhone, a vertical Fuji clip with a caption) → 348 frames for 14.5 s, as expected; Quick Sync H.265 → hvc1, 276 frames for 11.5 s, 3× faster than CPU; blur / bars / crop graphs on a portrait test picture; Stop; out-of-range selections refused.
- Speed: 4K sources to 1080p on the CPU run at about 0.85× real time, so the 18-minute test film takes about 20 minutes (Quick Sync about 7). A map card takes 15–20 s to draw once its map images are loaded; the first time, downloading them can take a few minutes.

**Milestone 5: GPS track and map cards** (decided with the user: OpenStreetMap + OpenSeaMap sea layer; whole trip drawn faintly, sailed part bright; animation and zoom configurable; date only, text optional)
- **GPS import** (Project & folders → "Import GPX file…", the file picker lists `.gpx` files): streamed with `iterparse`, so a 1 GB file works (the user's `Navionics_archive_export.gpx`: 4.26 M points, 101 tracks, 2020–2025, read in ~40 s). Overlapping tracks (same passage recorded twice) are kept once (fuller track wins); points thinned to one per 60 s or 150 m (plus the points around gaps) → 73,803 points, `gps.json` 2.3 MB, served as is at `GET /api/gps`. The original file is not needed afterwards. Progress shows in the jobs line.
- **Trip part of the track:** project setting "Trip track from / to" (dates); empty = the clips' time span, stretched while the track continues with gaps under 14 days (for the user: 28 Apr → 3 Oct 2025; the 2020–2022 tracks drop out).
- **Times:** GPX is UTC and matches tripcut's clip time `t` directly (camera time + per-camera offset). Checked: 7 of the 8 iPhone clips with their own GPS land on the track to 3 decimals. The 8th (15 Sep 18:00, filmed in the cabin on the Faroe → Stornoway passage) is 251 km off: the phone probably kept an old position offshore.
- **Map cards** (`cards` in `selections.json`, ids in `order` with the marks): `M` (Selections list, after the selected row; or trimming / film preview, after the current selection) or the "+ Map card" button. Fields: `t` (UTC), `auto` (follow the end of the selection before it in the film; default), `text`, `dur` (0 = default 4 s), `anim` (travel / static, '' = default), `zoom` (zoomin / trip / area, '' = default). Defaults are project settings. `POST /api/cards` add / update / delete; order validation accepts card ids. Undo for add, delete, and every field.
- **Drawing** (browser canvas, 16:9; the same function will render export frames): Web Mercator; tiles from `/tile/<osm|sea>/z/x/y.png` (server downloads each once, at most 2 at a time, with a tripcut User-Agent, into `tiles/` in the project; a 404 is remembered as `.none`; a coarser tile stands in while one loads; sea marks from zoom 7). Whole trip track dashed and faint, sailed part (up to the dot) orange with a white halo, dot at the position. Travel: the dot moves from the previous map card's position (or the trip start) at an even pace along the track (by map distance). Zoom-in: whole trip → area (the travelled leg, or ~zoom 9 around the dot) in the first 45 %, travel 45–90 %; other zooms travel 10–85 %. Label bottom left: date (local, project tz) and optional text; OSM attribution bottom right.
- **Player:** map cards play inside the film preview (Space / K / L / J / P / ← → / ↑ ↓ / Esc / Del / N / M) and open for editing with Enter / "Edit" (text, auto time or a time you set, length, animation, zoom). The Selections list shows a track-only thumbnail and warns when there is no track near the card's time.
- **Small map in the player** (top right, `G` or "Map" toggles, remembered): where the track puts you at the playhead; for clips with their own GPS it says whether they match (warns above 5 km: wrong clock, or a stale phone position).
- **GPS track tab** (third header tab; user request, decided: date range + per-day toggles, left-out parts hidden not deleted, map shows all tracks + clips + map cards): the page keeps the whole GPX (`GPSF`) and builds the trip track (`GPS`) from it: days from `map_from` to `map_to` (each '' = automatic, as before) minus `map_off` (list of days left out, project setting). Days are local and start at 04:00, like clip days. Left-out days break the drawn line (`brk`) and are not used for positions. Tab: from / to inputs and "Automatic dates", trip days and km, "Bring all back", how many clips have no track; a pan / zoom map (drag, wheel) with the trip in orange, everything else grey, the selected day yellow, a dot per clip at its track position (camera colour, click opens it), numbered map card markers (click edits); a bar of tracked days (height = distance, white dot = has clips; click selects); for the selected day: km, times, clips, "Leave this day out" (`X`), "Trip starts / ends here", "Zoom to this day". `←` / `→` step through days. Every change is undoable.
- **Map card position picked by hand** (user request): card fields `lat` / `lon` (null = from the GPS track). In the card editor, "📍 Pick position on the map…" switches to the GPS track tab in pick mode (green banner, crosshair, centred on the card's current position; Esc cancels); a click (not a drag) sets the position and reopens the card; "Pick again…" and "Use the GPS track" afterwards. `cardPos()` gives a card's position, used by the card drawing, the list row, the editor, and the tab's markers. Travel with a picked position at either end goes in a dashed straight line (it can cross land), and the sailed track is not joined to a picked dot. Use it for moments without a track (e.g. Lorient before 28 Apr).
- **"No track at this time"** only when the boat moved during a gap (> 3 km between the points around it) or the moment is outside the track; a gap while moored (Navionics records nothing in harbour) keeps the harbour position. On the test footage: 54 of 94 clips have no track, 49 of them from before the first track (22 Mar – 28 Apr), and 5 on 29–30 Apr (Bangor → Kinlochbervie, not recorded).
- **Date captions on selections** (user request; decided: whole selection, automatic on the first selection of each day, date and time): "Thursday, 19 June 2025 · 11:37" (the selection's start, local time) and an optional line under it, in the same box as map cards (`drawLabel`). Mark fields `caption` (null = automatic, true / false = set by you) and `ctext`. "Day" = the clip's day (starts at 04:00), compared along the film as filtered by rating; map cards don't count. Toggle with `D` or 📅 (list row; trimming; film preview); the row button shows "•" when set by hand. Drawn on a canvas over the picture area of the video (letterboxing left out; smaller on vertical clips), only in trimming and the film preview.
- Also fixed: the player's animation loop could double up when the film preview moved to another clip (each tick now cancels any other pending frame).

**Milestone 4: pass 2 (selections) and whole-clip selection**
- Every star and range is a **selection**. `A` (grid, on the selected card; or player) adds a range covering the whole clip, labelled "whole clip".
- Two views, switched with the header tabs or `T`: **Browse clips** (pass 1) and **Selections** (pass 2).
- **Selections list**, in film order: number, three frames (in / middle / out), editable name, date, clip, kind, length, rating (1–5 stars, click or keys), Trim / ▶ / ✕. Header: count, film length, "Play the film", rating filter, "Sort by date". Keys: ↑/↓ select, Shift+↑/↓ move, drag rows, Enter trim, P or Space play the film from here, 1–5 rate (0 clears; same key again clears), N name, Del delete.
- **Film order:** your order is saved as a list of mark ids (`order` in `selections.json`); `[]` = by recording date. New selections slot in after the last one recorded earlier. Selections of junk clips are left out (count shown).
- **Trimming** (player mode "edit"): the selection is outlined with white handles to drag; I / O move in / out to the playhead; **Shift+I then Shift+O add another range in the same clip** (buttons "New in" / "New out"; it joins the sequence at its place in the film; works in the film preview too); P plays in→out and stops at out; A makes it the whole clip; ↑/↓ previous/next selection; 1–5, N, Del; Esc back to the list. Mode label "Trimming selection k of N · name".
- **Cutting out a part (2026-12-21, user request):** `X` at one end of the part, `X` at the other (either order; trimming and film preview; `Esc` cancels; red zone `#pcut` on the strip). `Shift+X` only splits. `cutPart(id,a,b)`: the first piece keeps the id, the second is a new selection (id `cut…`) with the same look, sound, speed and rating, right after it in the film, joined by a plain cut. Clips and maps on top keep their moment: those starting before the part stay on the first piece, those after it go to the second. One that starts inside the part moves to the start of the second piece; one that follows another (`over.after`) keeps following it. One that runs past the cut plays to its end before the second piece starts (as at the end of any selection). A song anchored to the selection and starting after the part moves along. A part that touches an edge only trims it.
- `POST /api/together {steps:[{path, action, …}]}`: several changes to selections, cards and songs, all or none, one saved version. The cut and its undo use it (page: `together`).
- **Film preview** (player mode "film"): plays every selection (filtered by rating) in order, jumping to the next at each out point; clips without a proxy are skipped (and queued first). **Trimming while it plays** (user request): I / O move the playing selection's in / out to the playhead (O therefore cuts and goes on to the next), edges can be dragged (pauses), P replays the current selection, 1–5 / N / Del / A as in trimming (Del goes on with the next). All player keys work, including J/K/L; the L speed stays for the following selections.
- Undo covers rating, name, in/out (including handle drags), reorder, and delete (which restores the position in a custom order).
- Server: `POST /api/marks` actions `add`, `delete`, `update` (in/out/name/rating, validated), `order`.
- **Project lock** (`tripcut.lock`, msvcrt/fcntl lock held while open): a second tripcut on the same project is refused, because two servers overwrite each other's saves. Found when Claude's test server and the user's shared `E:\tripcut_test` (no data was lost; checked).
- Times in the player show m:ss.hundredths (they showed frames before, which read like hundredths).

**Milestone 3: skimming and marking**
- **Player overlay** (click a card or Enter): the proxy with sound; film strip + waveform under it with marks, playhead and pending in-point; click/drag to seek; marks list with jump and delete. Clip info, "clip k of N this day". Esc closes and returns to the same card.
- Keys: Space, J/K/L (forward 1/1.5/2/4×; backwards is emulated by seeking, so it is approximate), `,` `.` frame step, ←/→ 5 s (Shift 1 s), ↑/↓ previous/next clip, S star, I/O range, V seen, X junk + next clip, C "watch the day" (next clip starts when one ends; off by default), Ctrl+Z undo, ? cheat-sheet.
- **No proxy yet:** the player shows the preview strip (scrub, no sound), moves the clip to the front of the queue, and switches to video at the same position when the proxy is ready (`/api/jobs?watch=<id>`).
- **Grid:** hovering selects a card; S stars the moment under the mouse, ←/→ move the selection, V seen, X junk, Enter opens. Filter: all / not seen yet / with marks; "junk" checkbox shows hidden junk (dimmed).
- **Marks:** star = automatic range (3 s before, 5 s after; project setting; see the change after milestone 8), range = I then O (any number per clip; overlaps allowed). Times in seconds of the logical clip (original timeline; GoPro chapters back to back), snapped to a frame. Shown on cards (★n / ▭n badges, blocks on the waveform), day headers (seen x/N, marks), header totals.
- **Seen:** automatic when ~80% of a clip's seconds were watched or scrubbed (per browser session); V toggles by hand and then auto stops for that clip.
- **Undo:** Ctrl+Z undoes marks, deletions, seen and junk, in order (per browser session).
- Everything is saved at once to `selections.json` (marks keyed by clip key; seen and junk keyed by clip key).
- **Cheat-sheet:** `?` key or "Keys" button (header and player); shown by itself the first time; one-line key hint bar in the player (can be hidden; both remembered in the browser's localStorage); button tooltips name their key.
- Strips v2: the last 1-per-second frame was missing (fps filter drops it at end of clip); fixed with `tpad`, and `STRIP_VERSION` makes old strips regenerate.
- A second tripcut on the same port now fails with a clear message (Windows allowed both to bind silently).

**Milestone 2: projects, folders, background generation**
- Start page with recent projects (remembered in `~/.tripcut/recent.json`), "New project" and "Open project".
- In-page folder browser (the server lists drives and folders; a browser cannot read real paths). The native Windows dialog was considered and rejected because it can open behind the browser.
- Footage folders have a short name; clips are keyed `<name>/<path inside folder>`. Folders can be added, removed and re-pointed (drive letter changed). A folder that is offline keeps its clips in the library. Overlapping folders are refused.
- Background worker, one job at a time (the drive is the bottleneck), at below-normal CPU priority: first a preview strip + waveform for every clip, then proxies, both in timeline order. Clips the page asks for jump the queue. Pause/resume; on restart it continues (output is written to a temp file and renamed). Progress, speed and time left show in the page header.
- **Preview strip:** keyframes only (`-skip_frame nokey`, fast), 1 frame per second, 192×108 tiles, 10 per row, one jpg per clip (`strips/`). Waveform 1600×80 png, square-root scale (`waves/`). Hovering a card scrubs through the strip, with a playhead on the waveform.
- **Proxy:** short side 540/720/1080 (setting, default 720), H.264 + AAC stereo, keyframe every ~0.5 s, faststart, same frame rate, timestamps passed through. Checked: same frame count and duration as the original (Fuji, iPhone). Encoder setting "auto" = Intel Quick Sync (~7× real time on 4K), falling back to x264 (~3.7×) for rotated clips, on failure, and after 3 Quick Sync failures in a row; "cpu" = x264 only. Bitrate capped (4 Mbps at 720p). Proxies are served with HTTP Range support, so the browser can seek.
- Each generated file records a signature of its source files (path, size, mtime) in `assets.json`; it is regenerated when the source changes or the proxy resolution setting changes. Failures are recorded and not retried until the source changes.
- Server only answers requests for Host 127.0.0.1/localhost and JSON POSTs (guards against other websites driving it).

**Milestone 1: timeline and dates**
- Scans the footage folders recursively, reads metadata with ffprobe (parallel, cached in `library.json`, rescans only new or changed files).
- Detects the device, prefers the Apple capture date, merges GoPro chapters (`GOPR` + `GPnn`) into one logical clip, reads GPS where present.
- Sorts everything across cameras into one timeline, grouped by day (a day starts at 04:00 local), with "N days without footage" gaps.
- Date health check: trip window (set once in the UI), out-of-window clips go in a "Needs attention" row; clips whose date contradicts their file-number order are flagged; clips with no embedded date fall back to file date and are flagged.
- Clock correction: "Fix date" on a clip (since 2026-12-19 a panel with the map, see above), apply to the whole camera (offset) or just that clip (override); "Undo corrections" per device; a global timezone shift.
- Thumbnails (one frame per clip, cached), a per-day footage histogram that jumps to days on click, colour-coded cameras.
- User state lives in `project.json` in the project folder. Footage is never modified.
- Endpoints: `GET /api/state`, `/api/browse?path=`, `/api/library`, `/api/jobs`, `/thumb/<id>.jpg`, `/strip/<id>.jpg`, `/wave/<id>.png`, `/proxy/<id>.mp4`; `POST /api/open`, `/api/close`, `/api/folders`, `/api/settings`, `/api/jobs` (pause), `/api/prioritize`, `/api/project`, `/api/fix`, `/api/reset`.

Tested on the test footage (110 clips) through the API and in headless Edge screenshots; the user confirmed milestone 1 works in their browser. **Not yet run on the real library.** Milestone-1 project folders (`tripcut_test`, `tripcut_project` in this folder) use the old format and can be deleted.

## Known limitations

- Importing an existing proxy is not built yet (postponed by the user).
- Export: the page must stay open while it draws map and title card frames and works out the colour tables (the server cannot do either).
- Grading shows in the player (trimming, film preview) and in the export only: Browse, the list, the Timeline and a clip without a proxy show the clips as recorded. The camera match brings cameras closer in brightness, warmth and saturation; it does not make them identical. Very dark or coloured light can mislead Auto.
- Sound preview: volumes above 100% and the loudness evening-out are heard only in the export. No beat sync; songs are placed by hand.
- Preview of crossfades, wipes and slides freezes the outgoing picture (the export moves both); the first moment of a new clip can lag while its proxy loads.
- One text per selection (two lines). For two texts at different moments, split the selection into two ranges.
- Export: clips are conformed to the film's frame rate by dropping or repeating frames; 30 fps iPhone clips in a 24 fps film lose some smoothness on fast motion.
- Map images need the internet the first time each one is shown; offline, the card shows the sea colour and the track only. The tile servers' usage policies ask for light use: no bulk pre-download.
- Map cards cut in and out without a fade; transitions are for the export step.
- Reverse playback (J) is emulated by seeking and runs slower than the shown speed.
- Seen coverage and the undo history live in the browser page only; reloading the page clears them (marks and flags themselves are saved).
- Chapter merging goes by file number per device. If a card was reformatted and numbers reused, two different recordings could be wrongly joined. Add a time-gap check.
- Other devices' sequence numbers (DSCF, IMG_) are only used for the order check, not for merging.

## Decisions (2026-12-16)

- Skimming: **option C**. Hover-scrub strips in the day grid (with waveform) for the first pass; Enter opens a large player on the proxy with strip + waveform below; marking keys work in both. Strips for all clips first, proxies after, the opened clip jumps the queue.
- Proxies: tripcut generates its own; 720p default, resolution is a setting. Optional: the user picks an already-made proxy and tripcut copies it into the project **only if it passes a check** (same duration and frame rate as the original, starts at 0, browser-playable H.264 with AAC or no audio).
- Marking: **both** single stars (S) and in/out ranges (I/O).
- Export: **tripcut must export the finished video itself** (not only an edit list for Resolve/Premiere).
- Player as an **overlay** over the grid. "Watch the day" mode included, off by default (C).
- Seen (auto at ~80%, V by hand) and junk (X, hidden with a "show junk" toggle): wanted.
- Keys as in the cheat-sheet; an **easily accessible cheat-sheet** is a requirement (`?`, Keys button, hint bar, tooltips).

## Roadmap

1. ~~Projects and folders~~ (done, milestone 2).
2. ~~Background generation of strips, waveforms, proxies~~ (done, milestone 2).
3. **Proxy import** (postponed): pick an existing file per clip; check it as above; copy it in.
4. ~~Skimming and marking~~ (done, milestone 3).
5. ~~Pass 2~~ (done, milestone 4): selections list, trim, name, rate, reorder, film preview.
5b. ~~GPS track and map cards~~ (done, milestone 5).
6. ~~Export (finished video)~~ (done, milestone 6).
7. ~~Timeline and titles~~ (done, milestone 7).
8. ~~Sound~~ (done, milestone 8): music, per-selection camera sound, ducking, fades, loudness.
9. ~~Grading, option B~~ (done, milestone 9): film look, camera match, colours per selection. HDR clips converted.
8. **Later ideas:** borrow iPhone GPS for nearby-in-time Fuji and GoPro clips (label as a guess), pick the clock offset by matching a moment two cameras both filmed, keep ambient or speech audio, optional AI scene understanding, music and beat sync.

## Working agreements with the user

- They prefer to **brainstorm and agree on direction before code** (they interrupted once when Claude jumped straight into building). Propose, then build when they say go.
- Keep the user's footage private: everything runs locally, no frames sent anywhere.
- Ask what they want next rather than assuming; their answers have repeatedly corrected Claude's assumptions (device models, trip dates, which camera had the clock problem).

## Other files in this folder

`../autofilm/autofilm.py` is an early untested draft of a fully automatic highlight-reel tool. It does not match what the user asked for and can be ignored.
