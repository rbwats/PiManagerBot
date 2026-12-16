#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["discord.py>=2.4"]
# ///
"""PiManager: a small Discord bot for monitoring and controlling a Raspberry Pi.

Slash commands only; no privileged intents. System stats are read straight
from /proc and /sys, so discord.py is the only dependency.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import io
import logging
import os
import shutil
import signal
import socket
import struct
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger("pimanager")

CONFIG_PATH = Path(os.environ.get("PIMANAGER_CONFIG", Path(__file__).with_name("config.toml")))
VCGENCMD = shutil.which("vcgencmd")
HOSTNAME = socket.gethostname()
CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Config:
    token: str
    authorized_ids: frozenset[int]
    alert_channel_id: int = 0
    temp_warn: float = 70.0
    temp_critical: float = 80.0
    temp_check_seconds: float = 60.0
    shell_commands: dict[str, str] = field(default_factory=dict)


def load_config(path: Path = CONFIG_PATH) -> Config:
    """Read config.toml; DISCORD_TOKEN in the environment overrides the token."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        sys.exit(f"Config file not found: {path}\nCopy config.example.toml to config.toml and fill it in.")
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"{path.name} is not valid TOML: {exc}")

    token = os.environ.get("DISCORD_TOKEN") or raw.get("token", "")
    if not token.strip():
        sys.exit("No bot token: set 'token' in config.toml or the DISCORD_TOKEN environment variable.")

    ids = {int(i) for i in raw.get("allowed_user_ids", [])}
    if owner := int(raw.get("owner_id", 0)):
        ids.add(owner)
    if not ids:
        sys.exit("No authorized users: set 'owner_id' and/or 'allowed_user_ids' in config.toml.")

    temp = raw.get("temperature", {})
    return Config(
        token=token.strip(),
        authorized_ids=frozenset(ids),
        alert_channel_id=int(raw.get("alert_channel_id", 0)),
        temp_warn=float(temp.get("warn", 70.0)),
        temp_critical=float(temp.get("critical", 80.0)),
        temp_check_seconds=float(temp.get("check_seconds", 60)),
        shell_commands={str(k): str(v) for k, v in raw.get("commands", {}).items()},
    )


# --------------------------------------------------------------------------- #
# System helpers (Linux /proc and /sys; no psutil)
# --------------------------------------------------------------------------- #


async def run(cmd: str | list[str], timeout: float = 30) -> tuple[int | None, str]:
    """Run a command without blocking the event loop. Returns (exit code, output).

    A string is run through the shell; a list is executed directly. The exit
    code is None if the command timed out (its whole process group is killed).
    """
    kwargs = dict(stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    try:
        if isinstance(cmd, str):
            proc = await asyncio.create_subprocess_shell(cmd, **kwargs)
        else:
            proc = await asyncio.create_subprocess_exec(*cmd, **kwargs)
    except OSError as exc:
        return 127, str(exc)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()
        return None, f"(timed out after {timeout:.0f}s)"
    return proc.returncode, out.decode(errors="replace").strip()


async def vcgencmd(arg: str) -> str | None:
    """Return the value part of `vcgencmd <arg>` (e.g. 'temp=48.3'C' -> "48.3'C")."""
    if not VCGENCMD:
        return None
    code, out = await run([VCGENCMD, arg], timeout=5)
    return out.partition("=")[2] if code == 0 and "=" in out else None


async def cpu_temp() -> float | None:
    """CPU temperature in °C from sysfs, falling back to vcgencmd."""
    try:
        return round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError):
        pass
    value = await vcgencmd("measure_temp")
    try:
        return round(float(value.split("'")[0]), 1) if value else None
    except ValueError:
        return None


THROTTLE_FLAGS = {
    0: "Under-voltage detected",
    1: "ARM frequency capped",
    2: "Currently throttled",
    3: "Soft temperature limit active",
    16: "Under-voltage has occurred",
    17: "ARM frequency capping has occurred",
    18: "Throttling has occurred",
    19: "Soft temperature limit has occurred",
}


async def throttle_state() -> str | None:
    """Decode `vcgencmd get_throttled` into readable flags."""
    value = await vcgencmd("get_throttled")
    try:
        bits = int(value, 16) if value else None
    except ValueError:
        return None
    if bits is None:
        return None
    active = [msg for bit, msg in THROTTLE_FLAGS.items() if bits & (1 << bit)]
    return ", ".join(active) or "OK (no throttling)"


def meminfo() -> dict[str, int]:
    """/proc/meminfo as a dict of byte counts."""
    info = {}
    with open("/proc/meminfo") as fh:
        for line in fh:
            key, _, rest = line.partition(":")
            info[key] = int(rest.split()[0]) * 1024
    return info


def uptime_seconds() -> float:
    with open("/proc/uptime") as fh:
        return float(fh.read().split()[0])


def _cpu_times() -> tuple[int, int]:
    """(idle, total) jiffies from the aggregate line of /proc/stat."""
    with open("/proc/stat") as fh:
        fields = [int(x) for x in fh.readline().split()[1:9]]
    return fields[3] + fields[4], sum(fields)  # idle + iowait, total


def _process_times() -> dict[int, tuple[str, int, int]]:
    """pid -> (name, utime+stime jiffies, rss pages) for every process."""
    procs = {}
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            data = Path(entry.path, "stat").read_bytes()
        except OSError:
            continue
        lpar, rpar = data.find(b"("), data.rfind(b")")
        rest = data[rpar + 2 :].split()  # rest[0] is field 3 (state)
        procs[int(entry.name)] = (
            data[lpar + 1 : rpar].decode(errors="replace"),
            int(rest[11]) + int(rest[12]),
            int(rest[21]),
        )
    return procs


async def sample_cpu(seconds: float = 0.5) -> tuple[float, list[tuple[float, float, int, str]]]:
    """Sample for `seconds`; return (system CPU %, [(cpu %, mem %, pid, name), ...] sorted by CPU)."""
    idle0, total0 = _cpu_times()
    procs0, t0 = _process_times(), time.monotonic()
    await asyncio.sleep(seconds)
    idle1, total1 = _cpu_times()
    procs1, elapsed = _process_times(), time.monotonic() - t0

    busy = total1 - total0
    system = 100 * (1 - (idle1 - idle0) / busy) if busy else 0.0
    mem_total = meminfo()["MemTotal"]
    top = [
        (
            100 * (ticks - procs0[pid][1]) / CLK_TCK / elapsed if pid in procs0 else 0.0,
            100 * rss * PAGE_SIZE / mem_total,
            pid,
            name,
        )
        for pid, (name, ticks, rss) in procs1.items()
    ]
    top.sort(reverse=True)
    return system, top


def local_ip() -> str:
    """The address used for outbound traffic (no packet is actually sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "unknown"


def interface_addresses() -> list[str]:
    """'iface: ipv4' for each non-loopback interface that has an address."""
    lines = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            if name == "lo":
                continue
            try:  # SIOCGIFADDR
                packed = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
            except OSError:
                continue
            lines.append(f"{name}: {socket.inet_ntoa(packed[20:24])}")
    return lines


def human_duration(seconds: float) -> str:
    """e.g. '2d 3h 14m 5s'."""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    d, h = divmod(h, 24)
    parts = [f"{v}{u}" for v, u in ((d, "d"), (h, "h"), (m, "m")) if v]
    return " ".join([*parts, f"{s}s"])


def human_bytes(num: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(num) < 1024:
            return f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} PiB"


def usage(used: float, total: float) -> str:
    pct = 100 * used / total if total else 0
    return f"{human_bytes(used)} / {human_bytes(total)} ({pct:.0f}%)"


# --------------------------------------------------------------------------- #
# Bot
# --------------------------------------------------------------------------- #

# Indexed by temperature level: 0 = normal, 1 = warning, 2 = critical.
TEMP_EMOJI = ["✅", "⚠️", "🔥"]
TEMP_COLOR = [discord.Color.green(), discord.Color.orange(), discord.Color.red()]


class Tree(app_commands.CommandTree["PiManager"]):
    async def interaction_check(self, interaction: discord.Interaction[PiManager]) -> bool:
        """Only the owner and allow-listed users may use any command."""
        if interaction.user.id in interaction.client.cfg.authorized_ids:
            return True
        if interaction.type is discord.InteractionType.application_command:
            await interaction.response.send_message("🚫 You are not authorized to use this bot.", ephemeral=True)
        return False

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        log.exception("Command %s failed", interaction.command and interaction.command.name, exc_info=error)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send(f"⚠️ Error: `{getattr(error, 'original', error)}`", ephemeral=True)


class PiManager(discord.Client):
    def __init__(self, cfg: Config):
        super().__init__(
            intents=discord.Intents(guilds=True),  # slash commands need no privileged intents
            max_messages=None,  # don't cache messages; keeps memory low on a Pi
            member_cache_flags=discord.MemberCacheFlags.none(),
            chunk_guilds_at_startup=False,
            activity=discord.Game("/status"),
        )
        self.cfg = cfg
        self.tree = Tree(self)
        self.started = time.monotonic()
        self.exit_code = 0
        self._alert_level = 0  # 0 = normal, 1 = warning, 2 = critical

    async def setup_hook(self) -> None:
        for command in COMMANDS:
            self.tree.add_command(command)
        await self.tree.sync()
        if self.cfg.alert_channel_id:
            self.temperature_monitor.change_interval(seconds=self.cfg.temp_check_seconds)
            self.temperature_monitor.start()

    async def on_ready(self) -> None:
        log.info("Logged in as %s; authorized users: %s", self.user, sorted(self.cfg.authorized_ids))

    def temp_level(self, temp: float | None) -> int:
        if temp is None:
            return 0
        return 2 if temp >= self.cfg.temp_critical else 1 if temp >= self.cfg.temp_warn else 0

    @tasks.loop(seconds=60)
    async def temperature_monitor(self) -> None:
        """Post to the alert channel whenever the temperature level changes."""
        temp = await cpu_temp()
        level = self.temp_level(temp)
        if temp is None or level == self._alert_level:
            return

        c = self.cfg
        title, desc = [
            ("✅ Temperature back to normal", f"CPU temperature has dropped to **{temp}°C**."),
            ("⚠️ High temperature warning", f"CPU temperature is **{temp}°C** (warning ≥ {c.temp_warn}°C)."),
            (
                "🔥 CRITICAL TEMPERATURE",
                f"CPU temperature is **{temp}°C** (critical ≥ {c.temp_critical}°C).\n"
                "Improve cooling or reduce load now.",
            ),
        ][level]
        embed = discord.Embed(title=title, description=desc, color=TEMP_COLOR[level], timestamp=discord.utils.utcnow())
        try:
            channel = self.get_channel(c.alert_channel_id) or await self.fetch_channel(c.alert_channel_id)
            await channel.send(embed=embed)
            self._alert_level = level
        except discord.DiscordException:
            log.exception("Could not send temperature alert")

    @temperature_monitor.before_loop
    async def _wait_ready(self) -> None:
        await self.wait_until_ready()


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

Interaction = discord.Interaction[PiManager]


@app_commands.command()
async def status(interaction: Interaction):
    """Full system overview: temperature, CPU, memory, disk, uptime."""
    await interaction.response.defer(thinking=True)
    bot = interaction.client
    cpu, _ = await sample_cpu()
    temp, throttle = await cpu_temp(), await throttle_state()
    mem, disk = meminfo(), shutil.disk_usage("/")
    load = os.getloadavg()

    embed = discord.Embed(
        title=f"🖥️ {HOSTNAME}: System Status", color=discord.Color.blurple(), timestamp=discord.utils.utcnow()
    )
    embed.add_field(
        name="🌡️ CPU Temp", value=f"{temp}°C {TEMP_EMOJI[bot.temp_level(temp)]}" if temp is not None else "unavailable"
    )
    embed.add_field(name="⚙️ CPU Usage", value=f"{cpu:.0f}%")
    embed.add_field(name="📊 Load (1/5/15m)", value=" / ".join(f"{x:.2f}" for x in load))
    embed.add_field(name="🧠 Memory", value=usage(mem["MemTotal"] - mem["MemAvailable"], mem["MemTotal"]))
    embed.add_field(name="💾 Disk (/)", value=usage(disk.used, disk.total))
    embed.add_field(name="🔁 Swap", value=usage(mem["SwapTotal"] - mem["SwapFree"], mem["SwapTotal"]))
    embed.add_field(name="⏱️ System Uptime", value=human_duration(uptime_seconds()))
    embed.add_field(name="🤖 Bot Uptime", value=human_duration(time.monotonic() - bot.started))
    if throttle:
        embed.add_field(name="🚦 Throttling", value=throttle, inline=False)
    embed.set_footer(text=f"IP: {local_ip()}")
    await interaction.followup.send(embed=embed)


@app_commands.command()
async def temp(interaction: Interaction):
    """CPU temperature, core voltage and throttling state."""
    await interaction.response.defer(thinking=True)
    bot, c = interaction.client, interaction.client.cfg
    t = await cpu_temp()
    if t is None:
        await interaction.followup.send("Could not read the CPU temperature on this system.")
        return
    level = bot.temp_level(t)
    embed = discord.Embed(
        title=f"🌡️ CPU Temperature {TEMP_EMOJI[level]}",
        description=f"**{t}°C**",
        color=TEMP_COLOR[level],
        timestamp=discord.utils.utcnow(),
    )
    if volts := await vcgencmd("measure_volts"):
        embed.add_field(name="Core voltage", value=volts)
    embed.add_field(name="Thresholds", value=f"warn ≥ {c.temp_warn}°C\ncritical ≥ {c.temp_critical}°C")
    if throttle := await throttle_state():
        embed.add_field(name="Throttling", value=throttle, inline=False)
    await interaction.followup.send(embed=embed)


@app_commands.command()
async def uptime(interaction: Interaction):
    """System uptime, boot time and bot uptime."""
    up = uptime_seconds()
    boot = discord.utils.utcnow().timestamp() - up
    embed = discord.Embed(title="⏱️ Uptime", color=discord.Color.blurple())
    embed.add_field(name="System uptime", value=human_duration(up), inline=False)
    embed.add_field(name="Booted", value=f"<t:{boot:.0f}:F> (<t:{boot:.0f}:R>)", inline=False)
    embed.add_field(
        name="Bot uptime", value=human_duration(time.monotonic() - interaction.client.started), inline=False
    )
    await interaction.response.send_message(embed=embed)


@app_commands.command()
@app_commands.describe(count="How many processes to show")
async def top(interaction: Interaction, count: app_commands.Range[int, 1, 20] = 5):
    """Top processes by CPU usage."""
    await interaction.response.defer(thinking=True)
    _, procs = await sample_cpu()
    lines = [f"{'PID':>7}  {'CPU%':>6}  {'MEM%':>6}  NAME", "-" * 40]
    lines += [f"{pid:>7}  {cpu:>6.1f}  {mem:>6.1f}  {name[:20]}" for cpu, mem, pid, name in procs[:count]]
    await interaction.followup.send("```\n" + "\n".join(lines) + "\n```")


@app_commands.command()
async def ip(interaction: Interaction):
    """Hostname and network interface addresses."""
    embed = discord.Embed(title="🌐 Network", color=discord.Color.blurple())
    embed.add_field(name="Hostname", value=HOSTNAME)
    embed.add_field(name="Local IP", value=local_ip())
    if lines := interface_addresses():
        embed.add_field(name="Interfaces", value="\n".join(lines), inline=False)
    await interaction.response.send_message(embed=embed)


@app_commands.command()
async def ping(interaction: Interaction):
    """Bot gateway latency."""
    await interaction.response.send_message(f"🏓 Pong! Gateway latency: {interaction.client.latency * 1000:.0f} ms")


@app_commands.command(name="run")
@app_commands.describe(name="Name of a command from config.toml")
async def run_cmd(interaction: Interaction, name: str):
    """Run a whitelisted shell command from config.toml."""
    commands = interaction.client.cfg.shell_commands
    if name not in commands:
        available = ", ".join(f"`{k}`" for k in commands) or "none (add some under [commands] in config.toml)"
        await interaction.response.send_message(f"`{name}` is not whitelisted. Available: {available}", ephemeral=True)
        return
    await interaction.response.defer(thinking=True)
    code, out = await run(commands[name])
    out = out or "(no output)"
    header = f"`{name}` exited with {code}" if code else ""
    if len(out) > 1900:  # Discord's 2000-char limit: attach long output as a file
        await interaction.followup.send(
            header or f"`{name}` output:", file=discord.File(io.BytesIO(out.encode()), f"{name}.txt")
        )
    else:
        await interaction.followup.send("\n".join(filter(None, [header, f"```\n{out}\n```"])))


@run_cmd.autocomplete("name")
async def _run_autocomplete(interaction: Interaction, current: str) -> list[app_commands.Choice[str]]:
    names = [n for n in interaction.client.cfg.shell_commands if current.lower() in n.lower()]
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


class Confirm(discord.ui.View):
    """Confirm / Cancel buttons. The prompt is ephemeral, so only the invoker can click."""

    def __init__(self) -> None:
        super().__init__(timeout=30)
        self.confirmed: bool | None = None

    async def _answer(self, interaction: discord.Interaction, confirmed: bool, text: str) -> None:
        self.confirmed = confirmed
        await interaction.response.edit_message(content=text, view=None)
        self.stop()

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._answer(interaction, True, "Confirmed.")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._answer(interaction, False, "Cancelled.")


async def power_action(interaction: Interaction, verb: str, action: str, emoji: str, announcement: str) -> None:
    """Ask for confirmation, announce, then run `sudo systemctl <action>`."""
    view = Confirm()
    await interaction.response.send_message(f"{emoji} Really **{verb}** `{HOSTNAME}`?", view=view, ephemeral=True)
    if await view.wait():  # timed out
        await interaction.edit_original_response(content="⏳ Timed out; nothing was done.", view=None)
    if not view.confirmed:
        return
    await interaction.followup.send(announcement)
    code, out = await run(["sudo", "-n", "systemctl", action], timeout=15)
    if code not in (0, None):
        await interaction.followup.send(
            f"⚠️ Could not {verb}:\n```\n{out[:1500]}\n```\n"
            f"Is passwordless sudo set up for `systemctl {action}`? See README.md.",
            ephemeral=True,
        )


@app_commands.command()
async def reboot(interaction: Interaction):
    """Reboot the Pi (asks for confirmation)."""
    await power_action(interaction, "reboot", "reboot", "🔄", "🔄 Rebooting now; the bot will be back after boot.")


@app_commands.command()
async def shutdown(interaction: Interaction):
    """Power off the Pi (asks for confirmation)."""
    await power_action(
        interaction, "shut down", "poweroff", "⏻", "⏻ Shutting down. You'll need physical access to power it back on."
    )


@app_commands.command()
async def restartbot(interaction: Interaction):
    """Restart the bot process (systemd brings it back)."""
    await interaction.response.send_message("♻️ Restarting the bot…")
    interaction.client.exit_code = 1  # non-zero so systemd's Restart=on-failure kicks in
    await interaction.client.close()


COMMANDS = [status, temp, uptime, top, ip, ping, run_cmd, reboot, shutdown, restartbot]


def main() -> None:
    bot = PiManager(load_config())
    try:
        bot.run(bot.cfg.token, root_logger=True)
    except discord.LoginFailure:
        sys.exit("Login failed: check the bot token.")
    sys.exit(bot.exit_code)


if __name__ == "__main__":
    main()
