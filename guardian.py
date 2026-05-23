import discord
from discord import app_commands
from discord.ext import commands
import aiosqlite
import asyncio
import json
import re
import unicodedata
import logging
from datetime import datetime
from datetime import timedelta

DB_WARNS = "warns.db"
DB_LOGCONFIG = "logconfig.db"
DB_AUTOMOD = "automod_presets.db"
DB_VERIFY = "verify.db"
DB_WELCOME = "welcome.db"
DB_AUTOROLE = "autorole.db"
DB_TICKETS = "tickets.db"
BADWORDS_FILE = "badwords.json"

logging.basicConfig(level=logging.INFO)

# ----------------- VERIFICATION VIEW -----------------
class VerificationView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.green, custom_id="persistent_verify_button")
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Defer immediately to prevent "Lagging behind / Interaction failed" errors
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        user = interaction.user
        bot = interaction.client

        # Fetch configured roles from the high-speed cache instead of querying the DB
        config = bot.verify_cache.get(guild.id)

        if not config:
            await interaction.followup.send("❌ Verification is not properly configured. Ask an admin to re-run `/setup_verify`.", ephemeral=True)
            return

        unverified_role = guild.get_role(config["unverified"])
        verified_role = guild.get_role(config["verified"])

        if not unverified_role or not verified_role:
            await interaction.followup.send("❌ One or both of the configured verification roles no longer exist. Ask an admin to re-run `/setup_verify`.", ephemeral=True)
            return

        try:
            if unverified_role in user.roles:
                await user.remove_roles(unverified_role)
            if verified_role not in user.roles:
                await user.add_roles(verified_role)
            await interaction.followup.send("✅ You have been successfully verified!", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ I lack permissions to manage roles. Please ensure my role is higher than the Unverified/Verified roles.", ephemeral=True)
        except Exception as e:
            logging.exception(e)
            await interaction.followup.send("❌ An error occurred while verifying.", ephemeral=True)


# ----------------- TICKET SYSTEM VIEWS -----------------
class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Create Ticket", style=discord.ButtonStyle.blue, custom_id="persistent_ticket_button", emoji="🎫")
    async def create_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        bot = interaction.client

        config = bot.ticket_cache.get(guild.id)
        if not config:
            await interaction.followup.send("❌ Tickets are not set up on this server.", ephemeral=True)
            return

        category_id = config.get("category_id")
        category = guild.get_channel(category_id) if category_id else None

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            interaction.user: discord.PermissionOverwrite(read_messages=True, send_messages=True, view_channel=True),
            guild.me: discord.PermissionOverwrite(read_messages=True, send_messages=True, view_channel=True)
        }

        try:
            channel = await guild.create_text_channel(
                name=f"ticket-{interaction.user.name}",
                category=category,
                overwrites=overwrites,
                reason=f"Ticket created by {interaction.user}"
            )
        except discord.Forbidden:
            await interaction.followup.send("❌ I lack permissions to create channels.", ephemeral=True)
            return
        except Exception as e:
            logging.exception(e)
            await interaction.followup.send("❌ An error occurred while creating the ticket channel.", ephemeral=True)
            return

        embed = discord.Embed(
            title="🎫 Ticket Opened",
            description=f"Welcome {interaction.user.mention} to your ticket channel!\nStaff will assist you shortly. Click the button below to close this ticket.",
            color=discord.Color.blue()
        )
        await channel.send(embed=embed, view=TicketControlView())
        await interaction.followup.send(f"✅ Ticket channel created: {channel.mention}", ephemeral=True)


class TicketControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.red, custom_id="persistent_close_ticket_button", emoji="🔒")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        channel = interaction.channel
        await channel.send("🔒 Closing ticket in 5 seconds...")
        await asyncio.sleep(5)
        try:
            await channel.delete(reason="Ticket closed by user/staff")
        except discord.Forbidden:
            await interaction.followup.send("❌ I lack permissions to delete this channel.", ephemeral=True)
        except Exception as e:
            logging.exception(e)


class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())
        # Caches to drastically improve speed
        self.automod_cache = {}
        self.badwords_cache = []
        self.badwords_pattern = None
        self.log_channel_cache = {}
        self.verify_cache = {}
        self.welcome_cache = {}
        self.autorole_cache = {}
        self.ticket_cache = {}

    async def setup_hook(self):
        await self.init_dbs()
        await self.load_caches()
        
        self.add_view(VerificationView())
        self.add_view(TicketView())
        self.add_view(TicketControlView())
        
        await self.tree.sync()
        logging.info("Bot ready with DBs and commands synced!")

    async def init_dbs(self):
        tables = [
            (DB_WARNS, "CREATE TABLE IF NOT EXISTS warns (guild_id INTEGER, user_id INTEGER, moderator_id INTEGER, reason TEXT, timestamp TEXT)"),
            (DB_LOGCONFIG, "CREATE TABLE IF NOT EXISTS logconfig (guild_id INTEGER PRIMARY KEY, channel_id INTEGER)"),
            (DB_AUTOMOD, "CREATE TABLE IF NOT EXISTS automod_presets (guild_id INTEGER PRIMARY KEY, mention_spam INTEGER DEFAULT 0, bad_words INTEGER DEFAULT 0, links INTEGER DEFAULT 0)"),
            (DB_VERIFY, "CREATE TABLE IF NOT EXISTS verify_config (guild_id INTEGER PRIMARY KEY, unverified_role_id INTEGER, verified_role_id INTEGER)"),
            (DB_WELCOME, "CREATE TABLE IF NOT EXISTS welcome_config (guild_id INTEGER PRIMARY KEY, channel_id INTEGER, message TEXT)"),
            (DB_AUTOROLE, "CREATE TABLE IF NOT EXISTS autorole_config (guild_id INTEGER PRIMARY KEY, role_id INTEGER)"),
            (DB_TICKETS, "CREATE TABLE IF NOT EXISTS ticket_config (guild_id INTEGER PRIMARY KEY, category_id INTEGER)")
        ]
        for dbf, q in tables:
            async with aiosqlite.connect(dbf) as db:
                await db.execute(q)
                await db.commit()

    async def load_caches(self):
        # 1. Load Badwords & Compile Regex for massive speed boost on on_message
        try:
            with open(BADWORDS_FILE, "r", encoding="utf-8") as f:
                self.badwords_cache = [self.normalize_text(w) for w in json.load(f).get("badwords", [])]
        except Exception:
            self.badwords_cache = []

        if self.badwords_cache:
            self.badwords_pattern = re.compile(rf"\b({'|'.join(re.escape(w) for w in self.badwords_cache)})\b")
        else:
            self.badwords_pattern = None

        # 2. Pre-load Database items into memory (Prevents I/O blocking)
        async with aiosqlite.connect(DB_LOGCONFIG) as db:
            async with db.execute("SELECT guild_id, channel_id FROM logconfig") as cur:
                async for row in cur:
                    self.log_channel_cache[row[0]] = row[1]
                    
        async with aiosqlite.connect(DB_VERIFY) as db:
            async with db.execute("SELECT guild_id, unverified_role_id, verified_role_id FROM verify_config") as cur:
                async for row in cur:
                    self.verify_cache[row[0]] = {"unverified": row[1], "verified": row[2]}

        async with aiosqlite.connect(DB_WELCOME) as db:
            async with db.execute("SELECT guild_id, channel_id, message FROM welcome_config") as cur:
                async for row in cur:
                    self.welcome_cache[row[0]] = {"channel": row[1], "message": row[2]}

        async with aiosqlite.connect(DB_AUTOROLE) as db:
            async with db.execute("SELECT guild_id, role_id FROM autorole_config") as cur:
                async for row in cur:
                    self.autorole_cache[row[0]] = row[1]

        async with aiosqlite.connect(DB_TICKETS) as db:
            async with db.execute("SELECT guild_id, category_id FROM ticket_config") as cur:
                async for row in cur:
                    self.ticket_cache[row[0]] = {"category_id": row[1]}

    @staticmethod
    def normalize_text(txt: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFKD", txt) if not unicodedata.combining(c)).lower()


bot = MyBot()

# ----------------- HELP COMMAND -----------------

@bot.tree.command(name="help", description="Shows a list of all available commands")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🛡️ Bot Command Help",
        description="Detailed list of all available slash commands.",
        color=discord.Color.blue()
    )
    embed.add_field(
        name="🛠️ Moderation",
        value=(
            "`/kick [member] [reason]` - Kick a member\n"
            "`/ban [member] [reason]` - Ban a member\n"
            "`/softban [member] [reason]` - Ban and immediately unban\n"
            "`/timeout [member] [duration] [reason]` - Time out a member\n"
            "`/mute [member] [reason] [duration]` - Add the Muted role\n"
            "`/unmute [member]` - Remove the Muted role\n"
            "`/nick [member] [nickname]` - Change a member's name\n"
            "`/role [member] [role] [action:add/remove]` - Manage roles"
        ),
        inline=False
    )
    embed.add_field(
        name="⚠️ Warning System",
        value=(
            "`/warn [member] [reason]` - Give a member a warning\n"
            "`/warns [member]` - View a member's warning history\n"
            "`/clearwarns [member]` - Delete all warnings for a member"
        ),
        inline=False
    )
    embed.add_field(
        name="⚙️ Management & Config",
        value=(
            "`/logconfig [channel]` - Set the logging channel\n"
            "`/automod toggle [preset] [on/off]` - Manage filters\n"
            "`/lock [channel] [reason]` - Prevent users from sending messages\n"
            "`/unlock [channel] [reason]` - Allow users to send messages\n"
            "`/setup_verify [unverified_role] [verified_role]` - Send verification panel\n"
            "`/setup_welcome [channel] [message]` - Set up welcome system\n"
            "`/setup_autorole [role] [enabled]` - Auto-assign roles on join\n"
            "`/setup_tickets [category] [channel]` - Create a support ticket panel"
        ),
        inline=False
    )
    embed.add_field(
        name="📊 Info & Tools",
        value=(
            "`/serverinfo` - Display information about this server\n"
            "`/userinfo [member]` - Display information about a user\n"
            "`/ping` - Check bot latency\n"
            "`/embed [title] [description] ...` - Create a custom embed"
        ),
        inline=False
    )
    embed.set_footer(text=f"Requested by {interaction.user}", icon_url=interaction.user.display_avatar.url)
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ----------------- UTILITIES -----------------

async def get_muted_role(guild: discord.Guild) -> discord.Role:
    role = discord.utils.get(guild.roles, name="Muted")
    if not role:
        role = await guild.create_role(name="Muted")
        for ch in guild.channels:
            await ch.set_permissions(role, send_messages=False, speak=False, add_reactions=False)
    return role

async def get_log_channel(guild: discord.Guild):
    channel_id = bot.log_channel_cache.get(guild.id)
    return guild.get_channel(channel_id) if channel_id else None

async def log_embed(guild: discord.Guild, title: str, desc: str, color: discord.Color = discord.Color.blurple()):
    ch = await get_log_channel(guild)
    if ch:
        try:
            embed = discord.Embed(title=title, description=desc, color=color, timestamp=datetime.utcnow())
            await ch.send(embed=embed)
        except Exception:
            logging.warning(f"Missing perms in {ch.name}")

def safe_format(template: str, **kwargs) -> str:
    try:
        return template.format(**kwargs)
    except Exception:
        result = template
        for key, val in kwargs.items():
            result = result.replace(f"{{{key}}}", str(val))
        return result

# ----------------- AUTOMOD -----------------

async def get_automod_presets(gid: int) -> dict:
    if gid in bot.automod_cache:
        return bot.automod_cache[gid]
    async with aiosqlite.connect(DB_AUTOMOD) as db:
        async with db.execute("SELECT mention_spam, bad_words, links FROM automod_presets WHERE guild_id=?", (gid,)) as cur:
            row = await cur.fetchone()
            presets = {"mention_spam": bool(row[0]), "bad_words": bool(row[1]), "links": bool(row[2])} if row else {"mention_spam": False, "bad_words": False, "links": False}
        if not row:
            await db.execute("INSERT OR REPLACE INTO automod_presets(guild_id) VALUES(?)", (gid,))
            await db.commit()
    bot.automod_cache[gid] = presets
    return presets

async def set_automod_preset(gid: int, preset: str, value: bool):
    async with aiosqlite.connect(DB_AUTOMOD) as db:
        await db.execute(f"UPDATE automod_presets SET {preset}=? WHERE guild_id=?", (int(value), gid))
        await db.commit()
    bot.automod_cache[gid] = bot.automod_cache.get(gid, {})
    bot.automod_cache[gid][preset] = value

# ----------------- EVENTS -----------------

@bot.event
async def on_ready():
    logging.info(f"{bot.user} online!")

@bot.event
async def on_message(msg: discord.Message):
    if msg.author.bot or not msg.guild: return

    # Skip AutoMod filters for higher ups (moderators & administrators)
    if (msg.author.guild_permissions.manage_messages or 
        msg.author.guild_permissions.kick_members or 
        msg.author.guild_permissions.ban_members or 
        msg.author.guild_permissions.administrator):
        return

    presets = await get_automod_presets(msg.guild.id)
    content = bot.normalize_text(msg.content)
    
    if presets.get("mention_spam") and len(msg.mentions) > 5:
        await msg.delete()
        await log_embed(msg.guild, "🚫 Mention Spam", f"{msg.author.mention} sent too many mentions.", discord.Color.red())
        return
        
    # High-speed Regex matching
    if presets.get("bad_words") and bot.badwords_pattern and bot.badwords_pattern.search(content):
        await msg.delete()
        await log_embed(msg.guild, "🚫 Bad Word", f"{msg.author.mention} used a banned word.", discord.Color.red())
        return
        
    if presets.get("links") and re.search(r"https?://", msg.content):
        await msg.delete()
        await log_embed(msg.guild, "🚫 Link", f"{msg.author.mention} sent a link.", discord.Color.red())

@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild
    await log_embed(guild, "👋 Member Joined", f"{member.mention} joined.", discord.Color.green())

    # Auto Role assignment on join
    role_id = bot.autorole_cache.get(guild.id)
    if role_id:
        role = guild.get_role(role_id)
        if role:
            try:
                await member.add_roles(role, reason="Automatic role on join")
            except Exception as e:
                logging.warning(f"Failed to auto-assign role in {guild.name}: {e}")

    # Welcomer welcome message dispatch
    welcome_config = bot.welcome_cache.get(guild.id)
    if welcome_config:
        channel_id = welcome_config.get("channel")
        channel = guild.get_channel(channel_id)
        if channel:
            text = welcome_config.get("message", "")
            formatted = safe_format(
                text,
                user=member.mention,
                username=member.name,
                server=guild.name,
                member_count=guild.member_count
            )
            try:
                await channel.send(formatted)
            except Exception as e:
                logging.warning(f"Failed to send welcome message in {guild.name}: {e}")

@bot.event
async def on_member_remove(member: discord.Member):
    await log_embed(member.guild, "👋 Member Left", f"{member.mention} left.", discord.Color.orange())

@bot.event
async def on_guild_channel_create(channel: discord.abc.GuildChannel):
    await log_embed(channel.guild, "📂 Channel Created", f"{channel.mention} created.", discord.Color.green())

@bot.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    await log_embed(channel.guild, "📂 Channel Deleted", f"{channel.name} deleted.", discord.Color.red())

@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.nick != after.nick:
        await log_embed(after.guild, "✏️ Nick Changed", f"{before.mention} changed nickname to {after.nick}.", discord.Color.blurple())

@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if before.author.bot: return
    await log_embed(before.guild, "✏️ Message Edited", f"{before.author.mention} edited.\nBefore: {before.content}\nAfter: {after.content}", discord.Color.orange())

@bot.event
async def on_message_delete(message: discord.Message):
    if message.author.bot: return
    await log_embed(message.guild, "🗑️ Message Deleted", f"{message.author.mention} deleted: {message.content}", discord.Color.red())

@bot.event
async def on_guild_role_create(role: discord.Role):
    await log_embed(role.guild, "🔹 Role Created", f"{role.name} created.", discord.Color.green())

@bot.event
async def on_guild_role_delete(role: discord.Role):
    await log_embed(role.guild, "🔹 Role Deleted", f"{role.name} deleted.", discord.Color.red())

@bot.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    await log_embed(after.guild, "🔹 Role Updated", f"{before.name} updated to {after.name}.", discord.Color.blurple())

# ----------------- ERROR HANDLING -----------------

@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: Exception):
    msg = "❌ You don't have perms." if isinstance(error, app_commands.MissingPermissions) else "❌ Bot missing perms." if isinstance(error, app_commands.BotMissingPermissions) else f"❌ Error: {error}"
    if not interaction.response.is_done():
        await interaction.response.send_message(msg, ephemeral=True)
    else:
        await interaction.followup.send(msg, ephemeral=True)
    logging.exception(error)

# ----------------- LOG CONFIG & SETUP -----------------

@bot.tree.command(name="logconfig", description="Set the log channel")
@app_commands.describe(channel="The channel to use for logs")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def logconfig(interaction: discord.Interaction, channel: discord.TextChannel):
    await interaction.response.defer(ephemeral=True)
    async with aiosqlite.connect(DB_LOGCONFIG) as db:
        await db.execute("INSERT OR REPLACE INTO logconfig(guild_id, channel_id) VALUES (?, ?)", (interaction.guild.id, channel.id))
        await db.commit()
    bot.log_channel_cache[interaction.guild.id] = channel.id
    await interaction.followup.send(f"Log channel set to {channel.mention}.", ephemeral=True)

@bot.tree.command(name="setup_verify", description="Send a verification embed with a button")
@app_commands.describe(unverified_role="The role to REMOVE when verified", verified_role="The role to ADD when verified")
@app_commands.checks.has_permissions(administrator=True)
async def setup_verify(interaction: discord.Interaction, unverified_role: discord.Role, verified_role: discord.Role):
    await interaction.response.defer(ephemeral=True)

    async with aiosqlite.connect(DB_VERIFY) as db:
        await db.execute(
            "INSERT OR REPLACE INTO verify_config(guild_id, unverified_role_id, verified_role_id) VALUES (?, ?, ?)",
            (interaction.guild.id, unverified_role.id, verified_role.id)
        )
        await db.commit()

    bot.verify_cache[interaction.guild.id] = {"unverified": unverified_role.id, "verified": verified_role.id}

    embed = discord.Embed(
        title="🛡️ Server Verification",
        description="Welcome to the server! Please click the **Verify** button below to gain access to the rest of the channels.",
        color=discord.Color.green()
    )
    
    await interaction.channel.send(embed=embed, view=VerificationView())
    await interaction.followup.send(
        f"✅ Verification panel sent successfully! Configured to remove {unverified_role.mention} and add {verified_role.mention}.",
        ephemeral=True
    )

# ----------------- NEW MODULES SETUP -----------------

@bot.tree.command(name="setup_welcome", description="Setup or update the welcome message channel and custom text")
@app_commands.describe(
    channel="The channel to post welcome messages in", 
    message="Welcome text (Supports: {user}, {username}, {server}, {member_count})"
)
@app_commands.checks.has_permissions(administrator=True)
async def setup_welcome(interaction: discord.Interaction, channel: discord.TextChannel, message: str):
    await interaction.response.defer(ephemeral=True)

    async with aiosqlite.connect(DB_WELCOME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO welcome_config(guild_id, channel_id, message) VALUES (?, ?, ?)",
            (interaction.guild.id, channel.id, message)
        )
        await db.commit()

    bot.welcome_cache[interaction.guild.id] = {"channel": channel.id, "message": message}
    await interaction.followup.send(f"✅ Welcome message configured in {channel.mention}.", ephemeral=True)


@bot.tree.command(name="setup_autorole", description="Automatically assigns a role to new members on joining")
@app_commands.describe(role="The role to assign", enabled="Set to False to disable this auto role config")
@app_commands.checks.has_permissions(administrator=True)
async def setup_autorole(interaction: discord.Interaction, role: discord.Role, enabled: bool = True):
    await interaction.response.defer(ephemeral=True)

    if not enabled:
        async with aiosqlite.connect(DB_AUTOROLE) as db:
            await db.execute("DELETE FROM autorole_config WHERE guild_id = ?", (interaction.guild.id,))
            await db.commit()
        bot.autorole_cache.pop(interaction.guild.id, None)
        await interaction.followup.send("✅ Auto role assignment has been disabled.", ephemeral=True)
        return

    async with aiosqlite.connect(DB_AUTOROLE) as db:
        await db.execute(
            "INSERT OR REPLACE INTO autorole_config(guild_id, role_id) VALUES (?, ?)",
            (interaction.guild.id, role.id)
        )
        await db.commit()

    bot.autorole_cache[interaction.guild.id] = role.id
    await interaction.followup.send(f"✅ Auto role configured to grant {role.mention} to new arrivals.", ephemeral=True)


@bot.tree.command(name="setup_tickets", description="Setup ticket panel and category for ticket channels")
@app_commands.describe(category="The category where tickets should be made", channel="The channel to send the ticket panel in")
@app_commands.checks.has_permissions(administrator=True)
async def setup_tickets(interaction: discord.Interaction, category: discord.CategoryChannel, channel: discord.TextChannel):
    await interaction.response.defer(ephemeral=True)

    async with aiosqlite.connect(DB_TICKETS) as db:
        await db.execute(
            "INSERT OR REPLACE INTO ticket_config(guild_id, category_id) VALUES (?, ?)",
            (interaction.guild.id, category.id)
        )
        await db.commit()

    bot.ticket_cache[interaction.guild.id] = {"category_id": category.id}

    embed = discord.Embed(
        title="🎫 Support Tickets",
        description="Need assistance? Click the button below to create a private channel and reach the moderation team.",
        color=discord.Color.blue()
    )

    await channel.send(embed=embed, view=TicketView())
    await interaction.followup.send(f"✅ Ticket panel created in {channel.mention}. Channels will appear inside the **{category.name}** category.", ephemeral=True)

# ----------------- WARNING SYSTEM -----------------

@bot.tree.command(name="warn", description="Warn a member")
@app_commands.describe(member="The member to warn", reason="Reason for the warning", hidden="If True, your name won't be shown in the public warning message")
@app_commands.checks.has_permissions(kick_members=True)
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided", hidden: bool = False):
    await interaction.response.defer() # Public defer
    async with aiosqlite.connect(DB_WARNS) as db:
        await db.execute("INSERT INTO warns(guild_id,user_id,moderator_id,reason,timestamp) VALUES(?,?,?,?,?)", (interaction.guild.id, member.id, interaction.user.id, reason, datetime.utcnow().isoformat()))
        await db.commit()

    moderator_display = "Staff Member" if hidden else interaction.user.mention

    embed = discord.Embed(
        title="⚠️ Warning Issued",
        description=f"{member.mention} has been officially warned.",
        color=discord.Color.orange(),
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Reason", value=reason, inline=False)
    embed.add_field(name="Moderator", value=moderator_display, inline=True)
    embed.set_footer(text=f"User ID: {member.id}")
    embed.set_thumbnail(url=member.display_avatar.url)

    await interaction.followup.send(content=member.mention, embed=embed)
    await log_embed(interaction.guild, "⚠️ Member Warned", f"{member.mention} warned by {interaction.user.mention}. Reason: {reason}", discord.Color.orange())

@bot.tree.command(name="warns", description="View member warnings")
@app_commands.describe(member="Member")
@app_commands.checks.has_permissions(kick_members=True)
async def warnings(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True)
    async with aiosqlite.connect(DB_WARNS) as db:
        async with db.execute("SELECT moderator_id,reason,timestamp FROM warns WHERE guild_id=? AND user_id=?", (interaction.guild.id, member.id)) as cur:
            rows = await cur.fetchall()

    if not rows:
        await interaction.followup.send(f"{member.mention} has no warnings.", ephemeral=True)
        return

    embed = discord.Embed(title=f"Warnings for {member}", color=discord.Color.orange())
    for idx, (mod, r, ts) in enumerate(rows, 1):
        date_obj = datetime.fromisoformat(ts).strftime("%Y-%m-%d %H:%M")
        embed.add_field(name=f"Warning #{idx}", value=f"**By:** <@{mod}>\n**Reason:** {r}\n**Date:** {date_obj}", inline=False)

    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="clearwarns", description="Clear all warnings for a member")
@app_commands.describe(member="Member", reason="Reason for clearing these warnings")
@app_commands.checks.has_permissions(kick_members=True)
async def clearwarns(interaction: discord.Interaction, member: discord.Member, reason: str = "Issue resolved"):
    await interaction.response.defer()
    async with aiosqlite.connect(DB_WARNS) as db:
        await db.execute("DELETE FROM warns WHERE guild_id=? AND user_id=?", (interaction.guild.id, member.id))
        await db.commit()

    embed = discord.Embed(
        title="✅ Warnings Cleared",
        description=f"All warnings for {member.mention} have been removed.",
        color=discord.Color.green(),
        timestamp=datetime.utcnow()
    )
    embed.add_field(name="Operator", value=interaction.user.mention, inline=True)
    embed.add_field(name="Reason", value=reason, inline=True)

    await interaction.followup.send(content=member.mention, embed=embed)
    await log_embed(interaction.guild, "🧹 Warnings Cleared", f"Warnings for {member.mention} cleared by {interaction.user.mention}. Reason: {reason}", discord.Color.green())

# ----------------- MODERATION ACTION -----------------

async def moderation_action(interaction: discord.Interaction, member: discord.Member, action: str, reason: str = "No reason provided", duration: int = 0, role_obj: discord.Role = None):
    # Defer to prevent timeout lag on complex API calls
    await interaction.response.defer(ephemeral=True)
    try:
        if action == "kick":
            await member.kick(reason=reason)
            msg = f"{member.mention} kicked. Reason: {reason}"
        elif action == "ban":
            await member.ban(reason=reason)
            msg = f"{member.mention} banned. Reason: {reason}"
        elif action == "softban":
            await member.ban(reason=reason)
            await member.unban(reason=reason)
            msg = f"{member.mention} softbanned. Reason: {reason}"
        elif action == "mute":
            role = await get_muted_role(interaction.guild)
            await member.add_roles(role, reason=reason)
            msg = f"{member.mention} muted. Reason: {reason}"
            if duration > 0:
                await interaction.followup.send(msg, ephemeral=True)
                await asyncio.sleep(duration * 60)
                await member.remove_roles(role)
                await interaction.channel.send(f"{member.mention} unmuted after {duration} mins.")
                return
        elif action == "unmute":
            role = await get_muted_role(interaction.guild)
            if role in member.roles:
                await member.remove_roles(role)
                msg = f"{member.mention} unmuted."
            else:
                msg = f"{member.mention} is not muted."
        elif action == "nick":
            await member.edit(nick=reason)
            msg = f"{member.mention}'s nickname changed to {reason}."
        elif action == "role" and role_obj:
            if reason == "add":
                await member.add_roles(role_obj)
                msg = f"Role {role_obj.mention} added to {member.mention}."
            else:
                await member.remove_roles(role_obj)
                msg = f"Role {role_obj.mention} removed from {member.mention}."
                
        await interaction.followup.send(msg, ephemeral=True)
    except Exception as e:
        logging.exception(e)
        await interaction.followup.send("Failed.", ephemeral=True)

# ----------------- MODERATION COMMANDS -----------------

def make_mod_command(name: str):
    @app_commands.command(name=name, description=f"{name.capitalize()} a member")
    async def command(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason provided", role_obj: discord.Role = None, action: str = None):
        param = reason if name != "role" else action
        await moderation_action(interaction, member, name.lower(), param, role_obj=role_obj)
    return command

for cmd_name in ["kick", "ban", "softban", "mute", "unmute", "nick", "role"]:
    bot.tree.add_command(make_mod_command(cmd_name))

# ----------------- TIMEOUT -----------------

@bot.tree.command(name="timeout", description="Timeout a member")
@app_commands.describe(member="Member to timeout", duration="Duration in minutes", reason="Reason")
@app_commands.checks.has_permissions(moderate_members=True)
async def timeout(interaction: discord.Interaction, member: discord.Member, duration: int, reason: str = "No reason provided"):
    await interaction.response.defer(ephemeral=True)
    try:
        await member.timeout(duration=timedelta(minutes=duration), reason=reason)
        await interaction.followup.send(f"{member.mention} timed out for {duration} minutes. Reason: {reason}", ephemeral=True)
    except Exception as e:
        logging.exception(e)
        await interaction.followup.send("Failed to timeout member.", ephemeral=True)

# ----------------- LOCK/UNLOCK CHANNEL -----------------

@bot.tree.command(name="lock", description="Lock a text channel")
@app_commands.describe(channel="Channel to lock", reason="Optional reason for lockdown")
@app_commands.checks.has_permissions(manage_channels=True)
async def lock(interaction: discord.Interaction, channel: discord.TextChannel = None, reason: str = None):
    await interaction.response.defer(ephemeral=True)
    channel = channel or interaction.channel
    try:
        await channel.set_permissions(interaction.guild.default_role, send_messages=False)
        
        lock_embed = discord.Embed(
            title="🔒 Channel Locked",
            description="This channel has been locked by a moderator.",
            color=discord.Color.red()
        )
        if reason:
            lock_embed.add_field(name="Reason", value=reason)
            
        await channel.send(embed=lock_embed)
        await interaction.followup.send(f"{channel.mention} is now locked.", ephemeral=True)
    except Exception as e:
        logging.exception(e)
        await interaction.followup.send("Failed to lock channel.", ephemeral=True)

@bot.tree.command(name="unlock", description="Unlock a text channel")
@app_commands.describe(channel="Channel to unlock", reason="Optional reason for unlocking")
@app_commands.checks.has_permissions(manage_channels=True)
async def unlock(interaction: discord.Interaction, channel: discord.TextChannel = None, reason: str = None):
    await interaction.response.defer(ephemeral=True)
    channel = channel or interaction.channel
    try:
        await channel.set_permissions(interaction.guild.default_role, send_messages=True)
        
        unlock_embed = discord.Embed(
            title="🔓 Channel Unlocked",
            description="This channel has been unlocked by a moderator.",
            color=discord.Color.green()
        )
        if reason:
            unlock_embed.add_field(name="Reason", value=reason)
            
        await channel.send(embed=unlock_embed)
        await interaction.followup.send(f"{channel.mention} is now unlocked.", ephemeral=True)
    except Exception as e:
        logging.exception(e)
        await interaction.followup.send("Failed to unlock channel.", ephemeral=True)

# ----------------- EMBED CREATOR -----------------

@bot.tree.command(name="embed", description="Create a custom embed")
@app_commands.describe(title="Embed title", description="Embed description", color="Hex color (#RRGGBB)", author="Author name", footer="Footer text")
@app_commands.checks.has_permissions(manage_messages=True)
async def embed(interaction: discord.Interaction, title: str, description: str, color: str = "#2f3136", author: str = None, footer: str = None):
    try:
        color = int(color.lstrip("#"), 16)
        e = discord.Embed(title=title, description=description, color=color)
        if author:
            e.set_author(name=author)
        if footer:
            e.set_footer(text=footer)
        await interaction.response.send_message(embed=e)
    except Exception as e:
        logging.exception(e)
        await interaction.response.send_message("Failed to create embed.", ephemeral=True)

# ----------------- INFO COMMANDS -----------------

@bot.tree.command(name="serverinfo", description="Server info")
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    e = discord.Embed(title=g.name, color=discord.Color.blue())
    if g.icon:
        e.set_thumbnail(url=g.icon.url)
    e.add_field(name="ID", value=g.id)
    e.add_field(name="Owner", value=g.owner)
    e.add_field(name="Members", value=g.member_count)
    e.add_field(name="Created", value=g.created_at.strftime("%Y-%m-%d %H:%M:%S"))
    await interaction.response.send_message(embed=e, ephemeral=True)

@bot.tree.command(name="userinfo", description="User info")
@app_commands.describe(member="Optional member")
async def userinfo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    e = discord.Embed(title=str(member), color=discord.Color.green())
    e.set_thumbnail(url=member.display_avatar.url)
    e.add_field(name="ID", value=member.id)
    e.add_field(name="Joined", value=member.joined_at.strftime("%Y-%m-%d %H:%M:%S"))
    e.add_field(name="Created", value=member.created_at.strftime("%Y-%m-%d %H:%M:%S"))
    e.add_field(name="Roles", value=", ".join([r.mention for r in member.roles[1:]]) or "None")
    await interaction.response.send_message(embed=e, ephemeral=True)

@bot.tree.command(name="ping", description="Bot latency")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! 🏓 {round(bot.latency * 1000)}ms", ephemeral=True)

# ----------------- AUTOMOD GROUP -----------------

class AutoMod(app_commands.Group):
    def __init__(self):
        super().__init__(name="automod", description="Manage AutoMod presets")

    @app_commands.command(name="toggle", description="Enable/disable preset")
    @app_commands.describe(preset="Preset", state="On or Off")
    @app_commands.choices(
        preset=[
            app_commands.Choice(name="Mention Spam", value="mention_spam"),
            app_commands.Choice(name="Bad Words", value="bad_words"),
            app_commands.Choice(name="Links", value="links")
        ],
        state=[
            app_commands.Choice(name="On", value="on"),
            app_commands.Choice(name="Off", value="off")
        ]
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def toggle(self, interaction: discord.Interaction, preset: app_commands.Choice[str], state: app_commands.Choice[str]):
        await interaction.response.defer(ephemeral=True)
        try:
            await set_automod_preset(interaction.guild.id, preset.value, state.value == "on")
            await interaction.followup.send(f"✅ Preset `{preset.name}` turned {state.name}.", ephemeral=True)
        except Exception as e:
            logging.exception(e)
            await interaction.followup.send("Failed.", ephemeral=True)

bot.tree.add_command(AutoMod())

# ----------------- RUN BOT -----------------

bot.run("TOKEN")
