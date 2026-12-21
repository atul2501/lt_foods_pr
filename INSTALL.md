# Server setup (simple)

Everything stays inside **one folder**, `lt_foods_pr`:

| What | Where |
|---|---|
| Code | `lt_foods_pr/` |
| Python packages | `lt_foods_pr/.venv/` |
| Settings | `lt_foods_pr/.env` |
| Results | `lt_foods_pr/data/` |
| Logs | `lt_foods_pr/logs/` |

The setup doesn't install anything system-wide and doesn't use `sudo`, system services or firewall
changes, so other programs on the server aren't touched.

You need `git` and **Python 3.11 or 3.12** on the server.

---

## 1. Check Python

```bash
python3 --version
```

- `3.11.x` or `3.12.x`: good.
- Anything else: try `python3.12 --version` or `python3.11 --version`. Use whichever one works
  instead of `python3` in step 3. (Python 3.10 and 3.13 won't work.)

## 2. Get the code (first time only)

```bash
cd ~
git clone -b feature/india-gst-fields https://github.com/atul2501/lt_foods_pr.git
cd lt_foods_pr
```

The repo is private: for the password, enter a GitHub **personal access token**.

## 3. Create the Python environment

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

This takes 5-15 minutes. Everything is installed into `.venv` only.

## 4. Settings

```bash
cp .env.example .env
nano .env
```

Fill in:

| Setting | Value |
|---|---|
| `OLLAMA_API_KEY` | your key from https://ollama.com/settings/keys |
| `API_KEY` | a long random string (command below) |
| `API_BASIC_USERS` | `sap_user:some_password`, which SAP uses to log in |
| `IMAP_HOST`, `IMAP_USERNAME`, `IMAP_PASSWORD` | the invoice mailbox (an app password) |
| `IMAP_ALLOWED_SENDERS` | vendor emails/domains, e.g. `ap@chep.com,@supplier.co.uk` |

No email reading needed? Set `EMAIL_ENABLED=false` and skip the `IMAP_*` lines.

Generate a random key with:

```bash
.venv/bin/python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Save in nano with `Ctrl+O`, `Enter`, `Ctrl+X`.

## 5. Start

```bash
./run.sh
```

This starts the API and the email reader in the background. If either one crashes, `run.sh`
restarts it.

- The API runs on port **8002**. To use another port: `PORT=8001 ./run.sh`
- If the port is already used by another program, `run.sh` refuses to start, so it can't
  take over another app's port. Pick a free port with `PORT=...`.

| Command | Does |
|---|---|
| `./run.sh status` | is it running? |
| `./run.sh logs` | follow the logs (Ctrl+C stops following, not the app) |
| `./run.sh stop` | stop |
| `./run.sh restart` | restart (needed after changing `.env`) |

## 6. Test

```bash
curl http://localhost:8002/healthz
```

Expected: `{"status":"ok"}`. API docs in a browser: `http://SERVER_IP:8002/docs`

---

## Update to the latest code (git pull)

```bash
cd ~/lt_foods_pr
./run.sh stop
git pull origin feature/india-gst-fields
.venv/bin/pip install -r requirements.txt
./run.sh
```

`git pull` keeps your `.env`, `data/`, `logs/` and `.venv`. **Never** run `git clean` or
`git reset --hard` in this folder: `git clean` deletes the results in `data/`.

## Start automatically after a server reboot (optional)

`run.sh` doesn't come back by itself after a reboot. To make it start again, add it to
**your own** crontab (other users and programs aren't affected):

```bash
crontab -e
```

Add this line at the bottom:

```
@reboot cd $HOME/lt_foods_pr && ./run.sh
```

## If something goes wrong

| Problem | Fix |
|---|---|
| `ImportError: libGL.so.1` | The server is missing OCR libraries. Ask the admin to run `sudo apt install -y libgl1 libglib2.0-0 libgomp1`. It only adds libraries and changes nothing else. |
| `pip install` fails on paddlepaddle/numpy | Wrong Python version, see step 1 |
| "Port ... is already in use" | `PORT=8010 ./run.sh` (any free port) |
| API answers 503 | `API_KEY` / `API_BASIC_USERS` empty in `.env` |
| API answers 401 | wrong key or password in the request |
| Anything else | `./run.sh logs`, or `logs/run.log` for crashes |

## Remove completely

```bash
cd ~/lt_foods_pr && ./run.sh stop
cd ~ && rm -rf lt_foods_pr        # also deletes the results in data/
```

Nothing else on the server needs to be cleaned up.
