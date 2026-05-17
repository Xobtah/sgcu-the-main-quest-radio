#!/usr/bin/liquidsoap
# =============================================================================
#   Web Radio - LiquidSoap 2.2.5
#   Architecture:
#     - Music + jingles + IDs are auto-programmed
#     - request.queue receives requests pushed via telnet (from the API)
#     - Live DJ can take over via input.harbor on port 8005
#     - Two Icecast outputs (HQ MP3 + LQ Ogg) + hourly disk archive
#     - Telnet on 1234 exposes custom server commands consumed by the API
# =============================================================================

# -----------------------------------------------------------------------------
# Logging & servers
# -----------------------------------------------------------------------------
# Permit running as root inside the container. Required because the bind-mounted
# /radio/state must be writable by liquidsoap regardless of host UID. Inside
# a network-isolated container with no exposed surface beyond /live, this is fine.
settings.init.allow_root.set(true)

settings.log.level.set(3)
settings.log.stdout.set(true)

# Telnet server: bind on all interfaces so the API container can reach it.
# Inside the docker network, only the API can talk to it.
settings.server.telnet.set(true)
settings.server.telnet.bind_addr.set("0.0.0.0")
settings.server.telnet.port.set(1234)

# Harbor (used by input.harbor for live DJ ingest)
settings.harbor.bind_addrs.set(["0.0.0.0"])

# -----------------------------------------------------------------------------
# Paths
# -----------------------------------------------------------------------------
music_dir    = "/radio/music"
jingles_dir  = "/radio/jingles"
ids_dir      = "/radio/ids"
state_dir    = "/radio/state"
np_file      = "#{state_dir}/now_playing.json"

# State dir is created on demand by output.file when the recorder rolls.

# -----------------------------------------------------------------------------
# Music library
# -----------------------------------------------------------------------------
music = playlist(
  id="music",
  mode="randomize",
  reload_mode="watch",
  music_dir
)

# Apply ReplayGain so loudness is consistent across files.
# Files without replaygain tags simply pass through at 0 dB.
enable_replaygain_metadata()
music = amplify(override="replaygain_track_gain", 1., music)

# -----------------------------------------------------------------------------
# Jingles
# -----------------------------------------------------------------------------
jingles = playlist(
  id="jingles",
  mode="random",
  reload_mode="watch",
  jingles_dir
)

# -----------------------------------------------------------------------------
# Station IDs (every ~30 min)
# -----------------------------------------------------------------------------
# delay() makes a source unavailable for N seconds after each track ends.
# Combined with fallback below, this means an ID drops in roughly every 30 min.
ids_pl = playlist(
  id="ids_pl",
  mode="random",
  reload_mode="watch",
  ids_dir
)
ids = delay(1800., ids_pl)

# -----------------------------------------------------------------------------
# Request queue (filled by the API via telnet)
# -----------------------------------------------------------------------------
requests = request.queue(id="requests")

# -----------------------------------------------------------------------------
# Programming chain
# -----------------------------------------------------------------------------
# Priority: requests interrupt music as soon as they arrive.
core = fallback(
  id="core",
  track_sensitive=false,
  [requests, music]
)

# A jingle every ~4 tracks. weights MUST match source count (one weight per source).
with_jingles = rotate(
  id="with_jingles",
  weights=[4, 1],
  [core, jingles]
)

# Station IDs preempt every ~30 min.
programmed = fallback(
  id="programmed",
  track_sensitive=false,
  [ids, with_jingles]
)

# -----------------------------------------------------------------------------
# Live DJ takeover via Icecast harbor input
# -----------------------------------------------------------------------------
# Connect with Mixxx/BUTT to host:8005 mount /live, user "source", password djpass.
# When connected, the live stream takes priority. When disconnected, programmed audio resumes.
live = input.harbor(
  id="live",
  port=8005,
  password="djpass",
  buffer=5.,
  max=10.,
  "live"
)

main = fallback(
  id="main",
  track_sensitive=false,
  [live, programmed]
)

# -----------------------------------------------------------------------------
# Crossfade
# -----------------------------------------------------------------------------
main = crossfade(
  id="main_xf",
  duration=3.,
  smart=true,
  main
)

# -----------------------------------------------------------------------------
# Broadcast-style loudness chain: gentle compressor -> normalize -> brick-wall limit
# -----------------------------------------------------------------------------
main = compress(
  attack=100.,
  release=200.,
  threshold=-15.,
  ratio=3.,
  knee=2.,
  main
)
main = normalize(target=-14., main)
main = limit(threshold=-1., attack=20., release=50., main)

# -----------------------------------------------------------------------------
# Safety net: if everything fails, output silence (stream stays alive)
# -----------------------------------------------------------------------------
radio = mksafe(main)

# =============================================================================
#                         METADATA / STATE
# =============================================================================

# Track history kept in memory and serialized to disk on each change.
history = ref([])
max_history = 100

def write_now_playing(m) =
  now = {
    timestamp = time(),
    artist    = m["artist"],
    title     = m["title"],
    album     = m["album"],
    genre     = m["genre"],
    source    = m["source"],
    filename  = m["filename"],
    on_air    = m["on_air"]
  }
  hist = list.add(now, history())
  hist = if list.length(hist) > max_history then list.prefix(max_history, hist) else hist end
  history.set(hist)
  payload = json.stringify({ now = now, history = hist })
  ignore(file.write(data=payload, np_file))
end
radio.on_track(write_now_playing)

# =============================================================================
#                         SKIP-GENRE LOGIC
# =============================================================================
# When the API calls `skip_genre`, we record the current genre and keep skipping
# tracks until a track with a different genre starts.

skipping_genre = ref(false)
target_genre   = ref("")
skip_count     = ref(0)
max_consecutive_skips = 20

def genre_skip_check(m) =
  if skipping_genre() then
    g = m["genre"]
    same = (g != "") and (string.case(lower=true, g) == string.case(lower=true, target_genre()))
    if same and skip_count() < max_consecutive_skips then
      skip_count.set(skip_count() + 1)
      radio.skip()
    else
      skipping_genre.set(false)
      skip_count.set(0)
    end
  end
end
radio.on_track(genre_skip_check)

# =============================================================================
#                         CUSTOM SERVER COMMANDS (telnet)
# =============================================================================

server.register(
  "now",
  description="Return current track + recent history as JSON.",
  fun(_) -> begin
    if file.exists(np_file) then file.contents(np_file) else "{}" end
  end
)

server.register(
  "skip",
  description="Skip the currently playing track.",
  fun(_) -> begin
    radio.skip()
    "OK"
  end
)

server.register(
  "skip_genre",
  description="Skip current track and any subsequent tracks of the same genre.",
  fun(_) -> begin
    m = radio.last_metadata()
    if null.defined(m) then
      meta = null.get(m)
      g = meta["genre"]
      if g == "" then
        "ERROR no genre metadata on current track"
      else
        target_genre.set(g)
        skipping_genre.set(true)
        skip_count.set(0)
        radio.skip()
        "OK skipping genre: #{g}"
      end
    else
      "ERROR no current track"
    end
  end
)

# Note: playlists auto-register `<id>.reload`, `<id>.skip`, and `<id>.uri`
# as telnet server commands. The API calls `music.reload`, `jingles.reload`,
# and `ids_pl.reload` directly — no custom command needed here.

server.register(
  "radio_uptime",
  description="Return liquidsoap uptime as seconds since start.",
  fun(_) -> begin
    string_of(time())
  end
)

# Note: the request.queue also auto-registers these telnet commands:
#   requests.push <uri>     - enqueue a request, returns request id
#   requests.queue          - list pending request ids
#   requests.consider <id>  - prioritize this request next
# The API uses these directly.

# =============================================================================
#                         ICECAST OUTPUTS
# =============================================================================
# Icecast source password.
# This MUST match ICECAST_SOURCE_PASSWORD in your .env / docker-compose.yml.
# Both default to "sourcepass" — change in both places when you rotate it.
source_pw = "sourcepass"

# Main HQ stream
output.icecast(
  %mp3(bitrate=192, stereo=true),
  id="out_mp3_hq",
  host="icecast",
  port=8000,
  password=source_pw,
  mount="/radio.mp3",
  name="My Web Radio",
  description="Self-hosted team radio",
  genre="Various",
  url="http://radio.local",
  send_icy_metadata=true,
  encoding="UTF-8",
  radio
)

# Low-bandwidth Ogg stream (mobile / hotspot)
output.icecast(
  %vorbis(quality=0.3),
  id="out_ogg_lq",
  host="icecast",
  port=8000,
  password=source_pw,
  mount="/radio_low.ogg",
  name="My Web Radio (Low)",
  description="Low-bandwidth stream",
  genre="Various",
  send_icy_metadata=true,
  encoding="UTF-8",
  radio
)

# =============================================================================
#                         HOURLY DISK ARCHIVE
# =============================================================================
# A new file is opened every hour at xx:00, named YYYY-MM-DD/HH.mp3.
# Set fallible=true so a recording failure never kills the live stream.
output.file(
  %mp3(bitrate=128, stereo=true),
  id="recorder",
  reopen_when={0m},
  fallible=true,
  "#{state_dir}/archive/%Y-%m-%d/%H.mp3",
  radio
)

