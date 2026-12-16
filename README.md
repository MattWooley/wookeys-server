# WooKeys Server

Run AI editing and GIF search for [WooKeys on iPhone](https://apps.apple.com/us/app/wookeys/id6838535327)
on a computer you control. One HTTPS address and token work in both settings. The server uses a local
Ollama model and a folder of GIFs. No cloud AI key, public port, or private WooKeys source code is required.

**Use WooKeys 1.4 or later for GIF search.** Earlier releases can use My server for Tune where available.

## Start

On a Mac or Linux machine that stays awake, start [Docker with Compose](https://docs.docker.com/compose/install/).
Allow several GB for images and model files. The CPU setup was tested with 4 cores and 6 GB assigned to Docker.
Sign in to [Tailscale](https://tailscale.com/download/ios) on your iPhone.

[Download the ZIP](https://github.com/MattWooley/wookeys-server/archive/refs/heads/main.zip), extract it,
open a terminal in the extracted folder and run `sh setup.sh`. Or use Git.

```sh
git clone https://github.com/MattWooley/wookeys-server.git
cd wookeys-server
sh setup.sh
```

1. Compose builds the server, starts Ollama and a dedicated Tailscale node, and downloads
   [Qwen2.5 1.5B](https://ollama.com/library/qwen2.5:1.5b) on first use. The script checks a local edit and GIF search.
2. Follow the sign-in link in your terminal. Join the same tailnet as your iPhone. Approve the device if required.
   Enable [MagicDNS and HTTPS](https://tailscale.com/docs/how-to/set-up-https-certificates) if prompted.
   The certificate hostname appears in public certificate transparency logs. Use a non-sensitive machine name.
3. Copy the final **Server** and **Token** values privately. In WooKeys set **Tune → Fix with → My server**.
   Paste both values and tap **Try it**. Use the same pair under **GIF search**, enable its button and tap
   **Try the server**. The address starts with `https://` and needs no path or port.
4. In iPhone Settings → General → Keyboard → Keyboards, add WooKeys and enable **Allow Full Access**.
   Reopen the keyboard. Tap the wand to edit a draft. Tap GIF, search for **celebrate**, then hold a result
   and drag it into Messages. ABC returns to typing.

## Make it yours

- Copy GIFs directly into `gifs/`. Names like `party-parrot.gif` are searchable immediately as “party” or
  “parrot”. Use trusted GIF files up to 10 MiB and 2 megapixels per frame. The 12 included animations
  work out of the box. Search matches filename words and sample tags. It doesn't call a GIF provider or AI.
- Put `MODEL=qwen2.5:3b` in a file named `.env` beside `compose.yaml` and run `sh setup.sh` again to
  try a different local Ollama chat model. Larger models need more memory. Edits must finish within 60 seconds.
- Change `tune()` or `search()` in `server.py` and rerun setup to rebuild. Tune accepts a JSON POST at
  `/` with `text`, `strength`, `fixCapitalization`, `instructions` and `replaceInstructions`, returning
  `{"text":"…"}`. GIF routes are `GET /v1/health`, `POST /v1/search`, `GET /v1/preview/{id}`,
  `GET /v1/gif/{id}` and `POST /v1/picked`. Every request uses `Authorization: Bearer <token>`.
- The server has no third-party model or GIF integrations enabled. Review edits before sending.

## Operation and privacy

[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) makes the endpoint reachable within
your tailnet. The server binds to loopback in the Tailscale container's network namespace. Compose publishes
no host ports. Keep Funnel off. Limit access to this node on TCP 443 with your tailnet policy.
The server generates a random token and stores it in the settings volume. Anyone with Docker access on
the host can read it. Don't share terminal output, sign-in links, tokens or volumes.

The host receives requested text and edit instructions, searches, preview and GIF requests and picks.
The starter discards picks, doesn't log request bodies and caches thumbnails in memory. Ollama runs locally
with cloud features disabled. Docker and Ollama need internet for downloads. Tailscale manages device
connections and certificates. Other server implementations can handle data differently.

| Task | Command |
|---|---|
| Check locally without configuring Serve or signing in | `sh setup.sh --local` |
| Run integration tests on the running stack | `docker compose exec -T keyboard python - < test_server.py` |
| Show the current URL | `docker compose exec tailnet tailscale serve status` |
| Recover the token in a private terminal | `docker compose exec keyboard python server.py token` |
| Stop and keep all volumes | `docker compose down` |
| Restart or finish a previous setup | `sh setup.sh` |
| Rotate the token | `docker compose exec keyboard rm /state/token`, then `docker compose restart keyboard` and recover the new token |

The project uses the Compose name `wookeys`. Keep a single installation per Docker host. Named volumes
retain Tailscale identity, models and token. Removing volumes deletes them. To retire the node, stop the
stack and remove the device in the Tailscale admin console.

If setup stalls, check Docker's memory limit, network and free disk space. Check `docker compose ps`
and `docker compose logs --tail=30 keyboard ollama`. For connection errors verify both devices are
online, the iPhone's Tailscale VPN is active, HTTPS is enabled, and the exact printed address is allowed.
A 401 response means the token is missing or wrong. Only use a GIF or text you have permission to process.
