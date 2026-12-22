# Running lookout jobs on a server

This is what we learned moving a set of jobs from a laptop to a small cloud server, so that the laptop can close
and the jobs keep running. The README covers the mechanics: [Running on Linux](../README.md#running-on-linux) (the
bootstrap script and the systemd mapping), [Hosts](../README.md#hosts), [Deploying to another
machine](../README.md#deploying-to-another-machine), the [Dead-man check](../README.md#dead-man-check), and [the Jobs
page](../README.md#the-jobs-page). This page is the rest: choosing a host, moving jobs without running them twice,
backups, publishing the Jobs page behind a sign-in, and rebuilding the server from nothing.

Names below are placeholders: `server` is the machine's name in `~/.config/lookout/config.toml`, `<user>@<address>`
is its login, `example.com` is your domain, and `<team>` is your Cloudflare Zero Trust team name.

## Choosing a host

A small VPS is plenty. A 2-core, 4 GB, 40 GB Debian VPS running four repos' jobs (polling jobs every few minutes,
a keep-alive web dashboard, a daily headless Chromium job, and the Jobs page) used about 0.5 GB of memory, no swap,
and under a fifth of its disk.

Check where your jobs' services will see you from before you commit to a provider or a region. Some sites refuse
datacenter IP ranges, or IPs outside their country, and the failure doesn't look like a refusal: one US government
map service reset the TLS connection from a Canadian datacenter while every commercial site worked. Before paying for
a long term, run each job once from the server in its dry-run or no-send mode and treat it as a go/no-go:

```sh
ssh -i ~/.config/lookout/deploy_ed25519 -o BatchMode=yes <user>@<address> 'curl -sS -o /dev/null -w "%{http_code}\n" https://service.example.com/'
```

When a service refuses the server and there's no other host to use, look for a mirror of the same data (public
datasets are often republished by a mapping or data vendor). Prefer the original and fall back to the mirror, mark
results from the mirror as approximate, and have the job flag an approximate result for a person instead of acting on
it. Mirrors are often simplified, so they disagree with the original near edges.

## Debian notes

- Install the distribution's browser (`sudo apt-get install chromium`) and point Playwright at it
  (`chromium.launch(executable_path="/usr/bin/chromium")`) instead of running `playwright install chromium`. The
  package brings its own libraries, so the bootstrap script's `--chromium` isn't needed, every venv skips a large
  download, and unattended upgrades keep the browser patched.
- A stock server has no `rg`. Scripts and one-off commands run over ssh should use `grep`.
- Lingering has to be on (the bootstrap script does it); without it, the jobs stop when your ssh session ends.
- Set the timezone with the bootstrap script's `--timezone` when a job does something at a local time of day.
- For scripted ssh, add `-o BatchMode=yes` along with the deploy key, so a missing or refused key fails right away
  instead of waiting at a password prompt.

## Moving a job without running it twice

A job must never run on two machines at once: two copies send two emails and race on the same state file. The
README's [steps for moving a job](../README.md#deploying-to-another-machine) are the order to follow. What to add:

- Move a job between its runs, not in the middle of something it tracks across runs. A job that records in the
  morning what it checks in the afternoon loses that record if it moves at noon without its state.
- After `lookout off <job>` on the old machine and the deploy, compare the state before turning the job on: run
  `shasum -a 256 <files>` on the Mac and `sha256sum <files>` on the server over the job's `files`, and turn it on only
  when they match.
- `--overwrite-files` replaces the server's state with the deploying machine's copy, so it needs `--job` once the repo
  is on the server, to keep it from replacing other jobs' live state.
- A deploy restarts the jobs it installs. Give a job that runs for hours a `busy` command (in the README), so a
  deploy in the middle of its run is refused. To deploy without waiting for it, stage the deploy with `--when-idle`, and
  the server applies it when the job is done (the README's "Staging a deploy for later").
- Once a job has moved, the old machine's copy of its `data/` goes stale. Anything that reads that data on the old
  machine (a script, a notebook, an assistant session) should read the server's copy or a backup instead.

## Backups

A provider's included VPS backup or snapshot is worth turning on, since it costs nothing and restores the whole
disk, but it isn't disaster recovery: it usually keeps one restore point, sits in the same datacenter, and can't be
downloaded. Keep a copy somewhere else too. What worked was a daily lookout job on the server that copies each repo's
`data/` folder to Google Drive with [rclone](https://rclone.org). The server pushes its own backups, so no laptop has
to be awake for them, and the copies show up in Drive (and in Drive for Desktop), so you can restore to a new server
or run the jobs locally from them.

### A Google client of your own

rclone's built-in Google client is shared by every rclone user, and its sign-in can fail with `Error 403:
rate_limit_exceeded`. Make your own:

1. In the [Google Cloud console](https://console.cloud.google.com/), make a new project for this, not one shared
   with other work, and enable the Google Drive API.
2. Under Google Auth Platform, set up the consent screen as External. Publish it to production. While it's in testing,
   Google expires refresh tokens after 7 days, which breaks a backup a week after you set it up. The publish button
   stays disabled until the branding page has an app home page, a privacy policy link, and an authorized domain
   matching them (a page on a code host you control works for both links).
3. Make an OAuth client of type Desktop app and keep its client ID and secret.

Use the `drive.file` scope. It lets rclone see and change only the files it made, so a leaked token can't read the
rest of the Drive, and Google doesn't require app verification for it. It also means `rclone lsd gdrive:` lists
nothing until the first backup has run.

### Signing in from a machine with a browser

The server has no browser, so get the token on a machine that does, then write the server's config. Put the client
in a file only you can read and pass it to `rclone authorize` as base64url without padding (plain base64, or base64
with `=` padding, makes rclone fail to parse it):

```sh
umask 077
printf '{"client_id":"%s","client_secret":"%s","scope":"drive.file"}' "$CLIENT_ID" "$CLIENT_SECRET" > client.json
rclone authorize drive "$(base64 < client.json | tr -d '=\n' | tr '+/' '-_')" --auth-no-open-browser > token.out
```

Open the link it prints, sign in, and allow access. rclone writes what to paste on the remote machine after the line
`Paste the following into your remote machine --->`. Recent versions print a base64url blob of `{"token": "<token
JSON as a string>"}` there, while older ones print the token JSON itself. Debian 13 ships rclone 1.60, which expects
the plain token, so decode the blob and write the config yourself:

```sh
python3 - <<'EOF'
import base64, json, os
lines = open("token.out").read().splitlines()
blob = lines[lines.index("Paste the following into your remote machine --->") + 1].strip()
try:
    data = json.loads(base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4)))
    token = json.loads(data["token"]) if isinstance(data["token"], str) else data["token"]
except ValueError:
    token = json.loads(blob)
assert token.get("refresh_token"), "no refresh token"
client = json.load(open("client.json"))
conf = (f"[gdrive]\ntype = drive\nclient_id = {client['client_id']}\nclient_secret = {client['client_secret']}\n"
        f"scope = drive.file\ntoken = {json.dumps(token, separators=(',', ':'))}\n")
fd = os.open("rclone.conf", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, conf.encode())
os.close(fd)
EOF
ssh -i ~/.config/lookout/deploy_ed25519 -o BatchMode=yes <user>@<address> 'umask 077 && mkdir -p ~/.config/rclone && cat > ~/.config/rclone/rclone.conf' < rclone.conf
rm client.json token.out rclone.conf
```

Keep a copy of `rclone.conf` in a password manager if you want a rebuild to skip this step.

### The backup job

For each repo, sync `data/` into a `current` folder and have rclone move whatever the sync replaces or deletes into a
dated folder beside it:

```sh
rclone sync ~/workspace/<repo>/data "gdrive:Server backups/current/<repo>/data" \
  --backup-dir "gdrive:Server backups/old/2026-12-20_0300/<repo>/data" \
  --exclude "**/chrome-profile/**" --exclude "*.lock" --exclude "*.tmp" --retries 3 --low-level-retries 10
```

Then list the run folders with `rclone lsf --dirs-only "gdrive:Server backups/old"` and `rclone purge` the ones
older than your retention (30 days, say). `current` always holds the newest copy, and `old/<run>` holds what each run
replaced, so any file can be brought back to any day in the window. Leave out browser profiles, which are large,
change on every run, and hold live sessions. Run it as an interval job (`interval = 86400`); the first run uploads
everything and takes a while.

The first run can leave duplicate folders: Drive allows two folders with the same name, and rclone's parallel
uploads can each create one. `rclone dedupe --dedupe-mode newest "gdrive:Server backups"` merges duplicate folders
first, then keeps the newest of any duplicate files.

To restore, `rclone copy "gdrive:Server backups/current/<repo>/data" ~/workspace/<repo>/data` on the new machine, or
copy the folder out of Drive for Desktop.

## Publishing the Jobs page behind a sign-in

The Jobs page and other dashboards bind 127.0.0.1. An ssh tunnel or Tailscale (in the README) is enough for one
person. To open them from any browser, a phone included, without opening a port, use a Cloudflare Tunnel with
Cloudflare Access in front of it. This needs a domain on Cloudflare and the free Zero Trust plan.

The tunnel's `cloudflared` connects out to Cloudflare, so the server needs no open port, and nothing points at the
server's IP: a rebuilt server with a new address is back online as soon as `cloudflared` runs there with the same
token. Access makes everyone sign in at Cloudflare before a request reaches the server, so bots and strangers never
reach the page.

Set it up in this order, so nothing is public before the sign-in exists:

1. **Google as a login method.** In the Google project above, make an OAuth client of type Web application whose
   authorized redirect URI is `https://<team>.cloudflareaccess.com/cdn-cgi/access/callback`. In Zero Trust, add
   Google under the login methods with that client's ID and secret. The URI contains the team name, so if you rename
   the team, update the client's redirect URI too.
2. **The Access application.** Add a self-hosted application with every public hostname you'll publish (say
   `jobs.example.com` and `dashboard.example.com`), and an Allow policy whose include rule is Emails, listing the
   people who may sign in. Under authentication, turn off accepting all identity providers, pick Google, and turn on
   instant authentication so people go straight to Google. A session of a week or a month saves signing in every
   day.
3. **The tunnel.** Create a Cloudflare tunnel and store its token on the deploying machine as the secret
   `cloudflare-tunnel-token`. Install `cloudflared` on the server with the bootstrap script's `--cloudflared`, and
   run it as a job, so a deploy sends the token and the tunnel comes back with everything else:

   ```toml
   [jobs.tunnel]
   title = "Cloudflare tunnel"
   hidden = true        # a switch on the page would cut off the page it's on
   hosts = ["server"]
   secrets = ["cloudflare-tunnel-token"]

   [[jobs.tunnel.agents]]
   name = "tunnel"
   command = ["/usr/bin/cloudflared", "--no-autoupdate", "tunnel", "run", "--token-file",
              "{home}/.config/lookout/secrets/cloudflare-tunnel-token"]
   keep_alive = true
   log = "tmp/tunnel.log"
   ```

   Put it in the same repo as the Jobs page. `lookout off tunnel` on the server stops it.
4. **Routes.** On the tunnel, add a published application per hostname pointing at the local service
   (`http://localhost:8765` for the Jobs page). Cloudflare creates the DNS records.
5. **The page's host check.** The page answers only to names it knows. Add the hostname to the server's
   `~/.config/lookout/config.toml`, then restart the page (`lookout off <page job>` and `lookout on <page job>`), since
   it reads the file at startup:

   ```toml
   [serve]
   allowed_hosts = ["jobs.example.com"]
   ```

   Changes from the page then send the `https://jobs.example.com` origin, which the page accepts for a listed host.
6. **Check it.** `curl -sI https://jobs.example.com/` should answer with a redirect to
   `<team>.cloudflareaccess.com`, never with the page.

A dashboard of your own that only answers `Host: localhost:<port>` can have the route rewrite the header (the
route's HTTP Host Header setting, under its additional settings). Do that only when the app's changes also need
something a browser on another site can't send, such as a custom request header, since with the rewrite the app can
no longer tell local requests from tunneled ones. Point a job's `links` in jobs.toml at the public address, since a
`localhost` link opens the viewer's own machine.

## Known limits

- The page draws an on/off switch on every panel item, so a panel that only reports status (a progress card, say)
  still shows switches. Its command has to refuse `on` and `off` with a clear message.
- The page polls panels one after another, so one slow panel `status` delays the rest. A panel that calls a slow API
  should cache its answer for a minute or two.

## Rebuilding the server

Everything in git comes back with a deploy. These live only on the server or on the deploying machine:

| What | Where | How it comes back |
| --- | --- | --- |
| Job secrets | `~/.config/lookout/secrets` | `lookout deploy` copies them from the deploying machine |
| Machine name and known hosts | `~/.config/lookout/config.toml` | written by the first deploy |
| `[serve] allowed_hosts` | the same file | by hand |
| Job state and config | each repo's `data/` | the Drive backup |
| rclone's Drive token | `~/.config/rclone/rclone.conf` | your saved copy, or sign in again |
| The tunnel token | `~/.config/lookout/secrets`, with the other job secrets | `lookout deploy` copies it |

The order:

1. Create the server with your deploy key's public half and run the bootstrap script, with `--cloudflared` when a
   tunnel job publishes the dashboards.
2. Install rclone (the bootstrap script's `--rclone`), put back `rclone.conf`, and restore each repo's `data/` from Drive. Doing this before the deploy
   means the deploy finds the state already there and leaves it alone.
3. `lookout deploy server --off` for each repo, so nothing starts before you've looked.
4. Add `[serve] allowed_hosts`.
5. `lookout on` each job, the tunnel included, check the Jobs page through its public address, and watch for the next heartbeat.
