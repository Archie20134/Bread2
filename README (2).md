# Monagon Games — Discord Bot

## 1. Create the application
1. Go to https://discord.com/developers/applications → **New Application** → name it `Monagon Games`.
2. **Bot** tab → Reset Token, copy it (this is your `DISCORD_TOKEN`).
3. Under **Privileged Gateway Intents**, enable:
   - `SERVER MEMBERS INTENT`
   - `MESSAGE CONTENT INTENT`
4. **OAuth2 → URL Generator**: scopes `bot` + `applications.commands`. Permissions:
   `Manage Channels`, `Manage Roles`, `Kick Members`, `Ban Members`, `Moderate Members`,
   `Send Messages`, `Attach Files`, `Embed Links`, `Read Message History`, `Mention Everyone`.
   Open the generated URL and invite the bot to your server.

## 2. Install & configure
```bash
pip install -r requirements.txt --break-system-packages
```

Set these environment variables (a `.env` file + `python-dotenv`, or your host's secrets panel):

| Variable | Required | What it's for |
|---|---|---|
| `DISCORD_TOKEN` | yes | your bot token |
| `GUILD_ID` | recommended | server ID — makes slash commands appear instantly |
| `TICKET_CATEGORY_ID` | no | category ticket channels are created under |
| `SUPPORT_ROLE_IDS` | yes | comma-separated role IDs that can see every ticket |
| `MOD_ROLE_IDS` | yes | comma-separated role IDs allowed to use the mod panel |
| `DM_IMAGE_CHANNEL_ID` | no* | channel DMed images get forwarded to (*or set later with `/set-dm-image-channel`) |
| `MINE_ROLE_ID` | no* | role the hidden command grants (*or set later with `/set-mine-role`) |
| `YOUTUBE_API_KEY` | yes, for YouTube alerts | your YouTube Data API v3 key — see below |
| `YOUTUBE_CHANNEL_HANDLE` | no | defaults to `MONOGONGAMESOFFICIAL` |
| `YOUTUBE_ALERT_CHANNEL_ID` | no* | channel new-video alerts post in (*or set later with `/set-youtube-alert-channel`) |
| `YOUTUBE_ALERT_ROLE_ID` | no* | role to ping instead of @everyone (*or set later with `/set-youtube-alert-role`) |
| `YOUTUBE_CHECK_MINUTES` | no | how often to check for a new upload, default `5` |

To get an ID: enable Developer Mode (User Settings → Advanced), then right-click
a role/channel/server → **Copy ID**.

## 3. Run it
```bash
python bot.py
```

## 4. Put the panels up
In the server, an **administrator** runs:
- `/ticket-panel` — posts the "Open Ticket" button in the current channel.
- `/mod-panel` — posts the Mute / Kick / Ban panel in the current channel.
- `/set-mine-role role:<role>` — choose/change the role the hidden command grants.
- `/set-dm-image-channel channel:<channel>` — choose/change where DMed images land.

## How each feature behaves
- **Tickets**: clicking "Open Ticket" makes a private channel visible only to the
  person who opened it, your support roles, and admins. A "Close Ticket" button
  inside the channel deletes it (usable by support/admins).
- **DM images**: DM the bot an image and it asks you to reply with an **event code**,
  then an **event name** (each reply has a 3-minute window before it times out and
  cancels), then relays the image(s) into your configured channel with your name,
  the event code, and the event name attached. Non-image attachments are ignored.
- **Mod panel**: Mute/Kick/Ban buttons open a small form (user ID + reason, and
  duration for mutes). Only members with a configured mod role (or admins) can use
  them — "Mute" uses Discord's native timeout, so no mute role/permission setup needed.
- **Hidden `#mine`**: not a slash command and not listed anywhere. Anyone who types
  `#mine` in a channel the bot can read gets the configured role, the triggering
  message is deleted, and they get a DM confirmation — nothing shows up publicly.

## YouTube Upload Alerts
Discord has no push notification for YouTube, so the bot polls YouTube's API every
`YOUTUBE_CHECK_MINUTES` (default 5) and posts an alert the first time it sees a new
video from MONOGONGAMESOFFICIAL.

**Getting a YouTube API key (free):**
1. Go to https://console.cloud.google.com and create a project (or use an existing one).
2. In the left menu go to **APIs & Services > Library**, search **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services > Credentials > Create Credentials > API key**. Copy the key.
4. Put it in Railway's Variables as `YOUTUBE_API_KEY`.

Then, as an admin in Discord, run `/set-youtube-alert-channel channel:<channel>` to
pick where alerts post. By default it pings `@everyone`; run
`/set-youtube-alert-role role:<role>` to ping a specific role instead, or run it
again with no role to go back to @everyone.

The bot doesn't announce whatever video is currently live when it first starts —
it quietly records it, then alerts only on the *next* upload after that, so you
don't get pinged for old videos on every restart.

## Event Timer
- `/event-timer` (host/mod only) opens a form for an event number and a date/time
  (`YYYY-MM-DD HH:MM`, 24-hour), then a dropdown to pick the timezone that time is
  in (BST/GMT, EST/EDT, PST/PDT, etc. — it handles the daylight-saving switch for you).
- The bot posts one message in that channel and edits it every second as a live
  countdown. At 10 minutes left it sends an `@everyone` ping, and another
  `@everyone` ping when the countdown hits zero.
- After that, it pings `@everyone` again every 30 minutes with how long the event
  has been running, until someone runs `/event-timer-stop event_number:<number>`.
- Timers live in memory only — if the bot restarts mid-countdown, the timer is lost
  and needs to be started again. Avoid redeploying while one is running.
- Editing a message once a second is close to Discord's per-channel rate limit; the
  bot backs off automatically if it gets rate-limited, so the occasional second
  being skipped is expected and not a bug.

## Notes
- Renaming the bot's username in code (`on_ready`) is rate-limited by Discord
  (roughly twice per hour) — if it fails on startup that's expected; just rename it
  once manually in the Developer Portal and the check will quietly skip thereafter.
- Data (the chosen "mine" role and DM-forward channel) is stored in a local
  `data.json` file next to the bot — back it up if you redeploy elsewhere.
