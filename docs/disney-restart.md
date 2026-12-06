# Disney+ restart from the beginning

Deployment follow-up, December 5, 2026: the user installed commit `5434a9f` on the
server and restarted it. Their configuration check reported
`restart_enabled: False`, explaining why the new restart stage did not run.
Instructions to back up the protected configuration, enable the flag and restart
have been supplied. Actual activation and automatic end-to-end TV acceptance
remain unconfirmed. The simultaneous Alexa skill-response error is being
investigated separately; see [safe stage diagnostics](alexa-setup.md#diagnosing-a-skill-response-error).

The user separately requested implementation after testing the individual
actions on Coco. The manual evidence below remains distinct from automatic
acceptance of the deployed implementation.

## Device evidence

The existing Disney+ deep link with `startTime=0` can resume saved progress.
Selecting Restart on Coco's details page through ADB returned to the beginning,
but Back after a Movie Magic deep link returned to the Disney+ main menu. The
details-page approach therefore did not provide the required navigation path.

The user verified the player path: Up reveals playback controls; another Up
focuses Restart. Controls disappear quickly while playing, and the initial XML
captures missed them. Up, Up, then explicit Pause kept Restart focused. The fresh
paused capture identified `playbackRoot`, `topBarTitle` equal to Coco,
`videoView` reporting `paused`, `currentTimeTextView` at 5:05, and exactly one
focused, enabled, clickable, focusable `restartButton` labelled Restart. Select
returned to the beginning while remaining paused; explicit Play started the
opening. These are user-observed actions on Coco with the current app/device,
not evidence of the complete new implementation working automatically on all movies.

## Code and boundaries

- `MovieService.restart_title_for_id()` supplies a unique canonical title for
  backend catalog IDs. Duplicate IDs, conflicting normalized titles, missing or
  invalid titles and IDs absent from the catalog supply no restart identity.
  Aliases never substitute for the on-screen title. Legacy catalogs still work;
  this feature neither migrates nor rewrites catalog data.
- `PlaybackService` captures that identity at admission and coordinates restart
  after the existing launch/profile helper returns. Its reservation remains held
  until restart finishes or stops. Both legacy/iPad and asynchronous API/Alexa
  launches use this path. Existing request deduplication covers the whole job.
- `services/disney_restart.py` parses bounded, fresh XML and recognizes the player,
  title, state label, focus and timer. It rejects malformed/oversized/entity XML,
  mixed packages, sibling overlays and duplicate identifying nodes. It performs
  no device operations and matches the canonical title exactly, apart from
  leading/trailing whitespace.
- `FireTVService.restart_movie()` owns all fixed ADB operations. It waits for the
  known player, sends Up, waits one second locally, sends Up, then explicit Pause.
  It freshly verifies the intended title, paused state, timer and focused Restart
  before Select. It then requires a fresh same-title paused player with a timer
  between zero and two seconds before explicit Play. If Restart is already
  focused on the intended player, it can omit navigation and pause only if needed.

The hidden player has no title. The initial Up/Up/Pause sequence is allowed only
on the captured hidden, playing Disney+ player shape after launch delivery; title
verification follows before selecting Restart. If that reveals a different title,
the helper stops, potentially leaving that player paused. No other navigation,
coordinate tapping, PIN/login interaction or guessed Select is allowed. Avoid
using the remote or another controller while the short sequence runs; a capture
and the next input cannot be atomic with an independent remote.

## Timing and failure behavior

The flag adds one separate **15-second absolute restart window** after launch and
profile handling. This deliberately extends total job occupancy: the new API can
occupy the command slot for up to 30 seconds (15 launch/profile + 15 restart).
The default-off path keeps its existing limits. Legacy launch/reconnect timeouts
remain unchanged, followed by the existing bounded profile helper and, when
enabled, this additional 15-second stage. Its synchronous HTTP request can take
longer; review deployed HTTP timeouts before activation.

UI inspection may use the remaining restart window, including silent reads.
Key events retain the configured ADB inactivity timeout within that same absolute
deadline. Output is capped at 64 KiB. Every probe uses a generated unique TV file
and removes that file. A timed-out dump may finish cleanup later, but contains no
key events. Navigation begins only with at least eight seconds remaining; this
is an admission margin, not a guarantee of completion. Each input stage runs
once. The one-second delay is local so no delayed remote command chain continues
with later keys after a transport timeout.

Unknown UI, wrong focus/title, missing timers, command error output, transport
errors and deadline exhaustion stop the sequence. Completed nonzero timer reads
after Select may be polled within the deadline, but Select is never repeated and
Play requires paused zero. No timed-out inspection or uncertain input is
automatically retried. A failure after Pause/Select can leave the movie paused;
inspect the TV and use the remote. The helper never relaunches or sends a
speculative recovery Play. A title spelling mismatch requires a separately
reviewed catalog/mapping decision, rather than fuzzy matching or changing keys.

Logs distinguish `skipped`, `unconfirmed` and `play_sent`, with a fixed reason,
stage and elapsed time. They contain no raw XML, title, provider ID or exception
message. `play_sent` means paused-at-beginning UI evidence followed by Play command
delivery; it does not prove actual playback. API status and Alexa speech retain
their existing acceptance/launch-delivery meaning and unknown playback evidence.
Restart failure never changes an already-delivered launch into a failed launch.
Legacy valid IDs outside the catalog still launch, with restart skipped.

The enhanced tablet controller waits up to 35 seconds rather than 20, covering
the maximum new job plus HTTP margin. It still sends one POST and uses read-only
polling/recovery. The legacy grid's interaction and layout are preserved.

## Activation and rollback

The source default is off. During a separately approved production rollout only,
enable the following in the protected server configuration:

```dotenv
DISNEY_RESTART_ENABLED=true
```

Install reviewed source using the household's existing backup/preflight process,
validate with mocked tests, and restart only under explicit approval. Preserve
the catalog, authorized ADB identity, credentials, network policy and one Gunicorn
worker. No new endpoint, Alexa model, DNS change or migration is required. Do not
use deploy.sh or a hard reset as verification.

Acceptance must cover Coco plus another catalog movie with saved progress,
ordinary iPad and Alexa launches, an already-at-beginning movie, and a cold start
with the profile picker. Record the new automatic sequence separately from the
manual evidence above. Check observed beginning/playback against sanitized stage
logs; confirm failures never trigger repeated Select/launch or speculative Play.
Capture the post-Select paused-zero screen if its shape differs from the fixtures.
Verify unavailable/PIN/login screens and title mismatches fail closed. Review
end-to-end time against the new window and existing production HTTP timeouts.

To disable, set `DISNEY_RESTART_ENABLED=false` and restart during an approved
change. Source rollback restores only backed-up affected files, including the
tablet script/template together; preserve catalog edits and protected settings.

## Verification

Local Windows verification, December 5, 2026:

- `.venv/python.exe -B -m pytest -q -p no:cacheprovider`: **455 passed,
  11 skipped, 25 upstream SDK warnings in 10.96s**, with isolated loopback access.
  The initial sandboxed baseline had two blocked loopback socket failures. An
  intermediate run found the old script-version assertion; the assertion was
  updated to match the cache-busted script and the complete final run passed.
- `node --test tests/tablet.test.cjs`: **20 passed**, including a 30-second
  restart job completing without uncertainty or a second POST.
- `node --test tests/ui/tablet.spec.cjs`: **14 passed** using installed Playwright
  and headless Chrome. Checks included 768x1024 portrait and 1024x768 landscape,
  smaller viewports, touch, keyboard/focus, 200% text and AA contrast. The delayed
  response case now verifies the 35-second limit.
- Offline checks against both supplied paused-player captures and the hidden
  playing capture matched the expected title/state/focus evidence. No real ADB
  commands or production services were used for implementation verification.

Tests use synthetic equivalents of the supplied XML and fake ADB only. They cover
recognition/ambiguity, deadline exhaustion, every interrupted input stage, no
Select on incorrect title/focus, no Play before paused zero, both launch paths,
legacy pass-through, concurrent admission, idempotency and logging redaction.
The new recognizer is also checked offline against the supplied real captures;
those full private captures are not checked into source control.

The tablet timing change requires the existing controller and headless browser
checks: keyboard focus, one-touch launch, rapid taps, persistent status feedback,
touch cancellation, 200% text, reduced motion, AA contrast and portrait/landscape
tablet layouts. Chromium emulation is not physical iPad Safari or VoiceOver
acceptance. Physical checks remain part of approved rollout.
