# 🎤 OnePage-Karaoke

Turn a recording into a karaoke MP4 or a CDG + MP3 pair from one self-hosted web page. Start with a song, separate the vocals, sync the lyrics, and choose what the next singer will see and hear. The project began with a simple goal: sing new songs with the kids without waiting for someone else to make a karaoke version.

<img width="893" height="670" alt="OnePage-Karaoke editor and preview" src="https://github.com/user-attachments/assets/8cd1bf29-4bd3-45d1-ac5e-47dce8b47936" />

## Run with Docker Compose

Install [Docker with Compose](https://docs.docker.com/compose/install/). The supplied [docker-compose.yaml](docker-compose.yaml) requests an NVIDIA GPU; for that configuration you need a compatible GPU, its driver, and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).

```bash
git clone https://github.com/meirlazar/OnePage-Karaoke.git
cd OnePage-Karaoke
```

**CPU-only host:** Before launching, remove both `gpus: all` and the `deploy` GPU reservation from the `onepage-karaoke` service in `docker-compose.yaml`, and set `AI_DEVICE=cpu`. The app can fall back to CPU processing once it is running, but it cannot bypass a GPU requirement at container startup.

```bash
docker compose up -d --build
```

Open the **[karaoke editor](http://localhost:8002)**. Compose also starts the **[MeTube downloader](http://localhost:8001)**, which shares the `workspace/output/` directory. Allow time and network access for the first image build and model downloads. To stop the services, run `docker compose down`; projects stay on the host.

## Make your first karaoke track

1. In **Media Vault**, choose a profile (`Default` is ready to use). Under **Local Upload**, choose a file and click **Push**, or paste a URL under **Web Fetch** and click **Pull**. Only use media you have permission to process.
2. Follow **Active Jobs** while Demucs separates the vocal and instrumental stems. The app searches for timed lyrics; if none are found, Faster-Whisper transcribes the vocal stem. Wait for separation to finish before making an instrumental export.
3. Click **Load** beside the song in the Vault. Press **Play** in **Preview & Adjustments** and check whether the words light up when they are sung. Fix the text or timing in **Manage Lyrics**.
4. Choose the font, colors, effects, and resolution in the preview. In **Settings**, click **Save Project Snapshot** to keep your styling, timing, and lyric revisions for the next session.
5. Click **Create Std. Karaoke** for an instrumental video, or choose another [export](#choose-an-export). Click **Download** on the completed job. Files also remain in `workspace/output/<profile>/<project>/`.

## Sources and lyrics

**Media import:** Upload MP3, WAV, M4A, FLAC, OGG, AAC, WebM, or MP4. Web Fetch offers yt-dlp and MeTube; yt-dlp retries via MeTube for certain download failures. The project name is derived from available artist/title metadata or the filename. The pipeline packages vocal and backing MP3s as well as the separated WAV stems. For the backing MP3 it prefers subtracting the isolated vocals from the original mix, falling back to the Demucs instrumental.

**Lyric sources:** With a song loaded, use **Pull Lyrics** to compare LRCLib, syncedlyrics, and Genius results automatically, or pick a service yourself. For a Suno track, choose **Suno** and paste its song link, share link, or ID. Suno lyrics start with placeholder line timing, not word alignment. **Upload LRC** loads your own `.lrc` or `.txt` file instead. Plain text still needs timing.

**Transcription:** In **Settings**, choose `small`, `medium` (default), `large-v2`, or `large-v3`. Let Whisper detect the language or select English, Russian, Hebrew, or Spanish. Transcription uses voice activity detection and word timestamps. **Force Transcribe** in the Vault reruns the separation and lyrics pipeline for the loaded song; it still checks for synced lyrics before using Whisper.

## Edit and time the lyrics

Edits save automatically and update the canvas preview. Use a blank line to start a new phrase when words would otherwise be grouped together. The **Lyrics Revisions** arrows let you compare versions or restore an earlier one.

| If you need to… | Use |
| --- | --- |
| Time a phrase by ear | Turn on **Timing Mode**, play the song, and press **S** at each word's start. The next **S** ends the previous word; press **F** to end a word before a pause. Use **Prev** or **Next** to revisit a word, then turn timing mode off. Mobile mode has touch **START** and **END** buttons. |
| Fix a consistent early or late highlight | Select the affected words or lines, or leave nothing selected to shift the whole song. **I'm slow** moves timestamps 0.01 s earlier; **I'm fast** moves them 0.01 s later. Use **−1s** or **+1s** for larger shifts. |
| Align existing lyrics to the vocal stem | **Minor Auto-Correct** adjusts line timing by up to 2 s without rewriting the words. **Custom Auto-Correct** lets you choose the offset limit. **Major Auto-Correct** and **Safe Word-Level Sync** rebuild word timing from the alignment. **Clear All Timing** keeps the words so you can start again. |
| Keep the singer on just a few words | Select the words or lines and click **+Chorus**; use **−Chorus** to remove the marks. **Create Karaoke + Chorus** brings vocals back at those times. Without marks, the app looks for repeated lyric sections. |
| Show who sings, including overlapping parts | Mark lines **Male**, **Female**, or **Both** and use the voice toggle beside the color pickers to style each part. **None** clears the assignment. For simultaneous parts, select two or more adjacent lines and click **Tandem Group**: the lines stack, and each highlights on its own timing. **Ungroup** separates them again. |

## Preview, styling, and Track Insights

- **Listen and navigate:** Play, seek, skip five seconds, or rehearse at 0.5×, 1×, or 1.5× speed. Adjust volume and pitch (0.5–1.5×). Once the vocal stem is ready, click its waveform to seek, drag to pan, or scroll to change its vertical scale.
- **Lay out the lyrics:** Choose Scroll, Block, or Eager reveal with two, three, or four visible lines. Adjust font, size, line spacing, word padding, outline thickness, and sung/unsung colors. Use a solid color, gradient, spiral, or uploaded background image.
- **Style and animate:** Text styles are Flat, Shadow, Hard Drop, Glow, and Neon. Transitions include Fade, Pop, Slide, Zoom, Drop, Blur, 360 Rotate, Glimmer, Shake, Flip, Pulse, Sway, Skew, Stamp, and Focus. The **FX Customization** panel offers page, line, or word scope and speed controls. Choose **Bouncing Ball** to adjust its size, arc, bounce frequency, rotation, colors, and height above the words, or upload an image to replace the ball.
- **Inspect a track:** Click **Track Info** to open **Track Insights**. It estimates tempo, key and tuning, measures loudness and dynamics, and shows spectrum, stereo balance, format, and tags. When stems are available, it also estimates the singer's range and where most notes fall. Click the loudness timeline to seek. Analysis is cached; use refresh to re-analyze or **Auto-show on load** to open it for each song.
- **Arrange the workspace:** Drag, resize, or collapse panels, maximize the preview, switch between desktop and mobile layouts, or use **Reset UI** to fit the panels to your screen. The **Theme** picker changes the editor's appearance, independently of the video's styling.

## Choose an export

| Action | Output | When to use it |
| --- | --- | --- |
| **Create Std. Karaoke** | MP4 with instrumental backing | Sing the whole song yourself. |
| **Create Karaoke + Chorus** | MP4 with backing plus selected or detected chorus vocals | Keep the original singer on a refrain or response. |
| **Create Karaoke + Vocals** | MP4 with the original mix | Practice with the singer. |
| **Export CDG + MP3** | ZIP containing matching-name `.cdg` lyrics and `.mp3` audio files | Play the song on a CD+G-compatible karaoke player. It uses the instrumental when available and paginated, word-highlighted graphics rather than video effects. |
| **Export** in Media Vault | ZIP of the whole project directory | Back up the source, stems, lyrics, snapshot, and any renders together. |

For MP4, choose **Res** before rendering: 240p, 360p, 480p, 540p, 720p, 1080p, or 1440p. FFmpeg burns styled ASS subtitles into the video and can use NVIDIA NVENC or a CPU encoder. **Active Jobs** shows queue position, stage, hardware, and progress. Use **Stop** to cancel queued or running work and **Clear Inactive** to clear finished entries.

## Projects, storage, and configuration

Profiles organize the Vault; they are not user accounts. You can load, rename, remove, or export a project. With a second profile available, **Send to…** copies or moves a project between profiles. Deleting a profile moves its projects to `Default`; removing an individual project deletes its files. On startup, the app migrates older unprofiled projects into `Default`.

| Host path | What belongs there |
| --- | --- |
| `workspace/output/<profile>/<project>/` | Source media, `stems/`, backing and vocal tracks, `.lrc` lyrics, `.ass` subtitles, saved `*.proj.json` snapshots, and finished exports. |
| `fonts/` | Optional `.ttf` and `.otf` files. Compose mounts this folder read-only at `/workspace/fonts`; reload the editor to refresh the font list. |
| `workspace/frontend/themes/` | Editor theme JSON files. To generate three more from the repository root, run `bash workspace/frontend/theme_generator.sh workspace/frontend/themes 3`, then reload the editor. |
| `workspace/icons/` | Uploaded bouncing-ball images, served at `/icons/`. |

**Hardware:** Stem separation, Whisper, and rendering have independent device selectors in **Settings**. For Whisper on CUDA, the supported `WHISPER_COMPUTE_TYPE_CUDA` values are `int8_float16`, `float16`, and `float32`; the supplied Compose value of `int8` falls back to `int8_float16`.

**MeTube connection:** The backend calls `http://metube:8081`, while Compose names the service `local-metube`. To use MeTube from **Web Fetch** (including yt-dlp fallback), add this network alias under `local-metube` in `docker-compose.yaml`, then run `docker compose up -d`:

```yaml
    networks:
      default:
        aliases: [metube]
```

**Diagnostics:** If a job fails, use **Settings → Run Debugger** and **Copy Report** for syntax and job-error details. For server logs, run `docker compose logs -f onepage-karaoke`.

## Code and contributing

The [frontend](workspace/frontend/) uses HTML, CSS, vanilla JavaScript, and Canvas. The [Python 3.11 backend](workspace/backend/) runs FastAPI/Uvicorn and handles processing (PyTorch, Demucs, Faster-Whisper), track analysis, FFmpeg video rendering, and CDG encoding. Bug reports and feature requests are welcome in [Issues](https://github.com/meirlazar/OnePage-Karaoke/issues).

Released under the [MIT License](LICENSE).
