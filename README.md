# Music Assistant Alexa skill

Play a [Music Assistant](https://www.music-assistant.io/) queue on an Amazon Echo
using Home Assistant's built-in Alexa Devices and Universal Media Player
integrations. Each Echo gets a separate player. Choose music in Music Assistant
(MA), then open the skill by voice or have Home Assistant (HA) do it automatically.

This self-hosted Python service implements the Alexa AudioPlayer handoff. It
doesn't need Amazon account credentials, a custom HA integration or a new MA
provider. The playback mechanism was inspired by the
[Alexa skill prototype](https://github.com/alams154/music-assistant-alexa-skill-prototype).

## How it works

```mermaid
sequenceDiagram
    participant MA as Music Assistant
    participant HA as Home Assistant
    participant Skill as Skill backend
    participant Alexa
    participant Echo

    MA->>HA: play_media with stream URL
    HA->>Skill: POST /streams/{alias}
    Skill-->>HA: Stream staged (204)
    alt Automatic invocation
        HA->>Alexa: Send text command to open skill
    else Manual invocation
        Echo->>Alexa: Voice request to open skill
    end
    Alexa->>Skill: Signed POST /alexa with device ID
    Skill-->>Alexa: AudioPlayer.Play with HTTPS URL
    Alexa->>Echo: Play stream
    Echo->>MA: Request audio via reverse proxy
    MA-->>Echo: MP3 audio via reverse proxy
    Echo->>Alexa: Playback state changes
    Alexa->>Skill: Signed AudioPlayer events
    loop Every 2 seconds
        HA->>Skill: GET /streams
        Skill-->>HA: Playing or idle per speaker
    end
    HA-->>MA: Universal player state changes
```

1. MA's Home Assistant Media Players provider calls `play_media` on a Universal
   player. HA submits the generated stream URL to the skill's private API.
2. Opening the skill identifies the Echo by its skill-specific device ID.
   The backend verifies Alexa's signature, timestamp and skill ID, then returns
   an `AudioPlayer.Play` directive with the public HTTPS host and original
   stream path and query. The Echo fetches audio from MA through your reverse
   proxy. No audio passes through HA or the skill.
3. Alexa sends playback events. HA polls the backend every two seconds for
   the state of all speakers. Events for superseded playback tokens are ignored.

**Why the Universal player has no children:** an Echo can report idle through
Alexa Devices while skill audio is playing. It can also try to resume an expired
flow URL. Exposing stop and play_media without native pause lets MA save the
queue position, stop the Echo and issue a fresh URL on resume. The Echo and HA
show idle while the MA queue is paused. Volume and mute go to the physical Echo.

## How this differs from the prototype

Both projects use Alexa's `AudioPlayer.Play` directive to hand a stream URL to
an Echo. The [prototype](https://github.com/alams154/music-assistant-alexa-skill-prototype)
also includes tools for setting up and managing the skill. We keep the backend
small by relying on Home Assistant, Music Assistant and Amazon's developer console.

| What the prototype provides | What we use instead |
| --- | --- |
| A `/setup` wizard that creates or updates the skill, builds the interaction model and enables testing through the ASK CLI | Import the [interaction model](interaction-model.json) and manage the skill in Amazon's developer console. The container needs neither Node.js nor stored ASK CLI credentials. |
| A `/status` page that checks the skill's registration, endpoint and testing status | Check those settings in the developer console. Use container logs and HA script traces to diagnose playback. |
| A `/devices` page for pairing Echo IDs with MA player IDs | Map each Echo ID to a speaker alias in `DEVICES`. The backend reads the MA queue ID from each staged URL, so there's no second player mapping to maintain. |
| Playback through MA's Alexa player provider, which uses AlexaPy to send commands | MA's Home Assistant Media Players provider sends the URL to a Universal player. HA's Alexa Devices integration can open the skill automatically, or you can open it by voice. |
| Alexa handles pause and resume directly, with optional MA forwarding for next and previous | MA saves the queue position and supplies a fresh stream on resume. With `MA_TOKEN`, the skill can also forward voice pause and resume to MA. |
| Optional Echo Show artwork, live metadata and touch controls via Alexa Presentation Language (APL) | Use the same audio-only flow on every Echo. Browse artwork and manage the queue in MA. |
| An optional HTTP check of the rewritten stream URL before playback | Validate the URL format locally and let the Echo fetch the audio directly. Alexa reports playback failures to the skill. |

## Setup

You need an Echo, HA with [Alexa Devices](https://www.home-assistant.io/integrations/alexa_devices/)
and a working MA connection to HA, Docker Compose and an HTTPS reverse proxy.
The examples assume HA and the proxy can reach the Docker host's loopback
interface. For separate containers use a private network and the service address
`http://alexa-skill:8000` instead. The stream paths below match MA 2.11.1.

### 1. Route HTTPS

Use publicly trusted certificates on port 443. Replace these example hostnames
and allow only the listed requests. Preserve the path and query string.

| Public request | Private destination |
| --- | --- |
| `POST https://skill.example.com/alexa` | Skill service at `http://127.0.0.1:18095/alexa` |
| `GET` or `HEAD` on `https://audio.example.com` matching the pattern below | MA stream server, normally port 8097 |

```regex
^/(flow|single)/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+/(pos/[0-9]+|[a-zA-Z0-9_.-]+)/[a-zA-Z0-9_.-]+[.]mp3$
```

Keep `/streams`, the MA web interface and all other paths private. Anyone with
a valid stream URL can fetch it until MA expires it. Avoid recording full URLs
in proxy logs. The skill needs outbound HTTPS for Alexa certificate checks.

### 2. Create the skill and start the backend

In the Alexa developer console create a custom skill for the Echo's English
locale, enable Audio Player and import [interaction-model.json](interaction-model.json).
Build the model, set the HTTPS endpoint to `https://skill.example.com/alexa`,
select the matching certificate type and enable development testing on the
account linked to the Echo. Copy the skill ID.

From the repository root run:

```sh
cp .env.example .env
chmod 600 .env
openssl rand -hex 32
```

Edit `.env`. Set `SKILL_ID`, use the generated value for `API_TOKEN` and set
`STREAM_HOST` to your audio hostname without scheme or path. Leave the device
placeholder in place for discovery. Keep the real file private.

```sh
docker compose -f compose.example.yaml up -d --build
docker compose -f compose.example.yaml logs -f alexa-skill
```

Say “Alexa, open home tunes” on each Echo. Copy each verified unmapped ID from
the logs into the `DEVICES` JSON object, keyed by a unique alias such as
`speaker_one`. These IDs differ from HA device IDs. After changing `.env`, run
`docker compose -f compose.example.yaml up -d` to recreate the container.

### 3. Configure Home Assistant and MA

- Add `echo_stream_authorization: "Bearer YOUR_API_TOKEN"` to HA's
  `secrets.yaml`, substituting the same API token.
- Load [home-assistant.yaml](home-assistant.yaml) as a package or merge its
  sections into your configuration. If scripts live in `scripts.yaml`, put the
  contents of `script:` there. Replace every `media_player.example_echo` with
  the physical Alexa Devices entity. Match the invocation name in the script
  to your Alexa model. Set `invoke: false` for manual voice invocation.
- For each additional Echo, duplicate the REST sensor and Universal player.
  Change the names, unique IDs, sensor reference and physical entity. The
  sensor's JSON key and the script's `speaker` must match the alias in `DEVICES`.
- Validate and restart HA. In MA's Home Assistant Media Players provider select
  the Universal players. Use MP3 output and enable flow mode. If needed, select
  the Universal entity for volume and mute control in MA's player settings.

Start a queue in MA. With manual invocation, open the skill promptly after
each new stream is staged. Pause and resume in MA. Expect `PlaybackStarted`,
`PlaybackStopped`, then another `PlaybackStarted` with a new MA stream.
Buffering can affect the exact resume position. Live radio rejoins live.

### Optional voice queue controls

For voice pause, resume, next and previous, set `MA_TOKEN` to an MA access token
with queue control and set `MA_URL` to the HTTP or HTTPS base URL reachable
from Docker (normally port 8095). Keep credentials out of the URL. The backend
validates these settings at startup. Recreate the container. Automatic invocation
lets HA open the replacement stream hands-free. Without this token, voice pause
stops the audio and you resume from MA. The Compose example includes the client.
Set the build argument `QUEUE` to `"false"` and rebuild to omit it.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Skill rejects requests | Check HTTPS routing, skill ID, server clock and outbound certificate access. Use a physical Echo for device mapping. |
| No automatic launch | Inspect HA's script trace. Staging must return 204. A 401 means the bearer token differs, 404 means an unknown alias, and 400 means an unsupported URL. A null device ID usually means the physical entity is wrong. |
| Alexa reports PlaybackFailed | Check the skill log for the error type. Verify direct HTTPS access to the MP3 route without redirects or login pages. Start fresh playback in MA. Old session URLs can return 404. |
| HA state lags or becomes unavailable | Compare Alexa event timestamps with the REST sensor history. Check HA's REST logs for timeouts and confirm it can reach the private endpoint. Check the sensor entity ID in the state template. |
| Resume fails | Remove inherited play/pause commands and reload the MA provider. Check for a fresh HA script run and MA flow stream. For voice control, check MA token permissions and connectivity. |

The private API accepts `POST /streams/{alias}` with JSON `{"url":"..."}` and
returns per-speaker output states from `GET /streams`. Both require
`Authorization: Bearer <API_TOKEN>`. Run one worker. State lives in memory, so
start a fresh queue after a restart. Only MP3 queue URLs are supported.

## Development

With Python 3.13 and uv, run these checks from the repository root.

```sh
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked ty check
uv run --locked python -m unittest
```

Use `uv run ruff format` to apply formatting. The development environment includes
the optional queue client so ty checks that integration too. Tests simulate
Alexa events and queue commands. The lockfile pins an upstream oscrypto fix for
OpenSSL version detection in the official ASK request verifier's dependencies.

CI runs these checks and builds both Docker variants on pull requests and
pushes to main. Dependabot checks uv, Docker and GitHub Actions weekly.

## License

[MIT](LICENSE)
