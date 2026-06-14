#!/usr/bin/env python3
"""
PiManager - a Discord bot for managing a Raspberry Pi.

Provides system status, temperature monitoring/warnings, uptime/runtime info,
and remote power control (reboot/shutdown). All commands are restricted to the
bot owner and an explicit allow-list of user IDs.

Designed to run on a Raspberry Pi 3 (Raspberry Pi OS / Debian-based Linux).
"""

from __future__ import annotations  # allow `X | None` hints on Python 3.9 (Bullseye)

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord.ext import commands, tasks

try:
    import psutil
except ImportError:
    print("Missing dependency 'psutil'. Install requirements with: pip install -r requirements.txt")
    sys.exit(1)


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

CONFIG_PATH = Path(__file__).with_name("config.json")


def load_config() -> dict:
    """Load and validate config.json, exiting with a helpful message on error."""
    if not CONFIG_PATH.exists():
        print(f"Config file not found: {CONFIG_PATH}")
        print("Copy config.example.json to config.json and fill in your values.")
        sys.exit(1)

    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except json.JSONDecodeError as exc:
        print(f"config.json is not valid JSON: {exc}")
        sys.exit(1)

    token = cfg.get("token", "").strip()
    if not token or token == "PUT_YOUR_BOT_TOKEN_HERE":
        print("No bot token set in config.json. Add your Discord bot token under 'token'.")
        sys.exit(1)

    # Normalise / set sensible defaults.
    cfg.setdefault("command_prefix", "!")
    cfg.setdefault("owner_id", 0)
    cfg.setdefault("allowed_user_ids", [])
    cfg.setdefault("alert_channel_id", 0)
    cfg.setdefault("temp_warn_celsius", 70.0)
    cfg.setdefault("temp_critical_celsius", 80.0)
    cfg.setdefault("temp_check_seconds", 60)

    # Owner is always allowed.
    allowed = set(int(x) for x in cfg["allowed_user_ids"])
    if cfg["owner_id"]:
        allowed.add(int(cfg["owner_id"]))
    cfg["_authorized_ids"] = allowed

    return cfg


config = load_config()

intents = discord.Intents.default()
intents.message_content = True  # required to read command text in messages

bot = commands.Bot(
    command_prefix=config["command_prefix"],
    intents=intents,
    help_command=None,  # we provide a custom !help
)

START_MONOTONIC = time.monotonic()


# --------------------------------------------------------------------------- #
# Authorization
# --------------------------------------------------------------------------- #

def is_authorized():
    """Command check: only the owner and allow-listed user IDs may run commands."""

    async def predicate(ctx: commands.Context) -> bool:
        if ctx.author.id in config["_authorized_ids"]:
            return True
        # Silently ignore unauthorized users (no information leak).
        raise commands.CheckFailure("unauthorized")

    return commands.check(predicate)


# --------------------------------------------------------------------------- #
# System helpers
# --------------------------------------------------------------------------- #

def read_cpu_temp() -> float | None:
    """Return the CPU temperature in Celsius, or None if it can't be read.

    Tries the sysfs thermal zone first (works on all Pi models), then falls
    back to vcgencmd if available.
    """
    sysfs = Path("/sys/class/thermal/thermal_zone0/temp")
    if sysfs.exists():
        try:
            milli = int(sysfs.read_text().strip())
            return round(milli / 1000.0, 1)
        except (ValueError, OSError):
            pass

    vcgencmd = shutil.which("vcgencmd")
    if vcgencmd:
        try:
            out = subprocess.check_output([vcgencmd, "measure_temp"], text=True, timeout=5)
            # Format: temp=48.3'C
            return round(float(out.split("=")[1].split("'")[0]), 1)
        except (subprocess.SubprocessError, ValueError, IndexError):
            pass

    return None


def read_cpu_volts() -> str | None:
    """Return the core voltage as a string (e.g. '1.35V'), or None."""
    vcgencmd = shutil.which("vcgencmd")
    if not vcgencmd:
        return None
    try:
        out = subprocess.check_output([vcgencmd, "measure_volts"], text=True, timeout=5)
        return out.strip().split("=")[1]  # e.g. 1.3500V
    except (subprocess.SubprocessError, IndexError):
        return None


def throttled_state() -> str | None:
    """Decode vcgencmd get_throttled into a human-readable status."""
    vcgencmd = shutil.which("vcgencmd")
    if not vcgencmd:
        return None
    try:
        out = subprocess.check_output([vcgencmd, "get_throttled"], text=True, timeout=5)
        value = int(out.strip().split("=")[1], 16)
    except (subprocess.SubprocessError, ValueError, IndexError):
        return None

    flags = {
        0: "Under-voltage detected",
        1: "ARM frequency capped",
        2: "Currently throttled",
        3: "Soft temperature limit active",
        16: "Under-voltage has occurred",
        17: "ARM frequency capping has occurred",
        18: "Throttling has occurred",
        19: "Soft temperature limit has occurred",
    }
    active = [msg for bit, msg in flags.items() if value & (1 << bit)]
    if not active:
        return "OK (no throttling)"
    return ", ".join(active)


def human_timedelta(seconds: float) -> str:
    """Format a duration in seconds as e.g. '2d 3h 14m 5s'."""
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def human_bytes(num: float) -> str:
    """Format a byte count as a human-readable string."""
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024.0:
            return f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} PiB"


def get_ip_address() -> str:
    """Best-effort local IP address of the Pi."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "unknown"


def temp_emoji(temp: float | None) -> str:
    if temp is None:
        return "❓"
    if temp >= config["temp_critical_celsius"]:
        return "🔥"
    if temp >= config["temp_warn_celsius"]:
        return "⚠️"
    return "✅"


# --------------------------------------------------------------------------- #
# Background temperature monitor
# --------------------------------------------------------------------------- #

# Tracks the last alert level sent so we don't spam the channel every cycle.
# Levels: 0 = normal, 1 = warning, 2 = critical.
_last_temp_alert_level = 0


@tasks.loop(seconds=config["temp_check_seconds"])
async def temperature_monitor():
    global _last_temp_alert_level

    channel_id = config.get("alert_channel_id", 0)
    if not channel_id:
        return  # alerts disabled

    temp = read_cpu_temp()
    if temp is None:
        return

    if temp >= config["temp_critical_celsius"]:
        level = 2
    elif temp >= config["temp_warn_celsius"]:
        level = 1
    else:
        level = 0

    # Only message on a level change (escalation or recovery).
    if level == _last_temp_alert_level:
        return

    channel = bot.get_channel(channel_id)
    if channel is None:
        return

    if level == 2:
        embed = discord.Embed(
            title="🔥 CRITICAL TEMPERATURE",
            description=(
                f"CPU temperature is **{temp}°C**, at or above the critical "
                f"threshold of {config['temp_critical_celsius']}°C.\n"
                "Consider improving cooling or reducing load immediately."
            ),
            color=discord.Color.red(),
        )
    elif level == 1:
        embed = discord.Embed(
            title="⚠️ High temperature warning",
            description=(
                f"CPU temperature is **{temp}°C**, above the warning "
                f"threshold of {config['temp_warn_celsius']}°C."
            ),
            color=discord.Color.orange(),
        )
    else:
        embed = discord.Embed(
            title="✅ Temperature back to normal",
            description=f"CPU temperature has dropped to **{temp}°C**.",
            color=discord.Color.green(),
        )

    embed.timestamp = datetime.now()
    try:
        await channel.send(embed=embed)
        _last_temp_alert_level = level
    except discord.DiscordException:
        pass


@temperature_monitor.before_loop
async def before_temperature_monitor():
    await bot.wait_until_ready()


# --------------------------------------------------------------------------- #
# Events
# --------------------------------------------------------------------------- #

@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id: {bot.user.id})")
    print(f"Authorized user IDs: {sorted(config['_authorized_ids'])}")
    await bot.change_presence(activity=discord.Game(name=f"{config['command_prefix']}status"))
    if not temperature_monitor.is_running():
        temperature_monitor.start()


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CheckFailure):
        # Unauthorized or failed check — stay quiet to avoid leaking the bot's
        # command surface to strangers.
        return
    if isinstance(error, commands.CommandNotFound):
        return
    # Surface real errors to the user who issued the command.
    await ctx.send(f"⚠️ Error: `{error}`")


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

@bot.command(name="status")
@is_authorized()
async def status(ctx: commands.Context):
    """Full system status overview."""
    temp = read_cpu_temp()
    cpu_percent = psutil.cpu_percent(interval=0.5)
    load1, load5, load15 = (os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0))
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    disk = psutil.disk_usage("/")
    boot_time = psutil.boot_time()
    sys_uptime = time.time() - boot_time

    embed = discord.Embed(
        title=f"🖥️ {socket.gethostname()} — System Status",
        color=discord.Color.blurple(),
        timestamp=datetime.now(),
    )

    temp_str = f"{temp}°C {temp_emoji(temp)}" if temp is not None else "unavailable"
    embed.add_field(name="🌡️ CPU Temp", value=temp_str, inline=True)
    embed.add_field(name="⚙️ CPU Usage", value=f"{cpu_percent:.0f}%", inline=True)
    embed.add_field(
        name="📊 Load (1/5/15m)",
        value=f"{load1:.2f} / {load5:.2f} / {load15:.2f}",
        inline=True,
    )
    embed.add_field(
        name="🧠 Memory",
        value=f"{human_bytes(mem.used)} / {human_bytes(mem.total)} ({mem.percent:.0f}%)",
        inline=True,
    )
    embed.add_field(
        name="💾 Disk (/)",
        value=f"{human_bytes(disk.used)} / {human_bytes(disk.total)} ({disk.percent:.0f}%)",
        inline=True,
    )
    embed.add_field(
        name="🔁 Swap",
        value=f"{human_bytes(swap.used)} / {human_bytes(swap.total)} ({swap.percent:.0f}%)",
        inline=True,
    )
    embed.add_field(name="⏱️ System Uptime", value=human_timedelta(sys_uptime), inline=True)
    embed.add_field(
        name="🤖 Bot Uptime",
        value=human_timedelta(time.monotonic() - START_MONOTONIC),
        inline=True,
    )

    throttle = throttled_state()
    if throttle:
        embed.add_field(name="🚦 Throttling", value=throttle, inline=False)

    embed.set_footer(text=f"IP: {get_ip_address()}")
    await ctx.send(embed=embed)


@bot.command(name="temp", aliases=["temperature"])
@is_authorized()
async def temp_cmd(ctx: commands.Context):
    """Current CPU temperature and voltage."""
    temp = read_cpu_temp()
    if temp is None:
        await ctx.send("Could not read CPU temperature on this system.")
        return

    color = discord.Color.green()
    if temp >= config["temp_critical_celsius"]:
        color = discord.Color.red()
    elif temp >= config["temp_warn_celsius"]:
        color = discord.Color.orange()

    embed = discord.Embed(
        title=f"🌡️ CPU Temperature {temp_emoji(temp)}",
        description=f"**{temp}°C**",
        color=color,
        timestamp=datetime.now(),
    )
    volts = read_cpu_volts()
    if volts:
        embed.add_field(name="Core voltage", value=volts, inline=True)
    embed.add_field(
        name="Thresholds",
        value=f"warn ≥ {config['temp_warn_celsius']}°C\ncritical ≥ {config['temp_critical_celsius']}°C",
        inline=True,
    )
    throttle = throttled_state()
    if throttle:
        embed.add_field(name="Throttling", value=throttle, inline=False)
    await ctx.send(embed=embed)


@bot.command(name="uptime")
@is_authorized()
async def uptime_cmd(ctx: commands.Context):
    """Show system and bot uptime, plus boot time."""
    boot_time = psutil.boot_time()
    sys_uptime = time.time() - boot_time
    embed = discord.Embed(title="⏱️ Uptime", color=discord.Color.blurple())
    embed.add_field(name="System uptime", value=human_timedelta(sys_uptime), inline=False)
    embed.add_field(
        name="Booted at",
        value=datetime.fromtimestamp(boot_time).strftime("%Y-%m-%d %H:%M:%S"),
        inline=False,
    )
    embed.add_field(
        name="Bot uptime",
        value=human_timedelta(time.monotonic() - START_MONOTONIC),
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command(name="processes", aliases=["top", "ps"])
@is_authorized()
async def processes_cmd(ctx: commands.Context, count: int = 5):
    """Show the top processes by CPU usage. Usage: !top [count]"""
    count = max(1, min(count, 20))

    # Prime cpu_percent so the second read reflects real usage.
    for proc in psutil.process_iter():
        try:
            proc.cpu_percent(None)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    await asyncio.sleep(0.5)

    procs = []
    for proc in psutil.process_iter(["pid", "name", "memory_percent"]):
        try:
            cpu = proc.cpu_percent(None)
            procs.append((cpu, proc.info["pid"], proc.info["name"], proc.info["memory_percent"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass

    procs.sort(reverse=True)
    lines = [f"{'PID':>6}  {'CPU%':>6}  {'MEM%':>6}  NAME", "-" * 40]
    for cpu, pid, name, mem in procs[:count]:
        lines.append(f"{pid:>6}  {cpu:>6.1f}  {mem or 0:>6.1f}  {(name or '?')[:20]}")

    await ctx.send(f"```\n" + "\n".join(lines) + "\n```")


@bot.command(name="reboot", aliases=["restart"])
@is_authorized()
async def reboot_cmd(ctx: commands.Context):
    """Reboot the Raspberry Pi (requires confirmation)."""
    await _confirm_and_run(
        ctx,
        action="reboot",
        emoji="🔄",
        command=["sudo", "/sbin/reboot"],
        success_msg="🔄 Rebooting now — the bot will disconnect and return after boot.",
    )


@bot.command(name="shutdown", aliases=["poweroff"])
@is_authorized()
async def shutdown_cmd(ctx: commands.Context):
    """Shut down the Raspberry Pi (requires confirmation)."""
    await _confirm_and_run(
        ctx,
        action="shutdown",
        emoji="⏻",
        command=["sudo", "/sbin/shutdown", "-h", "now"],
        success_msg="⏻ Shutting down now. You'll need physical access to power back on.",
    )


async def _confirm_and_run(ctx, action, emoji, command, success_msg):
    """Ask the requester to confirm a destructive power action, then run it."""
    prompt = await ctx.send(
        f"{emoji} Are you sure you want to **{action}** "
        f"`{socket.gethostname()}`? Reply `yes` within 20 seconds to confirm."
    )

    def check(message: discord.Message) -> bool:
        return (
            message.author.id == ctx.author.id
            and message.channel.id == ctx.channel.id
            and message.content.strip().lower() in ("yes", "y", "confirm")
        )

    try:
        await bot.wait_for("message", check=check, timeout=20.0)
    except asyncio.TimeoutError:
        await prompt.reply(f"⏳ {action.capitalize()} cancelled (no confirmation).")
        return

    await ctx.send(success_msg)
    try:
        subprocess.Popen(command)
    except (OSError, subprocess.SubprocessError) as exc:
        await ctx.send(
            f"⚠️ Failed to {action}: `{exc}`\n"
            "Make sure passwordless sudo is configured for this command "
            "(see readme.txt)."
        )


@bot.command(name="restartbot")
@is_authorized()
async def restartbot_cmd(ctx: commands.Context):
    """Restart the bot process itself (relies on a service/auto-restart wrapper)."""
    await ctx.send(
        "♻️ Restarting the bot process. If you're running under systemd "
        "(`Restart=always`), it'll come right back."
    )
    await bot.close()
    # Exit non-zero so a supervisor restarts us.
    os._exit(1)


@bot.command(name="run", aliases=["exec"])
@is_authorized()
async def run_cmd(ctx: commands.Context, *, command: str = ""):
    """Run a whitelisted shell command. Usage: !run <name> [args]

    Only commands listed under 'allowed_shell_commands' in config.json may be
    invoked, to limit the blast radius of remote execution.
    """
    allowed = config.get("allowed_shell_commands", {})
    if not allowed:
        await ctx.send("No shell commands are whitelisted. Add some under 'allowed_shell_commands' in config.json.")
        return

    command = command.strip()
    if not command:
        names = ", ".join(f"`{k}`" for k in allowed)
        await ctx.send(f"Available commands: {names}\nUsage: `{config['command_prefix']}run <name>`")
        return

    name = command.split()[0]
    if name not in allowed:
        await ctx.send(f"`{name}` is not a whitelisted command.")
        return

    try:
        result = subprocess.run(
            allowed[name],
            shell=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = (result.stdout + result.stderr).strip() or "(no output)"
    except subprocess.TimeoutExpired:
        output = "(timed out after 30s)"
    except subprocess.SubprocessError as exc:
        output = f"(error: {exc})"

    # Discord messages cap at 2000 chars; leave room for the code fence.
    if len(output) > 1900:
        output = output[:1900] + "\n... (truncated)"
    await ctx.send(f"```\n{output}\n```")


@bot.command(name="ip", aliases=["network"])
@is_authorized()
async def ip_cmd(ctx: commands.Context):
    """Show network info: hostname and addresses."""
    embed = discord.Embed(title="🌐 Network", color=discord.Color.blurple())
    embed.add_field(name="Hostname", value=socket.gethostname(), inline=True)
    embed.add_field(name="Local IP", value=get_ip_address(), inline=True)

    addrs = psutil.net_if_addrs()
    lines = []
    for iface, addr_list in addrs.items():
        if iface == "lo":
            continue
        for addr in addr_list:
            if addr.family == socket.AF_INET:
                lines.append(f"{iface}: {addr.address}")
    if lines:
        embed.add_field(name="Interfaces", value="\n".join(lines), inline=False)
    await ctx.send(embed=embed)


@bot.command(name="ping")
@is_authorized()
async def ping_cmd(ctx: commands.Context):
    """Check the bot's Discord latency."""
    await ctx.send(f"🏓 Pong! Gateway latency: {bot.latency * 1000:.0f} ms")


@bot.command(name="help", aliases=["commands"])
@is_authorized()
async def help_cmd(ctx: commands.Context):
    """List available commands."""
    p = config["command_prefix"]
    embed = discord.Embed(
        title="📖 PiManager Commands",
        description="Restricted to the bot owner and authorized users.",
        color=discord.Color.blurple(),
    )
    entries = [
        (f"{p}status", "Full system status overview"),
        (f"{p}temp", "CPU temperature, voltage, throttling"),
        (f"{p}uptime", "System and bot uptime"),
        (f"{p}top [n]", "Top processes by CPU usage"),
        (f"{p}ip", "Network / IP information"),
        (f"{p}ping", "Bot gateway latency"),
        (f"{p}run [name]", "Run a whitelisted shell command"),
        (f"{p}reboot", "Reboot the Pi (with confirmation)"),
        (f"{p}shutdown", "Shut down the Pi (with confirmation)"),
        (f"{p}restartbot", "Restart the bot process"),
    ]
    for name, desc in entries:
        embed.add_field(name=name, value=desc, inline=False)
    await ctx.send(embed=embed)


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #

def main():
    try:
        bot.run(config["token"])
    except discord.LoginFailure:
        print("Login failed — check that the bot token in config.json is correct.")
        sys.exit(1)


if __name__ == "__main__":
    main()
