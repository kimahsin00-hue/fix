"""
티켓 시스템 cog.

원본에서 발견한 문제들:
- QnaReplyModal(최상위 버전, target_user_id 받는 것), AnonReplyModal, AnonymousReportModal
  세 클래스는 정의만 있고 실제로 어디서도 인스턴스화되지 않는 죽은 코드라 옮기지 않았습니다.
  (QnaAdminView/AnonAdminView 안에 각각 인라인으로 동일 기능이 이미 있어서 그쪽이 실제로 쓰입니다.)
- QnaAdminView.br 콜백에 `return await ...; schedule_ephemeral_delete(i)` 순서로 되어 있어서
  return 다음 줄이 죽은 코드였습니다 — 여기서 순서를 고쳤습니다.
- /설치-장기미접 명령어가 save_panel()을 호출하지 않아서 watchdog이 이 패널을 복구 대상에서
  놓치고 있었습니다 — 여기서 추가했습니다.

get_ticket_category()는 원본의 SetupJoinView._get_ticket_category 정적 메서드를 모듈 함수로
꺼낸 것입니다. party_system cog를 옮길 때 여기서 그대로 import해서 쓰면 됩니다.
"""
import asyncio
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from config import KST, ADMIN_ROLE_ID, NEWBIE_JOIN_ROLE_ID, TICKET_CATEGORY_MAPPING
from db import get_db, save_panel
from utils import schedule_ephemeral_delete, delete_message_after


def _is_admin(user: discord.Member) -> bool:
    return bool(getattr(user.guild_permissions, 'administrator', False)) or bool(user.get_role(ADMIN_ROLE_ID))


async def get_ticket_category(guild: discord.Guild, category_id: int = 0) -> discord.CategoryChannel:
    """지정된 category_id로 카테고리를 찾고, 없거나 0이면 '기타 문의' 카테고리 사용(자동 생성)."""
    if category_id:
        cat = guild.get_channel(category_id)
        if cat and isinstance(cat, discord.CategoryChannel):
            return cat
    cat = discord.utils.get(guild.categories, name="기타 문의")
    if not cat:
        cat = await guild.create_category("기타 문의")
    return cat


class CloseTicketModal(discord.ui.Modal, title="티켓 종료"):
    comment = discord.ui.TextInput(label="종료 사유 / 코멘트", style=discord.TextStyle.paragraph, required=True, placeholder="처리 결과 등을 적어주세요")

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        creator_id = None
        app_id = None
        topic = interaction.channel.topic or ""
        if "app_id:" in topic:
            try:
                parts = dict(p.split(":") for p in topic.split("|"))
                app_id = int(parts.get("app_id", 0))
                creator_id = int(parts.get("user_id", 0))
            except Exception:
                pass
        elif topic.isdigit():
            creator_id = int(topic)
        else:
            try:
                async for msg in interaction.channel.history(limit=10, oldest_first=True):
                    if msg.mentions:
                        creator_id = msg.mentions[0].id
                        break
            except Exception:
                pass

        if app_id:
            try:
                conn = get_db()
                conn.execute("DELETE FROM party_applications WHERE id=?", (app_id,))
                conn.commit()
                update_party_panel = getattr(self.bot, "update_party_panel", None)
                if update_party_panel:
                    await update_party_panel(interaction.guild)
            except Exception:
                pass

        if creator_id:
            user = interaction.guild.get_member(creator_id) or self.bot.get_user(creator_id)
            if user:
                try:
                    embed = discord.Embed(title="티켓이 종료되었습니다", description=self.comment.value, color=0x95a5a6)
                    embed.add_field(name="처리자", value=interaction.user.mention, inline=False)
                    embed.add_field(name="채널", value=interaction.channel.name, inline=False)
                    await user.send(embed=embed)
                except Exception:
                    pass

        await interaction.response.send_message(f"**티켓을 종료합니다. 5초 후 채널이 삭제됩니다.**\n사유: {self.comment.value}")
        await asyncio.sleep(5)
        try:
            await interaction.channel.delete()
        except Exception:
            pass


class CloseTicketView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="티켓 닫기", style=discord.ButtonStyle.danger, custom_id="close_ticket_button_v2")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_admin(interaction.user):
            await interaction.response.send_message("관리자만 사용 가능합니다.", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        await interaction.response.send_modal(CloseTicketModal(self.bot))


class JoinProcessModal(discord.ui.Modal, title='가입 처리결과 전송'):
    msg = discord.ui.TextInput(label='전달 내용', style=discord.TextStyle.paragraph, required=True)

    def __init__(self, t_uid: int, is_app: bool):
        super().__init__()
        self.tid = t_uid
        self.is_app = is_app

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        tm = i.guild.get_member(self.tid)
        if not tm:
            msg = await i.followup.send("유저 없음", ephemeral=True, wait=True)
            i.client.loop.create_task(delete_message_after(msg, 60))
            return
        e = discord.Embed(title="가입 승인됨" if self.is_app else "가입 거절됨", description=self.msg.value, color=0x2ecc71 if self.is_app else 0xe74c3c)
        if self.is_app:
            r = i.guild.get_role(NEWBIE_JOIN_ROLE_ID)
            if r:
                try:
                    await tm.add_roles(r)
                except Exception:
                    msg = await i.followup.send("권한 오류", ephemeral=True, wait=True)
                    i.client.loop.create_task(delete_message_after(msg, 60))
                    return
        try:
            await tm.send(embed=e)
        except Exception:
            pass
        try:
            await i.channel.delete()
        except Exception:
            pass


class JoinAdminView(discord.ui.View):
    def __init__(self, t_uid: int):
        super().__init__(timeout=None)
        self.tid = t_uid

    @discord.ui.button(label="가입 승인", style=discord.ButtonStyle.success)
    async def ba(self, i: discord.Interaction, b: discord.ui.Button):
        if _is_admin(i.user):
            await i.response.send_modal(JoinProcessModal(self.tid, True))
        else:
            await i.response.send_message("관리자 전용", ephemeral=True)
            schedule_ephemeral_delete(i)

    @discord.ui.button(label="가입 거절", style=discord.ButtonStyle.danger)
    async def br(self, i: discord.Interaction, b: discord.ui.Button):
        if _is_admin(i.user):
            await i.response.send_modal(JoinProcessModal(self.tid, False))
        else:
            await i.response.send_message("관리자 전용", ephemeral=True)
            schedule_ephemeral_delete(i)


class SetupJoinView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="가입 상담", style=discord.ButtonStyle.primary, custom_id="join_panel_btn")
    async def bj(self, i: discord.Interaction, b: discord.ui.Button):
        class TicketInputModal(discord.ui.Modal, title='가입 상담 폼'):
            f = discord.ui.TextInput(label='가문명', required=True)
            s = discord.ui.TextInput(label='플레이 성향 (PVP/PVE/초식)', required=True)

            async def on_submit(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                cat = await get_ticket_category(interaction.guild, TICKET_CATEGORY_MAPPING["join"])
                ch = await cat.create_text_channel(name=f"가입상담-{interaction.user.name}")
                e = discord.Embed(title="가입 상담", description="운영진과 대화 후 처리됩니다.", color=0x2b2d31)
                e.add_field(name="정보", value=f"가문명: {self.f.value}\n성향: {self.s.value}")
                await ch.send(content=interaction.user.mention, embed=e, view=JoinAdminView(interaction.user.id))
                msg = await interaction.followup.send(f"티켓 생성됨: {ch.mention}", ephemeral=True, wait=True)
                interaction.client.loop.create_task(delete_message_after(msg, 60))
        await i.response.send_modal(TicketInputModal())


class QnaAdminView(discord.ui.View):
    def __init__(self, t_uid: int):
        super().__init__(timeout=None)
        self.tid = t_uid

    @discord.ui.button(label="답변 전송", style=discord.ButtonStyle.success, custom_id="qna_reply_btn")
    async def br(self, i: discord.Interaction, b: discord.ui.Button):
        if not _is_admin(i.user):
            await i.response.send_message("관리자 전용", ephemeral=True)
            schedule_ephemeral_delete(i)
            return

        tid = self.tid

        class QnaReplyModal(discord.ui.Modal, title='답변 전송'):
            rm = discord.ui.TextInput(label='답변 내용', style=discord.TextStyle.paragraph, required=True)

            async def on_submit(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                schedule_ephemeral_delete(interaction)
                tm = interaction.guild.get_member(tid)
                if tm:
                    try:
                        await tm.send(embed=discord.Embed(title="답변", description=self.rm.value, color=0x3498db))
                    except Exception:
                        pass
                try:
                    await interaction.channel.delete()
                except Exception:
                    pass
        await i.response.send_modal(QnaReplyModal())


class QnaTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="문의/건의", style=discord.ButtonStyle.primary, custom_id="qna_ticket_btn")
    async def bq(self, i: discord.Interaction, b: discord.ui.Button):
        class TicketInputModal(discord.ui.Modal, title='문의 폼'):
            d = discord.ui.TextInput(label='내용', style=discord.TextStyle.paragraph, required=True)

            async def on_submit(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                cat = await get_ticket_category(interaction.guild, TICKET_CATEGORY_MAPPING["qna"])
                ch = await cat.create_text_channel(name=f"문의-{interaction.user.name}")
                await ch.send(content=interaction.user.mention, embed=discord.Embed(description=self.d.value), view=QnaAdminView(interaction.user.id))
                msg = await interaction.followup.send(f"티켓 생성됨: {ch.mention}", ephemeral=True, wait=True)
                interaction.client.loop.create_task(delete_message_after(msg, 60))
        await i.response.send_modal(TicketInputModal())


class ReportCloseModal(discord.ui.Modal, title='불편제보 처리 결과 전송'):
    msg = discord.ui.TextInput(label='처리 결과 / 코멘트', style=discord.TextStyle.paragraph, required=True, placeholder='제보자에게 전달할 내용을 입력하세요')

    def __init__(self, requester_id: int):
        super().__init__()
        self.requester_id = requester_id

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        member = i.guild.get_member(self.requester_id)
        embed = discord.Embed(title="📋 불편사항 제보 처리 결과", description=self.msg.value, color=0xe67e22)
        embed.set_footer(text=f"처리: {i.user.display_name}")
        if member:
            try:
                await member.send(embed=embed)
            except Exception:
                pass
        try:
            await i.channel.delete()
        except Exception:
            pass


class ReportAdminView(discord.ui.View):
    def __init__(self, requester_id: int):
        super().__init__(timeout=None)
        self.requester_id = requester_id

    @discord.ui.button(label="처리 완료 및 닫기", style=discord.ButtonStyle.success, custom_id="report_close_btn")
    async def close_with_comment(self, i: discord.Interaction, b: discord.ui.Button):
        if not _is_admin(i.user):
            await i.response.send_message("관리자만 사용 가능합니다.", ephemeral=True)
            return
        await i.response.send_modal(ReportCloseModal(self.requester_id))

    @discord.ui.button(label="닫기", style=discord.ButtonStyle.danger, custom_id="report_force_close_btn")
    async def force_close(self, i: discord.Interaction, b: discord.ui.Button):
        if not _is_admin(i.user):
            await i.response.send_message("관리자만 사용 가능합니다.", ephemeral=True)
            return
        await i.response.send_message("5초 후 채널이 삭제됩니다.")
        await asyncio.sleep(5)
        await i.channel.delete()


class ReportTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="불편사항 제보", style=discord.ButtonStyle.danger, custom_id="comp_ticket_btn")
    async def bc(self, i: discord.Interaction, b: discord.ui.Button):
        class TicketInputModal(discord.ui.Modal, title='제보 폼'):
            d = discord.ui.TextInput(label='내용', style=discord.TextStyle.paragraph, required=True)

            async def on_submit(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                cat = await get_ticket_category(interaction.guild, TICKET_CATEGORY_MAPPING["comp"])
                ch = await cat.create_text_channel(name=f"불편제보-{interaction.user.name}")
                await ch.send(content=interaction.user.mention, embed=discord.Embed(description=self.d.value), view=ReportAdminView(interaction.user.id))
                msg = await interaction.followup.send(f"티켓 생성됨: {ch.mention}", ephemeral=True, wait=True)
                interaction.client.loop.create_task(delete_message_after(msg, 60))
        await i.response.send_modal(TicketInputModal())


class AnonCloseModal(discord.ui.Modal, title='익명제보 처리 결과 전송'):
    msg = discord.ui.TextInput(label='처리 결과 / 코멘트', style=discord.TextStyle.paragraph, required=True, placeholder='제보자에게 전달할 내용을 입력하세요 (발신자 정보 미표시)')

    def __init__(self, requester_id: int):
        super().__init__()
        self.requester_id = requester_id

    async def on_submit(self, i: discord.Interaction):
        await i.response.defer(ephemeral=True)
        member = i.guild.get_member(self.requester_id)
        embed = discord.Embed(title="📋 익명 제보 처리 결과", description=self.msg.value, color=0x9b59b6)
        embed.set_footer(text="익명으로 처리된 결과입니다")
        if member:
            try:
                await member.send(embed=embed)
            except Exception:
                pass
        try:
            await i.channel.delete()
        except Exception:
            pass


class AnonAdminView(discord.ui.View):
    def __init__(self, t_uid: int):
        super().__init__(timeout=None)
        self.tid = t_uid

    @discord.ui.button(label="처리 완료 및 닫기", style=discord.ButtonStyle.success, custom_id="anon_close_btn")
    async def close_with_comment(self, i: discord.Interaction, b: discord.ui.Button):
        if not _is_admin(i.user):
            await i.response.send_message("관리자만 사용 가능합니다.", ephemeral=True)
            return
        await i.response.send_modal(AnonCloseModal(self.tid))

    @discord.ui.button(label="닫기", style=discord.ButtonStyle.danger, custom_id="anon_force_close_btn")
    async def force_close(self, i: discord.Interaction, b: discord.ui.Button):
        if not _is_admin(i.user):
            await i.response.send_message("관리자만 사용 가능합니다.", ephemeral=True)
            return
        await i.response.send_message("5초 후 채널이 삭제됩니다.")
        await asyncio.sleep(5)
        await i.channel.delete()


class AnonTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="익명 제보", style=discord.ButtonStyle.primary, custom_id="anon_ticket_btn")
    async def ba(self, i: discord.Interaction, b: discord.ui.Button):
        class TicketInputModal(discord.ui.Modal, title='익명 제보 폼'):
            d = discord.ui.TextInput(label='내용', style=discord.TextStyle.paragraph, required=True)

            async def on_submit(self, interaction: discord.Interaction):
                await interaction.response.defer(ephemeral=True)
                cat = await get_ticket_category(interaction.guild, TICKET_CATEGORY_MAPPING["anon"])
                ch = await cat.create_text_channel(name=f"익명제보-{datetime.now(KST).strftime('%m%d-%H%M')}")
                await ch.send(embed=discord.Embed(description=self.d.value), view=AnonAdminView(interaction.user.id))
                msg = await interaction.followup.send("익명으로 전송되었습니다.", ephemeral=True, wait=True)
                interaction.client.loop.create_task(delete_message_after(msg, 60))
        await i.response.send_modal(TicketInputModal())


class AbsenceModal(discord.ui.Modal, title='장기미접 사유 신고'):
    period = discord.ui.TextInput(label='미접 예정 기간', placeholder='예: 2026-07-10 ~ 2026-07-20', required=True, max_length=50)
    reason = discord.ui.TextInput(label='미접 사유', style=discord.TextStyle.paragraph, placeholder='연장 최대일수 30일까지 가능합니다.', required=True, max_length=1000)

    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        cat = await get_ticket_category(interaction.guild, TICKET_CATEGORY_MAPPING.get("absence", 0))
        ch_name = f"미접-{interaction.user.name}-{datetime.now(KST).strftime('%m%d%H%M')}"
        ch = await cat.create_text_channel(name=ch_name, topic=str(interaction.user.id))
        embed = discord.Embed(title="📋 장기미접 사유 신고", color=0xe67e22)
        embed.add_field(name="신청자", value=interaction.user.mention, inline=False)
        embed.add_field(name="미접 예정 기간", value=self.period.value, inline=False)
        embed.add_field(name="미접 사유", value=self.reason.value, inline=False)
        embed.set_footer(text=f"신고 시각: {datetime.now(KST).strftime('%Y-%m-%d %H:%M')}")
        await ch.send(content=interaction.user.mention, embed=embed, view=CloseTicketView(self.bot))
        msg = await interaction.followup.send(f"✅ 미접 사유가 접수되었습니다: {ch.mention}", ephemeral=True, wait=True)
        interaction.client.loop.create_task(delete_message_after(msg, 60))


class AbsenceTicketView(discord.ui.View):
    def __init__(self, bot: commands.Bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="📋 장기미접 사유 신고", style=discord.ButtonStyle.primary, custom_id="ticket_absence")
    async def btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AbsenceModal(self.bot))


class TicketsCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="설치-가입상담", description="[관리자] 가입 상담 티켓 패널 설치")
    @app_commands.default_permissions(administrator=True)
    async def cmd_install_join(self, interaction: discord.Interaction):
        embed = discord.Embed(title="📋 가입 상담", description="가입을 원하시면 아래 버튼을 눌러 상담 티켓을 생성해주세요.", color=0x3498db)
        msg = await interaction.channel.send(embed=embed, view=SetupJoinView())
        save_panel("join", msg)
        await interaction.response.send_message("✅ 가입 상담 패널 설치 완료", ephemeral=True)

    @app_commands.command(name="설치-문의건의", description="[관리자] 문의/건의 티켓 패널 설치")
    @app_commands.default_permissions(administrator=True)
    async def cmd_install_qna(self, interaction: discord.Interaction):
        embed = discord.Embed(title="💬 문의/건의", description="문의나 건의사항이 있으시면 아래 버튼을 눌러 티켓을 생성해주세요.", color=0x2ecc71)
        msg = await interaction.channel.send(embed=embed, view=QnaTicketView())
        save_panel("qna", msg)
        await interaction.response.send_message("✅ 문의/건의 패널 설치 완료", ephemeral=True)

    @app_commands.command(name="설치-불편제보", description="[관리자] 불편사항 제보 티켓 패널 설치")
    @app_commands.default_permissions(administrator=True)
    async def cmd_install_report(self, interaction: discord.Interaction):
        embed = discord.Embed(title="🚨 불편사항 제보", description="불편사항이 있으시면 아래 버튼을 눌러 제보해주세요.", color=0xe74c3c)
        msg = await interaction.channel.send(embed=embed, view=ReportTicketView())
        save_panel("report", msg)
        await interaction.response.send_message("✅ 불편제보 패널 설치 완료", ephemeral=True)

    @app_commands.command(name="설치-익명제보", description="[관리자] 익명 제보 티켓 패널 설치")
    @app_commands.default_permissions(administrator=True)
    async def cmd_install_anon(self, interaction: discord.Interaction):
        embed = discord.Embed(title="🕵️ 익명 제보", description="익명으로 제보하시려면 아래 버튼을 눌러주세요.", color=0x95a5a6)
        msg = await interaction.channel.send(embed=embed, view=AnonTicketView())
        save_panel("anon", msg)
        await interaction.response.send_message("✅ 익명제보 패널 설치 완료", ephemeral=True)

    @app_commands.command(name="설치-장기미접", description="[관리자] 장기미접 사유 신고 패널 설치")
    @app_commands.default_permissions(administrator=True)
    async def cmd_install_absence(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="📋 장기미접 사유 신고",
            description="장기간 게임에 접속하지 못하는 경우 아래 버튼으로 사유를 남겨주세요.\n\n미접 기간과 사유를 입력하면 관리자에게 전달됩니다.",
            color=0xe67e22,
        )
        msg = await interaction.channel.send(embed=embed, view=AbsenceTicketView(self.bot))
        save_panel("absence", msg)
        await interaction.response.send_message("✅ 장기미접 패널 설치 완료", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(TicketsCog(bot))
