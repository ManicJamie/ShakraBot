import csv
import io
from encodings.utf_8 import StreamWriter

from discord import (
    AllowedMentions,
    ButtonStyle,
    ChannelType,
    File,
    Interaction,
    Member,
    Role,
    TextChannel,
    TextStyle,
    Thread,
)
from discord.app_commands import command, default_permissions, guild_only
from discord.ext.commands import GroupCog
from discord.ui import Button, ChannelSelect, Label, Modal, RoleSelect, TextInput, View, button

from .. import Shakra
from ..models import VoteMessage, Voter
from ..utils import ConfirmationModal, MessageT


async def setup(bot: Shakra):
    await bot.add_cog(VoteUtilsCog(bot))
    bot.add_view(VoteMessageView())
    bot.add_view(VoteMessageClosed())


@guild_only
@default_permissions(manage_channels=True)
class VoteUtilsCog(GroupCog, name="votes"):
    def __init__(self, bot: Shakra):
        self.bot = bot

    @command()
    async def create(self, interaction: Interaction):
        """Create a new vote, with per-user checking."""
        await interaction.response.send_modal(CreateVoteModal(self.bot))

    @command()
    async def read(self, interaction: Interaction, message: MessageT):
        """Get a .csv file with all users who accessed the vote URL.

        Args:
            message (Message): URL to the vote message
        """
        voters = await Voter.filter(vote_message_id=message.id)

        if len(voters) == 0:
            await interaction.response.send_message(
                "No voters found! Check the message ID is correct.", ephemeral=True
            )
            return

        with io.BytesIO() as file_buffer:
            writer = csv.writer(StreamWriter(file_buffer))
            writer.writerows([v.username] for v in voters)

            with io.BytesIO(file_buffer.getvalue()) as byte_buffer:
                file = File(byte_buffer, filename="voters.csv")
        
        await interaction.response.send_message(file=file)
    
    @command()
    async def close(self, interaction: Interaction, message: MessageT):
        """Deactivate a vote.

        Args:
            message (MessageT): URL to the vote message
        """
        await interaction.response.defer(ephemeral=True)
        
        vm = await VoteMessage.get_or_none(message_id=message.id)
        if vm is None:
            await interaction.followup.send("Couldn't find a vote attached to this message; check the URL is correct.", ephemeral=True)
            return
        
        await message.edit(view=VoteMessageClosed())
        await interaction.followup.send("Disabled vote button; use /votes read to get all voters.", ephemeral=True)
    
    @command()
    async def reopen(self, interaction: Interaction, message: MessageT):
        """Reopen a previously closed vote.

        Args:
            message (MessageT): URL to the vote message
        """
        await interaction.response.defer(ephemeral=True)
        
        vm = await VoteMessage.get_or_none(message_id=message.id)
        if vm is None:
            await interaction.followup.send("Couldn't find a vote attached to this message; check the URL is correct.", ephemeral=True)
            return
        
        await message.edit(view=VoteMessageView())
        await interaction.followup.send("Reenabled vote button.", ephemeral=True)
    
    @command()
    async def clean(self, interaction: Interaction, message: MessageT):
        """Irreversibly delete all data for a vote, including all respondents.

        Args:
            message (MessageT): URL to the vote message
        """
        vm = await VoteMessage.get_or_none(message_id=message.id)
        if vm is None:
            await interaction.response.send_message("Couldn't find a vote attached to this message; check the URL is correct.", ephemeral=True)
            return
        
        async def perform_delete(interaction: Interaction):
            await vm.delete()
            await message.edit(view=VoteMessageClosed())
            await interaction.response.send_message("Vote deleted & cleaned.")
        
        await interaction.response.send_modal(ConfirmationModal(perform_delete, title="Clean Votes?", description="This will **irreversibly delete all records of who voted!**"))

class VoteMessageClosed(View):
    def __init__(self):
        super().__init__(timeout=None)
    
    @button(style=ButtonStyle.green, label="Votes closed", disabled=True, custom_id="VoteMessageClosed:vote_button")
    async def on_vote(self, interaction: Interaction, button: Button):
        pass


class VoteMessageView(View):
    def __init__(self):
        super().__init__(timeout=None)
    
    @button(style=ButtonStyle.green, label="Vote", custom_id="VoteMessageView:vote_button")
    async def on_vote(self, interaction: Interaction, button: Button):
        if interaction.message is None: return
        await interaction.response.defer(ephemeral=True)
        
        vm = await VoteMessage.get_or_none(message_id=interaction.message.id)
        if vm is None:
            await interaction.followup.send("This vote appears to have expired; please contact a moderator if you believe this is in error.", ephemeral=True)
            return
        
        assert isinstance(interaction.user, Member) and interaction.guild is not None

        if vm.role_id is not None and (interaction.user.get_role(vm.role_id) is None):
            await interaction.followup.send(f"You do not have the required role for this vote (<@&{vm.role_id}>).\nYou may be eligible to obtain this role by using /sr_roles.", ephemeral=True)
            return
        
        await Voter.get_or_create(vote_message_id=interaction.message.id, username=interaction.user.name)
        await interaction.followup.send(f"Your username has been recorded: [__Vote here__](<{vm.vote_url.replace('username', interaction.user.name)}>)", ephemeral=True)
    

class CreateVoteModal(Modal):
    def __init__(self, bot: Shakra):
        super().__init__(title="Creating new vote", timeout=3600)
        self.bot = bot
        
        self.channel_selector = ChannelSelect(channel_types=[ChannelType.text, ChannelType.news], required=True)
        self.add_item(Label(text="Channel", description="Where the vote message will be posted", component=self.channel_selector))
        
        self.role_selector = RoleSelect(required=False)
        self.add_item(Label(text="Role", description="If included, voters will be required to have this role to be given the URL.", component=self.role_selector))
        
        self.url_input = TextInput(required=True, placeholder="https://example.com", min_length=8)
        self.add_item(Label(text="Form URL", description="If prefilled, \"username\" is replaced with the user's name.", component=self.url_input))
        
        self.content_input = TextInput(style=TextStyle.paragraph, min_length=3, max_length=2000)
        self.add_item(Label(text="Message content", component=self.content_input))
    
    async def on_submit(self, interaction: Interaction):
        assert interaction.guild is not None
        channel_id = self.channel_selector.values[0].id
        channel: TextChannel | Thread | None = interaction.guild.get_channel_or_thread(channel_id)  # ty: ignore[invalid-assignment]  # Type narrowed by selector (yes this is clientside validation, i dont care)
        if channel is None:
            await interaction.response.send_message("Couldn't find the channel; this is a bot issue!", ephemeral=True)
            return
        
        await interaction.response.defer(ephemeral=True)
        content = self.content_input.value
        
        message = await channel.send(content, view=VoteMessageView())
        url = self.url_input.value
        role: Role | None = self.role_selector.values[0] if len(self.role_selector.values) > 0 else None
        
        await VoteMessage.create(message_id=message.id, vote_url=url, role_id=(role.id if role is not None else None))
        
        response = f"Created vote message to [__this form__](<{url}>): {message.jump_url}"
        if role is not None: response += f" (Requires <@&{role.id}>)"
        
        await interaction.followup.send(response, ephemeral=True, allowed_mentions=AllowedMentions.none())
        