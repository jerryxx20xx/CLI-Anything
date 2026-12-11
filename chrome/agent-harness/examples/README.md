# Examples

| File | What it shows | Try it |
|------|---------------|--------|
| `scripts/read-and-capture.json` | open, assert, extract with `js.run`, screenshot + PDF | `cli-anything-chrome script run scripts/read-and-capture.json --auto-start` |
| `scripts/login-and-save-session.yaml` | form login with a secret from the environment, then `cookie.export` | see the comment at the top of the file (needs `pip install pyyaml`) |
| `scripts/watch-for-change.json` | monitoring: exit code 1 when a value stops matching | `cli-anything-chrome script run scripts/watch-for-change.json --auto-start --repeat 0 --every 300` |
| `userscripts/hide-overlays.js` | auto-run script that removes cookie banners | `cli-anything-chrome autorun add userscripts/hide-overlays.js --match "https://*/*"` |
| `userscripts/record-errors.js` | auto-run script at `--run-at start` that records page errors | `cli-anything-chrome autorun add userscripts/record-errors.js --run-at start` |
| `api_client.py` | calling the HTTP API from Python (standard library only) | `cli-anything-chrome serve --auto-start`, then `python3 api_client.py https://example.com/` |

Override script variables with `-v name=value`, for example
`-v url=https://your.site/ -v expect="Your heading"`.
