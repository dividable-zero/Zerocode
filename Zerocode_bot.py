import threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import os

# 1. Create a tiny web server so Render stays happy
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ZeroCode bot is alive!")
    
    # Suppress console log spam from ping requests
    def log_message(self, format, *args):
        return

def run_web_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# 2. Start the web server in a background thread when the script boots
threading.Thread(target=run_web_server, daemon=True).start()

import json
import os
from datetime import date
import discord
from discord import app_commands
from discord.ext import commands, tasks
import gspread
from google.oauth2.service_account import Credentials

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "YOUR_GOOGLE_SHEET_ID")
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "123456789012345678"))

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def get_sheet():
    raw_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if raw_json:
        info = json.loads(raw_json)
        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=SCOPES)
    client = gspread.authorize(creds)
    return client.open_by_key(GOOGLE_SHEET_ID).sheet1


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
        await self.tree.sync()
        self.check_birthdays.start()

    @tasks.loop(minutes=30)
    async def check_birthdays(self):
        await self.wait_until_ready()
        channel = self.get_channel(CHANNEL_ID)
        if not channel:
            return

        today = date.today()
        rows = sheet.get_all_records()

        for row_num, r in enumerate(rows, start=2):
            user_id = str(r["User_ID"])
            name = str(r["Name"])
            day = int(r["Day"])
            month = int(r["Month"])
            year_val = str(r["Year"]).strip()

            is_bday_today = str(r["Is_Birthday_Today"]).upper() == "TRUE"
            wished_this_year = str(r["Wished_This_Year"]).upper() == "TRUE"
            reminded_yesterday = str(r["Reminded_Yesterday"]).upper() == "TRUE"

            rem = days_until_birthday(day, month, today)

            # Reset flags once birthday is more than 2 days away
            if rem > 2 and (is_bday_today or wished_this_year or reminded_yesterday):
                sheet.update(
                    values=[["FALSE", "FALSE", "FALSE"]],
                    range_name=f"F{row_num}:H{row_num}",
                )
                continue

            # 1. One day before reminder
            if rem == 1 and not reminded_yesterday:
                await channel.send(
                    f"â° Tomorrow is **{name}'s** (<@{user_id}>) birthday!"
                )
                sheet.update_cell(row_num, 8, "TRUE")

            # 2. On the birthday date
            elif rem == 0 and not wished_this_year:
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
                        f"@everyone today is **{name}'s** (<@{user_id}>) birthday! ðŸŽ‰{age_line}"
                    )

                    # Set Is_Birthday_Today back to FALSE after wishing once
                    sheet.update(
                        values=[["FALSE", "TRUE"]],
                        range_name=f"F{row_num}:G{row_num}",
                    )


bot = SimpleBirthdayBot()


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
    check_year = year if year else 2000
    try:
        date(check_year, month, day)
    except ValueError:
        await interaction.response.send_message(
            "âŒ Invalid date. Please check the day and month.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    user_id = str(interaction.user.id)
    name = interaction.user.display_name
    year_str = str(year) if year else ""

    # All reminder/wish flags start as FALSE whenever a birthday is set or changed
    entry = [[user_id, name, day, month, year_str, "FALSE", "FALSE", "FALSE"]]

    existing = sheet.find(user_id, in_column=1)
    if existing:
        sheet.update(values=entry, range_name=f"A{existing.row}:H{existing.row}")
        action_text = "updated"
    else:
        sheet.append_row(entry[0])
        action_text = "saved"

    year_note = f", {year}" if year else " (no birth year)"
    await interaction.followup.send(
        f"âœ… Your birthday has been {action_text}: **{day}/{month}{year_note}** (reminders reset).",
        ephemeral=True,
    )

    # Immediately check if their new/updated birthday is today
    await bot.check_birthdays()


@bot.tree.command(
    name="upcoming_birthdays",
    description="Show upcoming birthdays and days remaining",
)
async def upcoming_birthdays(interaction: discord.Interaction):
    await interaction.response.defer()
    rows = sheet.get_all_records()

    if not rows:
        await interaction.followup.send("No birthdays saved yet.")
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
        lines.append(f"â€¢ **{name}** ({day}/{month}) â€” {when}")

    await interaction.followup.send("ðŸŽ‚ **Upcoming Birthdays**\n" + "\n".join(lines))


bot.run(DISCORD_TOKEN)
                
