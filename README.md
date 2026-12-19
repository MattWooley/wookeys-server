# WooKeys Server

Run AI editing and GIF search for [WooKeys on iPhone](https://apps.apple.com/us/app/wookeys/id6838535327)
on a computer you control. One HTTPS address and token work in both settings. Edits use a local Ollama model.
GIF search covers your own folder of GIFs and Wikimedia Commons, and can use your own Anthropic API key to pick
better results. No public port is needed, and everything the server runs is in this repository.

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

1. Setup asks once for an optional [Anthropic API key](https://console.anthropic.com/settings/keys) for smart
   GIF search. Paste it, or press Enter to skip. The key stays in `.env` beside the script, readable only by you.
2. Compose builds the server, starts Ollama and a dedicated Tailscale node, and downloads
   [Qwen2.5 1.5B](https://ollama.com/library/qwen2.5:1.5b) on first use. The script checks a local edit and GIF search.
3. Follow the sign-in link in your terminal. Join the same tailnet as your iPhone. Approve the device if required.
   Enable [MagicDNS and HTTPS](https://tailscale.com/docs/how-to/set-up-https-certificates) if prompted.
   The certificate hostname appears in public certificate transparency logs. Use a non-sensitive machine name.
4. Copy the final **Server** and **Token** values privately. In WooKeys set **Tune → Fix with → My server**.
   Paste both values and tap **Try it**. Use the same pair under **GIF search**, enable its button and tap
   **Try the server**. The address starts with `https://` and needs no path or port.
5. In iPhone Settings → General → Keyboard → Keyboards, add WooKeys and enable **Allow Full Access**.
   Reopen the keyboard. Tap the wand to edit a draft. Tap GIF, search for **celebrate**, then hold a result
   and drag it into Messages. ABC returns to typing.

## GIF search

A search asks these sources in order and stops once it has enough:

| Source | What it searches |
|---|---|
| `folder` | GIFs in `gifs/`, plus the 12 included samples, by filename words and `tags.txt` |
| `cache` | GIFs this server has already found, by title, tags and past searches |
| `commons` | Animated GIFs on [Wikimedia Commons](https://commons.wikimedia.org/), free to reuse |

Your own GIFs come first. A dozen samples rarely fill a search, so most searches also ask Commons. Its GIFs lean
toward diagrams, science and old film, and without smart search they come back in Commons' own order, so expect
some odd matches. Each Commons result links to its file page, which names the author and licence. Many licences
ask for credit when you share a GIF publicly.

**Smart search** turns on when you add an Anthropic key. Claude Haiku rewrites each search into better phrasings,
looks at a few frames of each candidate and ranks them. Your Anthropic account pays for each new search; repeated
searches come from the server's index. Run `sh setup.sh --key` to add, change or remove the key.

**GIPHY, KLIPY and Tenor aren't included.** GIPHY's and KLIPY's API terms don't allow a server that caches,
indexes, re-ranks or mixes their GIFs with other sources without their written approval, even with your own key.
Tenor's API shut down on June 30, 2026.

## Make it yours

- Copy GIFs into `gifs/`. Names like `party-parrot.gif` are searchable immediately as “party” or “parrot”. To add
  more words, put a `tags.txt` in the same folder with lines like `party-parrot.gif: bird dance celebrate`. Use
  trusted GIF files up to 10 MiB.
- Put settings in a file named `.env` beside `compose.yaml`, one per line, then run `sh setup.sh` again:
  - `SOURCES=folder,cache` keeps every search on this computer. The default is `folder,cache,commons`.
  - `MODEL=qwen2.5:3b` tries a different local Ollama chat model. Larger models need more memory.
    Edits must finish within 60 seconds.
  - `CONTACT=you@example.com` adds your email address or web page to the User-Agent Wikimedia sees.
    Wikimedia asks automated clients for a way to reach whoever runs them. Without it, the project's page is used.
  - `CACHE_SIZE=1GB` caps the disk used for downloaded GIFs and previews.
- Change `tune()` in `server.py`, or how it builds the GIF engine, and rerun setup to rebuild. `gifserver/` is a
  copy of the WooKeys GIF server's engine and is replaced on each update, so make changes in `server.py`.
- Tune accepts a JSON POST at `/` with `text`, `strength`, `fixCapitalization`, `instructions` and
  `replaceInstructions`, returning `{"text":"…"}`. GIF routes are `GET /v1/health`, `POST /v1/search`,
  `GET /v1/preview/{id}`, `GET /v1/gif/{id}` and `POST /v1/picked`. Every request uses
  `Authorization: Bearer <token>`.

## Operation and privacy

[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) makes the endpoint reachable within
your tailnet. The server binds to loopback in the Tailscale container's network namespace. Compose publishes
no host ports. Keep Funnel off. Limit access to this node on TCP 443 with your tailnet policy.
The server generates a random token and stores it in the settings volume. Anyone with Docker access on
the host can read it. Don't share terminal output, sign-in links, tokens, `.env` or volumes.

The host receives requested text and edit instructions, searches, preview and GIF requests and picks.
Edits run in Ollama on this computer, with cloud features disabled, and aren't stored. GIF searches and picks are
kept in the server's index, with the GIFs and previews it has downloaded, so repeat searches are instant and picked
GIFs rank higher. The logs record a search's length and timing, never its words.

Searches that reach Commons send their words to Wikimedia, and the GIFs are downloaded from it. With an Anthropic
key, searches and a few small frames of each candidate GIF also go to Anthropic. Docker and Ollama need internet
for downloads. Tailscale manages device connections and certificates. Other server implementations can handle data
differently.

| Task | Command |
|---|---|
| Check locally without configuring Serve or signing in | `sh setup.sh --local` |
| Add, change or remove the Anthropic key | `sh setup.sh --key` |
| Run integration tests on the running stack | `docker compose exec -T keyboard python - < test_server.py` |
| Show the current URL | `docker compose exec tailnet tailscale serve status` |
| Recover the token in a private terminal | `docker compose exec keyboard python server.py token` |
| Stop and keep all volumes | `docker compose down` |
| Restart or finish a previous setup | `sh setup.sh` |
| Forget searches, picks and downloaded GIFs | `docker compose down`, `docker volume rm wookeys_index`, then `sh setup.sh` |
| Rotate the token | `docker compose exec keyboard rm /state/token`, then `docker compose restart keyboard` and recover the new token |

The project uses the Compose name `wookeys`. Keep a single installation per Docker host. Named volumes
retain Tailscale identity, models, token and the GIF index. Removing volumes deletes them. To retire the node,
stop the stack and remove the device in the Tailscale admin console.

If setup stalls, check Docker's memory limit, network and free disk space. Check `docker compose ps`
and `docker compose logs --tail=30 keyboard ollama`. For connection errors verify both devices are
online, the iPhone's Tailscale VPN is active, HTTPS is enabled, and the exact printed address is allowed.
A 401 response means the token is missing or wrong. Only use a GIF or text you have permission to process.
