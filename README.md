# radiomesh-servers

Server deployments for the radiomesh network. Each folder is a self-contained
Docker Compose project; the only thing a node needs is Docker with Compose.

| folder | what it is |
|---|---|
| [`mumble-mesh/`](mumble-mesh/) | Mumble servers on every node, reachable as `mumble.radiomesh.me`, with rooms (voice and text) linked across nodes over NetBird. Includes per-node Technitium DNS, Let's Encrypt via Cloudflare, self-healing public DNS and NetBird DNS forwarding, and self-joining nodes. |

Start with [`mumble-mesh/README.md`](mumble-mesh/README.md). Its Quick start deploys the
first nodes, and adding a node later is one command.

Secrets never go in this repository. Each project's `.gitignore` keeps out your
`deploy.env`, every node's `.env`, node state and certificates.
