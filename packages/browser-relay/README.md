# OMP Browser Relay (fork)

The bundled extension connects to omp's loopback WebSocket relay using the existing Chrome permissions. It does not install a native messaging host, restart Chrome, or ship upstream's new side panel and page overlay.

1. Run `omp browser-relay install` to write the bundled extension. In Chrome, open `chrome://extensions`, enable Developer mode, and choose **Load unpacked** with the printed folder. The command does not edit Chrome profiles.
2. Use `app: "relay"` on an individual Eval browser open. Set `browser.relay` only if you want the relay as the default in that profile. Explicit choices override the default.
3. The local relay starts on demand; a manually started relay is left alone. The extension's badge shows **on** when connected.

Without `target`, omp owns the tab it opens in the background. With `target`, it borrows the specified tab and leaves it open when released. Screenshots do not intentionally focus the tab. Chrome can refuse a debugger while another extension's UI is present. OMP does not hide that UI; dismiss it normally before retrying the same tab. Unrelated tabs stay untouched.

The relay binds loopback. Do not expose it publicly. This fork does not request Chrome downloads or scripting permissions; use managed Chromium for per-tab download tracking. Update the CLI and extension together, after active browser work.

Run `bun run build` in this package to produce the extension ZIP and regenerate the CLI bundle. The CLI bundle uses upstream's stamped archive format, but it contains only the existing relay worker, options, manifest and license.
