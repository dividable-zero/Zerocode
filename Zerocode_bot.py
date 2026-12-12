import asyncio
import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks
import gspread
from google.oauth2.service_account import Credentials

# Ensure UTF-8 output so emojis/special characters don't cause encoding errors on Render
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", line_buffering=True)


class FlushStreamHandler(logging.StreamHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[FlushStreamHandler(sys.stdout)],
)
logger = logging.getLogger("zerocode")


# 1. Tiny web server so Render Web Service stays happy even while waiting out a 429 backoff
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ZeroCode bot is alive!")

    def log_message(self, format, *args):
        return


def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    logger.info(f"[WEB] Starting health check HTTP server on 0.0.0.0:{port}")
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        server.serve_forever()
    except Exception:
        logger.exception("[WEB] Health check server crashed")


threading.Thread(target=run_web_server, daemon=True).start()


# 2. Environment & Config validation
logger.info("[BOOT] Reading environment variables...")
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID")
SYNC_COMMANDS = os.getenv("SYNC_COMMANDS", "false").strip().lower() in ("1", "true", "yes")

if not DISCORD_TOKEN:
    logger.critical("[BOOT] Missing DISCORD_TOKEN environment variable!")
if not GOOGLE_SHEET_ID:
    logger.critical("[BOOT] Missing GOOGLE_SHEET_ID environment variable!")

logger.info(
    f"[BOOT] Config loaded | SHEET_ID_SET={bool(GOOGLE_SHEET_ID)} | "
    f"HAS_JSON_CREDS={bool(os.getenv('GOOGLE_CREDENTIALS_JSON'))} | "
    f"SYNC_COMMANDS={SYNC_COMMANDS}"
)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def get_sheet():
    logger.info("[SHEETS] Initializing Google Sheets client...")
    raw_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    try:
        if raw_json:
            info = json.loads(raw_json)
            creds = Credentials.from_service_account_info(info, scopes=SCOPES)
            logger.info(f"[SHEETS] Loaded credentials from env as {info.get('client_email', 'unknown')}")
        else:
            creds = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)
            logger.info("[SHEETS] Loaded credentials from credentials.json")

        client = gspread.authorize(creds)
        worksheet = client.open_by_key(GOOGLE_SHEET_ID).sheet1
        logger.info(f"[SHEETS] Connected to worksheet '{worksheet.title}'")
        return worksheet
    except Exception:
        logger.exception("[SHEETS] Failed to connect to Google Sheets")
        raise


sheet = get_sheet()


def days_until_birthday(day: int, month: int, today: date) -> int:
    try:
        target = date(today.year, month, day)
    except ValueError:
        target = date(today.year, 2, 28)

    if target < today:
        try:
            target = date(today.year + 1, month, day)
        except ValueError:
            target = date(today.year + 1, 2, 28)

    return (target - today).days


def pick_announcement_channel(guild: discord.Guild):
    """Pick a text channel in the given guild where the bot can send messages."""
    me = guild.me
    if not me:
        return None

    if guild.system_channel:
        perms = guild.system_channel.permissions_for(me)
        if perms.view_channel and perms.send_messages:
            return guild.system_channel

    for ch in guild.text_channels:
        perms = ch.permissions_for(me)
        if perms.view_channel and perms.send_messages:
            return ch

    return None


class SimpleBirthdayBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        if SYNC_COMMANDS:
            logger.info("[DISCORD] SYNC_COMMANDS=true -> syncing slash commands globally...")
            try:
                synced = await self.tree.sync()
                logger.info(f"[DISCORD] Synced {len(synced)} slash command(s): {[c.name for c in synced]}")
            except Exception:
                logger.exception("[DISCORD] Failed to sync slash commands")
        else:
            logger.info("[DISCORD] Skipping slash command sync (set SYNC_COMMANDS=true to force sync)")

        if not self.check_birthdays.is_running():
            logger.info("[TASK] Starting check_birthdays background loop (every 30m)...")
            self.check_birthdays.start()

    async def on_ready(self):
        guild_names = [f"{g.name} ({g.id})" for g in self.guilds]
        logger.info(
            f"[DISCORD] Logged in as {self.user} (ID: {self.user.id}) "
            f"in {len(self.guilds)} guild(s): {guild_names}"
        )

    async def on_guild_join(self, guild: discord.Guild):
        logger.info(f"[DISCORD] Joined new guild: {guild.name} ({guild.id})")

    async def on_resumed(self):
        logger.info("[DISCORD] Gateway session resumed")

    async def on_disconnect(self):
        logger.warning("[DISCORD] Disconnected from Discord gateway")

    async def run_birthday_check_for_guild(self, target_guild_id: int | None = None):
        start_ts = time.perf_counter()
        run_id = uuid.uuid4().hex[:6]
        scope_label = f"guild={target_guild_id}" if target_guild_id else "all_guilds"
        logger.info(f"[TASK:{run_id}] Starting birthday check ({scope_label})...")

        await self.wait_until_ready()

        try:
            today = date.today()
            rows = sheet.get_all_records()
            logger.info(f"[TASK:{run_id}] Fetched {len(rows)} total row(s) from sheet for date {today}")

            for row_num, r in enumerate(rows, start=2):
                try:
                    row_guild_id = str(r.get("Guild_ID", "")).strip()
                    if not row_guild_id:
                        logger.warning(f"[TASK:{run_id}] Row {row_num} missing Guild_ID; skipping")
                        continue

                    if target_guild_id is not None and row_guild_id != str(target_guild_id):
                        continue

                    guild = self.get_guild(int(row_guild_id))
                    if not guild:
                        logger.warning(f"[TASK:{run_id}] Row {row_num}: bot is not in guild_id={row_guild_id}; skipping")
                        continue

                    user_id = str(r["User_ID"]).strip()
                    name = str(r["Name"]).strip()
                    day = int(r["Day"])
                    month = int(r["Month"])
                    year_val = str(r["Year"]).strip()

                    is_bday_today = str(r["Is_Birthday_Today"]).upper() == "TRUE"
                    wished_this_year = str(r["Wished_This_Year"]).upper() == "TRUE"
                    reminded_yesterday = str(r["Reminded_Yesterday"]).upper() == "TRUE"

                    rem = days_until_birthday(day, month, today)

                    # Columns A:I -> Guild_ID, User_ID, Name, Day, Month, Year, Is_Birthday_Today, Wished_This_Year, Reminded_Yesterday
                    if rem > 2 and (is_bday_today or wished_this_year or reminded_yesterday):
                        logger.info(f"[TASK:{run_id}] Guild {guild.id} Row {row_num} ({name}): resetting flags (rem={rem}d)")
                        sheet.update(
                            values=[["FALSE", "FALSE", "FALSE"]],
                            range_name=f"G{row_num}:I{row_num}",
                        )
                        continue

                    if rem == 1 and not reminded_yesterday:
                        channel = pick_announcement_channel(guild)
                        if not channel:
                            logger.warning(f"[TASK:{run_id}] Guild {guild.id}: no writable text channel found for reminder")
                            continue
                        logger.info(f"[TASK:{run_id}] Guild {guild.id} #{channel.name} Row {row_num} ({name}): sending tomorrow reminder")
                        await channel.send(f"⏰ Tomorrow is **{name}'s** (<@{user_id}>) birthday!")
                        sheet.update_cell(row_num, 9, "TRUE")
                        logger.info(f"[TASK:{run_id}] Guild {guild.id} Row {row_num} ({name}): marked Reminded_Yesterday=TRUE")

                    elif rem == 0 and not wished_this_year:
                        channel = pick_announcement_channel(guild)
                        if not channel:
                            logger.warning(f"[TASK:{run_id}] Guild {guild.id}: no writable text channel found for birthday wish")
                            continue

                        logger.info(f"[TASK:{run_id}] Guild {guild.id} Row {row_num} ({name}): birthday is TODAY, setting flag")
                        sheet.update_cell(row_num, 7, "TRUE")
                        flag_now = str(sheet.cell(row_num, 7).value).upper() == "TRUE"

                        if flag_now:
                            age_line = ""
                            if year_val.isdigit():
                                b_date = date(int(year_val), month, day)
                                years_old = today.year - b_date.year
                                days_old = (today - b_date).days
                                age_line = f"\nThis person is **{days_old} days old**! Or **{years_old} years**!"

                            await channel.send(
                                f"@everyone today is **{name}'s** (<@{user_id}>) birthday! 🎉{age_line}"
                            )
                            sheet.update(
                                values=[["FALSE", "TRUE"]],
                                range_name=f"G{row_num}:H{row_num}",
                            )
                            logger.info(f"[TASK:{run_id}] Guild {guild.id} #{channel.name} Row {row_num} ({name}): wished & marked Wished_This_Year=TRUE")
                except Exception:
                    logger.exception(f"[TASK:{run_id}] Error processing row {row_num}: {r}")

            elapsed = (time.perf_counter() - start_ts) * 1000
            logger.info(f"[TASK:{run_id}] Birthday check finished in {elapsed:.1f} ms")
        except Exception:
            logger.exception(f"[TASK:{run_id}] Birthday check failed")

    @tasks.loop(minutes=30)
    async def check_birthdays(self):
        await self.run_birthday_check_for_guild(target_guild_id=None)

    @check_birthdays.before_loop
    async def before_check_birthdays(self):
        logger.info("[TASK] Waiting for bot to be ready before first birthday loop...")
        await self.wait_until_ready()


def register_commands(bot: SimpleBirthdayBot):
    @bot.tree.error
    async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        cmd_name = interaction.command.name if interaction.command else "unknown"
        logger.exception(f"[CMD_ERR] Command '/{cmd_name}' failed for user {interaction.user.id}: {error}")
        msg = "❌ Something went wrong while processing that command. Please try again."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except Exception:
            logger.exception("[CMD_ERR] Failed to send error message to user")

    @bot.tree.command(
        name="set_birthday",
        description="Set or update your birthday in this server (birth year is optional)",
    )
    @app_commands.describe(
        day="Day of month (1-31)",
        month="Month (1-12)",
        year="Optional birth year (leave blank if you don't want to share)",
    )
    @app_commands.guild_only()
    async def set_birthday(
        interaction: discord.Interaction,
        day: app_commands.Range[int, 1, 31],
        month: app_commands.Range[int, 1, 12],
        year: app_commands.Range[int, 1900, 2026] = None,
    ):
        req_id = uuid.uuid4().hex[:6]
        start_ts = time.perf_counter()
        guild_id = str(interaction.guild_id)
        user_id = str(interaction.user.id)
        user_name = str(interaction.user)

        logger.info(
            f"[CMD:{req_id}] Received /set_birthday | guild={guild_id} | user={user_name} ({user_id}) | "
            f"args=(day={day}, month={month}, year={year})"
        )

        check_year = year if year else 2000
        try:
            date(check_year, month, day)
        except ValueError:
            logger.warning(f"[CMD:{req_id}] Invalid calendar date day={day}, month={month}, year={check_year}")
            await interaction.response.send_message(
                "❌ Invalid date. Please check the day and month.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        logger.info(f"[CMD:{req_id}] Deferred interaction; writing guild-scoped entry to Google Sheet...")

        year_str = str(year) if year else ""
        entry = [guild_id, user_id, interaction.user.display_name, day, month, year_str, "FALSE", "FALSE", "FALSE"]

        try:
            all_values = sheet.get_all_values()
            matching_row = None
            for idx, row in enumerate(all_values[1:], start=2):
                row_gid = row[0].strip() if len(row) > 0 else ""
                row_uid = row[1].strip() if len(row) > 1 else ""
                if row_gid == guild_id and row_uid == user_id:
                    matching_row = idx
                    break

            if matching_row:
                sheet.update(values=[entry], range_name=f"A{matching_row}:I{matching_row}")
                action_text = "updated"
                logger.info(f"[CMD:{req_id}] Updated existing row {matching_row} for guild_id={guild_id}, user_id={user_id}")
            else:
                sheet.append_row(entry)
                action_text = "saved"
                logger.info(f"[CMD:{req_id}] Appended new row for guild_id={guild_id}, user_id={user_id}")
        except Exception:
            logger.exception(f"[CMD:{req_id}] Google Sheets write failed for guild_id={guild_id}, user_id={user_id}")
            await interaction.followup.send("❌ Failed to save to Google Sheets.", ephemeral=True)
            return

        year_note = f", {year}" if year else " (no birth year)"
        await interaction.followup.send(
            f"✅ Your birthday in this server has been {action_text}: **{day}/{month}{year_note}** (reminders reset).",
            ephemeral=True,
        )

        elapsed = (time.perf_counter() - start_ts) * 1000
        logger.info(f"[CMD:{req_id}] Completed /set_birthday ({action_text}) in {elapsed:.1f} ms")

        if days_until_birthday(day, month, date.today()) == 0:
            logger.info(f"[CMD:{req_id}] Birthday is today in guild {guild_id}; triggering immediate guild check")
            await bot.run_birthday_check_for_guild(target_guild_id=int(guild_id))

    @bot.tree.command(
        name="upcoming_birthdays",
        description="Show upcoming birthdays and days remaining in this server",
    )
    @app_commands.guild_only()
    async def upcoming_birthdays(interaction: discord.Interaction):
        req_id = uuid.uuid4().hex[:6]
        start_ts = time.perf_counter()
        guild_id = str(interaction.guild_id)

        logger.info(
            f"[CMD:{req_id}] Received /upcoming_birthdays | guild={guild_id} | "
            f"user={interaction.user} ({interaction.user.id})"
        )

        await interaction.response.defer()
        try:
            rows = sheet.get_all_records()
            guild_rows = [r for r in rows if str(r.get("Guild_ID", "")).strip() == guild_id]
            logger.info(f"[CMD:{req_id}] Read {len(guild_rows)} record(s) for guild_id={guild_id} (total={len(rows)})")
        except Exception:
            logger.exception(f"[CMD:{req_id}] Failed reading sheet for /upcoming_birthdays in guild_id={guild_id}")
            await interaction.followup.send("❌ Failed to load birthdays from Google Sheets.")
            return

        if not guild_rows:
            await interaction.followup.send("No birthdays saved for this server yet.")
            logger.info(f"[CMD:{req_id}] Completed /upcoming_birthdays (no entries for guild_id={guild_id})")
            return

        today = date.today()
        items = []
        for r in guild_rows:
            rem = days_until_birthday(int(r["Day"]), int(r["Month"]), today)
            items.append((rem, str(r["Name"]), int(r["Day"]), int(r["Month"])))

        items.sort(key=lambda x: x[0])

        lines = []
        for rem, name, day, month in items[:15]:
            if rem == 0:
                when = "**Today!**"
            elif rem == 1:
                when = "**1 day remaining** (Tomorrow)"
            else:
                when = f"**{rem} days remaining**"
            lines.append(f"• **{name}** ({day}/{month}) — {when}")

        await interaction.followup.send("🎂 **Upcoming Birthdays (This Server)**\n" + "\n".join(lines))
        elapsed = (time.perf_counter() - start_ts) * 1000
        logger.info(f"[CMD:{req_id}] Completed /upcoming_birthdays ({len(lines)} shown) for guild_id={guild_id} in {elapsed:.1f} ms")


async def sleep_with_countdown(seconds: int, reason: str):
    """Sleep while logging exact retry timestamp and periodic heartbeats so Render logs clearly show waiting state."""
    retry_at_utc = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    logger.warning(
        f"[FAILSAFE] {reason} | Waiting {seconds}s ({seconds / 60:.1f} min) before next retry "
        f"(scheduled at {retry_at_utc.strftime('%Y-%m-%d %H:%M:%S UTC')})"
    )
    remaining = seconds
    while remaining > 0:
        chunk = min(60, remaining)
        await asyncio.sleep(chunk)
        remaining -= chunk
        if remaining > 0:
            logger.info(f"[FAILSAFE] Still cooling down... {remaining}s remaining before next Discord login attempt")


async def run_bot_with_backoff():
    backoff = 120  # Start with 2 minutes on rate-limit/network errors
    max_backoff = 900  # Cap at 15 minutes
    attempt = 0

    while True:
        attempt += 1
        bot = SimpleBirthdayBot()
        register_commands(bot)
        logger.info(f"[BOOT] Discord login attempt #{attempt}...")

        try:
            # reconnect=False prevents discord.py from tight-looping internally on startup failures
            await bot.start(DISCORD_TOKEN, reconnect=False)
            logger.warning("[DISCORD] bot.start() returned cleanly; resetting backoff and restarting in 15s...")
            backoff = 120
            await asyncio.sleep(15)

        except discord.LoginFailure:
            logger.critical("[FAILSAFE] Invalid DISCORD_TOKEN (401 Unauthorized). Halting retries so IP is not banned.")
            # Keep container alive quietly so Render doesn't crash-restart loop
            while True:
                await asyncio.sleep(3600)

        except discord.PrivilegedIntentsRequired:
            logger.critical(
                "[FAILSAFE] Privileged Intents missing in Discord Developer Portal (enable Server Members Intent). "
                "Halting retries."
            )
            while True:
                await asyncio.sleep(3600)

        except discord.HTTPException as e:
            retry_after_header = None
            if getattr(e, "response", None) is not None:
                retry_after_header = e.response.headers.get("Retry-After")

            is_cloudflare_1015 = "1015" in str(e.text) or "rate limited" in str(e.text).lower()
            if e.status == 429 or is_cloudflare_1015:
                wait_seconds = backoff
                if retry_after_header:
                    try:
                        wait_seconds = max(wait_seconds, int(float(retry_after_header)) + 10)
                    except ValueError:
                        pass

                logger.error(
                    f"[FAILSAFE] Rate limited by Discord/Cloudflare (HTTP {e.status}, "
                    f"cloudflare_1015={is_cloudflare_1015}, Retry-After={retry_after_header})."
                )
                await sleep_with_countdown(wait_seconds, f"HTTP {e.status} rate-limit cooldown")
                backoff = min(backoff * 2, max_backoff)
            else:
                logger.exception(f"[FAILSAFE] Discord HTTPException (status={e.status})")
                await sleep_with_countdown(backoff, f"HTTP {e.status} error cooldown")
                backoff = min(backoff * 2, max_backoff)

        except Exception:
            logger.exception("[FAILSAFE] Unexpected gateway/network exception")
            await sleep_with_countdown(backoff, "Gateway/network exception cooldown")
            backoff = min(backoff * 2, max_backoff)

        finally:
            if not bot.is_closed():
                await bot.close()


if not DISCORD_TOKEN:
    logger.error("[BOOT] Cannot start bot: DISCORD_TOKEN is empty")
    sys.exit(1)

asyncio.run(run_bot_with_backoff())
