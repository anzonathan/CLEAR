# Using CLEAR

How to use the CLEAR web app, by role. For running it, see `LOCAL_TEST.md` (your machine) and `DEPLOY.md` (server).

CLEAR has three kinds of account. The role decides where you land after signing in.

| Role | Lands on | Can use |
|---|---|---|
| Player (`user`) | `/app` | Pairing, games, phone camera |
| Developer (`developer`) | `/dev` | Everything a player can, plus the developer tools |
| Admin (`admin`) | `/admin` | The admin dashboard only |

New accounts are players. An admin changes roles from the admin dashboard.

The public landing page is at `/`. Signed-in visitors see an **Open CLEAR** button there instead of the sign-up buttons.

---

## Players

### 1. Pair with your partner

You need to be paired before you can play together. Pairing is done once per partner.

1. Open **Pair** (the orange **+** in the tab bar).
2. One of you chooses **Share my code** and taps **Generate Pair Code**. The six-character code is valid for 10 minutes.
3. The other chooses **Enter a code**, types it and taps **Connect**.

Your partner now appears under **Connect**.

### 2. Start or schedule a game

Open your partner from **Connect**.

- **Invite to play now** asks your partner to play right away.
- **Send invite** (under **Schedule for later**) proposes a date and time, singles or doubles, and an optional name.

Your partner has to accept the invite before the game can start. They see it under **Invites for you** on **Games** and at the top of the home screen, with **Accept** and **Decline**. You can pick your end while you wait, or withdraw the invite. Changing the time or format sends the game back to your partner to accept again.

### 3. Set up your phone

Each player films one end of the court with their own phone.

1. Open the game on your phone. It must be the `https://` address: browsers block the camera on plain `http`.
2. Under **Court ends**, tap **Film this end** on End A or End B. Your partner takes the other end.
3. Mount the phone behind your baseline, high and steady, with the whole court in view. Use the main camera, not the ultra-wide.
4. Tap **Start camera** and allow camera access.

Keep the CLEAR tab open and the screen on. If you switch apps or lock the phone, the browser stops sending video.

### 4. Play

When both ends are claimed and both cameras have been on and steady for about 3 seconds, the game **starts by itself**. Each phone then:

- plays a rising chime and vibrates,
- shows **Live** with the frame rate,
- shows the resolution and quality it is sending. It shows **weak signal** if it had to lower them.

Both ends are recorded from the moment the game starts.

If the phone shows **Calibrating**, a developer is lining up the cameras. The game waits until they finish. There is no chime during calibration.

### 5. End the game

Tap **End game**. Both phones play a falling tone, and the recording is saved.

When a developer has analysed the recording, the game page shows in and out calls and the top speed for each end.

### Cancel a game

On a scheduled game, tap **Cancel game**. You cannot cancel a game after it has started.

---

## Developers

Developer tools are at `/dev`. The sidebar also links to the **Player app**, because developers can pair and play too.

### Game analysis (`/dev`)

All paired games are listed under **Live now**, **Recorded** and **Scheduled**. The A and B dots show whether each end's camera is on.

Open a game to see more.

- **Scheduled:**
  - Which player holds each end, and whether their camera is on.
  - Calibration status for each end.
- **Live:**
  - Both annotated camera feeds, with detection counts, inference time, upload rate and calibration warnings.
  - The **Fused court** beside them: the ball, its trail and the players, merged from both cameras, plus ball speed, top speed and which camera saw the ball.
  - **End game** stops the game for both players.
- **Recorded:**
  - **Analyse recording** runs the full offline pipeline on each end's recording: detection, tracking, bounce judge and faults.
  - The results show in, out and close calls, bounces, average and top speed, strokes, ball-tracking coverage, foot faults, service faults and court charts for each end.

Only one game can be live on the server at a time.

### Calibration

Calibration maps each phone's picture onto the real court. Without it, line calls are not reliable: the live feed shows **NO COURT CALIBRATION** and reports are marked **Uncalibrated**.

Calibrate both ends of every game, because phones are re-mounted each time.

1. Open the game in `/dev` and click **Calibrate** next to End A.
2. **Before the game starts:**
   1. Ask both players to tap **Start camera**.
   2. Click **Start camera preview**. The phones send video, but nothing is recorded and the game does not start.
3. **During a live game:** the video is already flowing, so you can calibrate straight away.
4. A still frame appears. The text above it names the point to click, and the court map on the right highlights it. The map is drawn as **this camera sees it**, so "near" is the baseline in front of the camera and "left" is the camera's left.
5. Click the four **corners**: near left, near right, far right, far left. Click the outside edge where the lines meet. Zoom the browser for precision.
6. Optional: add the net posts, service-line points or singles corners. More points give a better fit.
7. Click **Save calibration**. The error is shown in centimetres: up to 10 cm is good, up to 25 cm is usable, above that re-place the points.
8. Check the **Overlay check** image. The drawn court lines should sit on the real lines.
9. Switch to **End B** with the button at the top right and repeat.
10. Click **Done: stop preview**. The game then starts by itself once both cameras are steady.

Tools on the page:

- **Auto-detect** tries to find the court lines itself and saves the result. Always check the overlay after using it.
- **New frame** grabs a fresh still.
- **Clear points** starts over.

### Data prep (`/dev/data`)

Prepare clips for labelling, for example in Roboflow.

1. **Pick clips.** Every recorded game is listed with each end's full recording and its trimmed segments. Tick single clips, or tick a game to select all of its clips. To make new segments, open the game with **Trim** and mark them on the recording.
2. **Analyse (optional).** **Analyse selected** runs the offline pipeline on the selected clips, one background run per game. This adds the pipeline overlay, tracks and line calls to the export. Labelling does not need it.
3. **Export.** Choose what goes in, then press **Export**. The ZIP builds in the background. Download it from **Exports** when it shows **Ready**.
   - **Raw clips:** the recording trimmed to the clip, as H.264.
   - **Overlay clips:** the same range with the CLEAR overlay. The overlay comes from the pipeline when that range was analysed, otherwise from the overlay recorded live.
   - **Frames for labelling:** JPGs sampled at the chosen rate (at most 3000 per clip).
   - **YOLO pre-labels:** boxes for ball, player and racket on each frame, from the stock detector. Check every box before you train on them.
   - **Analysis data:** summary, tracks, bounces and faults, when exactly that range was analysed.

Every export also holds `manifest.json`, `clips.csv` and `frames.csv`, plus `meta.json` and the camera calibration for each clip. `frame_idx` is always the frame number in the source recording, so a frame, its row in `tracks.csv` and its place in the clip line up. `README.md` in the ZIP describes the layout.

To label in Roboflow, upload the `roboflow/` folder from the ZIP as a YOLO dataset. The images and pre-labels import together.

Exports run one at a time. An export that was running when the server restarted shows as failed: start it again.

### Volume sweep (`/dev/sweep`)

A notebook-style page for testing how training volume, capture quality and model choice change results. Each cell has prose, output and a comment box.

1. **Data registry.** **Import recordings** adds one batch per recorded clip (each end and each trimmed segment) and one per video annotated from an upload in Annotate, with its capture quality and the player frames marked done. The **Annotated** column shows *done/total* frames and opens the job in Annotate. Annotated batches are listed first, and **Annotated only** hides the rest. Split totals count annotated frames. If the camera service is down, recorded clips are skipped and uploaded-video jobs still import. New clips start as *unassigned*: put each in train, val, test or unseen test. Keep all clips of one game in one split. The page warns when a game sits in train and in an evaluation split. Type in ball frames and bounces, and add TrackNet or Roboflow sets by hand. Tick rows to add a label (for example `dusk` or `court-2`) or move many batches to a split at once.
2. **Choose training data.** Filter train batches by source, capture, phone holder and labels. A batch must carry every label you pick. Pick a pretrained base model, then create the experiment. It keeps the pool size from that moment.
3. **Results.** Each experiment has runs at 10, 25, 50, 75 and 100% of its pool, plus a 0% row: the base model's score before fine-tuning. Type numbers into the grid, paste a metrics JSON, or record them on the server:

   ```bash
   python manage.py sweep_result --experiment "UCU 1080p60 v2" --fraction 50 --split unseen \
       --json ../results/eval/evaluation_metrics.json
   python manage.py sweep_result --experiment "UCU 1080p60 v2" --fraction 50 --split run --set train_min=42 --set fps=28
   ```

   Keys from `scripts/evaluate.py` (`ball_f1_5px`, `median_bounce_error_cm`, `call_agreement_pct`) and `scripts/eval_players_mot.py` (`mota`, `idf1`) are understood.
4. **Requirement cells** chart ball, player, bounce and cost metrics against volume, one line per experiment, with the target dashed.
5. **Models.** Register pretrained weights (scored as they are) and fine-tuned weights (linked to the run that made them). The benchmark compares each fine-tuned model with its base, metric by metric. **Use in live games** swaps the detector weights from the next game or preview that starts; **Use default** goes back to `CLEAR_YOLO_WEIGHTS`. The weights file must already be on the server.

Downloads are separate files: **Notebook (.ipynb)**, **Results CSV**, **Batches CSV** and **Models CSV**. Put the CSVs next to the notebook and run it.

**Share report** makes a no-login link to the whole sweep: one Markdown page with targets, data, every experiment's results per split (0% = pretrained base), models, the fine-tuned vs pretrained benchmark, training jobs and comments. Paste it to an LLM to write the report. The page links to `report.json` (everything, including every training epoch's loss and val mAP50, job progress and the end of each job's log), `results.csv` and `batches.csv` beside it, so `curl <link>report.json` gets it all. From the server, `python manage.py sweep_share --hours 24` prints a link. Links last 1 to 90 days and can be revoked. Player names are replaced by a game id unless you tick **Include player names**. Anyone with the link can read it.

### Training (`/dev/sweep/training`)

Fine-tune on the server GPU and get the sweep's numbers without leaving the browser.

1. **Add data.** Recorded clips come in through **Import recordings** in the Notebook tab. Their player boxes come from Annotate (frames marked done). Public sets go in here: upload a ZIP of a Roboflow YOLO export or a TrackNet folder (`Label.csv` beside the frames), or paste an https link for files over 100 MB. Ball and player classes are matched by name. TrackNet balls become 16 px boxes.
2. **Start a sweep.** Pick an experiment that has a pretrained base model, what to train (players, ball, or both), the fractions and the epochs. Only batches that label every trained class are used, so a clip with player boxes only never teaches the model that its ball is background. Training needs at least one labelled batch in val.
3. **Watch it.** Each job shows its step, epoch, val mAP50 and loss curves, and the log. **Stop** ends it; **Resume** continues from the last finished epoch.
4. **Results.** The pretrained base is scored first (the 0% row). Each fraction then trains twice, first with a frozen backbone and then the full network. The result is scored on val, test and unseen. Scores go into the Notebook grid with train time, FPS and model size. The weights are registered as a fine-tuned model linked to their base, so the benchmark updates by itself.

The GPU is shared with live games. A job **pauses on its own** while a game, calibration preview or camera is live, and resumes when it ends. After a server restart, open the Training tab to restart the job.

Scored automatically: ball F1, precision and recall within 5 px; ball and player mAP50; FPS; size; train time. MOTA and IDF1 (`scripts/eval_players_mot.py`) and bounce error need full video runs, so record them with `sweep_result`.

Files live under `<data dir>/sweep/`: `sets/` holds public datasets and `jobs/<id>/` holds datasets, runs, weights and the log.

### Streaming (`/dev/streaming`)

This page controls how phones send video. Changes reach running phones within a few seconds, without restarting their cameras.

**Presets**

| Preset | Width | Quality | fps | Floors (width / quality / fps) |
|---|---|---|---|---|
| Max detail | 1920 | 80 | 10 | 1280 / 70 / 5 |
| Balanced (default) | 1280 | 75 | 8 | 960 / 65 / 4 |
| Data saver | 1280 | 65 | 5 | 960 / 60 / 3 |

**Target:** the resolution, JPEG quality and frame rate each phone aims for.

**Adapt to weak signal:** when a phone's upload falls behind, it lowers its settings in this order:

1. frame rate,
2. quality,
3. resolution.

It never goes below the **floors**, and it steps back up when the link clears. Lowering the frame rate first keeps each frame large and sharp enough to show the ball.

**Can the detector see the ball?** This panel estimates how many pixels across the ball is at the net and at the far baseline, for the target and for the floor:

- The ball detector needs about 4 px.
- Each end's camera mainly covers its own half; the far baseline is the other camera's job.
- The estimate assumes the phone is about 3 m behind its baseline. Choose **Ultra-wide** if players use that lens.

**Detector input:** the size YOLO shrinks frames to (640, 960 or 1280). Larger keeps small balls but costs more compute, so use 960 or above only on the GPU. It applies when the next game or calibration preview starts.

**Phones right now:** what each connected phone is actually sending, measured on the server: resolution, quality, frame rate, frame size and upload in Mbps, with **weak signal** when it has stepped down.

---

## Admins

The admin dashboard at `/admin` shows system statistics and the user list. From it you can:

- change a user's role,
- delete a user.

Admins cannot open the player app or the developer tools.

The Django admin is at `/django-admin/`. It is for maintenance only: games, stream settings and users can be inspected there.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| "Camera needs a secure connection" | Page opened over `http://` | Open the `https://` domain on the phone |
| Phone stuck on **Ready** | Game not started: partner's camera off, or a calibration preview running | Check the checklist on the game page; ask the developer to click **Done: stop preview** |
| Phone shows **Reconnecting** | Network dropped | It retries automatically; keep the tab open |
| Phone shows **weak signal** | Upload cannot keep up | Move closer to wifi, or pick **Data saver** in Streaming |
| "Another game is live right now" | The server runs one live game at a time | Wait for it to end, or end it from `/dev` |
| Live feed says **uncalibrated** | No calibration saved for that camera | Calibrate the end in `/dev` |
| Feed stats say `cpu` on the server | GPU not reachable from the container | See *GPU* in `DEPLOY.md` |
