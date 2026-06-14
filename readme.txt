==============================================================================
 PiManager - a Discord bot for managing your Raspberry Pi
==============================================================================

A lightweight Discord bot for monitoring and controlling a Raspberry Pi 3
(or any Debian-based Linux box). It reports system status, watches the CPU
temperature and posts warnings, shows uptime/runtime info, and lets you
reboot or shut down the Pi remotely.

All commands are locked down to the bot owner plus an explicit allow-list of
Discord user IDs. Nobody else can use any command.


------------------------------------------------------------------------------
 FEATURES
------------------------------------------------------------------------------
  !status      Full overview: temp, CPU%, load, memory, disk, swap, uptime,
               throttling state, and IP address.
  !temp        Current CPU temperature, core voltage, and throttling flags.
  !uptime      System uptime, boot time, and bot uptime.
  !top [n]     Top N processes by CPU usage (default 5, max 20).
  !ip          Hostname and network interface addresses.
  !ping        Bot gateway latency.
  !run [name]  Run a whitelisted shell command (defined in config.json).
  !reboot      Reboot the Pi (asks for "yes" confirmation first).
  !shutdown    Power off the Pi (asks for "yes" confirmation first).
  !restartbot  Restart the bot process itself.
  !help        List all commands.

  Automatic temperature warnings are posted to a chosen channel when the CPU
  crosses the warning or critical threshold, and again when it recovers.


------------------------------------------------------------------------------
 1. CREATE THE DISCORD BOT
------------------------------------------------------------------------------
  1. Go to https://discord.com/developers/applications and click
     "New Application". Give it a name (e.g. PiManager).
  2. Open the "Bot" tab -> "Add Bot".
  3. Under "Privileged Gateway Intents", enable "MESSAGE CONTENT INTENT".
     (The bot reads the text of "!" commands, so this is required.)
  4. Click "Reset Token" and copy the token. Keep it secret.
  5. Invite the bot to your server: open the "OAuth2 > URL Generator" tab,
     tick the "bot" scope, give it at least "Send Messages" and
     "Read Message History" permissions, then open the generated URL.


------------------------------------------------------------------------------
 2. FIND THE REQUIRED IDS
------------------------------------------------------------------------------
  In Discord, enable Developer Mode:
    User Settings -> Advanced -> Developer Mode = ON

  Then:
    - Right-click your own name -> "Copy User ID"  (this is your owner_id)
    - Right-click any other trusted user -> "Copy User ID" for the allow-list
    - Right-click the channel you want temperature alerts in -> "Copy Channel ID"
      (this is alert_channel_id; set to 0 to disable alerts)


------------------------------------------------------------------------------
 3. INSTALL ON THE RASPBERRY PI
------------------------------------------------------------------------------
  Copy this whole folder onto the Pi (scp, git, USB drive, etc.), then:

    cd ~/PiManager
    python3 -m venv venv
    source venv/bin/activate
    pip install --upgrade pip
    pip install -r requirements.txt

  (No virtual environment is needed on your dev machine - only on the Pi.)


------------------------------------------------------------------------------
 4. CONFIGURE
------------------------------------------------------------------------------
  Copy the example config and edit it:

    cp config.example.json config.json
    nano config.json

  Fill in:
    token                  - your bot token from step 1
    owner_id               - your Discord user ID (always authorized)
    allowed_user_ids       - list of other user IDs allowed to use the bot
    alert_channel_id       - channel ID for temperature alerts (0 = off)
    temp_warn_celsius      - warning threshold (default 70)
    temp_critical_celsius  - critical threshold (default 80)
    temp_check_seconds     - how often to check temperature (default 60)
    allowed_shell_commands - name -> shell command pairs for the !run command

  config.json holds your secret token - do not commit or share it.


------------------------------------------------------------------------------
 5. ALLOW REBOOT / SHUTDOWN (passwordless sudo)
------------------------------------------------------------------------------
  The !reboot and !shutdown commands call sudo. Allow them without a password.

  Run:
    sudo visudo -f /etc/sudoers.d/pimanager

  Add this line (replace 'pi' with the user that runs the bot):
    pi ALL=(ALL) NOPASSWD: /sbin/reboot, /sbin/shutdown

  Save and exit. If you skip this step, status/temp/uptime still work, but
  reboot/shutdown will fail with a sudo password error.


------------------------------------------------------------------------------
 6. RUN IT
------------------------------------------------------------------------------
  Quick test (with the venv active):
    python3 bot.py

  You should see "Logged in as ..." and the bot should respond to !status.
  Press Ctrl+C to stop.


------------------------------------------------------------------------------
 7. RUN AUTOMATICALLY ON BOOT (recommended: systemd)
------------------------------------------------------------------------------
  Create the service file:
    sudo nano /etc/systemd/system/pimanager.service

  Paste (adjust the user and paths if different):

    [Unit]
    Description=PiManager Discord Bot
    After=network-online.target
    Wants=network-online.target

    [Service]
    Type=simple
    User=pi
    WorkingDirectory=/home/pi/PiManager
    ExecStart=/home/pi/PiManager/venv/bin/python3 /home/pi/PiManager/bot.py
    Restart=always
    RestartSec=5

    [Install]
    WantedBy=multi-user.target

  Then enable and start it:
    sudo systemctl daemon-reload
    sudo systemctl enable pimanager
    sudo systemctl start pimanager

  Check status / logs:
    systemctl status pimanager
    journalctl -u pimanager -f

  With Restart=always set, the !restartbot command will cleanly bounce the
  bot and systemd will bring it straight back.


------------------------------------------------------------------------------
 SECURITY NOTES
------------------------------------------------------------------------------
  - Only the owner_id and allowed_user_ids can run ANY command. Unauthorized
    users are ignored silently.
  - The !run command only executes commands you explicitly whitelist in
    config.json - it does not allow arbitrary shell input.
  - Keep config.json private; it contains your bot token.
  - reboot/shutdown both require an explicit "yes" confirmation in chat.


------------------------------------------------------------------------------
 TROUBLESHOOTING
------------------------------------------------------------------------------
  Bot starts but ignores commands:
    -> Make sure MESSAGE CONTENT INTENT is enabled (step 1.3).
    -> Make sure your user ID is in owner_id or allowed_user_ids.

  Temperature shows "unavailable":
    -> Normal on non-Pi hardware. On a real Pi it reads
       /sys/class/thermal/thermal_zone0/temp or vcgencmd.

  reboot/shutdown fails:
    -> Configure passwordless sudo (step 5).

  "Missing dependency 'psutil'":
    -> Activate the venv and run: pip install -r requirements.txt
==============================================================================
