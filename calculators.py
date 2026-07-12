"""
계산기 모음 cog.

원본 cian24.py에서는 이 View/Modal들이 '설치-편의기능' 패널(UtilContainer)의 버튼에서
직접 생성자를 호출하는 방식으로 쓰였습니다. 그 구조를 그대로 유지하기 위해 여기 클래스들은
Cog 안에 가두지 않고 모듈 최상위에 그대로 둡니다 — 나중에 admin_util cog에서

    from cogs.calculators import CaphrasSelectView, ApDpModal, DevourSelectView, \
        SovWeaponSelectView, TaxSelectView, AvgPriceModal

이렇게 그대로 import해서 버튼 콜백에 연결하면 됩니다.

CalculatorsCog 자체는 지금은 딱히 슬래시 커맨드나 리스너가 필요 없어서 거의 빈 껍데기지만,
extension으로 로드 가능한 형태를 갖춰두면 나중에 계산기 전용 슬래시 커맨드
(예: /카프라스계산기)를 추가하고 싶을 때 여기에 바로 붙일 수 있습니다.
"""
import asyncio

import discord
from discord.ext import commands
from thefuzz import process

from utils import format_kr, schedule_ephemeral_delete, delete_message_after
from market_api import ITEM_LIST, fetch_market_sublist, get_market_price, fetch_sov_prices
from data.game_data import CAPHRAS_DB, AP_BRACKETS, DP_BRACKETS, DEVOUR_GAIN_TABLES, DEVOUR_EMOJIS, SOV_RECIPES


# ==========================================
# [순수 계산 로직 - discord 의존성 없음, 테스트하기 쉬움]
# ==========================================
def _devour_gain(stack, devour_type):
    table = DEVOUR_GAIN_TABLES.get(devour_type, DEVOUR_GAIN_TABLES["어둠"])
    for lo, hi, g in table:
        if lo <= stack <= hi:
            return g
    return 1


def calculate_devour_type(start: int, target: int, devour_type: str):
    cur, count = start, 0
    while cur < target:
        cur += _devour_gain(cur, devour_type)
        count += 1
        if cur >= 300:
            cur = 300
            break
    return count, cur


def get_bracket_info(value, brackets, is_dp=False):
    current_bonus, next_req, next_bonus = 0, None, None
    for i, (req, bonus) in enumerate(brackets):
        if value >= req:
            current_bonus = bonus
            if i + 1 < len(brackets):
                next_req, next_bonus = brackets[i + 1][0], brackets[i + 1][1]
            else:
                next_req, next_bonus = None, None
        else:
            if current_bonus == 0 and i == 0:
                next_req, next_bonus = brackets[0][0], brackets[0][1]
            break
    unit = "%" if is_dp else ""
    t_name = "피해감소" if is_dp else "공격력"
    if current_bonus == 0 and next_req:
        return f"현재 보너스 없음\n▶ 다음 구간(**{next_req}**)까지: **{next_req - value}** 필요 (보너스 {next_bonus}{unit})"
    elif next_req:
        return f"현재 보너스 {t_name}: **+{current_bonus}{unit}**\n▶ 다음 구간(**{next_req}**)까지: **{next_req - value}** 필요 (보너스 +{next_bonus}{unit})"
    else:
        return f"현재 보너스 {t_name}: **+{current_bonus}{unit}**\n▶ (최고 보너스 구간 도달)"


# ==========================================
# [아이템 평균가 조회]
# ==========================================
class AvgPriceSelectView(discord.ui.View):
    def __init__(self, options, raw_input):
        super().__init__(timeout=None)
        self.select = discord.ui.Select(placeholder="아이템을 선택해주세요.", options=options)
        self.select.callback = self.select_callback
        self.add_item(self.select)

    async def select_callback(self, interaction: discord.Interaction):
        val = self.select.values[0]
        item_id, sid = map(int, val.split('_'))
        b_name = next(opt.label for opt in self.select.options if opt.value == val)
        await interaction.response.defer(ephemeral=True)
        schedule_ephemeral_delete(interaction)
        price, stock, _ = await get_market_price(item_id, sid)
        embed = discord.Embed(title="아이템 평균가 조회", color=0x3498db)
        embed.description = (
            f"**선택한 아이템:** `{b_name}`\n\n**가격:** **{price:,}** 은화 ({format_kr(price)})\n**매물:** {stock:,}개"
            if price > 0 else f"**선택한 아이템:** `{b_name}`\n\n매물 없거나 시세 조회 불가."
        )
        await interaction.edit_original_response(embed=embed, view=self)


class AvgPriceModal(discord.ui.Modal, title='아이템 평균가 조회'):
    item_input = discord.ui.TextInput(label='아이템 이름 (비슷하게 쳐도 됩니다)', required=True, max_length=30)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        raw = self.item_input.value.strip()
        if not ITEM_LIST:
            msg = await interaction.followup.send("데이터베이스 로드 중입니다. 잠시 후 다시 시도해주세요.", ephemeral=True, wait=True)
            interaction.client.loop.create_task(delete_message_after(msg, 60))
            return
        matches = [(n, i) for n, i in ITEM_LIST.items() if raw.replace(" ", "") in n.replace(" ", "")]
        if not matches:
            bests = process.extractBests(raw, ITEM_LIST.keys(), limit=5)
            matches = [(b, ITEM_LIST[b]) for b, s in bests if s >= 50]
        if not matches:
            msg = await interaction.followup.send(f"'{raw}'을(를) 찾을 수 없습니다.", ephemeral=True, wait=True)
            interaction.client.loop.create_task(delete_message_after(msg, 60))
            return
        matches = sorted(matches, key=lambda m: len(m[0]))[:15]
        results = await asyncio.gather(*[fetch_market_sublist(iid) for _, iid in matches], return_exceptions=True)
        options = []
        for (b_name, b_id), entries in zip(matches, results):
            if isinstance(entries, Exception) or not entries:
                continue
            for e in sorted(entries, key=lambda x: x.get("min_enhance", 0)):
                sid = e.get("min_enhance", 0)
                prefix = (
                    {"16": "장 ", "17": "광 ", "18": "고 ", "19": "유 ", "20": "동 "}.get(str(sid), f"+{sid} ")
                    if 16 <= sid <= 20 else f"+{sid} " if sid > 0 else ""
                )
                options.append(discord.SelectOption(label=f"{prefix}{b_name}".strip()[:100], value=f"{b_id}_{sid}"))
        if not options:
            msg = await interaction.followup.send("매물 데이터를 찾을 수 없습니다.", ephemeral=True, wait=True)
            interaction.client.loop.create_task(delete_message_after(msg, 60))
            return
        msg = await interaction.followup.send(
            embed=discord.Embed(title="아이템 평균가 조회", description="조회할 아이템을 선택해주세요.", color=0x2b2d31),
            view=AvgPriceSelectView(options[:25], raw), ephemeral=True, wait=True,
        )
        interaction.client.loop.create_task(delete_message_after(msg, 60))


# ==========================================
# [캐프라스 계산기]
# ==========================================
class CaphrasStepModal(discord.ui.Modal, title='단계 입력'):
    start_lvl = discord.ui.TextInput(label='현재 단계', placeholder='현재 단계를 입력하세요..', required=True, max_length=2)
    target_lvl = discord.ui.TextInput(label='목표 단계', placeholder='목표 단계를 입력하세요..', required=True, max_length=2)

    def __init__(self, display_name: str, eq: str, gr: str):
        super().__init__()
        self.display_name = display_name
        self.eq = eq
        self.gr = gr

    async def on_submit(self, interaction: discord.Interaction):
        try:
            start, target = int(self.start_lvl.value.strip()), int(self.target_lvl.value.strip())
        except ValueError:
            await interaction.response.send_message("숫자만 입력해 주세요!", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        db = CAPHRAS_DB.get(self.eq)
        if not db or start not in db or target not in db or start >= target:
            await interaction.response.send_message("올바른 단계 범위를 입력해 주세요.", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        req_stones = db[target] - db[start]
        c_price, _, _ = await get_market_price(721003, 0)
        total_silver = req_stones * (c_price if c_price > 0 else 3000000)
        embed = discord.Embed(
            color=0x2ecc71, title="카프라스 계산기",
            description=f"**{self.display_name}** {start}단계에서 {target}단계:\n\n필요한 카프라스: **{req_stones:,}개**\n필요 금액: **{total_silver:,}** ({format_kr(total_silver)})",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        schedule_ephemeral_delete(interaction)


class CaphrasSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        opts = [discord.SelectOption(label=d, value=str(i)) for i, (d, _, _) in enumerate([("주무기", "주무기", ""), ("동 방어구", "동 방어구", "")])]
        self.s = discord.ui.Select(placeholder="장비를 선택해주세요.", options=opts)
        self.s.callback = self.cb
        self.add_item(self.s)

    async def cb(self, interaction: discord.Interaction):
        d, eq, gr = [("주무기", "주무기", ""), ("동 방어구", "동 방어구", "")][int(self.s.values[0])]
        await interaction.response.send_modal(CaphrasStepModal(d, eq, gr))


# ==========================================
# [공/방 보너스 구간 계산기]
# ==========================================
class ApDpModal(discord.ui.Modal, title='공/방 보너스 구간 계산기'):
    ap_input = discord.ui.TextInput(label='현재 공격력 (생략가능)', required=False, max_length=3)
    dp_input = discord.ui.TextInput(label='현재 방어력 (생략가능)', required=False, max_length=3)

    async def on_submit(self, interaction: discord.Interaction):
        a, d = self.ap_input.value.strip(), self.dp_input.value.strip()
        if not a and not d:
            await interaction.response.send_message("최소 하나는 입력해 주세요!", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        embed = discord.Embed(title="공/방 보너스 계산 결과", color=0xe74c3c)
        if a and a.isdigit():
            embed.add_field(name=f"공격력 ({int(a)})", value=get_bracket_info(int(a), AP_BRACKETS, False), inline=False)
        if d and d.isdigit():
            embed.add_field(name=f"방어력 ({int(d)})", value=get_bracket_info(int(d), DP_BRACKETS, True), inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        schedule_ephemeral_delete(interaction)


# ==========================================
# [포식 계산기 - 거래소 / 이벤트(희미한) / 효율]
# ==========================================
class DevourTradeModal(discord.ui.Modal):
    def __init__(self, devour_type: str):
        super().__init__(title=f'{devour_type} 포식')
        self.devour_type = devour_type

    s_st = discord.ui.TextInput(label='현재스택 (순수스택)', required=True, max_length=3)
    t_st = discord.ui.TextInput(label='희망스택 (101~300)', required=True, max_length=3)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            start, target = int(self.s_st.value), int(self.t_st.value)
        except ValueError:
            await interaction.response.send_message("숫자만 입력해 주세요!", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        if not (100 <= start <= 299) or not (101 <= target <= 300) or start >= target:
            await interaction.response.send_message("올바른 스택 범위를 입력하세요.", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        await interaction.response.defer(ephemeral=True)
        count, f_stack = calculate_devour_type(start, target, self.devour_type)
        iid = {"어둠": 65319, "은은한": 767102, "정제된": 768000}.get(self.devour_type, 0)
        price, _, _ = await get_market_price(iid) if iid else (0, 0, 0)
        embed = discord.Embed(color=0x3498db, title=f"{self.devour_type} 포식 (거래소)")
        embed.add_field(name=f"{start}~{target}까지", value=f"필요한 포식: {count}개", inline=False)
        embed.add_field(name="적용후", value=f"{f_stack}스택", inline=True)
        embed.add_field(name="필요 금액", value=f"{count*price:,} ({format_kr(count*price)})" if price > 0 else "시세 조회 실패", inline=True)
        msg = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
        interaction.client.loop.create_task(delete_message_after(msg, 60))


class DevourFaintModal(discord.ui.Modal):
    start_stack = discord.ui.TextInput(label='현재스택 (모험일지, 발크스의 외침 미포함!! 순수 스택 입력)', placeholder='100', required=True, max_length=3)
    count_input = discord.ui.TextInput(label='보유개수', placeholder='예: 5', required=True, max_length=5)

    def __init__(self):
        super().__init__(title='희미한 포식 (이벤트)')

    async def on_submit(self, interaction: discord.Interaction):
        try:
            start, count = int(self.start_stack.value), int(self.count_input.value)
        except ValueError:
            await interaction.response.send_message("숫자만 입력해 주세요!", ephemeral=True)
            return
        if not (100 <= start <= 299):
            await interaction.response.send_message("현재스택은 100~299 사이로 입력해 주세요.", ephemeral=True)
            return
        if count <= 0:
            await interaction.response.send_message("보유개수는 1개 이상 입력해 주세요.", ephemeral=True)
            return
        final_stack = min(start + count, 300)
        embed = discord.Embed(color=0x9b59b6, title=f"{DEVOUR_EMOJIS['이벤트']} 희미한 포식 (이벤트)")
        embed.add_field(name="현재스택", value=f"{start}스택", inline=True)
        embed.add_field(name="보유 포식", value=f"{count}개", inline=True)
        embed.add_field(name="적용후", value=f"{final_stack}스택", inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)


class DevourEfficiencyModal(discord.ui.Modal, title='어둠 포식 효율 계산'):
    s_st = discord.ui.TextInput(label='현재스택 (순수스택)', required=True, max_length=3)
    t_st = discord.ui.TextInput(label='희망스택 (101~300)', required=True, max_length=3)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            start, target = int(self.s_st.value), int(self.t_st.value)
        except ValueError:
            await interaction.response.send_message("숫자만 입력해 주세요!", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        if not (100 <= start <= 299) or not (101 <= target <= 300) or start >= target:
            await interaction.response.send_message("올바른 범위 입력.", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        await interaction.response.defer(ephemeral=True)
        pd, _, _ = await get_market_price(65319)
        ps, _, _ = await get_market_price(767102)
        pr, _, _ = await get_market_price(768000)
        prices = {"어둠": pd, "은은한": ps, "정제된": pr}
        cur, counts, segments = start, {"어둠": 0, "은은한": 0, "정제된": 0}, []
        seg_start, seg_type = cur, None
        while cur < target:
            cands = {t: (prices.get(t, 0) / _devour_gain(cur, t) if prices.get(t, 0) > 0 else float('inf')) for t in ["어둠", "은은한", "정제된"]}
            best = min(cands, key=lambda k: cands[k])
            if cands[best] == float('inf'):
                best = "어둠"
            if best != seg_type:
                if seg_type:
                    segments.append((seg_start, cur, seg_type))
                seg_type, seg_start = best, cur
            cur += _devour_gain(cur, best)
            counts[best] += 1
            if cur >= 300:
                cur = 300
                break
        segments.append((seg_start, min(cur, target), seg_type))
        embed = discord.Embed(color=0x2b2d31, title="어둠 포식 효율 계산", description=f"시작 스택: {start}\n희망 스택: {target}\n최종 스택: {min(cur, 300)}")
        embed.add_field(name="구간별 효율적인 포식", value="\n".join([f"{s} → {e} : {t} 포식" for s, e, t in segments if s != e]) or "계산 불가", inline=False)
        grand = sum(counts[t] * prices[t] for t in counts)
        for t in counts:
            if counts[t] > 0:
                embed.add_field(name=f"{t} 포식", value=f"{counts[t]}개\n{counts[t]*prices[t]:,}은화", inline=False)
        embed.add_field(name="최종 결과", value=f"총 비용: {grand:,} ({format_kr(grand)})", inline=False)
        msg = await interaction.followup.send(embed=embed, ephemeral=True, wait=True)
        interaction.client.loop.create_task(delete_message_after(msg, 60))


class DevourSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="어둠 포식 (거래소)", style=discord.ButtonStyle.success)
    async def b_d(self, i: discord.Interaction, b: discord.ui.Button):
        await i.response.send_modal(DevourTradeModal("어둠"))

    @discord.ui.button(label="은은한 포식 (거래소)", style=discord.ButtonStyle.success)
    async def b_s(self, i: discord.Interaction, b: discord.ui.Button):
        await i.response.send_modal(DevourTradeModal("은은한"))

    @discord.ui.button(label="정제된 포식 (거래소)", style=discord.ButtonStyle.success)
    async def b_r(self, i: discord.Interaction, b: discord.ui.Button):
        await i.response.send_modal(DevourTradeModal("정제된"))

    @discord.ui.button(label="효율계산", style=discord.ButtonStyle.primary)
    async def b_eff(self, i: discord.Interaction, b: discord.ui.Button):
        await i.response.send_modal(DevourEfficiencyModal())

    @discord.ui.button(label="희미한 포식 (이벤트)", style=discord.ButtonStyle.secondary)
    async def b_faint(self, i: discord.Interaction, b: discord.ui.Button):
        await i.response.send_modal(DevourFaintModal())


# ==========================================
# [군왕 무기 계산기]
# ==========================================
class SovResultView(discord.ui.View):
    def __init__(self, w_type: str, prices: dict):
        super().__init__(timeout=None)
        self.wt = w_type
        self.p = prices

    def build_embed(self) -> discord.Embed:
        e = discord.Embed(title=f"군왕 무기 계산({self.wt})", color=0x2b2d31)
        e.description = "\n".join([f"**{rn}**\n> {format_kr(sum(self.p.get(n,(0,))[0]*q for n,q in ings))}\n" for rn, ings in SOV_RECIPES[self.wt]])
        return e

    @discord.ui.button(label="평균가 확인", style=discord.ButtonStyle.primary)
    async def btn_avg(self, interaction: discord.Interaction, button: discord.ui.Button):
        order = []
        for _, ings in SOV_RECIPES[self.wt]:
            for n, _ in ings:
                if n not in order:
                    order.append(n)
        fo = [n for n in order if "무기" in n]
        if any("보석" in n for n in order):
            fo.extend(["마력의 파편", "카프라스의 돌"])
        fo.extend([n for n in order if "보석" in n])

        GEM_NAMES = {"황혼의 보석", "태초의 보석"}
        mana_p = self.p.get("마력의 파편", (0,))[0]
        cap_p = self.p.get("카프라스의 돌", (0,))[0]

        lines = []
        for n in fo:
            price = self.p.get(n, (0,))[0]
            if n in GEM_NAMES:
                lines.append(
                    f"**{n}**\n"
                    f"> {price:,} ({format_kr(price)})\n"
                    f"> *(마력의 파편×100 {mana_p*100:,} + 카프라스의 돌×20,000 {cap_p*20000:,} 역산)*\n"
                )
            else:
                lines.append(f"**{n}**\n> {price:,} ({format_kr(price)})\n")

        e = discord.Embed(title="군왕 무기 계산기", color=0x2b2d31)
        e.description = "\n".join(lines)
        await interaction.response.send_message(embed=e, ephemeral=True)
        schedule_ephemeral_delete(interaction)


class SovWeaponSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _calc(self, interaction: discord.Interaction, w_type: str):
        await interaction.response.defer(ephemeral=True)
        view = SovResultView(w_type, await fetch_sov_prices(w_type))
        msg = await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True, wait=True)
        interaction.client.loop.create_task(delete_message_after(msg, 60))

    @discord.ui.button(label="주무기", style=discord.ButtonStyle.secondary)
    async def b_m(self, i: discord.Interaction, b: discord.ui.Button):
        await self._calc(i, "주무기")

    @discord.ui.button(label="각성무기", style=discord.ButtonStyle.secondary)
    async def b_a(self, i: discord.Interaction, b: discord.ui.Button):
        await self._calc(i, "각성무기")

    @discord.ui.button(label="보조무기", style=discord.ButtonStyle.secondary)
    async def b_s(self, i: discord.Interaction, b: discord.ui.Button):
        await self._calc(i, "보조무기")


# ==========================================
# [거래소 실수령액 계산기]
# ==========================================
class TaxModal(discord.ui.Modal, title='거래소 실수령액 계산기'):
    price_input = discord.ui.TextInput(label='판매 가격', required=True)
    qty_input = discord.ui.TextInput(label='개수', required=True)

    def __init__(self, bonus_rate):
        super().__init__()
        self.bonus_rate = bonus_rate

    async def on_submit(self, interaction: discord.Interaction):
        try:
            p, q = int(self.price_input.value.replace(",", "")), int(self.qty_input.value.replace(",", ""))
        except ValueError:
            await interaction.response.send_message("숫자만 입력!", ephemeral=True)
            schedule_ephemeral_delete(interaction)
            return
        tot = p * q
        res = int(tot * 0.65 * (1 + self.bonus_rate))
        embed = discord.Embed(
            color=0x3498db, title="거래소 실수령액 계산기",
            description=f"**판매 가격:** {p:,}\n**개수:** {q:,}개\n**총 판매가격:** {tot:,}\n\n**실제 수령액:** **{res:,}** ({format_kr(res)})",
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)
        schedule_ephemeral_delete(interaction)


class TaxSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.v = discord.ui.Select(placeholder="밸류 패키지", options=[discord.SelectOption(label="O", value="O"), discord.SelectOption(label="X", value="X")])
        self.f = discord.ui.Select(placeholder="가문 명성", options=[
            discord.SelectOption(label="없음", value="0"), discord.SelectOption(label="1단계", value="1"),
            discord.SelectOption(label="2단계", value="2"), discord.SelectOption(label="3단계", value="3"),
        ])
        self.r = discord.ui.Select(placeholder="거상의 반지", options=[discord.SelectOption(label="O", value="O"), discord.SelectOption(label="X", value="X")])

        async def dc(i):
            await i.response.defer()
        self.v.callback, self.f.callback, self.r.callback = dc, dc, dc
        self.add_item(self.v)
        self.add_item(self.f)
        self.add_item(self.r)

    @discord.ui.button(label="계산하기", style=discord.ButtonStyle.primary)
    async def btn_calc(self, interaction: discord.Interaction, button: discord.ui.Button):
        v, f, r = (self.v.values[0] if self.v.values else "X"), (self.f.values[0] if self.f.values else "0"), (self.r.values[0] if self.r.values else "X")
        b = sum([0.3 if v == "O" else 0, {"1": 0.005, "2": 0.01, "3": 0.015}.get(f, 0), 0.05 if r == "O" else 0])
        await interaction.response.send_modal(TaxModal(bonus_rate=b))


# ==========================================
# [Cog 등록]
# ==========================================
class CalculatorsCog(commands.Cog):
    """지금은 상태를 갖고 있지 않은 껍데기 Cog. 나중에 계산기 전용 슬래시 커맨드가
    필요해지면 여기에 추가하면 됩니다. 뷰/모달은 위에서 그대로 import해서 씁니다."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot


async def setup(bot: commands.Bot):
    await bot.add_cog(CalculatorsCog(bot))
