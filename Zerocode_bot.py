import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer

import discord
from discord import app_commands
from discord.ext import commands, tasks
import gspread
from google.oauth2.service_account import Credentials

# Ensure UTF-8 output so emojis/special characters don't cause UnicodeEncodeError on Render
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

# 1. Tiny web server so Render Web Service stays happy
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
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "123456789012345678")

if not DISCORD_TOKEN:
    logger.critical("[BOOT] Missing DISCORD_TOKEN environment variable!")
if not GOOGLE_SHEET_ID:
    logger.critical("[BOOT] Missing GOOGLE_SHEET_ID environment variable!")

try:
    CHANNEL_ID = int(CHANNEL_ID_RAW)
except ValueError:
    logger.error(f"[BOOT] Invalid CHANNEL_ID '{CHANNEL_ID_RAW}', falling back to 0")
    CHANNEL_ID = 0

logger.info(
    f"[BOOT] Config loaded | SHEET_ID_SET={bool(GOOGLE_SHEET_ID)} | "
    f"CHANNEL_ID={CHANNEL_ID} | HAS_JSON_CREDS={bool(os.getenv('GOOGLE_CREDENTIALS_JSON'))}"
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


class SimpleBirthdayBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        logger.info("[DISCORD] Running setup_hook: syncing slash commands...")
        try:
            synced = await self.tree.sync()
            logger.info(f"[DISCORD] Synced {len(synced)} slash command(s): {[c.name for c in synced]}")
        except Exception:
            logger.exception("[DISCORD] Failed to sync slash commands")

        logger.info("[TASK] Starting check_birthdays background loop (every 30m)...")
        self.check_birthdays.start()

    async def on_ready(self):
        logger.info(f"[DISCORD] Logged in as {self.user} (ID: {self.user.id}) in {len(self.guilds)} guild(s)")

    async def on_resumed(self):
        logger.info("[DISCORD] Gateway session resumed")

    async def on_disconnect(self):
        logger.warning("[DISCORD] Disconnected from Discord gateway")

    @tasks.loop(minutes=30)
    async def check_birthdays(self):
        start_ts = time.perf_counter()
        run_id = uuid.uuid4().hex[:6]
        logger.info(f"[TASK:{run_id}] Starting birthday check...")

        await self.wait_until_ready()
        channel = self.get_channel(CHANNEL_ID)
        if not channel:
            logger.error(f"[TASK:{run_id}] Target channel {CHANNEL_ID} not found or not accessible")
            return

        try:
            today = date.today()
            rows = sheet.get_all_records()
            logger.info(f"[TASK:{run_id}] Fetched {len(rows)} row(s) from sheet for date {today}")

            for row_num, r in enumerate(rows, start=2):
                try:
                    user_id = str(r["User_ID"]).strip()
                    name = str(r["Name"]).strip()
                    day = int(r["Day"])
                    month = int(r["Month"])
                    year_val = str(r["Year"]).strip()

                    is_bday_today = str(r["Is_Birthday_Today"]).upper() == "TRUE"
                    wished_this_year = str(r["Wished_This_Year"]).upper() == "TRUE"
                    reminded_yesterday = str(r["Reminded_Yesterday"]).upper() == "TRUE"

                    rem = days_until_birthday(day, month, today)

                    if rem > 2 and (is_bday_today or wished_this_year or reminded_yesterday):
                        logger.info(f"[TASK:{run_id}] Row {row_num} ({name}): resetting flags (rem={rem}d)")
                        sheet.update(
                            values=[["FALSE", "FALSE", "FALSE"]],
                            range_name=f"F{row_num}:H{row_num}",
                        )
                        continue

                    if rem == 1 and not reminded_yesterday:
                        logger.info(f"[TASK:{run_id}] Row {row_num} ({name}): sending tomorrow reminder")
                        await channel.send(f"⏰ Tomorrow is **{name}'s** (<@{user_id}>) birthday!")
                        sheet.update_cell(row_num, 8, "TRUE")
                        logger.info(f"[TASK:{run_id}] Row {row_num} ({name}): marked Reminded_Yesterday=TRUE")

                    elif rem == 0 and not wished_this_year:
                        logger.info(f"[TASK:{run_id}] Row {row_num} ({name}): birthday is TODAY, setting flag")
                        sheet.update_cell(row_num, 6, "TRUE")
                        flag_now = str(sheet.cell(row_num, 6).value).upper() == "TRUE"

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
                                range_name=f"F{row_num}:G{row_num}",
                            )
                            logger.info(f"[TASK:{run_id}] Row {row_num} ({name}): wished & marked Wished_This_Year=TRUE")
                except Exception:
                    logger.exception(f"[TASK:{run_id}] Error processing row {row_num}: {r}")

            elapsed = (time.perf_counter() - start_ts) * 1000
            logger.info(f"[TASK:{run_id}] Birthday check finished in {elapsed:.1f} ms")
        except Exception:
            logger.exception(f"[TASK:{run_id}] Birthday check failed")

    @check_birthdays.before_loop
    async def before_check_birthdays(self):
        logger.info("[TASK] Waiting for bot to be ready before first birthday loop...")
        await self.wait_until_ready()


bot = SimpleBirthdayBot()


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
    description="Set or update your birthday (birth year is optional)",
)
@app_commands.describe(
    day="Day of month (1-31)",
    month="Month (1-12)",
    year="Optional birth year (leave blank if you don't want to share)",
)
async def set_birthday(
    interaction: discord.Interaction,
    day: app_commands.Range[int, 1, 31],
    month: app_commands.Range[int, 1, 12],
    year: app_commands.Range[int, 1900, 2026] = None,
):
    req_id = uuid.uuid4().hex[:6]
    start_ts = time.perf_counter()
    user_id = str(interaction.user.id)
    user_name = str(interaction.user)

    logger.info(
        f"[CMD:{req_id}] Received /set_birthday | user={user_name} ({user_id}) | "
        f"guild={interaction.guild_id} | args=(day={day}, month={month}, year={year})"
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
    logger.info(f"[CMD:{req_id}] Deferred interaction; writing to Google Sheet...")

    year_str = str(year) if year else ""
    entry = [[user_id, interaction.user.display_name, day, month, year_str, "FALSE", "FALSE", "FALSE"]]

    try:
        existing = sheet.find(user_id, in_column=1)
        if existing:
            sheet.update(values=entry, range_name=f"A{existing.row}:H{existing.row}")
            action_text = "updated"
            logger.info(f"[CMD:{req_id}] Updated existing row {existing.row} for user_id={user_id}")
        else:
            sheet.append_row(entry[0])
            action_text = "saved"
            logger.info(f"[CMD:{req_id}] Appended new row for user_id={user_id}")
    except Exception:
        logger.exception(f"[CMD:{req_id}] Google Sheets write failed for user_id={user_id}")
        await interaction.followup.send("❌ Failed to save to Google Sheets.", ephemeral=True)
        return

    year_note = f", {year}" if year else " (no birth year)"
    await interaction.followup.send(
        f"✅ Your birthday has been {action_text}: **{day}/{month}{year_note}** (reminders reset).",
        ephemeral=True,
    )

    elapsed = (time.perf_counter() - start_ts) * 1000
    logger.info(f"[CMD:{req_id}] Completed /set_birthday ({action_text}) in {elapsed:.1f} ms")

    if days_until_birthday(day, month, date.today()) == 0:
        logger.info(f"[CMD:{req_id}] Birthday is today; triggering immediate check_birthdays()")
        await bot.check_birthdays()


@bot.tree.command(
    name="upcoming_birthdays",
    description="Show upcoming birthdays and days remaining",
)
async def upcoming_birthdays(interaction: discord.Interaction):
    req_id = uuid.uuid4().hex[:6]
    start_ts = time.perf_counter()
    logger.info(
        f"[CMD:{req_id}] Received /upcoming_birthdays | user={interaction.user} ({interaction.user.id}) | "
        f"guild={interaction.guild_id}"
    )

    await interaction.response.defer()
    try:
        rows = sheet.get_all_records()
        logger.info(f"[CMD:{req_id}] Read {len(rows)} record(s) from Google Sheet")
    except Exception:
        logger.exception(f"[CMD:{req_id}] Failed reading sheet for /upcoming_birthdays")
        await interaction.followup.send("❌ Failed to load birthdays from Google Sheets.")
        return

    if not rows:
        await interaction.followup.send("No birthdays saved yet.")
        logger.info(f"[CMD:{req_id}] Completed /upcoming_birthdays (empty sheet)")
        return

    today = date.today()
    items = []
    for r in rows:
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

    await interaction.followup.send("🎂 **Upcoming Birthdays**\n" + "\n".join(lines))
    elapsed = (time.perf_counter() - start_ts) * 1000
    logger.info(f"[CMD:{req_id}] Completed /upcoming_birthdays ({len(lines)} shown) in {elapsed:.1f} ms")


if not DISCORD_TOKEN:
    logger.error("[BOOT] Cannot start bot: DISCORD_TOKEN is empty")
    sys.exit(1)

logger.info("[BOOT] Starting Discord bot gateway connection...")
bot.run(DISCORD_TOKEN)
                        
