# mumble-mesh

**The only thing a node needs is Docker with Compose.** Everything else runs in
containers, NetBird included, and so does setup.

A Mumble server on every node, all reachable as **one name** (`mumble.radiomesh.me`),
with rooms linked so that a user on node A and a user on node B in the same room
hear each other. Nodes talk over NetBird; nodes may or may not have public IPs.

```
   internet clients ──► Cloudflare DNS: mumble.radiomesh.me = live public nodes (self-healing)
   LAN clients ──► site resolver ──► Technitium on the local node
   NetBird clients ──► NetBird DNS (radiomesh.me, auto-managed) ──► node Technitium
      ┌─────────┬──────────────────────────┐
      ▼         ▼                          ▼
   ┌──rn1──┐ ┌──rn2──┐                 ┌──rn3──┐   (rn3: LAN only, no public IP)
   │mumble │ │mumble │                 │mumble │
   │bridge │◄┼►bridge│◄───── NetBird ─────►bridge │
   │dns-sync │dns-sync│  ◄─ gossip ─►   │dns-sync│
   │technitium│technitium│              │technitium│
   └───────┘ └───────┘                 └───────┘
```

Each node runs one Compose stack:

| service      | what it does |
|--------------|--------------|
| `mumble`     | Official `mumblevoip/mumble-server`, wrapped so it picks up and hot-reloads renewed certificates. |
| `bridge`     | Creates the mesh's rooms locally, then links each room to the same room on every peer (see *How rooms are linked*). |
| `dns-sync`   | Health-checks every node over NetBird and every public node's public address. Keeps this node's Technitium answers (LAN/NetBird) pointed at the best healthy node, and adds or removes public nodes' A records in Cloudflare by majority vote. |
| `technitium` | *(profile `dns`)* Answers `mumble.radiomesh.me` for LAN and NetBird clients. Skip it if Technitium already runs on the host. |
| `acme`       | *(profile `acme`)* Gets and renews this node's Let's Encrypt certificate through the Cloudflare API (acme.sh, DNS-01). |
| `netbird`    | *(profile `netbird`, on by default)* NetBird agent in a container. It creates `wt0` on the host, which the other services use. |

## Keeping it in git

This folder is a git repository. Commit your own `mesh.yaml` (domain, rooms, DNS
options): it holds no secrets. Everything secret or per-node is ignored, so it never
gets committed:

| ignored | what it is |
|---|---|
| `deploy.env` | your workstation's secrets: mesh secret, Cloudflare and NetBird tokens |
| `.env` | a node's settings and generated passwords (written on the node by setup) |
| `config/` | a node's copy of the shared config (fetched from its seed) |
| `certs/*` | certificates and private keys |

```bash
git remote add origin git@github.com:you/mumble-mesh.git    # any git host
git push -u origin main
```

Back up `deploy.env` somewhere safe, outside git, because the mesh secret is in it.
`.gitattributes` keeps the shell scripts LF-only, so a checkout on Windows still runs
in the containers. Run all tests with `sudo -E bash tests/run-all.sh`.

## How a client picks a node

**Internet clients** resolve `mumble.radiomesh.me` through Cloudflare. Its A records
heal themselves and always list the public nodes that are live:

* Every node (LAN-only ones too) probes every public node's **public** address on TCP
  64738, the way an internet client would. It shares the results with its peers over
  NetBird (`status_port`, default 7380).
* A public node **adds its own record** once a majority of all mesh nodes can reach it.
  For its own vote it uses its local Mumble health, because many routers can't loop
  back to their own public IP.
* **Any node removes** a node's record once a majority can't reach it. That covers the
  case where the node is completely dead and can't remove itself.
* Nothing happens without a majority. A node that is cut off from the mesh, or has a
  broken view, can neither wipe records nor make them flap.
* The last A record on the name is never deleted. A records whose IP belongs to a mesh
  node are managed (hand-added ones are adopted, set DNS-only and given the configured
  TTL), and any other A record is left alone.
* `--public-ip auto` (`NODE_PUBLIC_IP=auto`) handles dynamic addresses. The node detects its public IP every
  5 minutes, tells its peers, and replaces its old record when the IP changes.

Timing: a dead node is removed about 30–60 s after it stops answering (3 failed probes
plus the next Cloudflare check). Clients that cached it can hold the old answer for up
to the 60 s TTL more. Records are always DNS-only (grey cloud), because Cloudflare's
proxy doesn't carry Mumble. With several live nodes, Cloudflare returns them in rotating
order. Set `public_dns.enabled: false` to manage the records by hand.

**LAN clients** ask the site resolver, which forwards the zone to the node's Technitium.
**NetBird clients** (any device running NetBird) are sent to the nodes' Technitium by a
NetBird nameserver group the mesh keeps up to date (below). Technitium holds a local `mumble.radiomesh.me` zone that overrides
the public record and answers by source network (Split Horizon app):

| client is on…        | gets, while the local server is healthy | if it isn't |
|----------------------|-----------------------------------------|-------------|
| this node's site LAN | this node's LAN IP                      | best healthy public node |
| NetBird              | this node's NetBird IP                  | best healthy peer's NetBird IP |

"Best" means lowest node priority (`--priority` / `NODE_PRIORITY`), then lowest RTT measured from this
node. So users at a site always land on their own site's node, including LAN-only
nodes like rn3, and fail over to a public node when it's down.

Pin a node with `rn1.mumble.radiomesh.me`, `rn2.mumble.radiomesh.me`, …. Technitium
serves these for every node on your LANs and NetBird. Each public node also keeps its
own name in Cloudflare pointed at its current IP. Pinned names aren't removed when the
node is down; pinning is explicit.

## How rooms are linked

Mumble has no server-to-server federation, so `bridge` does it with bots. For every
linked room, each node runs:

* an **RX bot** on its own server, sitting in the room and listening, and
* a **TX bot** on every peer's server (`[link]rn1.radio` on rn2, rn3, …) sitting in the same room.

Speech from real users on rn1 is mixed and played into the room on every peer by
rn1's TX bots. Bots ignore audio from any user named `[link]…`, so audio goes
exactly one hop: full mesh, no loops, no echo. Each TX bot's comment lists who
is in the room on its home node ("Linked from rn1: alice, bob").

**Text chat** in a linked room is bridged too. A message posted on rn1 shows up on every
other node as **[link]rn1.radio:** **alice** *@rn1*: anyone on the repeater?, posted by
rn1's bot in that room. Formatting, links and inline images pass through, and order is
kept. As with audio, bots never re-relay each other, so each message arrives exactly once
and never echoes back. Chat in local rooms stays local. One bot carries a whole room's chat
from its node, so the servers' text rate limit is raised to 10/s with bursts of 40
(`MUMBLE_MESSAGE_LIMIT` / `MUMBLE_MESSAGE_BURST`).

**Who's talking.** Remote speakers come through as the bridge bot, so each bot's comment
(tap or hover over `[link]rn1.radio`) shows who is talking on that node and who talked last:

> Linked from **rn1**: alice, bob
> **On air:** alice
> **Last heard:** carol, 16:05:12 CST (0:07)
> Earlier: bob 16:03:40 CST (0:12) · alice 15:58:02 CST (0:03)

It's a comment, not chat, so it makes no notification sounds. Key-ups shorter than a
second are skipped, and pauses under 2 seconds by the same person count as one
transmission. The last 5 transmissions are kept. Times use `TZ` from `.env` (for
example `America/Chicago`). Tune it with `LAST_HEARD_MIN_SECONDS`,
`LAST_HEARD_MERGE_SECONDS` and `LAST_HEARD_ENTRIES`.

Rooms are a **shared list** that every node keeps in step. Change it from any node and
every node applies the change live, within about a minute: it creates, renames or
deletes the channel and starts or stops the bridge links. No restarts and no editing
files elsewhere:

```bash
docker compose exec dns-sync python -m meshagent rooms                      # list
docker compose exec dns-sync python -m meshagent rooms add "Ops"            # shared room
docker compose exec dns-sync python -m meshagent rooms add "Desk" --local   # on every node, not linked
docker compose exec dns-sync python -m meshagent rooms rename "Ops" "Operations"
docker compose exec dns-sync python -m meshagent rooms unlink "Radio"       # make local; `link` to share again
docker compose exec dns-sync python -m meshagent rooms describe "Radio" "Repeater traffic"
docker compose exec dns-sync python -m meshagent rooms remove "Operations"
```

* A rename keeps the room: people in it stay in it, on every node.
* Removing a room deletes the channel on every node. Anyone inside is moved to the
  root channel by Mumble.
* Each room merges on its own (newest change wins per room). Two people adding
  different rooms on different nodes at the same moment both win, and a node that
  joins later gets the current list from its seed.
* `channels:` in `config/mesh.yaml` only seeds the list the first time. After that, the
  `rooms` command is how you change rooms.

Tested against three real `mumble-server` 1.5 instances (`tests/test_bridge.py`):
speech reaches every other node, nothing echoes or loops, two speakers on different
nodes are both heard, unlinked rooms stay local, and links recover after a server
restart.

## Deploy

Nodes describe themselves in their own `.env` and join through a **seed**, meaning
any node that is already running. Nobody keeps a node list, so adding a node later
never touches the existing ones. Every node learns the newcomer within seconds, by
gossip over NetBird authenticated with a shared `MESH_SECRET`. Its bridge links
rooms to it, and its DNS and the public-DNS vote include it, all without restarts.

### Quick start: three nodes now, two more later

**On each node:** Docker with Compose, and SSH access for a user that can run Docker.
Nothing else: no NetBird, curl, rsync, openssl or Python on the host, and no changes
to its DNS resolver.

**On your workstation:** ssh and tar. In NetBird's dashboard:

* create a **reusable setup key** that auto-assigns a group (e.g. `mumble-mesh`);
* give that group a policy allowing TCP+UDP 64738, TCP 7380 and UDP+TCP 53 between its
  members, and UDP+TCP 53 from the client groups that will use the DNS forwarder (step 1);
* create a **service user** with the admin role and an access token for it (used for
  the DNS forwarder group).

```bash
cp deploy.env.example deploy.env        # NB_SETUP_KEY, NETBIRD_API_TOKEN, CLOUDFLARE_API_TOKEN, ACME_EMAIL
cp mesh.example.yaml mesh.yaml          # rooms + shared settings (no node list)

scripts/deploy.sh root@node1 --name rn1 --first --public-ip 203.0.113.10 --priority 10
scripts/deploy.sh root@node2 --name rn2 --seed 100.92.10.1 --public-ip auto --priority 20
scripts/deploy.sh root@node3 --name rn3 --seed 100.92.10.1 \
    --lan-ip 10.30.0.5 --lan-cidrs 10.30.0.0/24          # LAN-only site
```

What each deploy does:

* It has the node clone this repo from GitHub into `/opt/radiomesh-servers`, using a
  throwaway git container. Push your commits first. `DEPLOY_METHOD=copy` streams the files
  instead.
* It runs setup in a container, which writes that node's `.env` with its own random
  passwords.
* It runs `docker compose up -d --build`.

On first start, the NetBird container joins with the setup key. The agent then reads
the node's NetBird IP from `wt0`, and a new node fetches `config/mesh.yaml` from its seed.

`--first` creates the mesh secret and saves it in `deploy.env`, which you should keep
safe. `100.92.10.1` is rn1's NetBird IP; it appears in the NetBird dashboard once rn1
is up.

Later, adding two nodes is just two more commands. Any running node works as the seed:

```bash
scripts/deploy.sh root@node4 --name rn4 --seed 100.92.10.2 --public-ip auto
scripts/deploy.sh root@node5 --name rn5 --seed 100.92.10.3 --lan-ip 192.168.5.10 --lan-cidrs 192.168.5.0/24
```

Check from any node: `docker compose exec dns-sync python -m meshagent status`.

**Without a workstation:** get the project folder onto the node any way you like (scp,
a USB stick, or `docker run --rm -v /opt:/o alpine/git clone <repo> /o/mumble-mesh`). Then:

```bash
cd /opt/radiomesh-servers/mumble-mesh
NB_SETUP_KEY=… CLOUDFLARE_API_TOKEN=… ACME_EMAIL=… scripts/setup-node.sh --name rn1 --first --up
MESH_SECRET=… NB_SETUP_KEY=… CLOUDFLARE_API_TOKEN=… scripts/setup-node.sh --name rn4 --seed 100.92.10.2 --up
```

`scripts/setup-node.sh --help` lists every option. `--host-netbird` skips the NetBird
container if the host already runs NetBird.

### 1. NetBird

NetBird runs in the `netbird` container (host networking, `/dev/net/tun`, kernel
WireGuard when available). The container creates `wt0` on the host, so Mumble, the
bridges and DNS all use the overlay. It registers with `NB_SETUP_KEY` the first time
and keeps its identity in a Docker volume afterwards. For a self-hosted NetBird, set
`NB_MANAGEMENT_URL`.

NetBird access policy between the mesh nodes: allow **TCP+UDP 64738** (Mumble),
**TCP 7380** (the agent API: membership gossip, health votes, config fetch) and
**UDP+TCP 53** (Technitium health checks). Allow **UDP+TCP 53** to the mesh nodes from
every client group that uses the `radiomesh.me` forwarder. Also allow TCP 5380 if you
want to manage Technitium over the mesh. Put the policy on the group
that the setup key auto-assigns, so new nodes get it automatically.

### 2. Shared config

`config/mesh.yaml` holds the rooms and shared settings, and no list of nodes. The
first node gets it from your workstation (your `mesh.yaml`), and every later node's
agent fetches it from its seed on first start, so it stays identical everywhere. `MUMBLE_SERVER_PASSWORD` (if used) and `MESH_SECRET` must
be the same on every node. `deploy.sh` takes both from `deploy.env`.

### 3. Certificates

Clients check the certificate against `mumble.radiomesh.me`. A publicly trusted
certificate means no prompt on any node, so that's the default.

**Automatic: Let's Encrypt + Cloudflare** (profile `acme`, on by default in `.env.example`)

1. In Cloudflare, go to **My Profile → API Tokens → Create Token → "Edit zone DNS"**.
   Scope it to `radiomesh.me` (permissions: Zone · DNS · Edit and Zone · Zone · Read).
   The same token is used for the certificate TXT records and the self-healing A records,
   and it goes on **every** node, since any node may remove a dead node's record.
2. In each node's `.env`, set `CLOUDFLARE_API_TOKEN` and `ACME_EMAIL`. If the token is
   limited to that one zone, also set `CLOUDFLARE_ZONE_ID` (on the zone's Overview page).
   A legacy Global API key works too (`CLOUDFLARE_API_KEY` + `CLOUDFLARE_EMAIL`).

How it works on each node:

* `acme` (acme.sh) requests one certificate for `mumble.radiomesh.me` plus the node's
  own name (`rn1.mumble.radiomesh.me`). Validation uses DNS-01: acme.sh writes
  `_acme-challenge` TXT records in Cloudflare and removes them afterwards. Because of
  that, LAN-only nodes get certificates too, with no inbound ports needed.
* Each node's name set is unique, so any number of nodes stays clear of Let's
  Encrypt's duplicate-certificate limit.
* Until the first certificate arrives, a temporary self-signed one lets Mumble start.
  acme.sh checks every 12 h and renews when due. Mumble is told to reload TLS (SIGUSR1)
  without dropping anyone. Failed attempts back off from 15 min up to 6 h.
* For a first try, set `ACME_SERVER=letsencrypt_test` (staging) and watch
  `docker compose logs -f acme`. Then switch to `letsencrypt`. The next start notices the
  change and gets a production certificate.

**Manual**: deploy with `--no-acme` (or leave `acme` out of `COMPOSE_PROFILES`) and put the
same certificate on every node. `make-shared-cert.sh` runs openssl in a container, while
`push-certs.sh` needs ssh and rsync on the node you run it from:

```bash
scripts/make-shared-cert.sh mumble.radiomesh.me   # self-signed; each client accepts it once
scripts/push-certs.sh root /opt/radiomesh-servers/mumble-mesh   # copies certs/ to every peer over NetBird
```

Either way, Mumble reads `certs/fullchain.pem` + `certs/privkey.pem`, and replacing
them later triggers a live reload.

### 4. DNS listener (nothing to do)

Technitium uses host networking so it sees real client addresses (needed for the
LAN/NetBird split). It does **not** take over port 53 on the whole host: dns-sync
makes it listen only on `<NetBird IP>:53` and `<LAN IP>:53`. That leaves systemd-resolved
(127.0.0.53) and the rest of the host's DNS untouched. After a reboot, NetBird's
address may come up after Technitium has started. dns-sync notices that Technitium
isn't answering there and rebinds it. Override with `TECHNITIUM_LISTEN` in `.env`
(e.g. `0.0.0.0:53` on a host whose port 53 is free).

Technitium only serves your LANs and NetBird, so **don't** open 53 to the internet.
The web console listens only on `TECHNITIUM_WEB_ADDRESSES` (default `127.0.0.1`).
Recursion is limited to loopback, RFC1918 and NetBird ranges.

**Local clients and NetBird routes.** If a NetBird route on a node covers one of that
site's own client networks, the node's replies to those clients go into the NetBird tunnel
and never arrive. That happens with a client VLAN the site router sends to the node, or
with another site reusing the same range. LAN clients then can't connect, even though
NetBird clients can. To prevent this, dns-sync keeps one policy rule per range in
`NODE_LAN_CIDRS`: `ip rule add to <range> lookup main priority 90`. The rule sits ahead of
NetBird's rules, so traffic to the site's clients always uses the normal LAN routing. It
re-applies after reboots and NetBird restarts, and it follows changes to
`NODE_LAN_CIDRS`. `status` lists the rules under "local clients bypass NetBird". So list
**every** client network at the site in `NODE_LAN_CIDRS`, for example
`192.168.6.0/24,192.168.10.0/24`. That also gives those clients this node's LAN IP for
`mumble.radiomesh.me`. Set `LOCAL_ROUTES=off` to turn the rules off.

Mumble also uses host networking, so LAN, NetBird and internet clients reach port 64738
directly instead of through Docker's port forwarding. That forwarding can be filtered for
LAN traffic even when NetBird traffic gets through. As a result, the host's own firewall
applies to Mumble. If ufw or firewalld is active, allow it, for example
`sudo ufw allow 64738` (TCP and UDP). Public nodes need TCP+UDP 64738 open to the
internet; LAN-only nodes need it open on the LAN.

### 5. Start

`deploy.sh` / `setup-node.sh --up` start the stack. By hand:

```bash
docker compose up -d --build
docker compose logs -f netbird dns-sync bridge acme
scripts/status.sh          # members, health, votes, rooms, bridge links
```

### 6. DNS

**Cloudflare** (public): nothing to add by hand. With `public_dns.enabled: true`, each
public node creates its own `mumble.radiomesh.me` and `rnN.mumble.radiomesh.me` A
records once the mesh agrees it is reachable. Records you already created for node IPs
are adopted. Watch it with `docker compose logs -f dns-sync | grep public-dns`.
`scripts/status.sh` shows the up/down vote counts per node.

**Site resolvers** (LAN): your resolvers already forward the zone to the node's Technitium.
Technitium answers from the most specific zone it holds, so `mumble.radiomesh.me` comes
from the new local zone even though `radiomesh.me` is also hosted there. If the site
resolver supports a fallback forwarder, add a public resolver (e.g. `1.1.1.1`) as the
second one. Then, if the node is down completely, LAN clients still get the Cloudflare answer.

**NetBird clients**: nothing to set up by hand. With `netbird_dns.enabled: true` and a
`NETBIRD_API_TOKEN` (service user with the admin role; one token for all nodes), the
mesh maintains a NetBird nameserver group:

* **Match domain** `radiomesh.me` (`netbird_dns.domains`). That covers
  `mumble.radiomesh.me` and any other names under it, such as `reticulum.radiomesh.me`.
  Names Technitium doesn't host are resolved recursively, which is allowed for the
  NetBird range.
* **Nameservers** are the NetBird IPs of the best 1–3 nodes whose Technitium is
  answering, ordered by node priority (NetBird allows at most 3 per group).
* **Distribution** goes to the NetBird groups in `netbird_dns.groups` (default `All`).

Every node probes every member's Technitium on UDP 53 over NetBird. Only one node
writes, the first healthy one by priority, and if it dies the next one takes over.
Changes follow the mesh:

* a node whose Technitium stops answering is swapped for the next one within about 30 s;
* a new node is added when there's room, or when its priority outranks one in the group;
* a forgotten node is dropped;
* the group is never emptied: if nothing answers, the last good set stays.

Watch it with `docker compose logs -f dns-sync | grep -i netbird`. Set
`netbird_dns.enabled: false` to manage NetBird DNS yourself.

> Keep the local `mumble.radiomesh.me` zone **out** of any Technitium cluster, catalog
> zone or zone transfer. Each node's copy answers differently on purpose.

## Updating nodes

A node's state is never part of an update. That covers `.env` (identity, passwords),
`config/` (shared config) and the Docker volumes: NetBird identity, Mumble database,
certificates, members and rooms. Updating swaps the code and restarts what changed.
It doesn't re-deploy, and nodes keep their NetBird IPs, users and certificates.

Nodes deployed from this git repo are git checkouts in `/opt/radiomesh-servers`.
Commit and push a change, then:

```bash
# from your workstation, one node at a time (stops at the first failure):
scripts/update-remote.sh root@node1 root@node2 root@node3

# or on a node:
cd /opt/radiomesh-servers/mumble-mesh && scripts/update.sh
```

`update.sh` uses the host's git if there is one, otherwise git in a container, so
nodes still need only Docker.

### Moving nodes deployed before the git repo

Nodes deployed earlier have a plain copy in `/opt/mumble-mesh`. Move each one to a
checkout once, one node at a time. The Compose project name is fixed (`mumble-mesh`),
so the new folder picks up the same volumes:

```bash
sudo docker run --rm -v /opt:/o alpine/git clone https://github.com/johnmeissner/radiomesh-servers /o/radiomesh-servers
sudo cp -a /opt/mumble-mesh/.env /opt/mumble-mesh/config /opt/mumble-mesh/certs /opt/radiomesh-servers/mumble-mesh/
cd /opt/mumble-mesh && sudo docker compose down         # containers only; volumes stay
cd /opt/radiomesh-servers/mumble-mesh && sudo docker compose up -d --build
sudo docker compose exec dns-sync python -m meshagent status   # same members, rooms, NetBird IP
```

Once that node looks right, delete `/opt/mumble-mesh` or keep it as a backup. If an old
node has `mesh.yaml` at the top level instead of `config/mesh.yaml`, copy it to
`config/mesh.yaml` in the new folder. From then on, `update-remote.sh` and `update.sh`
cover it.

## Operating

* `docker compose exec dns-sync python -m meshagent members`: who is in the mesh.
* `scripts/status.sh` (or `docker compose exec dns-sync python -m meshagent status`):
  members, peer health/RTT, votes, rooms, and bridge links per room.
* **Update the code:** `scripts/update-remote.sh root@node1 root@node2 …` (see *Updating nodes*).
* **Add a node:** `scripts/deploy.sh <host> --name rnN --seed <any node's NetBird IP> …`.
  Nothing else to do: the other nodes pick it up within a minute.
* **Retire a node:** stop it (`docker compose down` there), then on any other node run
  `docker compose exec dns-sync python -m meshagent forget rnN`. The removal spreads to
  every node: bridges close their links, Technitium drops its records, and its tagged
  Cloudflare record is cleaned up. A node that is still running re-announces itself.
* **Rooms:** `docker compose exec dns-sync python -m meshagent rooms …` on any node (see
  *How rooms are linked*). It is shared automatically.
* **Other shared settings** (domain, TTLs, public DNS options) still live in `config/mesh.yaml`,
  which isn't shared automatically. Edit it on every node and run
  `docker compose restart bridge dns-sync`. New nodes fetch it from their seed.
* Tests (need `mumble-server` and `pip install -r agent/requirements.txt`):
  ```bash
  python tests/test_grow_mesh.py     # 3 nodes, then 2 added via different seeds, then one retired
  python tests/test_shared_rooms.py  # add/rename/unlink/remove rooms live across nodes
  bash tests/test_deploy.sh          # deploy.sh + setup container with stand-in ssh/docker
  python tests/test_membership.py
  bash tests/start-test-servers.sh /tmp/mt && python tests/test_bridge.py && python tests/test_text_bridge.py
  python tests/test_last_heard.py    # "on air" / "last heard" in the bots' comments
  python tests/test_dns.py && python tests/test_technitium_client.py
  python tests/test_public_dns.py    # vote rules + 3 live dns-sync agents vs a fake Cloudflare
  python tests/test_netbird_dns.py   # forwarder group rules + live agents vs a fake NetBird API
  python tests/test_local_routes.py  # local-client routing rules against the real kernel (root)
  bash tests/test_cert_flow.sh       # acme + reload flow, with stand-ins for acme.sh/yq
  ```

## Troubleshooting

* **`required variable MUMBLE_SUPERUSER_PASSWORD is missing a value`** (with "NODE_NAME
  is not set" warnings): there's no `.env` in the project folder. Run setup first:
  `scripts/setup-node.sh --name rn1 --first … --up` on the node, or `scripts/deploy.sh`
  from your workstation. If `.env` exists, run `docker compose` as the same user that
  ran setup, because the file is mode 600.
* **LAN clients can't reach Mumble or DNS on the LAN IP, but NetBird works**: run
  `docker compose exec dns-sync python -m meshagent status`. If its self-test passes on
  the LAN line, the services are listening and something in between blocks the
  traffic: the host firewall (allow 53 and 64738), or Docker's own networks overlapping
  the LAN. If the LAN IP is in 172.17–172.31, check `ip route get <client IP>`, and if it
  shows `docker0`/`br-…`, move Docker's ranges with `bip` and `default-address-pools` in
  `/etc/docker/daemon.json`.
* **A LAN client on a different subnet than the node can't connect** (on the node,
  `tcpdump -ni eth0 port 64738` shows the client's SYNs but no replies): add the client's
  subnet to `NODE_LAN_CIDRS` and run `docker compose up -d dns-sync`. The node's replies
  were going into a NetBird route; the local rule fixes that (see *DNS listener*).
* **dns-sync log says `waiting for NetBird (wt0)`**: the NetBird container hasn't joined.
  Check `docker compose logs netbird`; usually `NB_SETUP_KEY` is empty or expired.
* **A new node says `waiting for a seed … to hand over mesh.yaml`**: it can't reach the
  seed's TCP 7380 over NetBird (policy, or wrong `--seed` IP), or its `MESH_SECRET` doesn't
  match (the seed's log says so).

## Limits worth knowing

* **Remote speakers appear as the bot.** Users on rn2 see `[link]rn1.radio` talking,
  not `alice`. The bot's comment shows who is on rn1. Chat works the same way: the bot
  posts it, with the sender's name and node in the message.
* Private messages between users on different nodes aren't bridged; only room chat is.
* Bridged text is capped at 4 messages per second per peer, and chat queued during an
  outage is dropped after 2 minutes. Text over Mumble's size limits (about 5000
  characters, or 128 KB with images) is replaced by a "too large to relay" notice.
* **Connections grow with the mesh**: each node holds `rooms × nodes` bot connections
  (6 linked rooms × 4 nodes = 24 per node). Fine for a handful of nodes; for
  dozens you'd want a hub topology instead.
* **Latency**: a relayed voice adds one Opus decode/encode and a 40 ms jitter buffer,
  so expect roughly 60–100 ms on top of the NetBird path.
* Server autoban is disabled (`autobanAttempts=0`), because a peer's bots all
  connect from one NetBird IP. Brute-force protection then relies on the server
  password, or on keeping 64738 closed where it isn't needed.
* Anyone who names themselves `[link]…` on a node is ignored by its bridge. That's
  harmless, but you can register those names on each server if you want them reserved.
* Technitium APP records don't work in DNSSEC-signed zones, so keep the local zone
  unsigned. Signing `radiomesh.me` in Cloudflare is fine.
* Majority means more than half of **all** mesh members. With only two nodes,
  the survivor of a failure is a single vote and can't remove the dead node's record.
  Run at least three nodes for automatic removal; a LAN-only node counts as a voter.
* A node behind the same NAT as a public node may be unable to reach that node's public
  IP (no hairpin NAT), which counts as a "down" vote. Enable NAT loopback on that
  router, or have more voters at other sites.
* Simultaneous edits to the **same** room on two nodes: the later one wins.
* Anyone with `MESH_SECRET` and NetBird access to TCP 7380 can join, vote and read the
  shared config, so keep the secret off the nodes' users and the port limited to mesh
  nodes. To rotate it, update `.env` everywhere and restart `dns-sync`.
* Members are remembered until you `forget` them, including nodes that are down.
  That's deliberate, because the public-DNS majority is counted over all members. A
  node you've turned off for good still counts until you forget it.
* Technitium's `DNS_SERVER_*` environment settings apply only on its first start.
* On a brand-new node, Technitium first tries its default listener (`0.0.0.0:53`),
  which fails while systemd-resolved holds 127.0.0.53, until dns-sync switches it to
  the NetBird/LAN addresses a few seconds later. Expect one bind error in its log.
* NetBird clients all get the same ordered nameserver list. The first node in the group
  answers most NetBird queries and sends NetBird users to itself, so give your best
  connected node the best priority. For per-region steering, make one group per
  region's clients by hand and set `netbird_dns.enabled: false`.
* Run only one NetBird client per host. If the host already has NetBird installed,
  deploy with `--host-netbird`.
