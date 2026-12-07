# memory-server manual one-time setup (needed before CI deploy)

`ark_memory` deploy `X Process completed with exit code 127` because `python3.12-venv` missing and runner cannot `sudo`.

Run once over `ssh service-user@memory-server`:

```bash
sudo apt update && sudo apt install -y python3.12-venv rsync
sudo mkdir -p /opt/ark-memory /var/backups/ark-memory
sudo chown -R service-user:service-user /opt/ark-memory /var/backups/ark-memory
# optional for passwordless deploy (otherwise run deploy manually)
sudo visudo
# add: service-user ALL=(ALL) NOPASSWD: /usr/bin/apt-get, /bin/systemctl, /usr/bin/rsync, /bin/cp, /usr/bin/apt
```

Then `Actions -> ci` will succeed: test (1m18s) -> deploy-memory-server rsyncs to /opt/ark-memory and enables ark-memory.service on 127.0.0.1:8765.
Memory usable immediately (FTS5 BM25 + BFS windowed graph) before windows llamacpp; reflect stays 202 queued until windows box healthy.

## Current state (2026-12-06, v4.2 sqlite-vec)

The one-time setup above is complete (venv exists, service running). Since then:

- CI (.github/workflows/ci.yml) rsyncs main to /opt/ark-memory, rebuilds
  /opt/ark-memory/.venv, and attempts systemctl restart on every push to main.
  v4.2 dependencies (sqlite-vec>=0.1.9, wheel-only, no compiler, no
  python3.12-dev) are installed by CI; annoy is gone (abandoned upstream) --
  nothing to uninstall. ARK_ANN_PATH and memory.ann are obsolete.
- The deploy job now fails loudly if /api/boot is still 404 after the restart
  attempt -- a silent no-op deploy (sudo unavailable) shows as red CI, not
  green.
- Remaining manual steps for full v4.2 activation:
  1. Provision /etc/ark-memory/ark-memory.env (root:root, mode 0640) with
     ARK_API_KEY=<shared secret>. Clients must carry the key BEFORE the
     restart flips enforcement. ARK_EMBEDDING_URL defaults to
     http://127.0.0.1:8080 in code; set it only to override. Embeddings
     use the OpenAI /v1/embeddings protocol; ARK_EMBED_MODEL (default
     embeddinggemma-300m-Q4_0) names the llama-swap alias to load.
  2. Either grant the runner restart rights (sudoers NOPASSWD for
     /bin/systemctl restart ark-memory.service) or run
     sudo systemctl restart ark-memory.service manually after the next deploy.
- Live DB migrates user_version 2 -> 3 automatically at first boot of the new
  code (additive, single transaction).
