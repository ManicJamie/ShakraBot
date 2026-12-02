import asyncio
import logging
import time
from typing import TYPE_CHECKING

from discord import (
    AllowedMentions,
    ChannelType,
    Interaction,
    Member,
    Message,
    PartialEmoji,
    RawReactionActionEvent,
    SelectDefaultValue,
    SelectDefaultValueType,
    VoiceChannel,
)
from discord.app_commands import (
    Choice,
    Range,
    allowed_contexts,
    allowed_installs,
    autocomplete,
    command,
    default_permissions,
    describe,
    guild_only,
)
from discord.ext.commands import Cog, Context, GroupCog, cooldown, hybrid_command
from discord.ui import ChannelSelect, Label, Modal, TextInput
from tortoise.expressions import Q

from ..models import GuildConfig, RaceChannel, RaceChannelGroup, Ready
from ..utils import APP_NAME, ConfirmationModal, DurationConverter, PartialEmojiT

if TYPE_CHECKING:
    from .. import Shakra


READY_EMOJI = PartialEmoji.from_str("🇷")
READY_COUNTDOWN = 15

logger = logging.getLogger("discord.shakra.race_utils")


async def setup(bot: Shakra):
    await bot.add_cog(RaceUtilsGlobal(bot))
    await bot.add_cog(RaceUtilsCog(bot))
    await bot.add_cog(ManageRaceUtilsCog(bot))


async def countdown_timeout(msg: Message, exit_time: int):
    await asyncio.sleep(exit_time - time.time())
    await msg.edit(content=f"{msg.content} Go!")


async def group_search_callback(interaction: Interaction, name: str) -> list[Choice[str]]:
    return [
        Choice(name=choice.name, value=choice.name)
        for choice in await RaceChannelGroup.filter(
            guild_id=interaction.guild_id, name__icontains=name
        )
        .order_by("name")
        .limit(25)
    ]


class RaceUtilsCog(Cog):
    bot: Shakra

    def __init__(self, bot: Shakra) -> None:
        self.bot = bot

    async def get_ready_emoji(self, guild_id: int | None) -> PartialEmoji:
        guild_config = await GuildConfig.get_or_none(guild_id=guild_id)
        return (
            READY_EMOJI
            if (guild_config is None or guild_config.ready_emoji == "")
            else PartialEmoji.from_str(guild_config.ready_emoji)
        )

    @Cog.listener("on_raw_reaction_add")
    async def ready_handler(self, payload: RawReactionActionEvent):
        if payload.emoji != await self.get_ready_emoji(payload.guild_id):
            return

        if (ready := await Ready.get_or_none(id=payload.message_id)) is None:
            return

        if (channel := await self.bot.get_messageable_safe(payload.channel_id)) is None:
            return
        ready_msg = await channel.fetch_message(payload.message_id)

        for reaction in filter(lambda x: str(payload.emoji) == str(x.emoji), ready_msg.reactions):
            if reaction.count > ready.ready_count:
                exit_time = int(time.time() + 15)
                msg = await ready_msg.reply(f"<t:{exit_time}:R>")
                await countdown_timeout(msg, exit_time)
                await ready.delete()

    @hybrid_command(
        name="ready",
        description="Start a countdown after the specified number of reacts are received.",
        aliases=["r"],
    )
    @describe(count="Number of reactions needed to start the countdown")
    @allowed_installs(guilds=True, users=True)
    @allowed_contexts(guilds=True, dms=True)
    @cooldown(1, 10)
    async def ready(self, ctx: Context, count: int):
        guild_id = ctx.guild.id if ctx.guild is not None else None
        ready_emoji = await self.get_ready_emoji(guild_id)

        msg = await ctx.reply(str(ready_emoji), mention_author=False)
        await Ready.create(id=msg.id, ready_count=count)
        await msg.add_reaction(ready_emoji)

    @command()
    @autocomplete(group=group_search_callback)
    async def pause(self, interaction: Interaction, group: Range[str, 1, 32] | None):
        """Call a pause for all users in related racing VCs.

        Args:
            group (Range[str, 1, 32] | None): Manually-specified racing group name.
        """
        assert isinstance(interaction.user, Member)
        assert interaction.guild is not None

        if group is not None:
            g = await RaceChannelGroup.get_or_none(guild_id=interaction.guild_id, name=group)
            if g is None:
                await interaction.response.send_message(
                    f"No group found named `{group}`", ephemeral=True
                )
                return
            groups = {g}
        else:
            channels: list[RaceChannel] = await RaceChannel.filter(
                channel_id=interaction.channel_id
            ).select_related("group")

            groups = {c.group for c in channels}

        if len(groups) == 0:
            await interaction.response.send_message(
                "This channel is not a racing channel; try in one of the channels you want to mention!",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        to_mention: set[Member] = set()
        for g in groups:
            await g.fetch_related("channels")
            for racing_channel in g.channels:
                channel = interaction.guild.get_channel(racing_channel.channel_id)
                if isinstance(channel, VoiceChannel):
                    to_mention.update(channel.members)

        await interaction.followup.send(
            f"Pause! ({', '.join(g.name for g in groups)})\n-# {', '.join(f'<@{m.id}>' for m in to_mention)}",
            allowed_mentions=AllowedMentions(users=True, replied_user=True),
        )


class RaceUtilsGlobal(Cog):
    @hybrid_command(
        name="countdown", description="Starts a `duration` second countdown.", aliases=["c"]
    )
    @allowed_installs(guilds=True, users=True)
    @allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def countdown(self, ctx: Context, duration: DurationConverter):
        assert isinstance(duration, float)  # TYPING: converter annotations are stupid :)

        await ctx.defer()
        exit_time = int(time.time() + duration)
        msg: Message = await ctx.send(f"<t:{exit_time}:R>")
        await countdown_timeout(msg, exit_time)


@default_permissions(manage_channels=True)
@guild_only
class ManageRaceUtilsCog(GroupCog, name="manage_racing"):
    bot: Shakra

    def __init__(self, bot: Shakra) -> None:
        self.bot = bot

    @command(name="set_ready_emote")
    async def set_ready_emote(self, interaction: Interaction, emoji: PartialEmojiT):
        """Set the emote that will be used by /ready in this server.

        Args:
            emoji (PartialEmoji): Emoji representing "Ready"
        """
        assert interaction.guild is not None

        if emoji.id is not None and interaction.client.get_emoji(emoji.id) is None:
            await interaction.response.send_message(
                f"Cannot use {emoji} - ensure this emoji is visible to {APP_NAME}.",
                ephemeral=True,
            )
            return

        config, _ = await GuildConfig.get_or_create(guild_id=interaction.guild.id)
        config.ready_emoji = str(emoji)
        await config.save()

        await interaction.response.send_message(f"Updated ready emoji to {emoji}!", ephemeral=True)

    @command(name="set_group")
    @autocomplete(name=group_search_callback)
    async def set_group(self, interaction: Interaction, name: Range[str, 1, 32]):
        """Create or edit a group of racing VCs & text channels.

        Args:
            name (str): Name for this group of VCs.
        """
        assert interaction.guild is not None
        channels: list[RaceChannel]

        if (
            group := await RaceChannelGroup.get_or_none(
                guild_id=interaction.guild_id, name=name
            ).prefetch_related("channels")
        ) is None:
            group = RaceChannelGroup(guild_id=interaction.guild_id, name=name)
            channels = []
        else:
            channels = await group.channels.all()

        await interaction.response.send_modal(RaceChannelGroupModal(group, channels))

    @command(name="delete_group")
    @autocomplete(name=group_search_callback)
    async def delete_group(self, interaction: Interaction, name: Range[str, 1, 32]):
        """Delete a racing group.

        Args:
            name (Range[str, 1, 16]): Name of the group to delete.
        """
        assert interaction.guild is not None

        group = await RaceChannelGroup.get_or_none(guild_id=interaction.guild_id, name=name)
        if group is None:
            await interaction.response.send_message(
                f"No group found named `{name}`", ephemeral=True
            )
            return

        async def handle_deletion(interaction: Interaction):
            await group.delete()
            await interaction.response.send_message(f"Deleted group {group.name}!", ephemeral=True)

        await interaction.response.send_modal(
            ConfirmationModal(
                handle_deletion,
                title="Delete Racing Group?",
                description=f"Are you sure you want to delete the group '{name}'?\nThis includes the following channels: {', '.join(f'<#{c.channel_id}>' for c in await group.channels)}",
            )
        )

    @command(name="list_groups")
    async def list_groups(self, interaction: Interaction):
        """Display a list of all race channel groups & the channels they include."""
        groups = await RaceChannelGroup.filter(guild_id=interaction.guild_id).prefetch_related(
            "channels"
        )
        if len(groups) == 0:
            await interaction.response.send_message("No groups are defined in this server!")
        else:
            await interaction.response.send_message(
                "\n".join(
                    [
                        f"{g.name}:{''.join(f' <#{c.channel_id}>' for c in g.channels)}"
                        for g in groups
                    ]
                ),
                ephemeral=True,
            )


class RaceChannelGroupModal(Modal):
    def __init__(self, group: RaceChannelGroup, channels: list[RaceChannel]):
        super().__init__(title=f"Manage group {group.name}")
        self.group = group

        self.name_input = TextInput(
            required=True, default=self.group.name, min_length=1, max_length=32
        )
        self.add_item(
            Label(
                text="Name",
                description="Users may call pauses on this group directly via /pause group:name",
                component=self.name_input,
            )
        )

        self.channel_selector = ChannelSelect(
            channel_types=[ChannelType.text, ChannelType.voice],
            default_values=[
                SelectDefaultValue(id=c.channel_id, type=SelectDefaultValueType.channel)
                for c in channels
            ],
            min_values=0,
            max_values=25,
        )
        self.add_item(
            Label(
                text="Channels",
                description="/pause in any text channel will ping all users in any voice channel.",
                component=self.channel_selector,
            )
        )

    async def on_submit(self, interaction: Interaction):
        channels = [c.id for c in self.channel_selector.values]
        if not self.group._saved_in_db:
            await self.group.save()

        preexisting_channels = [c.channel_id for c in await self.group.channels]
        to_add = [c for c in channels if c not in preexisting_channels]
        to_delete = [c for c in preexisting_channels if c not in channels]

        for c in to_add:
            await RaceChannel.create(group=self.group, channel_id=c)

        if len(to_delete) > 0:
            await self.group.channels.filter(
                Q(group=self.group) & Q(*(Q(channel_id=c) for c in to_delete), join_type="OR")
            ).delete()

        await interaction.response.send_message(
            f"Group {self.group.name}: Added {', '.join(f'<#{c}>' for c in to_add)}"
            + (
                (f" and removed {', '.join(f'<#{c}>' for c in to_delete)}")
                if len(to_delete) > 0
                else ""
            ),
            ephemeral=True,
        )
