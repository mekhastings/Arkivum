# homepuff2 manual one-time setup (needed before CI deploy)

`ark_memory` deploy `X Process completed with exit code 127` because `python3.12-venv` missing and runner cannot `sudo`.

Run once over `ssh khasti@homepuff2`:

```bash
sudo apt update && sudo apt install -y python3.12-venv rsync
sudo mkdir -p /srv/ark-memory /srv/backups
sudo chown -R khasti:khasti /srv/ark-memory /srv/backups
# optional for passwordless deploy (otherwise run deploy manually)
sudo visudo
# add: khasti ALL=(ALL) NOPASSWD: /usr/bin/apt-get, /bin/systemctl, /usr/bin/rsync, /bin/cp, /usr/bin/apt
```

Then `Actions -> ci` will succeed: test (1m18s) -> deploy-homepuff2 rsyncs to /srv/ark-memory and enables ark-memory.service on 127.0.0.1:8765.
Memory usable immediately (FTS5 BM25 + BFS windowed graph) before windows llamacpp; reflect stays 202 queued until windows box healthy.
