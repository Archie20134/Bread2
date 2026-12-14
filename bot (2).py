"""
Monagon Games — Discord Bot
----------------------------
Features:
  1. Ticket system — a button opens a private channel visible only to the
     ticket's creator + configured support roles (and staff/admins).
  2. DM image forwarding — images DMed to the bot trigger the bot to ask for
     an event code and event name, then relay the image(s) + that info to a
     chosen server channel.
  3. Moderation panel — buttons for Mute / Kick / Ban, usable only by
     members holding one of the configured mod roles.
  4. Hidden command "#mine" — not a slash command, not in any help menu.
     Typing it anywhere the bot can see (including DMs) quietly grants the
     configured role and deletes the triggering message where possible.

Setup is entirely through environment variables — see README.md.
"""

import os
import json
import asyncio
import logging
from typing import Optional
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

# ============================== CONFIGURATION ==============================

BOT_NAME = "Monagon Games"

TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)

# Category new ticket channels are created under (0 = top level, no category)
TICKET_CATEGORY_ID = int(os.getenv("TICKET_CATEGORY_ID", "0") or 0)

# Roles that can see EVERY ticket (support staff) — comma-separated IDs
SUPPORT_ROLE_IDS = [int(r) for r in os.getenv("SUPPORT_ROLE_IDS", "").split(",") if r.strip()]

# Roles allowed to use the Mute / Kick / Ban panel — comma-separated IDs
MOD_ROLE_IDS = [int(r) for r in os.getenv("MOD_ROLE_IDS", "").split(",") if r.strip()]

# Roles allowed to POST the panels (/ticket-panel and /mod-panel) — comma-separated IDs.
# Administrators can always use these regardless of this list.
PANEL_ROLE_IDS = [int(r) for r in os.getenv("PANEL_ROLE_IDS", "").split(",") if r.strip()]

# Channel DMed images get forwarded to
DM_IMAGE_CHANNEL_ID = int(os.getenv("DM_IMAGE_CHANNEL_ID", "0") or 0)

# Default role the hidden "#mine" command grants (can be changed at runtime
# with /set-mine-role, which is restricted to server admins)
DEFAULT_MINE_ROLE_ID = int(os.getenv("MINE_ROLE_ID", "0") or 0)

DATA_FILE = "data.json"

# Timezone picker options for /event-timer: (label shown to the user, IANA zone).
# zoneinfo handles the BST/GMT or EDT/EST switch automatically based on the date.
TIMEZONE_CHOICES = [
    ("BST / GMT (London)", "Europe/London"),
    ("CET / CEST (Paris, Berlin)", "Europe/Paris"),
    ("EST / EDT (New York)", "America/New_York"),
    ("CST / CDT (Chicago)", "America/Chicago"),
    ("MST / MDT (Denver)", "America/Denver"),
    ("PST / PDT (Los Angeles)", "America/Los_Angeles"),
    ("IST (India)", "Asia/Kolkata"),
    ("JST (Tokyo)", "Asia/Tokyo"),
    ("AEST / AEDT (Sydney)", "Australia/Sydney"),
    ("UTC", "UTC"),
]

# event_number (str) -> running asyncio.Task. In-memory only: timers don't
# survive a bot restart, so avoid redeploying while one is counting down.
active_event_timers: dict[str, asyncio.Task] = {}

# YouTube upload alerts — requires a free YouTube Data API v3 key (see README).
YOUTUBE_API_KEY = os.getenv("YOUTUBE_API_KEY")
YOUTUBE_CHANNEL_HANDLE = os.getenv("YOUTUBE_CHANNEL_HANDLE", "MONOGONGAMESOFFICIAL").lstrip("@")
DEFAULT_YOUTUBE_ALERT_CHANNEL_ID = int(os.getenv("YOUTUBE_ALERT_CHANNEL_ID", "0") or 0)
DEFAULT_YOUTUBE_ALERT_ROLE_ID = int(os.getenv("YOUTUBE_ALERT_ROLE_ID", "0") or 0)
YOUTUBE_CHECK_MINUTES = int(os.getenv("YOUTUBE_CHECK_MINUTES", "5") or 5)

# ============================================================================

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("monagon-games")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # required to read "#mine" and DM content

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)


# ------------------------------- tiny storage -------------------------------

def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {"mine_role_id": DEFAULT_MINE_ROLE_ID, "ticket_count": 0}


def save_data(data: dict) -> None:
    with open(DATA_FILE, "w") as f:
        json.dump(data, f)


data_store = load_data()


# -------------------------------- role checks --------------------------------

def member_has_any_role(member: discord.Member, role_ids: list[int]) -> bool:
    if member.guild_permissions.administrator:
        return True
    member_role_ids = {r.id for r in member.roles}
    return any(rid in member_role_ids for rid in role_ids)


def is_support(member: discord.Member) -> bool:
    return member_has_any_role(member, SUPPORT_ROLE_IDS)


def is_mod(member: discord.Member) -> bool:
    return member_has_any_role(member, MOD_ROLE_IDS)


def can_post_panels(member: discord.Member) -> bool:
    return member_has_any_role(member, PANEL_ROLE_IDS)


def panel_only():
    """Slash-command check: lets through admins or anyone holding a PANEL_ROLE_IDS role."""
    async def predicate(interaction: discord.Interaction) -> bool:
        member = interaction.user
        if isinstance(member, discord.Member) and can_post_panels(member):
            return True
        raise app_commands.CheckFailure("You don't have permission to use this command.")
    return app_commands.check(predicate)


# ================================ TICKETS ===================================

class TicketPanelView(discord.ui.View):
    """Posted once in a channel; the button stays live forever (persistent)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", style=discord.ButtonStyle.green, emoji="🎫", custom_id="monagon:open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        author = interaction.user

        # Avoid duplicate open tickets for the same person
        existing = discord.utils.get(guild.text_channels, name=f"ticket-{author.name}".lower()[:90])
        if existing:
            await interaction.response.send_message(
                f"You already have an open ticket: {existing.mention}", ephemeral=True
            )
            return

        data_store["ticket_count"] += 1
        save_data(data_store)

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
            author: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        }
        for rid in SUPPORT_ROLE_IDS:
            role = guild.get_role(rid)
            if role:
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)

        category = guild.get_channel(TICKET_CATEGORY_ID) if TICKET_CATEGORY_ID else None

        channel = await guild.create_text_channel(
            name=f"ticket-{author.name}"[:90],
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            reason=f"Ticket opened by {author}",
        )

        embed = discord.Embed(
            title="🎫 Ticket Opened",
            description=f"Hey {author.mention}, support will be with you shortly.\nExplain your issue here.",
            color=discord.Color.green(),
        )
        await channel.send(embed=embed, view=TicketCloseView())
        await interaction.response.send_message(f"Your ticket has been created: {channel.mention}", ephemeral=True)


class TicketCloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.red, emoji="🔒", custom_id="monagon:close_ticket")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        member = interaction.user
        if not (is_support(member) or interaction.channel.permissions_for(member).manage_channels):
            await interaction.response.send_message("You can't close this ticket.", ephemeral=True)
            return
        await interaction.response.send_message("Closing ticket in 5 seconds...")
        await discord.utils.sleep_until(discord.utils.utcnow() + __import__("datetime").timedelta(seconds=5))
        await interaction.channel.delete(reason=f"Ticket closed by {member}")


# ============================== MODERATION PANEL ==============================

class ReasonModal(discord.ui.Modal):
    user_id: discord.ui.TextInput
    reason: discord.ui.TextInput
    duration: Optional[discord.ui.TextInput]

    def __init__(self, action: str):
        super().__init__(title=f"{action} a member")
        self.action = action
        self.user_id = discord.ui.TextInput(label="User ID", placeholder="e.g. 123456789012345678")
        self.reason = discord.ui.TextInput(label="Reason", required=False, style=discord.TextStyle.paragraph)
        self.add_item(self.user_id)
        self.add_item(self.reason)
        if action == "Mute":
            self.duration = discord.ui.TextInput(label="Duration in minutes", default="10")
            self.add_item(self.duration)
        else:
            self.duration = None

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        if not is_mod(interaction.user):
            await interaction.response.send_message("You don't have permission to do that.", ephemeral=True)
            return

        try:
            target = await guild.fetch_member(int(self.user_id.value.strip()))
        except Exception:
            await interaction.response.send_message("Couldn't find that member.", ephemeral=True)
            return

        reason = self.reason.value or "No reason given"

        try:
            if self.action == "Mute":
                minutes = int(self.duration.value) if self.duration and self.duration.value.isdigit() else 10
                await target.timeout(discord.utils.utcnow() + __import__("datetime").timedelta(minutes=minutes), reason=reason)
                msg = f"🔇 Muted {target.mention} for {minutes} minute(s). Reason: {reason}"
            elif self.action == "Kick":
                await target.kick(reason=reason)
                msg = f"👢 Kicked {target.mention}. Reason: {reason}"
            elif self.action == "Ban":
                await target.ban(reason=reason)
                msg = f"🔨 Banned {target.mention}. Reason: {reason}"
            else:
                msg = "Unknown action."
        except discord.Forbidden:
            msg = "I don't have permission to do that to this member."
        except Exception as e:
            msg = f"Something went wrong: {e}"

        await interaction.response.send_message(msg, ephemeral=False)


class ModPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _check(self, interaction: discord.Interaction) -> bool:
        if not is_mod(interaction.user):
            await interaction.response.send_message("You don't have permission to use this panel.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Mute", style=discord.ButtonStyle.gray, emoji="🔇", custom_id="monagon:mute")
    async def mute(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._check(interaction):
            await interaction.response.send_modal(ReasonModal("Mute"))

    @discord.ui.button(label="Kick", style=discord.ButtonStyle.blurple, emoji="👢", custom_id="monagon:kick")
    async def kick(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._check(interaction):
            await interaction.response.send_modal(ReasonModal("Kick"))

    @discord.ui.button(label="Ban", style=discord.ButtonStyle.red, emoji="🔨", custom_id="monagon:ban")
    async def ban(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self._check(interaction):
            await interaction.response.send_modal(ReasonModal("Ban"))


# ================================ EVENT TIMER ==================================

async def run_event_timer(channel: discord.TextChannel, event_number: str, target_utc: datetime):
    """Counts down to target_utc, editing one message every second, pings
    @everyone at the 10-minute mark and again when it hits zero, then keeps
    pinging @everyone every 30 minutes until stopped with /event-timer-stop."""
    everyone = discord.AllowedMentions(everyone=True)
    msg = await channel.send(f"⏳ **Event #{event_number}** — countdown starting...")
    ten_minute_alerted = False

    try:
        while True:
            now = datetime.now(timezone.utc)
            remaining = (target_utc - now).total_seconds()
            if remaining <= 0:
                break

            remaining_int = int(remaining)
            hrs, rem = divmod(remaining_int, 3600)
            mins, secs = divmod(rem, 60)
            countdown_str = f"{hrs:02d}:{mins:02d}:{secs:02d}"

            try:
                await msg.edit(content=f"⏳ **Event #{event_number}** starts in `{countdown_str}`")
            except discord.HTTPException as e:
                # Back off and keep going if we get rate-limited on the edit.
                await asyncio.sleep(getattr(e, "retry_after", 2) or 2)

            if not ten_minute_alerted and remaining_int <= 600:
                ten_minute_alerted = True
                await channel.send(
                    f"@everyone ⏰ **Event #{event_number}** starts in **10 minutes**!",
                    allowed_mentions=everyone,
                )

            await asyncio.sleep(1)

        # Countdown reached zero
        try:
            await msg.edit(content=f"🚨 **Event #{event_number}** has started!")
        except discord.HTTPException:
            pass
        await channel.send(
            f"@everyone 🚨 **Event #{event_number}** is starting now!",
            allowed_mentions=everyone,
        )

        # Recurring reminder every 30 minutes until the timer is stopped
        started_at = datetime.now(timezone.utc)
        while True:
            await asyncio.sleep(1800)
            elapsed = datetime.now(timezone.utc) - started_at
            h, rem = divmod(int(elapsed.total_seconds()), 3600)
            m = rem // 60
            await channel.send(
                f"@everyone 🔔 **Event #{event_number}** reminder — running for {h}h {m}m. "
                f"Use `/event-timer-stop` to end these reminders.",
                allowed_mentions=everyone,
            )
    except asyncio.CancelledError:
        try:
            await channel.send(f"⏹️ Timer for **Event #{event_number}** was stopped.")
        except discord.HTTPException:
            pass
        raise
    finally:
        active_event_timers.pop(event_number, None)


class TimezoneSelect(discord.ui.Select):
    def __init__(self, event_number: str, naive_dt: datetime, channel: discord.TextChannel):
        self.event_number = event_number
        self.naive_dt = naive_dt
        self.channel = channel
        options = [discord.SelectOption(label=label, value=zone) for label, zone in TIMEZONE_CHOICES]
        super().__init__(placeholder="Select the timezone that time is in...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        zone_name = self.values[0]
        target_local = self.naive_dt.replace(tzinfo=ZoneInfo(zone_name))
        target_utc = target_local.astimezone(timezone.utc)

        if target_utc <= datetime.now(timezone.utc):
            await interaction.response.edit_message(
                content="That time is already in the past — run `/event-timer` again with a future time.",
                view=None,
            )
            return

        if self.event_number in active_event_timers:
            await interaction.response.edit_message(
                content=f"Event #{self.event_number} already has a running timer.", view=None
            )
            return

        task = bot.loop.create_task(run_event_timer(self.channel, self.event_number, target_utc))
        active_event_timers[self.event_number] = task

        await interaction.response.edit_message(
            content=(
                f"✅ Timer started for **Event #{self.event_number}** in {self.channel.mention}, "
                f"counting down to <t:{int(target_utc.timestamp())}:F>."
            ),
            view=None,
        )


class TimezoneSelectView(discord.ui.View):
    def __init__(self, event_number: str, naive_dt: datetime, channel: discord.TextChannel):
        super().__init__(timeout=120)
        self.add_item(TimezoneSelect(event_number, naive_dt, channel))


class EventTimerModal(discord.ui.Modal, title="Set up Event Timer"):
    event_number = discord.ui.TextInput(label="Event number", placeholder="e.g. 42", max_length=20)
    event_datetime = discord.ui.TextInput(
        label="Date & time (YYYY-MM-DD HH:MM, 24h)",
        placeholder="2026-12-25 18:00",
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            naive_dt = datetime.strptime(self.event_datetime.value.strip(), "%Y-%m-%d %H:%M")
        except ValueError:
            await interaction.response.send_message(
                "That didn't parse — use the format `YYYY-MM-DD HH:MM` in 24-hour time, "
                "e.g. `2026-12-25 18:00`.",
                ephemeral=True,
            )
            return

        event_number = self.event_number.value.strip()
        if event_number in active_event_timers:
            await interaction.response.send_message(
                f"Event #{event_number} already has a running timer.", ephemeral=True
            )
            return

        view = TimezoneSelectView(event_number, naive_dt, interaction.channel)
        await interaction.response.send_message(
            f"Got it — Event #{event_number} at `{naive_dt.strftime('%Y-%m-%d %H:%M')}`. "
            f"Now pick the timezone that time is in:",
            view=view,
            ephemeral=True,
        )


# ============================== YOUTUBE UPLOAD ALERTS ===========================

async def resolve_youtube_channel(session: aiohttp.ClientSession) -> bool:
    """Looks up MONOGONGAMESOFFICIAL's channel ID + uploads playlist once, then caches it."""
    if data_store.get("youtube_uploads_playlist_id"):
        return True

    url = "https://www.googleapis.com/youtube/v3/channels"
    params = {"part": "contentDetails", "forHandle": f"@{YOUTUBE_CHANNEL_HANDLE}", "key": YOUTUBE_API_KEY}
    async with session.get(url, params=params) as resp:
        payload = await resp.json()

    items = payload.get("items") or []
    if not items:
        log.warning(f"Could not resolve YouTube handle '@{YOUTUBE_CHANNEL_HANDLE}': {payload}")
        return False

    data_store["youtube_uploads_playlist_id"] = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    save_data(data_store)
    return True


async def fetch_latest_youtube_video(session: aiohttp.ClientSession):
    playlist_id = data_store.get("youtube_uploads_playlist_id")
    if not playlist_id:
        return None

    url = "https://www.googleapis.com/youtube/v3/playlistItems"
    params = {"part": "snippet", "playlistId": playlist_id, "maxResults": 1, "key": YOUTUBE_API_KEY}
    async with session.get(url, params=params) as resp:
        payload = await resp.json()

    items = payload.get("items") or []
    if not items:
        return None

    snippet = items[0]["snippet"]
    return snippet["resourceId"]["videoId"], snippet["title"]


@tasks.loop(minutes=YOUTUBE_CHECK_MINUTES)
async def check_youtube_uploads():
    if not YOUTUBE_API_KEY:
        return

    channel_id = data_store.get("youtube_alert_channel_id") or DEFAULT_YOUTUBE_ALERT_CHANNEL_ID
    channel = bot.get_channel(channel_id) if channel_id else None
    if not channel:
        return

    async with aiohttp.ClientSession() as session:
        try:
            if not await resolve_youtube_channel(session):
                return
            result = await fetch_latest_youtube_video(session)
        except Exception as e:
            log.warning(f"YouTube upload check failed: {e}")
            return

    if not result:
        return
    video_id, title = result

    last_seen = data_store.get("youtube_last_video_id")
    if last_seen is None:
        # First run — just record the current latest video, don't announce it as "new".
        data_store["youtube_last_video_id"] = video_id
        save_data(data_store)
        return

    if video_id == last_seen:
        return

    data_store["youtube_last_video_id"] = video_id
    save_data(data_store)

    role_id = data_store.get("youtube_alert_role_id") or DEFAULT_YOUTUBE_ALERT_ROLE_ID
    role = channel.guild.get_role(role_id) if role_id else None
    mention = role.mention if role else "@everyone"
    allowed = discord.AllowedMentions(everyone=not role, roles=[role] if role else [])

    await channel.send(
        f"{mention} 📺 **MONOGONGAMESOFFICIAL** just uploaded a new video!\n"
        f"**{title}**\nhttps://www.youtube.com/watch?v={video_id}",
        allowed_mentions=allowed,
    )


@check_youtube_uploads.before_loop
async def before_check_youtube_uploads():
    await bot.wait_until_ready()


# ================================ SLASH COMMANDS ================================

@bot.tree.command(name="ticket-panel", description="Post the ticket-opening panel in this channel.")
@panel_only()
async def ticket_panel_cmd(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Need help?",
        description="Click the button below to open a private support ticket.",
        color=discord.Color.blurple(),
    )
    await interaction.channel.send(embed=embed, view=TicketPanelView())
    await interaction.response.send_message("Ticket panel posted.", ephemeral=True)


@bot.tree.command(name="mod-panel", description="Post the moderation panel in this channel (admin only).")
@app_commands.checks.has_permissions(administrator=True)
async def mod_panel_cmd(interaction: discord.Interaction):
    embed = discord.Embed(
        title="Moderation Panel",
        description="Mute, kick, or ban a member. Restricted to staff roles.",
        color=discord.Color.red(),
    )
    await interaction.channel.send(embed=embed, view=ModPanelView())
    await interaction.response.send_message("Mod panel posted.", ephemeral=True)


@bot.tree.command(name="event-timer", description="Start a countdown timer for an event (host/mod only).")
async def event_timer_cmd(interaction: discord.Interaction):
    if not is_mod(interaction.user):
        await interaction.response.send_message("You don't have permission to start event timers.", ephemeral=True)
        return
    await interaction.response.send_modal(EventTimerModal())


@bot.tree.command(name="event-timer-stop", description="Stop a running event timer and its reminders (host/mod only).")
@app_commands.describe(event_number="The event number to stop")
async def event_timer_stop_cmd(interaction: discord.Interaction, event_number: str):
    if not is_mod(interaction.user):
        await interaction.response.send_message("You don't have permission to stop event timers.", ephemeral=True)
        return
    task = active_event_timers.get(event_number)
    if not task:
        await interaction.response.send_message(f"No running timer found for Event #{event_number}.", ephemeral=True)
        return
    task.cancel()
    await interaction.response.send_message(f"Stopping the timer for Event #{event_number}.", ephemeral=True)


@bot.tree.command(name="set-youtube-alert-channel", description="Choose where new-video alerts get posted (admin only).")
@app_commands.checks.has_permissions(administrator=True)
async def set_youtube_channel_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    data_store["youtube_alert_channel_id"] = channel.id
    save_data(data_store)
    await interaction.response.send_message(f"New-video alerts will now post in {channel.mention}.", ephemeral=True)


@bot.tree.command(name="set-youtube-alert-role", description="Choose which role gets pinged for new videos (admin only).")
@app_commands.describe(role="Leave this out and run the command again to go back to pinging @everyone")
@app_commands.checks.has_permissions(administrator=True)
async def set_youtube_role_cmd(interaction: discord.Interaction, role: Optional[discord.Role] = None):
    data_store["youtube_alert_role_id"] = role.id if role else None
    save_data(data_store)
    if role:
        await interaction.response.send_message(f"New-video alerts will now ping {role.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message("New-video alerts will now ping @everyone.", ephemeral=True)


@bot.tree.command(name="set-mine-role", description="Choose which role the hidden command grants (admin only).")
@app_commands.checks.has_permissions(administrator=True)
async def set_mine_role_cmd(interaction: discord.Interaction, role: discord.Role):
    data_store["mine_role_id"] = role.id
    save_data(data_store)
    await interaction.response.send_message(f"Done — the hidden command now grants {role.mention}.", ephemeral=True)


@bot.tree.command(name="set-dm-image-channel", description="Choose where DMed images get forwarded (admin only).")
@app_commands.checks.has_permissions(administrator=True)
async def set_dm_channel_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    data_store["dm_image_channel_id"] = channel.id
    save_data(data_store)
    await interaction.response.send_message(f"DMed images will now be forwarded to {channel.mention}.", ephemeral=True)


# ================================ EVENTS ================================

@bot.event
async def on_ready():
    bot.add_view(TicketPanelView())
    bot.add_view(TicketCloseView())
    bot.add_view(ModPanelView())

    try:
        if bot.user.name != BOT_NAME:
            await bot.user.edit(username=BOT_NAME)
    except Exception as e:
        log.warning(f"Could not rename bot to '{BOT_NAME}': {e}")

    if GUILD_ID:
        await bot.tree.sync(guild=discord.Object(id=GUILD_ID))
    else:
        await bot.tree.sync()

    if not check_youtube_uploads.is_running():
        check_youtube_uploads.start()

    log.info(f"Logged in as {bot.user} ({bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    # ---- Hidden command: #mine ----
    # No slash command, no help entry — just a plain message trigger.
    if message.content.strip().lower() == "#mine":
        role_id = data_store.get("mine_role_id") or DEFAULT_MINE_ROLE_ID
        if message.guild and role_id:
            role = message.guild.get_role(role_id)
            member = message.guild.get_member(message.author.id)
            if role and member:
                try:
                    await member.add_roles(role, reason="Hidden #mine command")
                    try:
                        await message.author.send(f"✅ You've been given the **{role.name}** role.")
                    except discord.Forbidden:
                        pass
                except discord.Forbidden:
                    pass
        try:
            await message.delete()
        except (discord.Forbidden, discord.NotFound):
            pass
        return  # don't fall through to process_commands

    # ---- DM image forwarding ----
    if message.guild is None and message.attachments:
        images = [a for a in message.attachments if (a.content_type or "").startswith("image/")]
        if images:
            await collect_event_info_and_forward(message, images)
            return  # the two follow-up answers are consumed by wait_for above

    await bot.process_commands(message)


async def collect_event_info_and_forward(message: discord.Message, images: list[discord.Attachment]):
    """Asks the DMer for an event code and event name, then forwards their
    image(s) to the configured channel along with that info."""
    channel_id = data_store.get("dm_image_channel_id") or DM_IMAGE_CHANNEL_ID
    forward_channel = bot.get_channel(channel_id) if channel_id else None

    if not forward_channel:
        try:
            await message.channel.send("Thanks, but no forwarding channel is set up yet — let an admin know.")
        except discord.Forbidden:
            pass
        return

    def check(m: discord.Message) -> bool:
        return m.author.id == message.author.id and isinstance(m.channel, discord.DMChannel)

    try:
        await message.channel.send("Thanks for the image! What's the **event code**?")
        code_msg = await bot.wait_for("message", timeout=180, check=check)
        event_code = code_msg.content.strip()

        await message.channel.send("And what's the **event name**?")
        name_msg = await bot.wait_for("message", timeout=180, check=check)
        event_name = name_msg.content.strip()
    except asyncio.TimeoutError:
        await message.channel.send("⌛ Timed out waiting for a reply — send the image again when you're ready.")
        return

    files = [await a.to_file() for a in images]
    embed = discord.Embed(color=discord.Color.blurple())
    embed.set_author(name=str(message.author), icon_url=message.author.display_avatar.url)
    embed.add_field(name="Event Code", value=event_code, inline=True)
    embed.add_field(name="Event Name", value=event_name, inline=True)
    if message.content:
        embed.add_field(name="Message", value=message.content, inline=False)

    try:
        await forward_channel.send(embed=embed, files=files)
        await message.channel.send("✅ Sent to the server!")
    except discord.Forbidden:
        await message.channel.send("I couldn't post that in the server — let an admin know.")


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set the DISCORD_TOKEN environment variable before running the bot.")
    bot.run(TOKEN)
