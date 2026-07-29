from __future__ import annotations

import re
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff


PERFORMANCE_SOURCE_ID = 1530475606867836938
PERFORMANCE_FORUM_ID = 1531120535491186870
RANKINGS_SOURCE_ID = 1521700548758470706
RANKINGS_FORUM_ID = 1531121758256631838
FORUM_COVER_DIR = Path(__file__).resolve().parent.parent / "assets" / "forum-covers"


def _post_title(message: discord.Message) -> str:
    if message.embeds and message.embeds[0].title:
        title = message.embeds[0].title
    elif message.content.strip():
        title = message.content.strip().splitlines()[0]
    else:
        title = f"Official Record {message.id}"
    title = re.sub(r"\s+", " ", title).strip()
    return title[:100] or f"Official Record {message.id}"


def _dataset_title(message: discord.Message) -> str:
    """Collapse paginated messages into one forum dataset."""
    title = _post_title(message)
    title = re.sub(r"\s*[\(\[]?\d+\s*/\s*\d+[\)\]]?\s*$", "", title)
    title = re.sub(r"\s*[—\-:]\s*page\s+\d+(?:\s+of\s+\d+)?\s*$", "", title, flags=re.I)
    title = re.sub(r"\s*\bpage\s+\d+(?:\s*/\s*\d+|\s+of\s+\d+)?\s*$", "", title, flags=re.I)
    return re.sub(r"\s+", " ", title).strip(" -—:")[:90] or "Official Dataset"


def _dataset_key(message: discord.Message) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _dataset_title(message).casefold()).strip("-")


class ContentLibraryCog(commands.Cog):
    content_library = app_commands.Group(
        name="content-library",
        description="Organize official Globo Sports records into forum libraries.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _resolve_channels(
        self,
        guild: discord.Guild,
        source_id: int,
        destination_id: int,
    ) -> tuple[object | None, object | None, list[str]]:
        errors: list[str] = []
        source = guild.get_channel(source_id)
        destination = guild.get_channel(destination_id)
        if source is None:
            try:
                source = await guild.fetch_channel(source_id)
            except discord.Forbidden:
                errors.append(
                    f"Source `{source_id}` exists, but Discord denied View Channel."
                )
                source = None
            except discord.NotFound:
                errors.append(f"Source `{source_id}` was not found in this server.")
                source = None
            except discord.HTTPException as exc:
                errors.append(f"Source `{source_id}` lookup failed: `{exc}`")
                source = None
        if destination is None:
            try:
                destination = await guild.fetch_channel(destination_id)
            except discord.Forbidden:
                errors.append(
                    f"Destination `{destination_id}` exists, but Discord denied "
                    "View Channel."
                )
                destination = None
            except discord.NotFound:
                errors.append(
                    f"Destination `{destination_id}` was not found in this server."
                )
                destination = None
            except discord.HTTPException as exc:
                errors.append(
                    f"Destination `{destination_id}` lookup failed: `{exc}`"
                )
                destination = None
        return source, destination, errors

    async def _send_source_record(
        self,
        guild: discord.Guild,
        thread: discord.Thread,
        message: discord.Message,
        library_name: str,
        actor_id: int,
    ) -> str:
        setting = (
            f"content_library_v2_{thread.parent_id}_source_message_{message.id}"
        )
        existing = await self.bot.db.get_setting(guild.id, setting)
        if existing and existing.isdigit():
            try:
                await thread.fetch_message(int(existing))
                return "existing"
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass

        embeds = [embed.copy() for embed in message.embeds[:10]]
        files: list[discord.File] = []
        for attachment in message.attachments[:10]:
            try:
                files.append(
                    await attachment.to_file(
                        filename=attachment.filename,
                        description=attachment.description,
                        use_cached=True,
                    )
                )
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                continue

        content_parts: list[str] = []
        if message.content.strip():
            content_parts.append(message.content.strip())
        content_parts.append(
            f"📎 [Open original record]({message.jump_url})"
        )
        content = "\n\n".join(content_parts)
        send_options: dict = {"content": content[:2000]}
        if embeds:
            send_options["embeds"] = embeds
        if files:
            send_options["files"] = files
        copied = await thread.send(**send_options)
        await self.bot.db.set_setting(
            guild.id, setting, str(copied.id)
        )
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "content_library.copy",
            (
                f"source_message={message.id};source_channel={message.channel.id};"
                f"forum={thread.parent_id};thread={thread.id};copy={copied.id}"
            ),
        )
        return "created"

    async def _get_or_create_dataset(
        self,
        guild: discord.Guild,
        destination: discord.ForumChannel,
        *,
        dataset_key: str,
        title: str,
        index: int,
        total: int,
        library_name: str,
        cover_name: str,
    ) -> tuple[discord.Thread, bool]:
        setting = f"content_library_v2_{destination.id}_dataset_{dataset_key}"
        existing = await self.bot.db.get_setting(guild.id, setting)
        numbered_title = f"{index:02d} · {title}"[:100]
        if existing and existing.isdigit():
            try:
                thread = guild.get_channel(int(existing))
                if thread is None:
                    thread = await guild.fetch_channel(int(existing))
                if isinstance(thread, discord.Thread):
                    if thread.name != numbered_title or thread.archived:
                        await thread.edit(name=numbered_title, archived=False)
                    return thread, False
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass

        cover_path = FORUM_COVER_DIR / cover_name
        opener = discord.Embed(
            title=f"📚 {library_name}",
            description=(
                f"**Dataset {index:02d} of {total:02d}**\n"
                f"All continuous or paginated records for **{title}** are kept "
                "together inside this post in their original numerical order."
            ),
            color=discord.Color.gold(),
        )
        opener.set_footer(text="Globo Sports • Organized official records")
        options: dict = {
            "name": numbered_title,
            "embed": opener,
        }
        if cover_path.exists():
            cover = discord.File(
                cover_path,
                filename=cover_path.name,
                description=f"{library_name} gallery cover",
            )
            opener.set_image(url=f"attachment://{cover_path.name}")
            options["file"] = cover
        created = await destination.create_thread(**options)
        await self.bot.db.set_setting(
            guild.id, setting, str(created.thread.id)
        )
        return created.thread, True

    async def _archive_v1_posts(
        self,
        guild: discord.Guild,
        destination: discord.ForumChannel,
        messages: list[discord.Message],
        keep_threads: set[int],
    ) -> int:
        archived = 0
        for message in messages:
            setting = (
                f"content_library_{destination.id}_source_message_{message.id}"
            )
            value = await self.bot.db.get_setting(guild.id, setting)
            if not value or not value.isdigit() or int(value) in keep_threads:
                continue
            try:
                thread = guild.get_channel(int(value))
                if thread is None:
                    thread = await guild.fetch_channel(int(value))
                if isinstance(thread, discord.Thread) and not thread.archived:
                    await thread.edit(
                        archived=True,
                        reason="Replaced by ordered grouped content library",
                    )
                    archived += 1
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                continue
        return archived

    async def _archive_other_bot_posts(
        self,
        destination: discord.ForumChannel,
        *,
        keep_thread_id: int,
    ) -> int:
        """Hide obsolete migration copies after the canonical covered post exists."""
        bot_id = self.bot.user.id if self.bot.user else None
        archived = 0
        for thread in list(destination.threads):
            if thread.id == keep_thread_id:
                continue
            if bot_id is not None and thread.owner_id != bot_id:
                continue
            try:
                await thread.edit(
                    archived=True,
                    reason="Replaced by canonical covered Globo Sports dataset",
                )
                archived += 1
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                continue
        return archived

    async def refresh_performance_forum(
        self,
        guild: discord.Guild,
        tournament_id: int,
        actor_id: int,
    ) -> discord.Thread | None:
        """Publish verified database totals to the canonical performance forum."""
        destination = guild.get_channel(PERFORMANCE_FORUM_ID)
        if destination is None:
            try:
                destination = await guild.fetch_channel(PERFORMANCE_FORUM_ID)
            except (
                discord.Forbidden,
                discord.NotFound,
                discord.HTTPException,
            ):
                return None
        if not isinstance(destination, discord.ForumChannel):
            return None
        event = await self.bot.db.fetchone(
            "SELECT id,name FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, guild.id),
        )
        stats_cog = self.bot.get_cog("StatsCog")
        if not event or stats_cog is None:
            return None
        embeds = await stats_cog.performance_embeds(tournament_id)
        thread, _ = await self._get_or_create_dataset(
            guild,
            destination,
            dataset_key=f"verified-event-{tournament_id}-player-performance",
            title=f"{event['name']} — Complete Player Performance",
            index=1,
            total=1,
            library_name="Player Performance Library",
            cover_name="player-performance-library.png",
        )
        for page_index, embed in enumerate(embeds, 1):
            setting = (
                f"content_library_v2_{destination.id}_event_{tournament_id}"
                f"_performance_page_{page_index}"
            )
            stored = await self.bot.db.get_setting(guild.id, setting)
            message = None
            if stored and stored.isdigit():
                try:
                    message = await thread.fetch_message(int(stored))
                except (
                    discord.Forbidden,
                    discord.NotFound,
                    discord.HTTPException,
                ):
                    message = None
            if message is None:
                message = await thread.send(embed=embed)
            else:
                await message.edit(content=None, embed=embed, view=None)
            await self.bot.db.set_setting(guild.id, setting, str(message.id))
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "content_library.refresh_performance",
            (
                f"event={tournament_id};forum={destination.id};"
                f"thread={thread.id};pages={len(embeds)}"
            ),
        )
        await self._archive_other_bot_posts(
            destination,
            keep_thread_id=thread.id,
        )
        return thread

    async def refresh_rankings_forum(
        self,
        guild: discord.Guild,
        actor_id: int,
    ) -> discord.Thread | None:
        """Publish the live Top 25 and ladder records to their separate forum."""
        destination = guild.get_channel(RANKINGS_FORUM_ID)
        if destination is None:
            try:
                destination = await guild.fetch_channel(RANKINGS_FORUM_ID)
            except (
                discord.Forbidden,
                discord.NotFound,
                discord.HTTPException,
            ):
                return None
        if not isinstance(destination, discord.ForumChannel):
            return None
        latest = await self.bot.db.fetchone(
            """SELECT tournament_id FROM placement_rankings
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"""
        )
        if not latest:
            return None
        rows = await self.bot.db.fetchall(
            """SELECT p.rank_number,p.user_id,p.display_name,
               COALESCE(s.matches,0) matches,COALESCE(s.wins,0) wins,
               COALESCE(s.losses,0) losses,
               COALESCE(s.current_streak,0) streak,
               COALESCE(s.ranks_climbed,0) climbed
               FROM placement_rankings p
               LEFT JOIN challenge_player_stats s
                 ON s.guild_id=? AND s.user_id=p.user_id
               WHERE p.tournament_id=? AND p.rank_number IS NOT NULL
               ORDER BY p.rank_number""",
            (guild.id, latest["tournament_id"]),
        )
        lines: list[str] = []
        for row in rows:
            player = (
                f"<@{row['user_id']}>"
                if row["user_id"]
                else row["display_name"]
            )
            rate = (
                round((row["wins"] / row["matches"]) * 100)
                if row["matches"]
                else 0
            )
            rank_number = int(row["rank_number"])
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank_number, "🏅")
            lines.append(
                f"{medal} **#{rank_number:02d} — {player}**\n"
                f"> ⚔️ **{row['wins']}–{row['losses']}** · "
                f"📊 **{rate}%** · 🔥 **{row['streak']}** · "
                f"📈 **{row['climbed']} climbed**"
            )
        embed = discord.Embed(
            title="🏆 GLOBO SPORTS — LIVE TOP 25",
            description=(
                "**Official ranks with Challenge Ladder performance**\n"
                "Tournament performance statistics remain in the separate "
                "Player Performance forum."
            ),
            color=discord.Color.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        for start in range(0, len(lines), 5):
            end = min(start + 5, len(lines))
            embed.add_field(
                name=f"🏆 RANKS #{start + 1:02d}–#{end:02d}",
                value="\n\n".join(lines[start:end]),
                inline=False,
            )
        if not lines:
            embed.add_field(
                name="Rankings",
                value="Rankings have not been published.",
                inline=False,
            )
        embed.add_field(
            name="📖 Challenge record key",
            value=(
                "⚔️ Approved ladder wins–losses · 📊 Win rate\n"
                "🔥 Current challenge streak · 📈 Total ranks climbed"
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Updates after approved ladder results"
        )
        thread, _ = await self._get_or_create_dataset(
            guild,
            destination,
            dataset_key="official-live-top-25",
            title="Official Live Top 25 & Challenge Ladder",
            index=1,
            total=1,
            library_name="Top 25 Rankings Library",
            cover_name="top25-rankings-library.png",
        )
        setting = f"content_library_v2_{destination.id}_live_top25_message"
        stored = await self.bot.db.get_setting(guild.id, setting)
        message = None
        if stored and stored.isdigit():
            try:
                message = await thread.fetch_message(int(stored))
            except (
                discord.Forbidden,
                discord.NotFound,
                discord.HTTPException,
            ):
                message = None
        if message is None:
            message = await thread.send(embed=embed)
        else:
            await message.edit(content=None, embed=embed, view=None)
        await self.bot.db.set_setting(guild.id, setting, str(message.id))
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "content_library.refresh_rankings",
            (
                f"tournament={latest['tournament_id']};forum={destination.id};"
                f"thread={thread.id};players={len(rows)}"
            ),
        )
        await self._archive_other_bot_posts(
            destination,
            keep_thread_id=thread.id,
        )
        return thread

    async def _publish_rankings_from_database(
        self,
        interaction: discord.Interaction,
        destination: discord.ForumChannel,
    ) -> None:
        thread = await self.refresh_rankings_forum(
            interaction.guild,
            interaction.user.id,
        )
        if thread is None:
            await interaction.followup.send(
                "❌ I found the rankings forum, but no saved placement rankings "
                "could be published.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=discord.Embed(
                title="✅ Rankings Library Rebuilt",
                description=(
                    f"The deleted source channel was not needed.\n"
                    f"Fresh official rankings were published in {thread.mention} "
                    "from saved Top 25 and Challenge Ladder data."
                ),
                color=discord.Color.green(),
            ),
            ephemeral=True,
        )

    async def _publish_performance_from_database(
        self,
        interaction: discord.Interaction,
        destination: discord.ForumChannel,
        *,
        library_name: str,
        cover_name: str,
    ) -> None:
        """Rebuild the library when its retired source channel no longer exists."""
        event = await self.bot.db.fetchone(
            """SELECT id,name FROM tournaments
               WHERE guild_id=?
               ORDER BY CASE WHEN id=1 THEN 0 ELSE 1 END,id DESC LIMIT 1""",
            (interaction.guild_id,),
        )
        stats_cog = self.bot.get_cog("StatsCog")
        if not event or stats_cog is None:
            await interaction.followup.send(
                "❌ The old performance channel is gone and I could not locate "
                "both the tournament record and Stats module needed to rebuild it.",
                ephemeral=True,
            )
            return

        embeds = await stats_cog.performance_embeds(int(event["id"]))
        thread, was_created = await self._get_or_create_dataset(
            interaction.guild,
            destination,
            dataset_key=f"verified-event-{event['id']}-player-performance",
            title=f"{event['name']} — Complete Player Performance",
            index=1,
            total=1,
            library_name=library_name,
            cover_name=cover_name,
        )
        created_pages = 0
        existing_pages = 0
        for page_index, embed in enumerate(embeds, 1):
            setting = (
                f"content_library_v2_{destination.id}_event_{event['id']}"
                f"_performance_page_{page_index}"
            )
            stored = await self.bot.db.get_setting(
                interaction.guild_id, setting
            )
            message = None
            if stored and stored.isdigit():
                try:
                    message = await thread.fetch_message(int(stored))
                except (
                    discord.Forbidden,
                    discord.NotFound,
                    discord.HTTPException,
                ):
                    message = None
            if message is None:
                message = await thread.send(embed=embed)
                created_pages += 1
            else:
                await message.edit(content=None, embed=embed, view=None)
                existing_pages += 1
            await self.bot.db.set_setting(
                interaction.guild_id, setting, str(message.id)
            )

        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "content_library.rebuild_performance",
            (
                f"event={event['id']};forum={destination.id};thread={thread.id};"
                f"pages={len(embeds)}"
            ),
        )
        embed = discord.Embed(
            title="✅ Player Performance Library Rebuilt",
            description=(
                f"**Tournament:** {event['name']}\n"
                f"**Grouped forum post:** {thread.mention}\n"
                f"**New stat pages:** {created_pages}\n"
                f"**Updated stat pages:** {existing_pages}\n\n"
                "The deleted source channel was not needed. These pages were "
                "regenerated from the verified tournament database."
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(
            text="Globo Sports • Database-authoritative performance records"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    async def _migrate(
        self,
        interaction: discord.Interaction,
        *,
        source_id: int,
        destination_id: int,
        library_name: str,
        cover_name: str,
    ) -> None:
        # Discord requires an acknowledgement within roughly three seconds.
        # Defer before database-backed permission checks or channel discovery.
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not interaction.guild:
            await interaction.followup.send(
                "This command must be used in Globo Sports.", ephemeral=True
            )
            return
        if not await require_staff(interaction, silent=True):
            await interaction.followup.send(
                "❌ You need the configured Staff role or higher.",
                ephemeral=True,
            )
            return
        source, destination, lookup_errors = await self._resolve_channels(
            interaction.guild, source_id, destination_id
        )
        diagnostics = list(lookup_errors)
        if (
            source is None
            and source_id == PERFORMANCE_SOURCE_ID
            and isinstance(destination, discord.ForumChannel)
        ):
            # The original public performance channel has been retired. Rebuild
            # the official pages from approved database totals instead.
            await self._publish_performance_from_database(
                interaction,
                destination,
                library_name=library_name,
                cover_name=cover_name,
            )
            return
        if (
            source is None
            and source_id == RANKINGS_SOURCE_ID
            and isinstance(destination, discord.ForumChannel)
        ):
            await self._publish_rankings_from_database(
                interaction,
                destination,
            )
            return
        if source is not None and not isinstance(
            source, (discord.TextChannel, discord.Thread)
        ):
            diagnostics.append(
                f"Source `{source_id}` is **{type(source).__name__}** "
                f"(`{getattr(source, 'name', 'unknown')}`), not a text channel."
            )
        if destination is not None and not isinstance(
            destination, discord.ForumChannel
        ):
            diagnostics.append(
                f"Destination `{destination_id}` is "
                f"**{type(destination).__name__}** "
                f"(`{getattr(destination, 'name', 'unknown')}`), not a Forum."
            )
        if (
            diagnostics
            or not isinstance(source, (discord.TextChannel, discord.Thread))
            or not isinstance(destination, discord.ForumChannel)
        ):
            await interaction.followup.send(
                "❌ **Content Library Diagnostic**\n"
                + (
                    "\n".join(f"• {item}" for item in diagnostics)
                    or "• Discord did not return one configured channel."
                )
                + "\n\nNothing was copied or deleted.",
                ephemeral=True,
            )
            return

        bot_member = interaction.guild.me
        source_permissions = source.permissions_for(bot_member)
        destination_permissions = destination.permissions_for(bot_member)
        missing_source = [
            label
            for label, allowed in (
                ("View Channel", source_permissions.view_channel),
                ("Read Message History", source_permissions.read_message_history),
            )
            if not allowed
        ]
        missing_destination = [
            label
            for label, allowed in (
                ("View Channel", destination_permissions.view_channel),
                (
                    "Create Posts",
                    destination_permissions.create_public_threads,
                ),
                (
                    "Send Messages in Posts",
                    destination_permissions.send_messages_in_threads,
                ),
                ("Embed Links", destination_permissions.embed_links),
                ("Attach Files", destination_permissions.attach_files),
            )
            if not allowed
        ]
        if missing_source or missing_destination:
            details: list[str] = []
            if missing_source:
                details.append(
                    f"**Source <#{source.id}> missing:** "
                    + ", ".join(missing_source)
                )
            if missing_destination:
                details.append(
                    f"**Forum <#{destination.id}> missing:** "
                    + ", ".join(missing_destination)
                )
            await interaction.followup.send(
                "❌ **Content Library Permission Diagnostic**\n"
                + "\n".join(details)
                + "\n\nAdd the **Globo Sports Bot role** directly to the listed "
                "channel, enable the missing permissions, save, and rerun.",
                ephemeral=True,
            )
            return

        source_messages: list[discord.Message] = []
        async for message in source.history(limit=None, oldest_first=True):
            if message.author.bot and (
                message.content.strip() or message.embeds or message.attachments
            ):
                source_messages.append(message)

        grouped: OrderedDict[str, list[discord.Message]] = OrderedDict()
        titles: dict[str, str] = {}
        for message in source_messages:
            key = _dataset_key(message) or str(message.id)
            grouped.setdefault(key, []).append(message)
            titles.setdefault(key, _dataset_title(message))

        created = 0
        existing = 0
        failed: list[int] = []
        dataset_threads: set[int] = set()
        datasets = list(grouped.items())
        # Discord Gallery View shows most recently active posts first. Creating
        # high numbers first leaves Dataset 01 at the left/top of the gallery.
        for reverse_index in range(len(datasets) - 1, -1, -1):
            key, messages = datasets[reverse_index]
            index = reverse_index + 1
            try:
                thread, was_created = await self._get_or_create_dataset(
                    interaction.guild,
                    destination,
                    dataset_key=key,
                    title=titles[key],
                    index=index,
                    total=len(datasets),
                    library_name=library_name,
                    cover_name=cover_name,
                )
                dataset_threads.add(thread.id)
                created += int(was_created)
                existing += int(not was_created)
                for message in messages:
                    try:
                        await self._send_source_record(
                            interaction.guild,
                            thread,
                            message,
                            library_name,
                            interaction.user.id,
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        failed.append(message.id)
            except (discord.Forbidden, discord.HTTPException):
                failed.extend(message.id for message in messages)

        archived = await self._archive_v1_posts(
            interaction.guild,
            destination,
            source_messages,
            dataset_threads,
        )

        result = discord.Embed(
            title=f"✅ {library_name} Organized",
            description=(
                f"**Numbered datasets:** {len(datasets)}\n"
                f"**New grouped posts:** {created}\n"
                f"**Already organized:** {existing}\n"
                f"**Old ungrouped posts archived:** {archived}\n"
                f"**Failed:** {len(failed)}\n\n"
                "Gallery posts are numbered for left-to-right viewing. Paginated "
                "statistics are stored together inside one dataset post. Original "
                "messages remain preserved, and rerunning is duplicate-safe."
            ),
            color=discord.Color.green() if not failed else discord.Color.orange(),
        )
        if failed:
            result.add_field(
                name="Messages needing attention",
                value=", ".join(str(item) for item in failed[:20]),
                inline=False,
            )
        result.set_footer(text="Globo Sports • Verified forum migration")
        await interaction.followup.send(embed=result, ephemeral=True)

    @content_library.command(
        name="migrate-performance",
        description="Copy official performance documents into the performance forum.",
    )
    async def migrate_performance(
        self, interaction: discord.Interaction
    ) -> None:
        await self._migrate(
            interaction,
            source_id=PERFORMANCE_SOURCE_ID,
            destination_id=PERFORMANCE_FORUM_ID,
            library_name="Player Performance Library",
            cover_name="player-performance-library.png",
        )

    @content_library.command(
        name="migrate-rankings",
        description="Copy official Top 25 documents into the rankings forum.",
    )
    async def migrate_rankings(self, interaction: discord.Interaction) -> None:
        await self._migrate(
            interaction,
            source_id=RANKINGS_SOURCE_ID,
            destination_id=RANKINGS_FORUM_ID,
            library_name="Top 25 Rankings Library",
            cover_name="top25-rankings-library.png",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ContentLibraryCog(bot))
