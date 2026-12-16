# PiManager

A small Discord bot for monitoring and controlling a Raspberry Pi (or any Linux box).
It reports system status, warns you when the CPU gets hot, and can reboot or shut
down the Pi remotely.

- **Slash commands** with built-in autocomplete. No message-content intent needed.
- **One dependency** (`discord.py`). Stats come straight from `/proc` and `/sys`.
- **Locked down**: only the owner and an allow-list of user IDs can use it. Anyone
  else gets a private "not authorized" reply.

## Commands

| Command          | What it does                                                        |
| ---------------- | ------------------------------------------------------------------- |
| `/status`        | Temperature, CPU %, load, memory, disk, swap, uptime, throttling, IP |
| `/temp`          | CPU temperature, core voltage, throttling flags                     |
| `/uptime`        | System uptime, boot time, bot uptime                                |
| `/top [count]`   | Top processes by CPU (1–20, default 5)                              |
| `/ip`            | Hostname and interface addresses                                    |
| `/ping`          | Gateway latency                                                     |
| `/run <name>`    | Run a shell command whitelisted in `config.toml`                    |
| `/reboot`        | Reboot, after you click **Confirm**                                 |
| `/shutdown`      | Power off, after you click **Confirm**                              |
| `/restartbot`    | Restart the bot process                                             |

If `alert_channel_id` is set, the bot posts to that channel when the CPU crosses
the warning or critical threshold, and again when it cools down.

## Setup

Requires **Python 3.11+** (Raspberry Pi OS Bookworm or newer).

### 1. Create the Discord bot

1. At <https://discord.com/developers/applications>, click **New Application**.
2. On the **Bot** tab, click **Reset Token** and copy the token. No privileged
   intents are needed.
3. On **OAuth2 → URL Generator**, tick the `bot` and `applications.commands` scopes
   and the **Send Messages** permission. Open the generated URL to invite the bot.

To get IDs, turn on **User Settings → Advanced → Developer Mode**, then right-click
a user or channel and pick **Copy ID**.

### 2. Install

```bash
git clone https://github.com/rbwats/PiManagerBot.git ~/PiManagerBot
```

```bash
cd ~/PiManagerBot && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

If you use [uv](https://docs.astral.sh/uv/), you can skip the venv: `uv run bot.py`
reads the dependencies declared at the top of `bot.py`.

### 3. Configure

```bash
cp config.example.toml config.toml && nano config.toml
```

Set `token`, `owner_id`, optionally `allowed_user_ids` and `alert_channel_id`, and
the commands `/run` may execute. The token can come from the `DISCORD_TOKEN`
environment variable instead, and `PIMANAGER_CONFIG` can point to a config file
somewhere else. Keep `config.toml` private: it holds your token and is git-ignored.

### 4. Allow reboot and shutdown

`/reboot` and `/shutdown` run `sudo -n systemctl reboot|poweroff`. Allow those
without a password (replace `pi` with the user that runs the bot):

```bash
echo 'pi ALL=(root) NOPASSWD: /usr/bin/systemctl reboot, /usr/bin/systemctl poweroff' | sudo tee /etc/sudoers.d/pimanager && sudo chmod 440 /etc/sudoers.d/pimanager
```

Everything else works without this step.

### 5. Run

Try it in the foreground first:

```bash
.venv/bin/python bot.py
```

Then install it as a service so it starts on boot. Edit `User=` and the paths in
`pimanager.service` if yours differ, then:

```bash
sudo cp pimanager.service /etc/systemd/system/ && sudo systemctl enable --now pimanager
```

```bash
journalctl -u pimanager -f
```

Slash commands are registered on startup and can take a minute to show up in
Discord the first time.

## Upgrading from the old `!` command version

- Commands are now slash commands (`/status` instead of `!status`). You can turn
  off the **Message Content Intent** in the developer portal.
- Re-invite the bot with the `applications.commands` scope (step 1.3).
- `config.json` is replaced by `config.toml`. Copy `token`, `owner_id`,
  `allowed_user_ids` and `alert_channel_id` across. The `temp_*` settings move
  under `[temperature]`, and `allowed_shell_commands` becomes `[commands]`.
  `command_prefix` is gone.
- `psutil` is no longer needed.
- Update the sudoers rule (step 4) and the service file: the venv is now `.venv`,
  and `Restart=on-failure` replaces `Restart=always`.

## Troubleshooting

- **Commands don't appear**: make sure the bot was invited with the
  `applications.commands` scope, then restart Discord.
- **"Not authorized"**: your user ID must be `owner_id` or in `allowed_user_ids`.
- **Temperature "unavailable"**: normal on non-Pi hardware.
- **Voltage or throttling missing**: these need `vcgencmd`; the bot's user must be
  in the `video` group.
- **Reboot or shutdown fails**: set up passwordless sudo (step 4).
