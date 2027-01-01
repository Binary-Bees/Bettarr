<img src="app/logo.webp" alt="" width="96">

# Bettarr

A phone-friendly library manager that sits on top of your own Radarr and Sonarr.
See what every file is and how big it is, pick a better or smaller release without
the fiddly screens, and find out what happened to every download.

**Bettarr does not find, host or include any content.** It has no indexers and no
download sources. It only talks to the Radarr and Sonarr you already run. Use it
only with content you have the right to download.

## What it does

- Overview of where your disk space goes
- Movies and episodes with quality and size, as posters or columns
- One-tap upgrade, interactive search, and "Smallest good one"
- Downloads you asked for stay listed: searching, downloading, done, failed or nothing found
- Failed downloads with the reason, "Try the next one", discard or hide
- "Good enough": stop upgrades for the titles you choose
- Flags for special versions (director's cut, unrated, theatrical and more)
- Language preferences and size limits
- Folder check: tells you what to move so Radarr and Sonarr can import it
- Light and dark mode

## Install

You need Docker, and Radarr and/or Sonarr.

```bash
git clone https://github.com/Binary-Bees/Bettarr.git
cd Bettarr
mkdir config
docker compose up -d --build
```

Open `http://<your-server>:8095`. The first time, it asks for a setup code.
Find it with `docker logs bettarr`. Then choose a password and paste your Radarr and
Sonarr API keys (Settings, General in each app).

### With Portainer

Add a stack, choose **Repository**, and enter this repository's address. Under
**Environment variables** set `CONFIG_DIR` to a folder on your server (needed,
because a relative folder would land inside Portainer's own copy), `PUID` and
`PGID` to its owner, and optionally the other values listed in `docker-compose.yml`.
To update later, open the stack and choose **Pull and redeploy**.

## What it changes

Bettarr never moves, renames or deletes files in your library itself. It asks Radarr
and Sonarr to search, download and import. The one setting it changes is **Monitored**,
and only for titles you mark "Good enough".

To reach it away from home, put it behind a VPN or an HTTPS tunnel. Do not expose
the plain port to the internet.

## Licence

MIT. © JMZ
