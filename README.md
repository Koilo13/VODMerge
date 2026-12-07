# VODMerge

Watch a full Twitch VOD with **Twitch chat on the side** – and with the sound that Twitch muted
brought back from the YouTube upload.

- Video and chat come from Twitch, so nothing is cut and chat is always in sync
- Muted parts get their sound from the YouTube VOD; parts YouTube cut out are detected automatically
- Parts that are muted on Twitch **and** cut from YouTube stay silent (there is no sound for them anywhere)

Windows 10/11 only.

## Download

Get **VODMerge.exe** from the [latest release](../../releases/latest) (under *Assets*).

Windows may show "Windows protected your PC" because the app isn't signed (signing costs money).
Click **More info → Run anyway**. The app is built automatically by GitHub from the code in this
repository – you can check the build log under the *Actions* tab.

## How to use

1. Open **VODMerge.exe**. The first time, it downloads the free tools it needs (about 250 MB).
2. Paste the **Twitch VOD link** and the **YouTube VOD link** of the same stream and press **Start**.
3. Wait – a long stream takes roughly an hour or more. You get a pop-up when it's ready.
4. Select the stream in the list and press **Watch**
   (or **Watch (chat on video)** for fullscreen with chat on top of the stream).

You can press **Stop** anytime; press **Start** later with the same links to continue.
**Free up space** deletes the original downloads after processing (the stream stays watchable).
A 9.5 h stream needs about 30 GB while processing.

**Age-restricted YouTube VODs:** install Firefox, log in to YouTube there, close Firefox,
then press Start again – the app uses that login automatically.

**Something suddenly stopped working?** Press **Update tools** – Twitch and YouTube change things
regularly and the tools get fixed quickly.

Player keys: Space = pause, arrows = skip, 9 / 0 = volume, F = fullscreen.

Please only use this for watching on your own PC – don't re-upload the results.

## Credits

VODMerge downloads and uses these free, open-source tools (they are not included in this repository):
[yt-dlp](https://github.com/yt-dlp/yt-dlp),
[FFmpeg](https://ffmpeg.org) ([builds by BtbN](https://github.com/BtbN/FFmpeg-Builds)),
[Deno](https://deno.com),
[TwitchDownloader](https://github.com/lay295/TwitchDownloader),
[mpv](https://mpv.io) ([builds by shinchiro](https://github.com/shinchiro/mpv-winbuild-cmake)),
[7-Zip](https://www.7-zip.org).
