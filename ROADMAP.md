# Roadmap

Larger work that shouldn't be done in passing. Remove an item when it ships.

- **Animated album artwork downloads.** Optionally fetch matching animated covers and save one
  video per album alongside the audio. Keep static artwork for tags and fallback, select a
  suitable resolution within a configurable size limit, and let imports finish when artwork
  is unavailable. Evaluate source access and reuse terms before choosing a provider.
- **Share links on request.** Keep library search read-only; create a public Navidrome share only
  after the user chooses to share an entry.
- **Scan completion feedback.** Track Navidrome scan status after requesting a scan, report
  completion or failure, and distinguish a scan request from a release appearing in the catalogue.
- **Release folders without audio.** Remove the whole release folder when its last audio
  file is deleted and only artwork, lyrics or other known sidecar files remain. Cover tracks
  in disc subfolders and preserve releases that still contain audio. Save artwork only after
  audio is in the library so failed or cancelled downloads and imports leave no cover-only
  folders. Add a cleanup preview for existing folders and require confirmation before deleting
  them. Refresh the library and shares after cleanup.
- **Soulseek messages in Telegram.** Notify authorised users of new slskd private messages
  in their private bot chat. Show the sender and message, and let the user reply to the
  matching Soulseek conversation with a Telegram reply. Keep forwarding opt-in and deduplicate
  notifications across restarts. Confirm delivery or report a failed send.
