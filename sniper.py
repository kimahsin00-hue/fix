"""
저격 수렵 계산기 cog.

calculators.py와 같은 패턴: admin_util(편의기능 패널) 쪽 버튼에서
    from cogs.sniper import SnipeMainView
이렇게 바로 가져다 쓰면 됩니다.

주의: SnipeCalcView는 timeout=None(영구)인데 인스턴스별 self.data 상태를
메모리에만 들고 있습니다. 봇이 재시작되면 사용자가 입력하던 중간 값은 날아갑니다.
원본도 동일한 동작이라 그대로 유지했지만, 나중에 "입력하다가 봇 재시작돼서
다 날아갔다"는 불만이 생기면 이 부분을 DB에 임시 저장하는 방식으로 바꾸는 걸
고려해볼 수 있습니다.
"""
import discord
from discord.ext import commands

from utils import format_kr, schedule_ephemeral_delete, delete_message_after
from market_api import get_market_price
from data.item_data import SNIPE_ITEMS_GROUPS, SNIPE_ITEM_IDS


class SnipeInputModal(discord.ui.Modal):
    def __init__(self, page, parent_view):
        super().__init__(title=f'저격 수렵 계산기 - 입력 {page}')
        self.page = page
        self.parent_view = parent_view
        self.inputs = []
        for item_name in SNIPE_ITEMS_GROUPS[page - 1]:
            val = self.parent_view.data[item_name]
            text_input = discord.ui.TextInput(label=item_name, placeholder='0', required=False, default=str(val) if val > 0 else None)
            self.inputs.append(text_input)
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction):
        for text_input, item_name in zip(self.inputs, SNIPE_ITEMS_GROUPS[self.page - 1]):
            val = text_input.value.strip().replace(",", "")
            self.parent_view.data[item_name] = int(val) if val.isdigit() else 0
        await self.parent_view.update_message(interaction)


class SnipeCalcView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.data = {name: 0 for group in SNIPE_ITEMS_GROUPS for name in group}

    def generate_embed(self):
        embed = discord.Embed(title="저격 수렵 계산기", color=0x2b2d31)
        embed.description = "".join([f" {n} : `{c}`\n" for n, c in self.data.items()])
        return embed

    async def update_message(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.generate_embed(), view=self)

    @discord.ui.button(label="입력1", style=discord.ButtonStyle.secondary)
    async def btn_in1(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SnipeInputModal(1, self))

    @discord.ui.button(label="입력2", style=discord.ButtonStyle.secondary)
    async def btn_in2(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SnipeInputModal(2, self))

    @discord.ui.button(label="입력3", style=discord.ButtonStyle.secondary)
    async def btn_in3(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SnipeInputModal(3, self))

    @discord.ui.button(label="계산하기", style=discord.ButtonStyle.success)
    async def btn_calc(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        total_silver = 0
        details = []
        for n, count in self.data.items():
            if count > 0:
                item_id = SNIPE_ITEM_IDS.get(n, 0)
                price, _, _ = await get_market_price(item_id) if item_id > 0 else (0, 0, 0)
                subtotal = count * price
                total_silver += subtotal
                details.append(f"**{n}** : {price:,} x {count} = **{subtotal:,}**")
        embed = discord.Embed(title="저격 수렵 최종 수익", color=0x2ecc71)
        if details:
            embed.description = "\n".join(details) + f"\n\n**총 수익:** **{total_silver:,}** 은화\n({format_kr(total_silver)})"
        else:
            embed.description = "입력된 수렵 전리품이 없습니다."
        msg = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
        interaction.client.loop.create_task(delete_message_after(msg, 60))


class SnipeMainView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="계산하기", style=discord.ButtonStyle.success)
    async def bc(self, i: discord.Interaction, b: discord.ui.Button):
        v = SnipeCalcView()
        await i.response.send_message(embed=discord.Embed(title="저격 수렵 계산기", description="초기화 됨", color=0x2b2d31), view=v, ephemeral=True)
        schedule_ephemeral_delete(i)


class SniperCog(commands.Cog):
    """calculators cog와 마찬가지로 지금은 상태 없는 껍데기. 뷰는 위에서 바로 import해서 씁니다."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot


async def setup(bot: commands.Bot):
    await bot.add_cog(SniperCog(bot))
