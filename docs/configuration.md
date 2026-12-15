# Configuration reference

`config.py` is the single place that resolves configuration, from three layers
in order of precedence:

1. **Environment variables** — `.env.example` documents every one. Load them
   however you like: a `.env` sourced into the shell, systemd's
   `EnvironmentFile=`, or real exported variables.
2. **`config.json`** — written by the browser setup wizard (`/setup`). Path from
   `CONFIG_FILE`; default `./config.json`, or
   `/etc/homelab-galaxy-dashboard/config.json` when that exists (the installer
   sets it). Same keys as the environment, lower case, grouped by section
   (the section ids and keys are the `SECTIONS` table in `config.py`):

   ```json
   {"pve": [{"name": "pve1", "url": "https://10.0.0.10:8006", "token": "..."}],
    "pve_settings": {"verify_tls": false},
    "zabbix": {"url": "", "user": "", "pass": ""},
    "ui": {"brand": "GALAXY", "domain": "", "wan_label": "ISP",
           "node_accents": {"pve1": "#5ad7ff"}, "palette": {}, "categories": {"ai": ["ollama", "immich"]}},
    "features": {"doom": true, "lights": false}}
   ```

   A list section (`pve`, `ollama`, `snmp`, `svc`, `fleet`, `gpux`, `aisrv`) is a JSON
   array; its section-level fields live under `<id>_settings`. The file may
   hold credentials, so the wizard writes it mode `0600`.
3. **Defaults** in the `SECTIONS` table.

```bash
cp .env.example .env
$EDITOR .env
set -a; . ./.env; set +a
python3 app.py
```

Three start-up outcomes:

| State | What happens |
|---|---|
| Nothing configured | The app starts, prints `[setup] token: ...`, and `/` redirects to `/setup`. No pollers run until something is saved and applied. |
| Partially configured (e.g. `ZBX_URL` without `ZBX_PASS`) | Prints exactly what is wrong and exits non-zero rather than starting into a half-broken scene. |
| `DEMO=1` | Serves everything from `demo/fixtures/`; no validation, no pollers, no network. |

Variables marked **reserved** below are read by `config.py` but not yet applied
by the pollers; the tables state the actual current behaviour in each case.

## The setup wizard

`GET /setup` renders the page; `/api/setup/*` is the API it uses
(`schema`, `config`, `test`, `apply` — see `docs/contracts.md`). Every API call
carries `X-Setup-Token`:

- `SETUP_TOKEN` if set; otherwise generated at first start, printed on the
  console and stored next to `config.json` as `setup-token` (`0600`). Under
  systemd: `journalctl -u homelab-dashboard | grep '\[setup\] token'`.
- `SETUP_UI=false` disables both the page and the API.

The wizard shows which values come from the environment (those win and cannot
be changed from the browser). **Save** writes `config.json`; **Apply**
re-executes the process (`os.execv`, same PID) so the pollers start with the
new configuration. Connection tests actually try the backend (Proxmox
`/api2/json/version` + node list, Zabbix `apiinfo.version` + login + host
count, UniFi login + client count, Frigate `/api/stats`, Ollama `/api/tags`,
Prometheus `/-/ready`, Emby `/System/Info`, one real SNMP poll per listed
device that names which of timeout / authentication / no-such-object happened,
a plain GET for the rest) and never log the credential.

## Indexed lists

Anything that can occur more than once is declared with contiguous indexed
variables starting at `0`. Resolution stops at the first gap, so numbering must
not skip:

```ini
SVC_0_NAME=grafana
SVC_0_CATEGORY=monitor
SVC_0_URL=http://10.0.0.50:3000/api/health

SVC_1_NAME=jellyfin
SVC_1_CATEGORY=media
SVC_1_URL=http://10.0.0.80:8096/System/Info/Public
```

An indexed list set in the environment replaces the whole list from
`config.json` (lists are not merged item by item).

## Reference

### Modes and files

| Variable | Default | Meaning |
|---|---|---|
| `DEMO` | `false` | Fixture mode. Skips validation and pollers; every route answers from `demo/fixtures/`. |
| `DEMO_ADDONS` | `false` | Load `addons/` in demo mode too. |
| `SETUP_UI` | `true` | Serve `/setup` and `/api/setup/*`. |
| `SETUP_TOKEN` | *generated* | Gate for the setup API. |
| `CONFIG_FILE` | `./config.json` | The wizard's file (`/etc/homelab-galaxy-dashboard/config.json` when that exists). |
| `DATA_DIR` | cwd | History DB, `.mode.json` (display mode), `.inventory.json` (last-good node discovery). |

### Brand & screens

| Variable | Default | Meaning |
|---|---|---|
| `BRAND` | `GALAXY` | Big word on both screens. |
| `DOMAIN` | *empty* | Printed under the brand. |
| `TAGLINE` | `live topology · flows · telemetry` | |
| `WAN_LABEL` | `ISP` | Internet-edge label when UniFi reports no ISP name. |
| `UI_PALETTE` | `{}` | JSON: colour per category, merged over the defaults (`ai media network monitor web infra stopped`). |
| `UI_CATEGORIES` | `{}` | JSON: guest-name keywords per category, merged over the defaults. New keys add categories. |
| `UI_NODE_ACCENTS` | `{}` | JSON: galaxy colour per node name. Unset nodes get cyan, amber, violet, green, rose, gold by index. |
| `UI_NODE_LABELS` | `{}` | JSON: label per node name (default: the name, upper-cased). |

### Proxmox — required

| Variable | Default | Meaning |
|---|---|---|
| `PVE_<n>_NAME` | — | Node name as Proxmox knows it. Every endpoint is also asked `/api2/json/nodes`, so a clustered endpoint contributes all its nodes and a typo here is logged. |
| `PVE_<n>_URL` | — | e.g. `https://10.0.0.10:8006` |
| `PVE_<n>_TOKEN` | — | `user@realm!tokenid=secret` |
| `PVE_<n>_LABEL` / `PVE_<n>_ACCENT` | — | Per-node label / colour (also `UI_NODE_*`). |
| `PVE_VERIFY_TLS` | `false` | **Reserved — not yet applied.** All backend requests skip TLS verification. |

### Zabbix / UniFi / Frigate / Grafana / Prometheus

| Variable | Default | Meaning |
|---|---|---|
| `ZBX_URL`, `ZBX_USER`, `ZBX_PASS` | *unset* | Full path to `api_jsonrpc.php`; user/pass required if the URL is set. |
| `UNIFI_URL`, `UNIFI_USER`, `UNIFI_PASS` | *unset* | Controller base URL; a local read-only account. |
| `UNIFI_SITE` | `default` | Site id used in every controller path. |
| `FRIGATE_URL` | *unset* | NVR base URL. Enables camera satellites, `/cam/<name>.jpg`, the showtime detector panel and `features.cameras`. |
| `NP_NVR_IP` | *empty* | A camera NVR on another site, drawn as an external topology node. |
| `GRAFANA_URL` / `GRAFANA_TOKEN` | *unset* | Up/down plus dashboard count. |
| `PROM_URL` | *unset* | Prometheus base URL: node-exporter temperatures, the telemetry panel, `/api/prom`. |
| `UPS_METRIC_PREFIX` | *empty* | Name prefix of the UPS gauges in Prometheus (for example `ups_`). Puts the rack UPS on the Power stop and serves `/api/ups`. Empty = no UPS. |

### Ollama

| Variable | Default | Meaning |
|---|---|---|
| `OLLAMA_<n>_NAME` / `OLLAMA_<n>_URL` | — | Indexed instances for the showtime panel (loaded models, VRAM, busy). |
| `OLLAMA_<n>_GPUS` | *empty* | Local NVML GPU indexes the instance runs on, comma separated. |
| `OLLAMA_<n>_LABEL` | *empty* | GPU label printed next to it. |
| `OLLAMA_URL` | first instance | The chat relay's Ollama (`/api/chat`). |
| `OLLAMA_MODEL` | `qwen2.5:7b` | Model name sent to `/api/generate`. |

### Topology & probing

| Variable | Default | Meaning |
|---|---|---|
| `NETMAP_URL` | *unset* | External SNMP topology JSON (LibreNMS). See `data-sources.md`. |
| `NTOPNG_URL`, `NTOPNG_USER`, `NTOPNG_PASS` | *unset* / `admin` | ntopng for flow arcs; password required if the URL is set. |
| `NTOPNG_IFNAME` | `vmbr0` | Capture interface resolved to an ntopng interface id. |
| `NTOPNG_IFID` | `0` | Fallback id when the name cannot be resolved (`0` = none). |
| `ENABLE_PROBE` | `false` | fping RTT/jitter/loss per node plus a subnet sweep for hosts nothing else lists. Needs `fping`. |
| `SNMP_<n>_HOST` | — | A managed switch or router to poll directly (indexed list; see `data-sources.md`). Needs `pip install pysnmp`. |
| `SNMP_<n>_NAME` | *empty* | Label printed instead of its `sysName`. |
| `SNMP_<n>_VERSION` | `2c` | `2c` or `3`. |
| `SNMP_<n>_COMMUNITY` | *empty* | v2c read-only community. **Secret.** Required for v2c. |
| `SNMP_<n>_USER` | *empty* | v3 user. Required for v3. |
| `SNMP_<n>_AUTH_PROTO` / `SNMP_<n>_AUTH_PASS` | `sha` / *empty* | v3 auth: `none`, `md5`, `sha`, `sha224`, `sha256`, `sha384`, `sha512`. The passphrase is a **secret**. |
| `SNMP_<n>_PRIV_PROTO` / `SNMP_<n>_PRIV_PASS` | `none` / *empty* | v3 privacy: `none`, `des`, `3des`, `aes`, `aes192`, `aes256`. Needs an auth protocol too, and `pip install cryptography`. The passphrase is a **secret**. |
| `SNMP_<n>_PORT` | `161` | |
| `SNMP_<n>_ROLE` | `switch` | `switch`, `router`, `gateway`, `ap`. A `gateway` is drawn as the first hop inside the internet edge; the rest are placed by LLDP/CDP. |
| `SNMP_POLL_S` | `30` | Counter/status poll interval. Structure and neighbours refresh every 5 min. |
| `NP_CERT_HOSTS` | *empty* | Comma-separated `host[:port]` list for TLS expiry. |
| `TOPOLOGY_CLIENT_OVERRIDES` | `[]` | JSON list of `{"mac", "alt_macs": [], "ip", "cat", "label"}`. `alt_macs` merge a multi-NIC machine into one node. |
| `TOPOLOGY_ALIASES` | `{}` | JSON: UniFi device name → what the screens print. |
| `TOPOLOGY_CLIENT_CAP` | `120` | Anonymous idle wireless clients beyond the busiest N may be dropped. Named/wired clients never are. |

### The internet edge, security, audience

| Variable | Default | Meaning |
|---|---|---|
| `CLOUDFLARED_METRICS_URL` | *unset* | cloudflared's Prometheus endpoint → `edge.cloudflare`. |
| `CROWDSEC_EXPORT_URL` | *unset* | Base URL of `alerts.json` / `decisions.json` (`deploy/edge/`) → `edge.crowdsec` and the threat timeline. |
| `AKVORADO_URL` | *unset* | Akvorado console → `external`. |
| `SECMON_URL` | *unset* | A findings API → `edge.secmon` and the threat level. |
| `SECMON_TZ` | `UTC` | IANA zone for naive timestamps in its findings. |
| `CF_API_TOKEN`, `CF_ZONE_ID` | *unset* | Cloudflare zone analytics (real unique visitors) → `edge.audience`. Both required together. |
| `AUDIENCE_URL` | *unset* | `audience.json` from the origin log exporter; the fallback when the GraphQL path fails, or the only source without a token. |
| `EMBY_URL`, `EMBY_API_KEY` | *unset* | Emby or Jellyfin sessions → `showtime.emby`. |

### Lights, presence, alert mode, features

| Variable | Default | Meaning |
|---|---|---|
| `ENABLE_LIGHTS` | `false` | `features.lights`; the driver in `deploy/lights/` follows `/api/lightstate`. |
| `LIGHTS_STALE_S` | `45` | `/api/lightstate` reports `stale: true` after this long without a POST. |
| `PRESENCE_GRACE_S` | `900` | One positive `/api/presence` report keeps the screens awake this long. |
| `PRESENCE_SILENT_S` | `900` | No `/api/presence` report for this long sends one ntfy message. The screens keep their last state (fail-dark). |
| `NTFY_URL`, `NTFY_TOPIC`, `NTFY_TOKEN` | *unset* | Where the "presence feed silent" message goes. Unset = no message. |
| `ALERT_SEV` | `3` | Zabbix severity at or above which a *new* problem enters alert mode. |
| `ALERT_IGNORE` | `^High CPU` | Regex of problem names that mean busy, not broken. |
| `ENABLE_NEXUS` | `true` | `features.nexus`. |
| `ENABLE_DOOM` | `true` | `features.doom` — true only when `static/doom/js-dos.js` also exists. |
| `ENABLE_CAMERAS` | `true` | `features.cameras` — true only with a Frigate URL. |
| `ENABLE_THREATS` | `true` | `features.threats` — true only with a CrowdSec export or Security Monitor. |
| `ENABLE_CINEMATICS` | `false` | `features.cinematics`; scripted camera moves every few laps. A screen can override with `?cinematics=on`. |
| `CINEMATICS_LAPS` | `3` | Tour laps between cinematic moves (clamped 1..50 by the front end). |

### Lists

| Prefix | Fields | Purpose |
|---|---|---|
| `PVE_<n>_` | `NAME`, `URL`, `TOKEN`, `LABEL`, `ACCENT` | Proxmox endpoints (max 64) |
| `OLLAMA_<n>_` | `NAME`, `URL`, `GPUS`, `LABEL` | Ollama instances |
| `SVC_<n>_` | `NAME`, `CATEGORY`, `URL`, `GUEST` | Service health pips. `GUEST` = exact guest name whose live IP replaces the URL host. |
| `FLEET_<n>_` | `NAME`, `HOST`, `PORT` | TCP reachability checks |
| `GPUX_<n>_` | `NAME`, `URL` | Remote `nvidia_gpu_exporter` endpoints |
| `AISRV_<n>_` | `NAME`, `IP` | Hosts shown with Ollama + node_exporter readouts (guests matching `AI_MARKERS` are discovered too) |
| `SNMP_<n>_` | `HOST`, `NAME`, `VERSION`, `COMMUNITY`, `USER`, `AUTH_PROTO`, `AUTH_PASS`, `PRIV_PROTO`, `PRIV_PASS`, `PORT`, `ROLE` | Switches and routers polled over SNMP (max 32) |

`FLEET_STATS_URL` is a single optional JSON endpoint whose top-level keys are
rendered as rows in the fleet panel. `ADDONS_DIR` points the add-on loader at
another directory (default `addons/`; see `addons/README.md`).

### Universe registry and tour (optional)

| Variable | Default | Meaning |
|---|---|---|
| `UNIVERSE_SITES` | `[]` | JSON list of remote sites `{"id", "label", "cidr", "accent"}`. Each becomes a system `sys:<id>`; a device whose address falls in `cidr` joins it. |
| `UNIVERSE_CAMERA_SITE` | *empty* | Site id the NVR cameras belong to. Default: the site holding `NP_NVR_IP`, else home. |
| `UNIVERSE_LAB_GROUPS` | *empty* | Zabbix host groups that are bench gear: LAB badge, never an outage, never red. |
| `UNIVERSE_LAB_HOSTS` | *empty* | Host names or addresses that are bench gear (same effect). |
| `UNIVERSE_LAB_VMIDS` | *empty* | Proxmox guests that are scratch boxes (`vmid` or `node:vmid`). A guest tagged `lab` counts too. Lab guests are left out of the backup totals. |
| `UNIVERSE_TUNNELS` | `[]` | Site-to-site tunnels `{"host", "if", "local", "remote", "local_ip", "remote_ip", "label"}`: the Zabbix `net.if.in/out` items of `host`/`if` measure the traffic between the two systems. Needs the Zabbix credentials. |
| `UNIVERSE_NAME_PREFIXES` | *empty* | Words dropped from the start of on-screen short names ("Acme UDM" → "UDM"). The brand and the first label of `DOMAIN` are dropped too. |
| `UNIVERSE_DIR` | `DATA_DIR` | Where `universe_slots.json` (the append-only layout) lives, plus the optional operator files `universe_names.json` (`{"<id>": "<short>" or null}`), `universe_same.json` (same-device groups), `universe_declared.json` (devices no feed sees, e.g. unmanaged switches) and `universe_traffic.json` (`{"tunnels": [...]}`). |
| `UI_FEATURED_NODE` | *most guests* | The node whose galaxy gets one tour stop per guest category. |
| `TOUR_ASPECTS` | *all ten* | Which aspect stops `/api/tour` lists, in order (`asp:internet`, `asp:security`, `asp:web`, `asp:wifi`, `asp:storage`, `asp:power`, `asp:monitoring`, `asp:ai`, `asp:cameras`, `asp:media`). |
| `TOUR_ANCHORS` | `{}` | `{"<aspect>": "<universe body id>"}`: where the camera flies for an aspect. Default: found by class and well-known application names. |
| `TOUR_TZ` | *server local* | IANA zone for clock times on screen. |

### Kubernetes / k3s (optional)

`K8S_CLUSTERS`, `KUBECONFIG`, `K8S_CONTEXT`, `K8S_CLUSTER_NAME`, `K8S_POLL_S`,
`K8S_NS_CATS`, `K8S_RETAIN_S`, `K8S_DISABLE`, `K8S_ALLOW_INSECURE` (environment
only): see [k3s.md](k3s.md).

### Access control (optional)

| Variable | Default | Meaning |
|---|---|---|
| `DASH_API_KEY` | *empty* | Shared key in front of every page, API route and stream. Empty = no gate (the historical behaviour). See [Access control](#access-control) below. |

### Local behaviour

| Variable | Default | Meaning |
|---|---|---|
| `LISTEN_HOST` | `0.0.0.0` | Bind address. Set to `127.0.0.1` if a reverse proxy fronts it. With no `DASH_API_KEY` set, `0.0.0.0` earns a loud warning at startup. |
| `LISTEN_PORT` | `8080` | |
| `POLL_INTERVAL` | `20` | **Reserved — not yet applied.** Each poller uses its own fixed cadence. |
| `METRICS_DB` | `<DATA_DIR>/metrics.db` | SQLite history store path. |
| `HISTORY_DAYS` | `7` | Retention window for sampled history rows. |
| `STATIC_IMMUTABLE` | `true` | `/static/<file>?h=<content hash>` is served `immutable` for a year. `false` keeps every static response at `no-cache`. |
| `STATIC_GZIP` | `true` | Gzip text static files and the app's JSON / HTML responses. |
| `ENABLE_GPU` | `true` | NVML telemetry. Set `false` on a host with no NVIDIA GPU. |
| `ENABLE_GPU_RENDER` | `false` | Offscreen EGL render to `static/gpu_scene.png`; needs `moderngl`, `numpy`, `Pillow`. Pauses when `/api/presence` says the room is empty. |

Booleans accept `1`, `true`, `yes`, `on` (case-insensitive); anything else is false.

## Tuning the guest categories

Planet colour comes from substring-matching a guest's name against the
category keyword table (`DEFAULT_CATEGORIES` in `config.py`). Override or
extend it without touching code — `config.json`:

```json
{"ui": {"categories": {"media": ["jellyfin", "plex", "sonarr"], "lab": ["bench", "ci-"]},
        "palette": {"lab": "#f5d90a"}}}
```

A category listed there replaces the default keyword list for that category; a
new name appends a category (give it a palette colour too). Unmatched guests
fall back to `infra`, so a guest is never dropped from the scene just because
it is unrecognised.

## Access control

The dashboard draws a complete picture of an infrastructure — every guest with
its id and address, the topology, alerts, cameras, storage — and historically
had no gate of its own. The advice in the README has not changed: front it with
a reverse proxy, SSO or a trusted VLAN. `DASH_API_KEY` is defence in depth
behind that, and for the window before it is in place.

```bash
DASH_API_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
```

Set it in the environment or at `/setup` -> **Access control** (it is a secret
field, so the wizard masks it like any other credential). Then:

| Leave it empty | Set it |
|---|---|
| Nothing changes. No gate, exactly as before — an existing install upgrades without locking itself out. | Every page, API route, stream and `/static` asset needs the key. |

**How a caller presents it**

- `X-API-Key: <key>` — scripts, `curl`, the lights driver in `deploy/lights/`.
- `?key=<key>` — for a kiosk browser you can only hand a URL. It lands in
  access logs; prefer the form below where you have a keyboard.
- The session cookie, set automatically after either of the above succeeds.

```bash
curl -H "X-API-Key: $DASH_API_KEY" http://dashboard:8080/api/all
```

**In a browser.** The front end fetches a dozen endpoints with a bare `fetch()`
and subscribes to several `EventSource` streams; neither can send a header, so
a header-only gate would lock the dashboard out of itself. Visit `/login` once,
paste the key, and the browser gets a cookie (`HttpOnly`, `SameSite=Lax`,
`Secure` when the request arrived over HTTPS, 30 days) that every later request
carries by itself. Navigating to any page without it lands on the same form.
The cookie holds an HMAC of the key rather than the key, and is derived rather
than random, so it survives a restart — a wall display does not need a human
after every deploy.

**What stays open.** `/setup` and `/api/setup/*` keep their own `SETUP_TOKEN`
gate and are not touched by this one, so a locked-out operator can still reach
the wizard with the setup token.

**Things that will need the key once you set one**

- `deploy/lights/galaxy-lights.py` — set `DASH_API_KEY` in its environment too.
- Any uptime monitor polling `/` sees `401`. Point it at a URL carrying
  `?key=`, send the header, or treat `401` as up. The kiosk's own readiness
  probe in `deploy/kiosk/xinitrc.example` already treats any HTTP answer as
  "serving", so it is not affected.
- Anything of your own that scrapes `/api/all`.

**What this is not.** One shared key, no user accounts, no rate limiting, no
audit trail. It keeps an unauthenticated scrape off the inventory; it is not a
reason to put the dashboard on the internet.

## Security

- Nothing here is logged. Pollers print the *name* of a failing backend and the
  exception, never the credential; the wizard's connection tests do the same.
- Keep `.env` at mode `0600` and owned by the service account. `config.json`
  is written `0600` by the wizard. The installer in `deploy/` sets both up:
  `/etc/homelab-galaxy-dashboard/env` is created `root:dashboard` mode `0640`
  (the service reads it; nobody else can), and the config directory is `0750`
  owned by the service account so the wizard can write `config.json` into it.
- The wizard's **Test** button sends the *stored* secret when a field still
  shows `••••`, to whatever URL is in the form beside it. That is what makes
  "change the host, keep the password" work, and it also means anyone holding
  the setup token can point a section at a host they control and read a stored
  credential back out of it. Treat `SETUP_TOKEN` as equivalent to the
  credentials it configures — it already lets the holder rewrite `config.json`
  and restart the process — and set `SETUP_UI=false` on an install that is
  finished being configured.
- Prefer a dedicated read-only account per backend over reusing an admin login.
- `/api/config` never contains a credential; `/api/setup/config` masks them.
- The dashboard has **no login of its own unless you set `DASH_API_KEY`** (see
  [Access control](#access-control)), and the setup token protects the settings,
  not the view. Either way: front it with your reverse proxy or SSO, and do not
  expose it to the internet.
- With no key, not in demo mode, and bound to anything other than loopback, the
  app prints a loud startup warning naming what is on offer.
