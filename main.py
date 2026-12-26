from datetime import datetime, timedelta
import time
import re
from decimal import Decimal, ROUND_HALF_UP

from astrbot.api import logger
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.event.filter import EventMessageType
from astrbot.api.star import Context, Star, register
from astrbot.api.message_components import At

from .core.db import YucunDB

def _collect_command_names():
    """从本文件源码里提取本插件的全部指令名（用来判断"这句话是不是功能指令"）"""
    names = set()
    try:
        with open(__file__, encoding="utf-8") as f:
            src = f.read()
        for m in re.finditer(r'cmd\s*(?:==|in)\s*(?:\((.*?)\)|"([^"]+)")', src, re.S):
            if m.group(1):
                names.update(re.findall(r'"([^"]+)"', m.group(1)))
            elif m.group(2):
                names.add(m.group(2))
    except Exception as e:
        logger.warning(f"指令名提取失败（门槛判断会放宽）：{e}")
    return names


COMMAND_NAMES = _collect_command_names()


FALLBACK_ADMIN = ""

MAX_AMOUNT = 10_000_000   # 单笔金额上限（一千万），防止 inf / 天文数字污染数据


def _amt(x, limit=MAX_AMOUNT, nd=2):
    """安全金额解析：非法、非有限（inf/nan）、超上限 一律返回 0.0，
    交由调用处既有的 `<= 0` 校验去拒绝，避免余额被写成 inf。"""
    try:
        import math
        v = float(str(x).strip())
        if not math.isfinite(v) or abs(v) > limit:
            return 0.0
        return round(v, nd)
    except Exception:
        return 0.0

@register("astrbot_plugin_yucun", "预存", "预存管理系统", "v2.9.10")
class YucunPlugin(Star):
    def __init__(self, context, config=None):
        super().__init__(context)
        self.config = config or {}
        self.db = YucunDB()

    # 权限
    def _sid(self, event):
        return str(event.get_sender_id())

    async def _is_admin(self, event):
        sid = self._sid(event)
        admins = self.config.get("admins_id", [])
        if isinstance(admins, str):
            admins = [admins]
        admin_strs = [str(a) for a in admins if str(a).strip()] + ([FALLBACK_ADMIN] if FALLBACK_ADMIN else [])
        if sid in admin_strs:
            return True
        if not sid.isdigit():
            qq = await self.db.get_qq_by_openid(sid)
            if qq:
                if qq in admin_strs:
                    return True
                if await self.db.is_dynamic_admin(qq):
                    return True
        else:
            if await self.db.is_dynamic_admin(sid):
                return True
        return False

    async def _check_auth(self, event):
        gid = str(event.get_group_id())
        if not gid or gid == "None":
            return False
        if await self._is_admin(event):
            return True
        # 必须先绑定群号，否则无法使用
        bound = await self.db.get_group_number_by_openid(gid)
        if not bound:
            return False
        return await self.db.check_group_auth(gid)

    async def _auth_fail_reason(self, event):
        """返回鉴权失败原因（未绑定群号 / 授权过期）"""
        gid = str(event.get_group_id())
        if not gid or gid == "None":
            return "请在群内使用"
        if await self._is_admin(event):
            return ""
        bound = await self.db.get_group_number_by_openid(gid)
        if not bound:
            return "本群未绑定群号，无法使用预存功能，请在本群发送「绑定群 群号」完成绑定"
        return "本群授权已过期，请联系管理员续费"

    async def _get_uin(self, event):
        sid = self._sid(event)
        if sid.isdigit():
            return sid
        qq = await self.db.get_qq_by_openid(sid)
        return qq if qq else sid

    async def _is_agent(self, event):
        gid = str(event.get_group_id())
        if not gid or gid == "None":
            return False
        uin = await self._get_uin(event)
        return await self.db.is_agent(gid, uin)

    async def _can_manage(self, event):
        return await self._is_admin(event) or await self._is_agent(event)

    def _max_agents(self):
        """每群代理上限，0 或负数 = 不限制（后台 max_agents 可配）
        注意：0 是有效值（不限制），不能用 or 兜底"""
        try:
            v = self.config.get("max_agents", 5)
            if v is None or (isinstance(v, str) and not v.strip()):
                return 5
            return int(float(v))
        except:
            return 5

    def _max_agents_txt(self):
        m = self._max_agents()
        return "不限" if m <= 0 else str(m)

    async def _get_mentioned_openids(self, event):
        """从消息中提取被@的用户openid"""
        openids = []
        try:
            raw = event.message_obj.raw_message
            if hasattr(raw, 'mentions') and raw.mentions:
                for mention in raw.mentions:
                    mid = str(getattr(mention, 'id', '') or '')
                    if mid and not getattr(mention, 'is_you', False):
                        openids.append(mid)
        except:
            pass
        if not openids:
            try:
                msgs = event.get_messages()
                openids = [str(c.qq) for c in msgs if isinstance(c, At) and str(c.qq) not in ("0", "", str(event.get_self_id()))]
            except:
                pass
        return openids

    async def _get_at_qqs(self, event):
        """获取被@用户的QQ号列表（已转QQ号，未绑定则跳过）"""
        openids = await self._get_mentioned_openids(event)
        qqs = []
        for oid in openids:
            if oid.isdigit():
                qqs.append(oid)
            else:
                qq = await self.db.get_qq_by_openid(oid)
                if qq:
                    qqs.append(qq)
        return qqs

    async def _member_levels(self, gid=None):
        """会员等级配置: {等级名: 折扣}，折扣为小数（0.95=9.5折）
        优先使用群自定义配置，没配置用全局默认"""
        default = {
            "星尘": 0.95,
            "月华": 0.9,
            "曜日": 0.8,
        }
        if gid:
            try:
                levels = await self.db.get_group_levels(gid)
                if levels:
                    return levels
            except:
                pass
        return default

    def _level_discount(self, level, levels=None):
        """获取等级折扣，未知等级返回1（无折扣）"""
        if levels is None:
            return 1.0
        return levels.get(level, 1.0)

    async def _unit(self, gid):
        """获取群预存单位（无配置用默认'元'）"""
        try:
            u = await self.db.get_group_unit(gid)
            return u if u else "元"
        except:
            return "元"

    async def _is_target_banned(self, gid, target):
        """检查目标用户是否被封禁（兼容 openid / QQ号 / 绑定QQ）"""
        if await self.db.is_banned(gid, target, target):
            return True
        # 若目标是QQ号，查它绑定的 openid 一起查
        if target.isdigit():
            oid = await self.db.is_qq_bound(target)
            if oid and await self.db.is_banned(gid, target, oid):
                return True
        return False

    def _parse_date(self, date_str):
        """解析日期，支持 2099-12-31 / 2099.12.31 / 2099/12/31"""
        m = re.match(r"(\d{4})\D(\d{1,2})\D(\d{1,2})", date_str.strip())
        if not m:
            raise ValueError("invalid date")
        try:
            return int(datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).timestamp())
        except ValueError:
            raise ValueError("invalid date")

    @filter.event_message_type(EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        msg = (event.message_str or "").strip()
        # 兼容指令面板/唤醒词的斜杠前缀：/查预存、／查预存 → 查预存
        if msg.startswith(("/", "／")):
            msg = msg.lstrip("/／").strip()
        if not msg:
            return

        parts = msg.split()
        cmd = parts[0] if parts else ""
        # 兼容"先@人、再打指令"：QQ 会把 @某人 放在文本最前面，
        # 导致 cmd 变成 "@张三" 而不认识指令 → 整条消息被忽略（多人@加预存就是这个坑）
        if cmd not in COMMAND_NAMES and cmd.startswith("@"):
            # 只在开头是 @某人 时才往后找指令，避免闲聊里出现的指令词被误执行
            for _i, _t in enumerate(parts):
                if _t in COMMAND_NAMES:
                    cmd = _t
                    parts = parts[_i:]
                    break
        # 获取群预存单位（私聊/无群用默认"元"）
        try:
            _gid_tmp = str(event.get_group_id())
            unit = await self._unit(_gid_tmp) if _gid_tmp and _gid_tmp != "None" else "元"
        except:
            unit = "元"


        # 自动清理：群授权过期超过 N 天（默认30）自动清数据
        try:
            gid_now = str(event.get_group_id())
            if gid_now and gid_now != "None":
                clean_days = float(self.config.get("auto_clean_days", 30) or 30)
                if clean_days > 0:
                    expired_groups = await self.db.get_expired_groups(clean_days)
                    for egid, _ex in expired_groups:
                        if egid == gid_now:
                            cnt = await self.db.cleanup_expired_group(egid)
                            yield event.plain_result(f"本群授权已过期超过{clean_days:g}天未续费，数据已自动清理。如需继续使用请联系管理员重新绑定并授权。")
                            try: event.stop_event()
                            except: pass
                            return
        except:
            pass

        # 会员到期提醒：快到期（1天内）时顺带提醒本人（限制频率：只在部分指令触发）
        if cmd in ("查预存", "查余额", "预存", "余额", "扣预存", "扣余额", "签到", "查积分", "我的会员", "会员", "查账单"):
            try:
                gid = str(event.get_group_id())
                if gid and gid != "None" and not await self.db.is_banned(gid, str(event.get_sender_id()), str(event.get_sender_id())):
                    card = await self.db.get_member_card_raw(gid, str(event.get_sender_id()))
                    if card:
                        now_ts = int(time.time())
                        left = card["expire_at"] - now_ts
                        if 0 < left <= 86400:  # 剩1天内
                            from datetime import datetime as _remind_dt
                            es = _remind_dt.fromtimestamp(card["expire_at"]).strftime("%Y-%m-%d")
                            yield event.plain_result(f"提醒：你的会员（{card['level']}）即将到期！到期时间 {es}，快找管理员/代理续费吧～")
            except:
                pass

        # ===== 用户绑定门槛（v2.8.5；v2.9.0 起只对"功能指令"生效）=====
        # 非管理员必须先绑定QQ（发送「绑定QQ 你的QQ号」）才能使用功能指令
        # 数字ID的平台（如 aiocqhttp）本身就是QQ号，不受影响
        # 白名单（不提示）：绑定QQ/解绑QQ/查绑定/菜单/用前须知/绑定群/卡密类指令
        try:
            _sid_gate = self._sid(event)
            if not str(_sid_gate).isdigit() and not await self._is_admin(event):
                # 只有"功能指令"才提示，闲聊一句不打扰（v2.9.0）
                if cmd in COMMAND_NAMES and cmd not in ("绑定QQ", "解绑QQ", "查绑定", "查询当前绑定",
                               "菜单", "帮助", "help", "用前须知", "须知",
                               "绑定群",
                               "生成卡密", "生成卡", "生成授权卡密", "生成授权卡", "授权卡生成",
                               "查卡密", "卡密列表"):   # 充值不再放行：必须先绑QQ，否则余额会记在 openid 名下
                    if not await self.db.get_qq_by_openid(str(_sid_gate)):
                        yield event.plain_result("请先绑定QQ再使用：发送「绑定QQ 你的QQ号」完成绑定")
                        try: event.stop_event()
                        except: pass
                        return
        except Exception:
            pass

        # ===== 统一门槛（v2.8.4；v2.9.0 起只对"功能指令"生效）=====
        # 群内消息：未绑定群号 或 授权过期 → 拒绝功能指令（管理员不受限）
        # 闲聊等非指令消息不拦、不提示
        # 白名单（不受此门槛限制）：绑定群 / 菜单 / 用前须知 / 卡密类指令 / 充值（过期群自救）
        try:
            _gid_gate = str(event.get_group_id())
            if _gid_gate and _gid_gate != "None" and not await self._is_admin(event):
                # 只有"功能指令"才提示，闲聊一句不打扰（v2.9.0）
                if cmd in COMMAND_NAMES and cmd not in ("绑定群", "菜单", "帮助", "help", "用前须知", "须知",
                               "生成卡密", "生成卡", "生成授权卡密", "生成授权卡", "授权卡生成",
                               "查卡密", "卡密列表",
                               # 充值是"续期自救"入口：过期的群必须能用授权卡把自己救回来
                               # （未绑定群仍会被充值流程里的绑定校验拦住）
                               "充值", "充卡", "充值卡"):
                    # 注意：_auth_fail_reason 只是"给失败找理由"，它不判断是否通过，
                    # 必须先调 _check_auth 判通过与否，再取理由文案
                    if not await self._check_auth(event):
                        _gate_reason = await self._auth_fail_reason(event) or "本群未绑定群号或授权已过期：未绑定请发送「绑定群 群号」，过期请联系管理员续费"
                        yield event.plain_result(_gate_reason)
                        try: event.stop_event()
                        except: pass
                        return
        except Exception:
            pass

        # 绑定群
        if cmd == "绑定群":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用此命令")
                return
            number = parts[1] if len(parts) > 1 else ""
            if not number:
                yield event.plain_result("格式: 绑定群 群号")
                return
            # 群号必须是纯数字
            if not number.isdigit():
                yield event.plain_result("群号必须是数字（纯数字）")
                return
            # 检查当前群是否已绑定，防止覆盖已有绑定
            current_number = await self.db.get_group_number_by_openid(gid)
            if current_number:
                yield event.plain_result(f"本群已绑定群号 {current_number}，如需更换请先发送「解绑群」")
                return
            # 检查群号是否已被其他群绑定（群号不能重复绑定）
            existing_gid = await self.db.get_group_openid_by_number(number)
            if existing_gid and existing_gid != gid:
                yield event.plain_result(f"群号 {number} 已被其他群绑定，无法重复绑定")
                return
            await self.db.bind_group_number(gid, number)
            yield event.plain_result(f"已绑定群号 {number}")
            try: event.stop_event()
            except: pass
            return

        # 解绑群（管理员：任意群；代理：只能解绑自己代理的群；群聊不带参数=解绑当前群；私聊需带群号）
        if cmd == "解绑群":
            gid = str(event.get_group_id())
            number = parts[1] if len(parts) > 1 else ""
            uin = await self._get_uin(event)
            is_admin_user = await self._is_admin(event)
            if (not number) and gid and gid != "None":
                # 群聊不带参数 -> 解绑当前群
                number = await self.db.get_group_number_by_openid(gid) or ""
                if not number:
                    yield event.plain_result("本群未绑定群号")
                    return
                target_gid = gid
            else:
                if not number:
                    yield event.plain_result("私聊格式: 解绑群 群号")
                    return
                target_gid = await self.db.get_group_openid_by_number(number)
                if not target_gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定")
                    return
            # 权限：管理员随意；代理只能解绑「自己代理的群」
            if not is_admin_user:
                if not await self.db.is_agent(target_gid, uin):
                    if target_gid == gid:
                        yield event.plain_result("只有管理员或代理才能解绑群")
                    else:
                        yield event.plain_result("只有管理员才能解绑别人的群；代理只能解绑自己代理的群")
                    return
            ok = await self.db.unbind_group_number(target_gid)
            yield event.plain_result(f"已解绑群号 {number}" if ok else "解绑失败")
            try: event.stop_event()
            except: pass
            return

        # 授权群（管理员，私聊可用）
        if cmd == "授权群":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能授权")
                return
            if len(parts) < 3:
                yield event.plain_result("格式: 授权群 群号 日期 (例: 授权群 12345 2099.12.31)")
                return
            target_gid = await self.db.get_group_openid_by_number(parts[1])
            if not target_gid:
                yield event.plain_result(f"未找到群号 {parts[1]} 的绑定，请先让该群绑定群号")
                return
            try:
                expire = self._parse_date(parts[2])
            except:
                yield event.plain_result("日期格式错误，例: 2099.12.31")
                return
            await self.db.set_group_auth(target_gid, expire)
            yield event.plain_result(f"已授权群 {parts[1]}，有效期至 {parts[2]}")
            try: event.stop_event()
            except: pass
            return

        # 授权一个月
        if cmd == "授权一个月":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能授权")
                return
            number = parts[1] if len(parts) > 1 else ""
            if not number:
                yield event.plain_result("格式: 授权一个月 群号")
                return
            gid = await self.db.get_group_openid_by_number(number)
            if not gid:
                yield event.plain_result(f"未找到群号 {number} 的绑定")
                return
            info = await self.db.get_group_auth(gid)
            now = int(time.time())
            if info and info["status"] == "active" and info["expire_at"] > now:
                base = datetime.fromtimestamp(info["expire_at"])
            else:
                base = datetime.now()
            new_expire = int((base + timedelta(days=30)).timestamp())
            await self.db.set_group_auth(gid, new_expire)
            yield event.plain_result(f"已延长授权一个月，有效期至 {datetime.fromtimestamp(new_expire).strftime('%Y-%m-%d')}")
            try: event.stop_event()
            except: pass
            return

        # 授权一年
        if cmd == "授权一年":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能授权")
                return
            number = parts[1] if len(parts) > 1 else ""
            if not number:
                yield event.plain_result("格式: 授权一年 群号")
                return
            gid = await self.db.get_group_openid_by_number(number)
            if not gid:
                yield event.plain_result(f"未找到群号 {number} 的绑定")
                return
            info = await self.db.get_group_auth(gid)
            now = int(time.time())
            if info and info["status"] == "active" and info["expire_at"] > now:
                base = datetime.fromtimestamp(info["expire_at"])
            else:
                base = datetime.now()
            new_expire = int((base + timedelta(days=365)).timestamp())
            await self.db.set_group_auth(gid, new_expire)
            yield event.plain_result(f"已延长授权一年，有效期至 {datetime.fromtimestamp(new_expire).strftime('%Y-%m-%d')}")
            try: event.stop_event()
            except: pass
            return

        # 取消授权
        if cmd == "取消授权":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能取消授权")
                return
            gid = str(event.get_group_id())
            number = parts[1] if len(parts) > 1 else ""
            if number:
                gid = await self.db.get_group_openid_by_number(number)
                if not gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定")
                    return
            elif not gid or gid == "None":
                yield event.plain_result("格式: 取消授权 [群号]")
                return
            await self.db.remove_group_auth(gid)
            yield event.plain_result("已取消授权")
            try: event.stop_event()
            except: pass
            return

        # 授权列表
        if cmd == "授权列表":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能查看授权列表")
                try: event.stop_event()
                except: pass
                return
            auths = await self.db.list_group_auths()
            if not auths:
                yield event.plain_result("暂无授权记录")
                return
            now = int(time.time())
            lines = ["已授权群列表："]
            for a in auths:
                gid = a["group_id"]
                group_number = await self.db.get_group_number_by_openid(gid)
                num_txt = f" (群号{group_number})" if group_number else " (未绑定群号)"
                expire_str = datetime.fromtimestamp(a["expire_at"]).strftime("%Y-%m-%d")
                valid = "有效" if a["status"] == "active" and a["expire_at"] > now else "过期"
                lines.append(f"  {gid[:16]}{num_txt}  {valid} 到期{expire_str}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 绑定QQ（私聊和群聊都能用）
        if cmd == "绑定QQ":
            qq = parts[1] if len(parts) > 1 else ""
            if not qq:
                yield event.plain_result("格式: 绑定QQ <QQ号>")
                return
            openid = self._sid(event)
            if openid.isdigit():
                yield event.plain_result("你使用的是QQ号登录，无需绑定")
                return
            qq = qq.strip()
            if not qq.isdigit():
                yield event.plain_result("QQ号必须是数字")
                return
            bound = await self.db.get_qq_by_openid(openid)
            if bound:
                yield event.plain_result(f"已绑定到QQ: {bound}，如需更换请先发送「解绑QQ」")
                return
            other = await self.db.is_qq_bound(qq)
            if other and other != openid:
                yield event.plain_result(f"QQ号 {qq} 已被其他账号绑定，无法重复绑定")
                return
            await self.db.bind_openid(openid, qq)
            yield event.plain_result(f"绑定成功！当前账号已绑定到QQ: {qq}")

            # 把此前挂在 openid 名下的余额/积分/签到/会员卡 合并到这个QQ名下

            try:

                _moved = await self.db.merge_uin(str(event.get_sender_id()), qq)

                if _moved:

                    yield event.plain_result(f"已把之前记录在你账号下的预存/积分合并到QQ {qq} 名下（{_moved} 项）")

            except Exception:

                pass
            try: event.stop_event()
            except: pass
            return

        # 解绑QQ
        if cmd == "解绑QQ":
            openid = self._sid(event)
            if openid.isdigit():
                yield event.plain_result("你使用的是QQ号登录，无需解绑")
                return
            # 管理员可以帮别人解绑: 解绑QQ QQ号
            if len(parts) >= 2 and await self._is_admin(event):
                target_qq = parts[1].strip()
                # 找到这个QQ绑定的openid
                target_openid = await self.db.is_qq_bound(target_qq)
                if not target_openid:
                    yield event.plain_result(f"未找到QQ {target_qq} 的绑定")
                    return
                ok = await self.db.unbind_openid(target_openid)
                yield event.plain_result(f"已解绑QQ {target_qq}" if ok else "解绑失败")
                try: event.stop_event()
                except: pass
                return
            ok = await self.db.unbind_openid(openid)
            yield event.plain_result("解绑成功" if ok else "你还没有绑定QQ")
            try: event.stop_event()
            except: pass
            return

        # 查绑定
        if cmd in ("查绑定", "查询当前绑定"):
            sid = self._sid(event)
            if sid.isdigit():
                yield event.plain_result(f"你的QQ号：{sid}（直接使用QQ号登录，无需绑定）")
                return
            qq = await self.db.get_qq_by_openid(sid)
            if qq:
                yield event.plain_result(f"你已绑定到QQ: {qq}")
            else:
                yield event.plain_result("你还没有绑定QQ，请发送「绑定QQ 你的QQ号」进行绑定")
            try: event.stop_event()
            except: pass
            return

        # 添加代理（管理员）
        if cmd == "添加代理":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能添加代理")
                return
            gid = str(event.get_group_id())
            if gid and gid != "None":
                qq = parts[1] if len(parts) > 1 else ""
                if not qq:
                    yield event.plain_result("格式: 添加代理 QQ号")
                    return
                res = await self.db.add_agent(gid, qq.strip(), self._sid(event), self._max_agents())
                if res == "ok":
                    yield event.plain_result(f"已添加代理 {qq}（本群代理 {len(await self.db.get_agents(gid))}/{self._max_agents_txt()}）")
                elif res == "exists":
                    yield event.plain_result(f"{qq} 已经是本群代理了")
                else:
                    yield event.plain_result(f"代理已达上限（最多{self._max_agents()}个），可先「删除代理 QQ号」腾位置，或让管理员调大上限")
            else:
                if len(parts) < 3:
                    yield event.plain_result("私聊格式: 添加代理 群号 QQ号")
                    return
                number = parts[1].strip()
                gid = await self.db.get_group_openid_by_number(number)
                if not gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定，请先让该群绑定群号")
                    return
                agent_qq = parts[2].strip()
                res = await self.db.add_agent(gid, agent_qq, self._sid(event), self._max_agents())
                if res == "ok":
                    yield event.plain_result(f"已为群 {number} 添加代理 {agent_qq}（该群代理 {len(await self.db.get_agents(gid))}/{self._max_agents_txt()}）")
                elif res == "exists":
                    yield event.plain_result(f"{agent_qq} 已经是群 {number} 的代理了")
                else:
                    yield event.plain_result(f"群 {number} 代理已达上限（最多{self._max_agents()}个），可先「删除代理 QQ号」腾位置")
            try: event.stop_event()
            except: pass
            return

        # 删除代理（管理员）
        if cmd == "删除代理":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能删除代理")
                return
            gid = str(event.get_group_id())
            if gid and gid != "None":
                qq = parts[1] if len(parts) > 1 else ""
                if not qq:
                    yield event.plain_result("格式: 删除代理 QQ号")
                    return
                ok = await self.db.remove_agent(gid, qq.strip())
                yield event.plain_result(f"已删除代理 {qq}" if ok else f"未找到代理 {qq}")
            else:
                if len(parts) < 3:
                    yield event.plain_result("私聊格式: 删除代理 群号 QQ号")
                    return
                number = parts[1].strip()
                gid = await self.db.get_group_openid_by_number(number)
                if not gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定")
                    return
                agent_qq = parts[2].strip()
                ok = await self.db.remove_agent(gid, agent_qq)
                yield event.plain_result(f"已删除群 {number} 的代理 {agent_qq}" if ok else f"未找到代理 {agent_qq}")
            try: event.stop_event()
            except: pass
            return

        # 代理列表
        if cmd == "代理列表":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            agents = await self.db.get_agents(gid)
            if not agents:
                yield event.plain_result("本群暂无代理")
                return
            yield event.plain_result(f"本群代理列表（{len(agents)}/{self._max_agents_txt()}）：\n" + "\n".join(f"  {a}" for a in agents))
            try: event.stop_event()
            except: pass
            return

        # 查代理
        if cmd == "查代理":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            uin = await self._get_uin(event)
            target = parts[1] if len(parts) > 1 else uin
            is_agent = await self.db.is_agent(gid, target)
            yield event.plain_result(f"用户 {target} 是本群代理" if is_agent else f"用户 {target} 不是本群代理")
            try: event.stop_event()
            except: pass
            return

        # 加预存（管理员/代理）
        if cmd in ("加预存", "加余额"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能加预存")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            # 操作者被封禁则不允许操作
            if await self.db.is_banned(gid, await self._get_uin(event), self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            # 先尝试@用户
            at_qqs = await self._get_at_qqs(event)
            if at_qqs:
                nums = re.findall(r"-?\d+(?:\.\d+)?", msg)
                if not nums:
                    yield event.plain_result("金额必须是数字")
                    return
                amt = _amt(nums[-1])
                if amt <= 0:
                    yield event.plain_result("金额必须大于0")
                    return
                ok_cnt = 0
                skip_cnt = 0
                msgs = []
                for target in at_qqs:
                    if await self._is_target_banned(gid, target):
                        skip_cnt += 1
                        msgs.append(f"用户 {target} 已被封禁，跳过")
                        continue
                    gift, _gift_rule = await self.db.get_best_gift(gid, amt)
                    total_add = round(amt + gift, 2) if gift > 0 else round(amt, 2)
                    nb = await self.db.add_balance(gid, target, total_add, await self._get_uin(event), f"充值{round(amt, 2)}送{round(gift, 2)}" if gift > 0 else "充值")
                    await self.db.add_operation_log(gid, await self._get_uin(event), "加预存", target, total_add, f"存{round(amt, 2)}送{round(gift, 2)}" if gift > 0 else "")
                    ok_cnt += 1
                    msgs.append(f"已为用户 {target} 加 {round(amt, 2)} {unit}" + (f"(赠送 {round(gift, 2)} {unit})" if gift > 0 else "") + f"，当前预存：{nb} {unit}")
                _all_m = await self._get_mentioned_openids(event)
                _unresolved = max(0, len(_all_m) - len(at_qqs))
                if _unresolved:
                    msgs.append(f"注意：有 {_unresolved} 位被@的人还没绑定QQ，已跳过（让 TA 先发「绑定QQ TA的QQ号」）")
                if len(at_qqs) > 1 or _unresolved:
                    summary = (f"本次共处理 {len(at_qqs) + _unresolved} 人："
                               f"成功 {ok_cnt} 人，跳过 {skip_cnt + _unresolved} 人")
                    yield event.plain_result("\n".join([summary] + msgs))
                else:
                    for m in msgs:
                        yield event.plain_result(m)
                try: event.stop_event()
                except: pass
                return
            # 消息里含@但没识别到目标用户
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请直接输入QQ号（如：加预存 10001 10）或确保对方已绑定QQ")
                return
            # 没有@，用QQ号
            if len(parts) < 3:
                yield event.plain_result("格式: 加预存 QQ号 金额 或 加预存 @用户 金额")
                return
            target, amt = parts[1].strip(), parts[2].strip()
            if not target.isdigit():
                yield event.plain_result("第一个参数必须是QQ号（纯数字）")
                return
            try:
                float(str(amt).strip())
            except:
                yield event.plain_result("金额必须是数字")
                return
            amt = _amt(amt)
            if amt <= 0:
                yield event.plain_result("金额必须大于0，且不超过 1000 万")
                return
            if await self._is_target_banned(gid, target):
                yield event.plain_result(f"用户 {target} 已被封禁，无法加预存")
                return
            gift, _gift_rule = await self.db.get_best_gift(gid, amt)
            total_add = round(amt + gift, 2) if gift > 0 else round(amt, 2)
            nb = await self.db.add_balance(gid, target, total_add, await self._get_uin(event), f"充值{round(amt, 2)}送{round(gift, 2)}" if gift > 0 else "充值")
            await self.db.add_operation_log(gid, await self._get_uin(event), "加预存", target, total_add, f"存{round(amt, 2)}送{round(gift, 2)}" if gift > 0 else "")
            if gift > 0:
                yield event.plain_result(f"已为用户 {target} 加 {round(amt, 2)} {unit}(赠送 {round(gift, 2)} {unit})，当前预存：{nb} {unit}")
            else:
                yield event.plain_result(f"已为用户 {target} 加 {round(amt, 2)} {unit}，当前预存：{nb} {unit}")
            try: event.stop_event()
            except: pass
            return

        # 扣预存
        if cmd in ("扣预存", "扣余额"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            # 检查封禁
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            feats = await self.db.get_group_features(gid)
            at_qqs = await self._get_at_qqs(event)
            # 管理员/代理 @用户 金额
            if at_qqs and await self._can_manage(event):
                nums = re.findall(r"-?\d+(?:\.\d+)?", msg)
                if not nums:
                    yield event.plain_result("金额必须是数字")
                    return
                amt = _amt(nums[-1])
                if amt <= 0:
                    yield event.plain_result("金额必须大于0")
                    return
                svc = ""
                _all_m2 = await self._get_mentioned_openids(event)
                _unresolved2 = max(0, len(_all_m2) - len(at_qqs))
                _out2 = []          # 收集起来，最后合并成一条消息发
                _ok2 = 0
                _fail2 = 0
                if _unresolved2:
                    _out2.append(f"注意：有 {_unresolved2} 位被@的人还没绑定QQ，已跳过（让 TA 先发「绑定QQ TA的QQ号」）")
                for target in at_qqs:
                    if await self._is_target_banned(gid, target):
                        _out2.append(f"用户 {target} 已被封禁，无法扣预存")
                        continue
                    # 会员折扣：被扣款方是会员且会员功能开启才打折
                    lv = await self.db.get_member_level(gid, target) if feats["member"] else None
                    mlevels = await self._member_levels(gid)
                    disc = self._level_discount(lv, mlevels) if lv else 1.0
                    real_amt = round(amt * disc, 2) if disc < 1.0 else amt
                    ok, bal = await self.db.deduct_balance(gid, target, real_amt, uin, svc)
                    if ok:
                        await self.db.add_operation_log(gid, uin, "扣预存", target, real_amt, f"会员{lv}折扣" if lv else "")
                        # 消费送积分（精确到分，四舍五入，优先群配置，需积分开关开启）
                        gcfg = await self.db.get_group_points_config(gid)
                        ratio = gcfg["consume_ratio"] if gcfg["consume_ratio"] is not None else float(self.config.get("consume_points_ratio", 1) or 1)
                        ratio = float(ratio)
                        if feats["points"] and ratio > 0:
                            pts = int((Decimal(str(amt)) * Decimal(str(ratio))).quantize(Decimal('1'), rounding=ROUND_HALF_UP))  # 按原价送积分
                            if pts > 0:
                                await self.db.add_points(gid, target, pts, uin, "消费送积分")
                        disc_txt = f"（{lv} {disc*10:g}折，原价{round(amt, 2)}元）" if lv else ""
                        _out2.append(f"已扣除用户 {target} {round(real_amt, 2)} {unit}{disc_txt}，剩余：{bal} {unit}")
                        _ok2 += 1
                    else:
                        _out2.append(f"用户 {target} 预存不足！需要 {round(real_amt, 2)} {unit}" + (f"（{lv} {disc*10:g}折后）" if lv else ""))
                        _fail2 += 1
                # 合并成一条消息（与「加预存」行为统一）
                _head2 = []
                if len(at_qqs) > 1 or _unresolved2:
                    _head2.append(f"本次共处理 {len(at_qqs) + _unresolved2} 人：成功 {_ok2} 人，失败 {_fail2} 人"
                                  + (f"，未绑定QQ跳过 {_unresolved2} 人" if _unresolved2 else ""))
                yield event.plain_result("\n".join(_head2 + _out2))
                try: event.stop_event()
                except: pass
                return
            # 消息里含@但没识别到目标用户
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请直接输入QQ号（如：扣预存 10001 10）或确保对方已绑定QQ")
                return
            # 管理员/代理 QQ号 金额 [服务]
            if await self._can_manage(event) and len(parts) >= 3:
                target = parts[1].strip()
                try:
                    float(str(parts[2]).strip())
                except:
                    yield event.plain_result("金额必须是数字")
                    return
                amt = _amt(parts[2])
                if amt <= 0:
                    yield event.plain_result("金额必须大于0，且不超过 1000 万")
                    return
                svc = parts[3] if len(parts) >= 4 else ""
                if await self._is_target_banned(gid, target):
                    yield event.plain_result(f"用户 {target} 已被封禁，无法扣预存")
                    return
                # 会员折扣：被扣款方是会员且会员功能开启才打折
                lv = await self.db.get_member_level(gid, target) if feats["member"] else None
                mlevels = await self._member_levels(gid)
                disc = self._level_discount(lv, mlevels) if lv else 1.0
                real_amt = round(amt * disc, 2) if disc < 1.0 else amt
                ok, bal = await self.db.deduct_balance(gid, target, real_amt, uin, svc)
                if ok:
                    await self.db.add_operation_log(gid, uin, "扣预存", target, real_amt, svc + (f" 会员{lv}折扣" if lv else ""))
                    # 消费送积分（精确到分，四舍五入，需积分开关开启）
                    gcfg = await self.db.get_group_points_config(gid)
                    ratio = gcfg["consume_ratio"] if gcfg["consume_ratio"] is not None else float(self.config.get("consume_points_ratio", 1) or 1)
                    ratio = float(ratio)
                    if feats["points"] and ratio > 0:
                        pts = int((Decimal(str(amt)) * Decimal(str(ratio))).quantize(Decimal('1'), rounding=ROUND_HALF_UP))  # 按原价送积分
                        if pts > 0:
                            await self.db.add_points(gid, target, pts, uin, "消费送积分")
                    disc_txt = f"（{lv} {disc*10:g}折，原价{round(amt, 2)}元）" if lv else ""
                    yield event.plain_result(f"已扣除用户 {target} {round(real_amt, 2)} {unit}{disc_txt}，剩余：{bal} {unit}")
                else:
                    yield event.plain_result(f"用户 {target} 预存不足！需要 {round(real_amt, 2)} {unit}" + (f"（{lv} {disc*10:g}折后）" if lv else "") + "")
                try: event.stop_event()
                except: pass
                return
            # 自己扣: 扣预存 金额 [服务]
            if len(parts) < 2:
                yield event.plain_result("格式: 扣预存 金额 [服务] 或 扣预存 @用户 金额 或 扣预存 QQ号 金额")
                return
            try:
                float(str(parts[1]).strip())
            except:
                yield event.plain_result("金额必须是数字")
                return
            amt = _amt(parts[1])
            if amt <= 0:
                yield event.plain_result("金额必须大于0，且不超过 1000 万")
                return
            svc = parts[2] if len(parts) >= 3 else ""
            # 会员折扣：自己是会员且会员功能开启才打折
            lv = await self.db.get_member_level(gid, uin) if feats["member"] else None
            mlevels = await self._member_levels(gid)
            disc = self._level_discount(lv, mlevels) if lv else 1.0
            real_amt = round(amt * disc, 2) if disc < 1.0 else amt
            ok, bal = await self.db.deduct_balance(gid, uin, real_amt, uin, svc)
            if ok:
                await self.db.add_operation_log(gid, uin, "扣预存", uin, real_amt, svc + (f" 会员{lv}折扣" if lv else ""))
                # 消费送积分（精确到分，四舍五入，需积分开关开启）
                gcfg = await self.db.get_group_points_config(gid)
                ratio = gcfg["consume_ratio"] if gcfg["consume_ratio"] is not None else float(self.config.get("consume_points_ratio", 1) or 1)
                ratio = float(ratio)
                if feats["points"] and ratio > 0:
                    pts = int((Decimal(str(amt)) * Decimal(str(ratio))).quantize(Decimal('1'), rounding=ROUND_HALF_UP))  # 按原价送积分
                    if pts > 0:
                        await self.db.add_points(gid, uin, pts, uin, "消费送积分")
                disc_txt = f"（{lv} {disc*10:g}折，原价{round(amt, 2)}元）" if lv else ""
                yield event.plain_result(f"已扣除 {round(real_amt, 2)} {unit}{disc_txt}，剩余预存：{bal} {unit}")
                threshold = self.config.get("low_balance_threshold", 5)
                if bal < threshold:
                    yield event.plain_result(f"提醒：预存已不足 {threshold} {unit}，请及时充值")
            else:
                yield event.plain_result(f"预存不足！需要 {round(real_amt, 2)} {unit}" + (f"（{lv} {disc*10:g}折后）" if lv else "") + "")
            try: event.stop_event()
            except: pass
            return

        # 查预存 / 预存
        if cmd in ("查预存", "查余额", "预存", "余额"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            # 封禁用户不能查预存
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            # 管理员/代理可查他人: @用户 或 查预存 QQ号
            at_qqs = await self._get_at_qqs(event)
            if at_qqs and await self._can_manage(event):
                for target in at_qqs:
                    b = await self.db.get_balance(gid, target)
                    yield event.plain_result(f"用户 {target} 的预存：{b} {unit}")
                try: event.stop_event()
                except: pass
                return
            # 消息里含@但没识别到目标用户
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请输入QQ号（如：查预存 10001）或确保对方已绑定QQ")
                return
            if await self._can_manage(event) and len(parts) >= 2:
                target = parts[1].strip()
                b = await self.db.get_balance(gid, target)
                yield event.plain_result(f"用户 {target} 的预存：{b} {unit}")
                try: event.stop_event()
                except: pass
                return
            b = await self.db.get_balance(gid, uin)
            yield event.plain_result(f"你的当前预存：{b} {unit}")
            try: event.stop_event()
            except: pass
            return

        # 查预存全部（管理员/代理）
        if cmd in ("查预存全部", "查余额全部"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能查看全部预存")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            all_bal = await self.db.get_all_balances(gid)
            if not all_bal:
                yield event.plain_result("本群暂无预存记录")
                try: event.stop_event()
                except: pass
                return
            lines = [f"本群所有人预存（共{len(all_bal)}人）："]
            lines.append("━━━━━━━━━━━━━━━━━━")
            total = 0.0
            for i, (uin, bal) in enumerate(all_bal, 1):
                total += bal
                lines.append(f"{i}. {uin}  {bal}{unit}")
            lines.append("━━━━━━━━━━━━━━━━━━")
            lines.append(f"总预存：{round(total, 2)}{unit}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 签到（每天一次，领积分）
        if cmd == "签到":
            try:
                gid = str(event.get_group_id())
                if not gid or gid == "None":
                    yield event.plain_result("请在群内使用")
                    return
                feats = await self.db.get_group_features(gid)
                if not feats["points"]:
                    yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                    return
                if not await self._check_auth(event):
                    yield event.plain_result(await self._auth_fail_reason(event))
                    return
                uin = await self._get_uin(event)
                if await self.db.is_banned(gid, uin, self._sid(event)):
                    yield event.plain_result("你已被封禁，无法使用预存功能")
                    return
                ok, total = await self.db.do_signin(gid, uin)
                if not ok:
                    yield event.plain_result("你今天已经签到过了，明天再来吧～")
                    try: event.stop_event()
                    except: pass
                    return
                gcfg = await self.db.get_group_points_config(gid)
                sp = gcfg["sign_points"] if gcfg["sign_points"] is not None else float(self.config.get("sign_points", 5) or 5)
                sp = float(sp)
                pts = await self.db.add_points(gid, uin, sp, uin, "签到")
                yield event.plain_result(f"签到成功！已获得 {sp:g} 积分，当前积分：{pts:g}（累计签到 {total} 天）")
                try: event.stop_event()
                except: pass
                return
            except Exception as e:
                import traceback
                logger.error(f"[预存ERROR] 签到出错: {e}\n{traceback.format_exc()}")
                yield event.plain_result(f"签到出错: {type(e).__name__}: {e}")
                return
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            ok, total = await self.db.do_signin(gid, uin)
            if not ok:
                yield event.plain_result("你今天已经签到过了，明天再来吧～")
                try: event.stop_event()
                except: pass
                return
            # 优先用本群配置，没设用全局默认
            gcfg = await self.db.get_group_points_config(gid)
            sp = gcfg["sign_points"] if gcfg["sign_points"] is not None else float(self.config.get("sign_points", 5) or 5)
            sp = float(sp)
            pts = await self.db.add_points(gid, uin, sp, uin, "签到")
            yield event.plain_result(f"签到成功！已获得 {sp:g} 积分，当前积分：{pts:g}（累计签到 {total} 天）")
            try: event.stop_event()
            except: pass
            return

        # 查积分
        if cmd == "查积分":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            # 管理员/代理可查他人: @用户 或 查积分 QQ号
            at_qqs = await self._get_at_qqs(event)
            if at_qqs and await self._can_manage(event):
                for target in at_qqs:
                    pts = await self.db.get_points(gid, target)
                    yield event.plain_result(f"用户 {target} 的积分：{pts:g}")
                try: event.stop_event()
                except: pass
                return
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请输入QQ号或确保对方已绑定QQ")
                return
            if await self._can_manage(event) and len(parts) >= 2:
                target = parts[1].strip()
                pts = await self.db.get_points(gid, target)
                yield event.plain_result(f"用户 {target} 的积分：{pts:g}")
                try: event.stop_event()
                except: pass
                return
            pts = await self.db.get_points(gid, uin)
            yield event.plain_result(f"你的当前积分：{pts:g}")
            try: event.stop_event()
            except: pass
            return

        # 扣积分（代理/管理员）
        if cmd == "扣积分":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能扣积分")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            if len(parts) < 3:
                yield event.plain_result("格式: 扣积分 QQ号 数量")
                return
            target, amt = parts[1].strip(), parts[2].strip()
            try:
                amt = _amt(amt)
            except:
                yield event.plain_result("数量必须是数字")
                return
            if amt <= 0:
                yield event.plain_result("数量必须大于0")
                return
            ok, remain = await self.db.deduct_points(gid, target, amt, await self._get_uin(event), "代理扣积分")
            if ok:
                yield event.plain_result(f"已扣除用户 {target} {amt:g} 积分，剩余：{remain:g}")
            else:
                yield event.plain_result(f"用户 {target} 积分不足！需要 {amt:g} 积分")
            try: event.stop_event()
            except: pass
            return

        # 加积分（代理/管理员，补发用）
        if cmd == "加积分":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能加积分")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            if len(parts) < 3:
                yield event.plain_result("格式: 加积分 QQ号 数量")
                return
            target, amt = parts[1].strip(), parts[2].strip()
            try:
                amt = _amt(amt)
            except:
                yield event.plain_result("数量必须是数字")
                return
            if amt <= 0:
                yield event.plain_result("数量必须大于0")
                return
            pts = await self.db.add_points(gid, target, amt, await self._get_uin(event), "代理加积分")
            yield event.plain_result(f"已为用户 {target} 加 {amt:g} 积分，当前：{pts:g}")
            try: event.stop_event()
            except: pass
            return

        # 设置消费积分比例（管理员/代理，每群独立）
        # 格式: 设置积分比例 1:N  （1 = 一毛钱，N = 这一毛钱可得多少积分）
        if cmd == "设置积分比例":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置积分比例")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 设置积分比例 1:多少（例：1:5 表示1毛钱=5积分）")
                return
            raw = parts[1].strip()
            # 宽容解析：兼容中文/英文冒号、多余空格
            norm = raw.replace("：", ":").replace(" ", "").replace("　", "")
            # 解析 1:N 格式
            if ":" in norm:
                left, right = norm.split(":", 1)
                try:
                    left_num = float(left)
                    right_num = float(right)
                except:
                    yield event.plain_result("格式有点问题，试试这样：设置积分比例 1:5（意思是1毛钱=5积分）")
                    return
                if left_num <= 0:
                    yield event.plain_result("左边的数字要大于0哦（1就表示1毛钱）")
                    return
                if right_num <= 0:
                    yield event.plain_result("积分不能是 0 或负数；想关掉送积分请用「关闭积分」")
                    return
                # 每1毛钱 = right_num 积分 → 每1元 = right_num * 10 积分
                ratio = round(right_num * 10 / left_num, 4)
                # 展示用 1:多少 形式（每1毛钱得多少积分）
                per_mao = right_num / left_num
                yield event.plain_result(f"已设置本群积分比例：1毛钱 = {per_mao:g} 积分（即每1元 = {ratio:g} 积分）")
            else:
                # 兼容旧格式：直接输入每1元得多少积分
                try:
                    float(str(raw).strip())          # 先判"是不是数字"，否则下面会静默变 0
                except:
                    yield event.plain_result("格式: 设置积分比例 1:多少（例：1:5 表示1毛钱=5积分）")
                    return
                ratio = _amt(raw, limit=100000, nd=4)
                if ratio <= 0:
                    yield event.plain_result("积分比例要大于0（例：设置积分比例 1:5）；想关掉送积分请用「关闭积分」")
                    return
                yield event.plain_result(f"已设置本群消费积分比例：每消费1元得 {ratio:g} 积分")
            await self.db.set_group_consume_ratio(gid, ratio)
            try: event.stop_event()
            except: pass
            return

        # 设置签到积分（管理员/代理，每群独立）
        if cmd == "设置签到积分":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置签到积分")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 设置签到积分 数值（例：10 表示签到得10积分）")
                return
            try:
                sp = _amt(parts[1], limit=100000, nd=4)
            except:
                yield event.plain_result("数值得是数字哦（例：设置签到积分 10）")
                return
            if sp < 0:
                yield event.plain_result("积分不能是负数啦")
                return
            await self.db.set_group_sign_points(gid, sp)
            yield event.plain_result(f"已设置本群签到积分：{sp:g} 积分/次")
            try: event.stop_event()
            except: pass
            return

        # 查看本群积分配置
        if cmd in ("查看积分配置", "积分配置"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            cfg = await self.db.get_group_points_config(gid)
            global_ratio = float(self.config.get("consume_points_ratio", 1) or 1)
            global_sign = float(self.config.get("sign_points", 5) or 5)
            ratio = cfg["consume_ratio"] if cfg["consume_ratio"] is not None else global_ratio
            sign = cfg["sign_points"] if cfg["sign_points"] is not None else global_sign
            per_mao = ratio / 10.0 if ratio > 0 else 0
            yield event.plain_result(
                f"本群积分配置\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"消费积分比例：1毛钱 = {per_mao:g} 积分\n"
                f"签到积分：{sign:g} 积分/次\n"
                f"（设置为 1:0 表示消费不送积分）"
            )
            try: event.stop_event()
            except: pass
            return

        # 设置本群预存单位（代理/管理员，每群独立）
        if cmd in ("设置单位", "改单位"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置单位")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 设置单位 单位名（例：设置单位 币）")
                return
            unit = parts[1].strip()
            if len(unit) > 4:
                yield event.plain_result("单位名最多4个字")
                return
            await self.db.set_group_unit(gid, unit)
            yield event.plain_result(f"已设置本群预存单位为「{unit}」")
            try: event.stop_event()
            except: pass
            return

        # 查看本群单位
        if cmd in ("查看单位", "单位"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            u = await self._unit(gid)
            yield event.plain_result(f"本群预存单位：{u}")
            try: event.stop_event()
            except: pass
            return

        # ===== 功能开关（积分/会员卡，每群独立，代理可开关）=====
        if cmd in ("开启积分", "关闭积分", "开启会员", "关闭会员"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能操作功能开关")
                return
            if cmd in ("开启积分", "关闭积分"):
                enable = (cmd == "开启积分")
                await self.db.set_points_enabled(gid, enable)
                yield event.plain_result(f"已{'开启' if enable else '关闭'}本群积分功能")
            else:
                enable = (cmd == "开启会员")
                await self.db.set_member_enabled(gid, enable)
                yield event.plain_result(f"已{'开启' if enable else '关闭'}本群会员卡功能")
            try: event.stop_event()
            except: pass
            return

        # 查看本群功能开关
        if cmd in ("查看功能", "功能开关"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            yield event.plain_result(
                f"本群功能开关\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"积分功能：{'开启' if feats['points'] else '关闭'}\n"
                f"会员卡功能：{'开启' if feats['member'] else '关闭'}"
            )
            try: event.stop_event()
            except: pass
            return

        # ===== 会员卡系统 =====
        # 设置本群等级（等级名+折扣，代理/管理员，每群独立）
        if cmd in ("设置等级", "设置折扣"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置等级")
                return
            if len(parts) < 3:
                yield event.plain_result("格式: 设置等级 名称 折扣（例：设置等级 星尘 0.95）\n折扣是小数，0.95=9.5折，0.8=8折，1=无折扣")
                return
            lv_name = parts[1].strip()
            try:
                lv_disc = round(float(parts[2]), 4)
            except:
                yield event.plain_result("折扣必须是数字（0.95=9.5折）")
                return
            if lv_disc <= 0 or lv_disc > 1:
                yield event.plain_result("折扣必须在 0~1 之间（1=无折扣，0.8=8折）")
                return
            # 读取当前群等级配置，叠加修改
            levels = await self.db.get_group_levels(gid)
            if not levels:
                levels = await self._member_levels(gid)  # 从默认开始
            levels[lv_name] = lv_disc
            await self.db.set_group_levels(gid, levels)
            yield event.plain_result(f"已设置本群等级：{lv_name} = {lv_disc*10:g}折")
            try: event.stop_event()
            except: pass
            return

        # 删除本群等级（代理/管理员）
        if cmd in ("删除等级", "移除等级"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能删除等级")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 删除等级 名称（例：删除等级 星尘）")
                return
            lv_name = parts[1].strip()
            levels = await self.db.get_group_levels(gid)
            if lv_name not in levels:
                yield event.plain_result(f"本群没有等级「{lv_name}」，当前等级: " + "、".join(levels.keys()) if levels else "本群没有自定义等级")
                return
            del levels[lv_name]
            await self.db.set_group_levels(gid, levels)
            yield event.plain_result(f"已删除本群等级「{lv_name}」")
            try: event.stop_event()
            except: pass
            return

        # 查看本群等级（等级名+折扣+价格，所有人）
        if cmd in ("查看等级", "等级列表", "等级信息"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            levels = await self._member_levels(gid)
            prices = await self.db.get_group_card_prices(gid)
            lines = ["本群会员等级："]
            lines.append("━━━━━━━━━━━━━━━━━━")
            for lv, disc in levels.items():
                price = prices.get(lv)
                price_txt = f"{price:g} 元/月" if price is not None else "未定价"
                lines.append(f"  {lv}：{disc*10:g}折  ｜  {price_txt}")
            lines.append("━━━━━━━━━━━━━━━━━━")
            lines.append("（折扣 1=无折扣，0.8=8折；价格用「设置卡价」定价）")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 设置本群会员卡价格（代理/管理员）
        if cmd == "设置卡价":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置卡价")
                return
            if len(parts) < 2:
                levels = await self._member_levels(gid)
                yield event.plain_result("格式: 设置卡价 等级 价格（例：设置卡价 星尘 30）\n可选等级: " + "、".join(levels.keys()))
                return
            level = parts[1].strip()
            mlevels = await self._member_levels(gid)
            if level not in mlevels:
                yield event.plain_result(f"等级「{level}」不存在，可选: " + "、".join(mlevels.keys()))
                return
            if len(parts) < 3:
                yield event.plain_result(f"格式: 设置卡价 {level} 价格（例：设置卡价 {level} 30）")
                return
            try:
                price = _amt(parts[2])
            except:
                yield event.plain_result("价格必须是数字")
                return
            if price <= 0:
                yield event.plain_result("价格必须大于0")
                return
            prices = await self.db.get_group_card_prices(gid)
            prices[level] = price
            await self.db.set_group_card_prices(gid, prices)
            yield event.plain_result(f"已设置本群 {level} 月卡价格：{price:g} 元/月")
            try: event.stop_event()
            except: pass
            return

        # 查看本群卡价
        if cmd in ("卡价", "会员价格"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            prices = await self.db.get_group_card_prices(gid)
            if not prices:
                yield event.plain_result("本群尚未设置会员卡价格，请联系管理员设置")
                return
            lines = ["本群会员卡价格（月卡）："]
            levels = await self._member_levels(gid)
            for lv in levels:
                price = prices.get(lv)
                if price is not None:
                    disc = levels[lv]
                    lines.append(f"  {lv}：{price:g} 元/月（扣预存{disc*10:g}折）")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 办卡（代理/管理员）
        if cmd in ("办卡", "开卡"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能办卡")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 办卡 QQ号 等级 [天数]（例：办卡 12345 星尘 30，不填默认30天）")
                return
            target = parts[1].strip()
            level = parts[2].strip() if len(parts) > 2 else ""
            if not level:
                yield event.plain_result("格式: 办卡 QQ号 等级 [天数]（例：办卡 12345 星尘 30）")
                return
            mlevels = await self._member_levels(gid)
            if level not in mlevels:
                yield event.plain_result(f"等级「{level}」不存在，可选: " + "、".join(mlevels.keys()))
                return
            # 天数：可选参数，默认30天
            days = 30
            if len(parts) > 3:
                try:
                    days = int(float(parts[3]))
                except:
                    days = 0
                if days <= 0:
                    yield event.plain_result("天数必须是正整数（如 30 月卡 / 90 季卡 / 365 年卡）")
                    return
                if days > 3650:
                    yield event.plain_result("天数太长了，最多3650天（10年）")
                    return
            expire = await self.db.issue_card(gid, target, level, days)
            from datetime import datetime as _dt
            expire_str = _dt.fromtimestamp(expire).strftime("%Y-%m-%d")
            card_name = "月卡" if days == 30 else f"{days}天卡"
            yield event.plain_result(f"已为用户 {target} 开通 {level} {card_name}（{days}天），到期时间：{expire_str}")
            try: event.stop_event()
            except: pass
            return

        # 续卡（代理/管理员）
        if cmd == "续卡":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能续卡")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 续卡 QQ号 等级 [天数]（例：续卡 12345 星尘 30，不填默认30天）")
                return
            target = parts[1].strip()
            level = parts[2].strip() if len(parts) > 2 else ""
            if not level:
                yield event.plain_result("格式: 续卡 QQ号 等级 [天数]（例：续卡 12345 星尘 30）")
                return
            mlevels = await self._member_levels(gid)
            if level not in mlevels:
                yield event.plain_result(f"等级「{level}」不存在，可选: " + "、".join(mlevels.keys()))
                return
            # 天数：可选参数，默认30天
            days = 30
            if len(parts) > 3:
                try:
                    days = int(float(parts[3]))
                except:
                    days = 0
                if days <= 0:
                    yield event.plain_result("天数必须是正整数（如 30 月卡 / 90 季卡 / 365 年卡）")
                    return
                if days > 3650:
                    yield event.plain_result("天数太长了，最多3650天（10年）")
                    return
            expire = await self.db.renew_card(gid, target, level, days)
            from datetime import datetime as _dt2
            expire_str = _dt2.fromtimestamp(expire).strftime("%Y-%m-%d")
            card_name = "月卡" if days == 30 else f"{days}天卡"
            yield event.plain_result(f"已为用户 {target} 续费 {level} {card_name}（+{days}天），到期时间：{expire_str}")
            try: event.stop_event()
            except: pass
            return

        # 取消会员卡 / 退卡（代理/管理员）
        if cmd in ("取消会员卡", "取消会员", "退卡", "删卡", "删除会员卡", "删除会员", "解除会员"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能取消会员卡")
                return
            # 目标用户：支持 @用户 或 QQ号
            at_qqs = await self._get_at_qqs(event)
            target = None
            if at_qqs:
                target = at_qqs[0]
            elif len(parts) >= 2:
                target = parts[1].strip()
            if not target:
                yield event.plain_result(
                    "格式: 取消会员卡 QQ号（或 取消会员卡 @用户）\n"
                    "取消后该用户立即失去会员折扣，恢复为普通用户\n"
                    "取消全部: 取消会员卡 全部"
                )
                return
            op_uin = await self._get_uin(event)
            from datetime import datetime as _dt5
            # 批量取消本群全部会员卡
            if target in ("全部", "所有", "所有人", "all", "ALL"):
                cards = await self.db.list_active_members(gid)
                cnt = await self.db.revoke_all_cards(gid)
                if not cnt:
                    yield event.plain_result("本群没有会员卡记录")
                    try: event.stop_event()
                    except: pass
                    return
                await self.db.add_operation_log(gid, op_uin, "取消会员卡", "全部", 0, f"共{cnt}张")
                yield event.plain_result(f"已取消本群全部会员卡（共 {cnt} 张，其中有效会员 {len(cards)} 人）")
                try: event.stop_event()
                except: pass
                return
            # 兼容传的是 openid 的情况
            if not target.isdigit():
                qq = await self.db.get_qq_by_openid(target)
                if qq:
                    target = qq
            card = await self.db.get_member_card_raw(gid, target)
            if not card:
                yield event.plain_result(f"用户 {target} 在本群没有会员卡，无需取消")
                try: event.stop_event()
                except: pass
                return
            await self.db.revoke_card(gid, target)
            es = _dt5.fromtimestamp(card["expire_at"]).strftime("%Y-%m-%d")
            valid = card["expire_at"] > int(time.time())
            await self.db.add_operation_log(gid, op_uin, "取消会员卡", target, 0, f"{card['level']} 原到期{es}")
            if valid:
                yield event.plain_result(f"已取消用户 {target} 的会员卡（{card['level']}，原到期 {es}），该用户已恢复为普通用户")
            else:
                yield event.plain_result(f"已清理用户 {target} 的过期会员卡记录（{card['level']}，到期 {es}）")
            try: event.stop_event()
            except: pass
            return

        # ===== 一键清空预存（代理/管理员；权限按「当前群」，代理只能清自己代理的群；必须二次确认）=====
        if cmd in ("清空预存", "清空所有预存", "清空余额", "清零余额", "一键清空", "预存清空"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能清空预存")
                return
            args = parts[1:]
            confirmed = any(a in ("确认", "确定", "yes", "y", "YES", "Y", "ok") for a in args)
            full = any(a in ("彻底", "全部", "所有", "彻底清空", "清空所有") for a in args)
            op_uin = await self._get_uin(event)
            # 未带「确认」只做预览，防止手滑
            if not confirmed:
                cnt, total = await self.db.get_group_balance_summary(gid)
                members = await self.db.count_active_members(gid)
                _nl = "\n"
                lines = [
                    "清空预存 · 需要二次确认",
                    "━━━━━━━━━━━━━━━━━━",
                    f"用户数：{cnt} 人 ｜ 预存合计：{total:g} {unit}",
                    f"有效会员卡：{members} 张（本操作不清会员卡，需清理请用「取消会员卡 全部」）",
                    "影响：所有用户预存归零；账单、积分、会员卡、用户档案保留",
                    "━━━━━━━━━━━━━━━━━━",
                    "确认执行请发送：清空预存 确认",
                    "如需连账单/积分/会员卡/群配置一起删除：清空预存 彻底 确认",
                    "数据清空后无法恢复，请谨慎操作",
                ]
                yield event.plain_result(_nl.join(lines))
                try: event.stop_event()
                except: pass
                return
            # 彻底清空（仅管理员）
            if full:
                items = await self.db.clear_group_all(gid)
                await self.db.add_operation_log(gid, op_uin, "清空预存", "全部", 0, f"彻底清空 {items} 项")
                yield event.plain_result(
                    f"已彻底清空本群预存数据（共 {items} 项：预存/账单/积分/会员卡/赠送/等级/卡价/功能开关）" + "\n" +
                    "群绑定已保留，群授权已解除，如需继续使用请联系管理员重新授权"
                )
                try: event.stop_event()
                except: pass
                return
            # 普通清空：预存归零
            cnt, total = await self.db.clear_group_balances(gid)
            if not cnt:
                yield event.plain_result("本群暂无预存记录，无需清空")
                try: event.stop_event()
                except: pass
                return
            await self.db.add_operation_log(gid, op_uin, "清空预存", "全部", total, f"共{cnt}人 原合计{total:g}")
            yield event.plain_result(f"已清空本群全部预存：{cnt} 位用户预存归零，原预存合计 {total:g} {unit}")
            try: event.stop_event()
            except: pass
            return

        # ===== 卡密系统（私聊专用）=====
        # 生成卡密（私聊，代理/管理员；代理只能生成自己所在群的卡密）
        if cmd in ("生成卡密", "生成卡"):
            gid = str(event.get_group_id())
            if gid and gid != "None":
                yield event.plain_result("生成卡密请在私聊使用，避免卡密在群里暴露！\n私聊格式: 生成卡密 群号 张数 金额")
                return
            uin = await self._get_uin(event)
            is_admin = await self._is_admin(event)
            # 管理员，或任意群的代理（代理具体能生成哪个群，下面按群校验）
            if not is_admin and not await self.db.get_agent_groups(uin):
                yield event.plain_result("只有管理员或代理才能生成卡密")
                return
            # 两种写法：
            #   生成卡密 群号 张数 金额   → 绑定卡（只能在该群充值）
            #   生成卡密 张数 金额        → 通用卡（哪个群充就充到哪个群，仅管理员）
            if len(parts) == 4:
                number = parts[1].strip()
                try:
                    count = int(float(parts[2])); amount = _amt(parts[3])
                except:
                    yield event.plain_result("格式: 生成卡密 群号 张数 金额（例：生成卡密 88888 10 100）\n也可不加群号生成通用卡：生成卡密 10 100")
                    return
            elif len(parts) == 3:
                number = ""
                if not is_admin:
                    yield event.plain_result("通用卡密只有管理员能生成；代理请指定自己代理的群号")
                    return
                try:
                    count = int(float(parts[1])); amount = _amt(parts[2])
                except:
                    yield event.plain_result("格式: 生成卡密 张数 金额（例：生成卡密 10 100）")
                    return
            else:
                yield event.plain_result("格式: 生成卡密 群号 张数 金额（例：生成卡密 88888 10 100）\n也可不加群号生成通用卡：生成卡密 10 100")
                return
            if count <= 0 or count > 100:
                yield event.plain_result("张数需在 1~100 之间")
                return
            if amount <= 0:
                yield event.plain_result("金额必须大于0")
                return
            # 根据群号找群 openid（不加群号=通用卡）
            if number:
                target_gid = await self.db.get_group_openid_by_number(number)
                if not target_gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定，请先让该群绑定群号")
                    return
                if not is_admin:
                    agent_groups = await self.db.get_agent_groups(uin)
                    if target_gid not in agent_groups:
                        yield event.plain_result("你只能为自己代理的群生成卡密（可用「查卡密 群号」确认自己代理了哪些群）")
                        return
            else:
                target_gid = ""   # 通用卡：不绑群
            # 卡密位数：从配置读取（默认12）
            try:
                clen = int(float(self.config.get("card_code_length", 12) or 12))
            except:
                clen = 12
            if clen < 4:
                clen = 4
            if clen > 64:
                clen = 64
            codes = await self.db.create_cards(target_gid, count, amount, uin, clen)
            where = f"群 {number}" if number else "通用（不限群）"
            await self.db.add_operation_log(target_gid or "-", uin, "生成卡密", uin, amount, f"{where} {count}张")
            tips = "用户在群里发「充值 卡密」即可充到本群" if number else "通用卡：用户在任意群发「充值 卡密」，就充到那个群并加到本人预存"
            yield event.plain_result(
                f"已生成 {count} 张卡密（{where}，每张 {amount:g} 元，{clen}位）\n"
                + "\n".join(f"  {c}" for c in codes[:20])
                + (f"\n…共{count}张" if count > 20 else "")
                + "\n" + tips
            )
            try: event.stop_event()
            except: pass
            return

        # 生成授权卡密（私聊，代理/管理员；用卡密给群加授权天数）
        if cmd in ("生成授权卡密", "生成授权卡", "授权卡生成"):
            gid = str(event.get_group_id())
            if gid and gid != "None":
                yield event.plain_result("生成授权卡密请在私聊使用！\n私聊格式: 生成授权卡密 群号 张数 天数")
                return
            uin = await self._get_uin(event)
            is_admin = await self._is_admin(event)
            if not is_admin and not await self.db.get_agent_groups(uin):
                yield event.plain_result("只有管理员或代理才能生成卡密")
                return
            # 两种写法：
            #   生成授权卡密 群号 张数 天数   → 绑定卡（只能在该群用）
            #   生成授权卡密 张数 天数        → 通用卡（哪个群充就加哪个群，仅管理员可生成）
            if len(parts) == 4:
                number = parts[1].strip()
                try:
                    count = int(float(parts[2])); days = int(float(parts[3]))
                except:
                    yield event.plain_result("格式: 生成授权卡密 群号 张数 天数（例：生成授权卡密 88888 5 30）\n也可不加群号生成通用卡：生成授权卡密 5 30")
                    return
            elif len(parts) == 3:
                number = ""
                if not is_admin:
                    yield event.plain_result("通用授权卡只有管理员能生成；代理请指定自己代理的群号")
                    return
                try:
                    count = int(float(parts[1])); days = int(float(parts[2]))
                except:
                    yield event.plain_result("格式: 生成授权卡密 张数 天数（例：生成授权卡密 5 30）")
                    return
            else:
                yield event.plain_result("格式: 生成授权卡密 群号 张数 天数（例：生成授权卡密 88888 5 30）\n也可不加群号生成通用卡：生成授权卡密 5 30")
                return
            if count <= 0 or count > 100:
                yield event.plain_result("张数需在 1~100 之间")
                return
            if days <= 0 or days > 3650:
                yield event.plain_result("天数需在 1~3650 之间")
                return
            if number:
                target_gid = await self.db.get_group_openid_by_number(number)
                if not target_gid:
                    yield event.plain_result(f"未找到群号 {number} 的绑定，请先让该群绑定群号")
                    return
                if not is_admin:
                    if target_gid not in await self.db.get_agent_groups(uin):
                        yield event.plain_result("你只能为自己代理的群生成卡密")
                        return
            else:
                target_gid = ""   # 通用卡：不绑群
            try:
                clen = int(float(self.config.get("card_code_length", 12) or 12))
            except:
                clen = 12
            clen = max(4, min(clen, 64))
            codes = await self.db.create_cards(target_gid, count, 0, uin, clen, ctype="auth", days=days)
            where = f"群 {number}" if number else "通用（不限群）"
            await self.db.add_operation_log(target_gid or "-", uin, "生成授权卡密", uin, 0, f"{where} {count}张 {days}天")
            tips = "用户在群里发「充值 卡密」即可为本群增加授权天数" if number else "通用卡：用户在任意群发「充值 卡密」，就给那个群加授权天数"
            yield event.plain_result(
                f"已生成 {count} 张授权卡密（{where}，每张 {days} 天，{clen}位）\n"
                + "\n".join(f"  {c}" for c in codes[:20])
                + (f"\n…共{count}张" if count > 20 else "")
                + "\n" + tips
            )
            try: event.stop_event()
            except: pass
            return

        # 充值卡密（群里+私聊都可用）
        if cmd in ("充值", "充卡", "充值卡"):
            gid = str(event.get_group_id())
            in_group = gid and gid != "None"
            if len(parts) < 2:
                yield event.plain_result("格式: 充值 卡密（例：充值 ABC123DEF456）")
                return
            code = parts[1].strip()
            info = await self.db.get_card_info(code)
            if not info:
                yield event.plain_result("卡密不存在，请检查是否输入正确")
                return
            if info["used"] == 1:
                yield event.plain_result("这张卡密已被使用过了")
                return
            # 充值目标群：群里=当前群，私聊=卡密所属群
            card_gid = info.get("group_id") or ""
            universal = (card_gid == "")
            if in_group:
                target_gid = gid
            else:
                if universal:
                    yield event.plain_result("这张是通用卡密，请在群里发「充值 卡密」使用")
                    return
                target_gid = card_gid
            # 群里充值时校验卡密属于当前群（通用卡不校验）
            if in_group and card_gid and card_gid != gid:
                yield event.plain_result("这张卡密不属于本群，请在对应的群或私聊使用")
                return
            number = await self.db.get_group_number_by_openid(target_gid)
            uin = await self._get_uin(event)
            if await self.db.is_banned(target_gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            # 未绑定群号的群，不允许用卡密（授权 / 预存都不行），且不消耗卡密
            if not number:
                yield event.plain_result("本群未绑定群号，无法使用卡密。请先在本群发「绑定群 群号」完成绑定，再充值（卡密不会被消耗）")
                return
            ok = await self.db.use_card(code, target_gid, uin)
            if not ok:
                yield event.plain_result("卡密使用失败（可能已被使用）")
                return
            ctype = (info.get("ctype") or "balance") if isinstance(info, dict) else "balance"
            if ctype == "auth":
                from datetime import datetime as _adt
                days = int(info.get("days") or 0)
                if days <= 0:
                    yield event.plain_result("这张授权卡密数据异常，请联系管理员")
                    return
                expire = await self.db.extend_auth(target_gid, days)
                await self.db.add_operation_log(target_gid, uin, "授权卡密充值", uin, 0, f"卡密{code[:8]}... 加{days}天")
                es = _adt.fromtimestamp(expire).strftime("%Y-%m-%d")
                yield event.plain_result(f"充值成功！已为群 {number or target_gid[:8]} 增加授权 {days} 天，到期时间：{es}")
                try: event.stop_event()
                except: pass
                return
            amt = info["amount"]
            nb = await self.db.add_balance(target_gid, uin, amt, uin, "卡密充值")
            await self.db.add_operation_log(target_gid, uin, "卡密充值", uin, amt, f"卡密{code[:8]}...")
            yield event.plain_result(f"充值成功！QQ {uin} 已为群 {number or target_gid[:8]} 充值 {amt:g} {unit}，当前预存：{nb:g} {unit}")
            try: event.stop_event()
            except: pass
            return

        # 查卡密（私聊，代理/管理员）
        if cmd in ("查卡密", "卡密列表"):
            gid = str(event.get_group_id())
            if gid and gid != "None":
                yield event.plain_result("查卡密请在私聊使用！\n私聊格式: 查卡密 群号")
                return
            uin = await self._get_uin(event)
            is_admin = await self._is_admin(event)
            if not is_admin and not await self.db.get_agent_groups(uin):
                yield event.plain_result("只有管理员或代理才能查看卡密")
                return
            if len(parts) < 2:
                yield event.plain_result("私聊格式: 查卡密 群号（例：查卡密 88888）\n查看通用卡：查卡密 通用")
                return
            number = parts[1].strip()
            # 查通用卡（未绑定群的授权卡）
            if number == "通用":
                if not is_admin:
                    yield event.plain_result("通用卡只有管理员能查看")
                    return
                cards = await self.db.list_cards_all_groups(50)
                if not cards:
                    yield event.plain_result("暂无通用卡密")
                    try: event.stop_event()
                    except: pass
                    return
                from datetime import datetime as _cdt2
                lines = [f"通用卡密（共{len(cards)}张，未绑定群）："]
                for c in cards:
                    status = "未用" if c["used"] == 0 else f"已用({c['used_by']})"
                    ts = _cdt2.fromtimestamp(c["created_at"]).strftime("%m-%d")
                    _face = (f"{int(c.get('days') or 0)}天授权" if (c.get("ctype") or "balance") == "auth" else f"{c['amount']:g}{unit}")
                    lines.append(f"  {c['code']} {_face} [{status}] {ts}")
                yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            target_gid = await self.db.get_group_openid_by_number(number)
            if not target_gid:
                yield event.plain_result(f"未找到群号 {number} 的绑定")
                return
            if not is_admin:
                agent_groups = await self.db.get_agent_groups(uin)
                if target_gid not in agent_groups:
                    yield event.plain_result("你只能查看自己代理的群的卡密")
                    return
            cards = await self.db.list_cards(target_gid, 20)
            stats = await self.db.count_cards(target_gid)
            if not cards:
                yield event.plain_result(f"群 {number} 暂无卡密（总数{stats['total']}）")
                try: event.stop_event()
                except: pass
                return
            lines = [f"群 {number} 卡密（总数{stats['total']}，未用{stats['unused']}，已用{stats['used']}）："]
            from datetime import datetime as _cdt
            for c in cards:
                status = "未用" if c["used"] == 0 else f"已用({c['used_by']})"
                ts = _cdt.fromtimestamp(c["created_at"]).strftime("%m-%d")
                _ct = (c.get("ctype") or "balance")
                _face = (f"{int(c.get('days') or 0)}天授权" if _ct == "auth" else f"{c['amount']:g}{unit}")
                lines.append(f"  {c['code']} {_face} [{status}] {ts}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 我的会员 / 查会员
        if cmd in ("我的会员", "查会员", "会员"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            # 查别人（代理/管理员）
            at_qqs = await self._get_at_qqs(event)
            target_uin = None
            if at_qqs and await self._can_manage(event):
                target_uin = at_qqs[0]
            elif await self._can_manage(event) and len(parts) >= 2:
                target_uin = parts[1].strip()
            if target_uin:
                card = await self.db.get_member_card(gid, target_uin)
                if card:
                    from datetime import datetime as _dt3
                    es = _dt3.fromtimestamp(card["expire_at"]).strftime("%Y-%m-%d")
                    mlevels = await self._member_levels(gid)
                    disc = self._level_discount(card["level"], mlevels)
                    left_days = max(0, (card["expire_at"] - int(time.time())) // 86400)
                    yield event.plain_result(f"用户 {target_uin} 的会员：{card['level']}（扣预存{disc*10:g}折），到期：{es}（剩余{left_days}天）")
                else:
                    yield event.plain_result(f"用户 {target_uin} 暂无有效会员")
                try: event.stop_event()
                except: pass
                return
            # 查自己
            uin = await self._get_uin(event)
            card = await self.db.get_member_card(gid, uin)
            if card:
                from datetime import datetime as _dt4
                es = _dt4.fromtimestamp(card["expire_at"]).strftime("%Y-%m-%d")
                mlevels = await self._member_levels(gid)
                disc = self._level_discount(card["level"], mlevels)
                left_days = max(0, (card["expire_at"] - int(time.time())) // 86400)
                yield event.plain_result(f"你的会员：{card['level']}（扣预存{disc*10:g}折），到期：{es}（剩余{left_days}天）")
            else:
                prices = await self.db.get_group_card_prices(gid)
                if prices:
                    lines = ["你还没有会员哦～ 本群月卡价格："]
                    for lv, pr in prices.items():
                        lines.append(f"  {lv}：{pr:g} 元/月")
                    lines.append("找管理员/代理办卡即可")
                    yield event.plain_result("\n".join(lines))
                else:
                    yield event.plain_result("你还没有会员哦～ 可以找管理员/代理办卡")
            try: event.stop_event()
            except: pass
            return

        # 会员列表（查看本群全部有效会员）
        if cmd in ("会员列表", "全部会员", "会员名单"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["member"]:
                yield event.plain_result("本群未开启会员卡功能，请联系管理员/代理开启")
                return
            members = await self.db.list_active_members(gid)
            if not members:
                yield event.plain_result("本群暂无有效会员")
                try: event.stop_event()
                except: pass
                return
            lines = [f"本群会员列表（共{len(members)}人）："]
            lines.append("━━━━━━━━━━━━━━━━━━")
            from datetime import datetime as _mdt
            mlevels = await self._member_levels(gid)
            now_ts = int(time.time())
            for i, m in enumerate(members, 1):
                es = _mdt.fromtimestamp(m["expire_at"]).strftime("%m-%d")
                disc = self._level_discount(m["level"], mlevels)
                left_days = max(0, (m["expire_at"] - now_ts) // 86400)
                lines.append(f"{i}. {m['uin']}  {m['level']}（{disc*10:g}折） 剩余{left_days}天")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 积分流水（所有人查自己，代理查别人）
        if cmd in ("积分流水", "积分记录", "查流水"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            uin = await self._get_uin(event)
            # 代理/管理员可查别人: @用户 或 QQ号
            at_qqs = await self._get_at_qqs(event)
            target = None
            if at_qqs and await self._can_manage(event):
                target = at_qqs[0]
            elif await self._can_manage(event) and len(parts) >= 2:
                target = parts[1].strip()
            if target:
                logs = await self.db.get_points_log(gid, target, 10)
                if not logs:
                    yield event.plain_result(f"用户 {target} 暂无积分流水")
                    try: event.stop_event()
                    except: pass
                    return
                lines = [f"用户 {target} 最近积分流水："]
                type_map = {"add": "获得", "deduct": "扣除"}
                for log in logs:
                    tp = type_map.get(log["type"], log["type"])
                    remark = f" ({log['remark']})" if log.get("remark") else ""
                    ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                    sign = "+" if log["type"] == "add" else "-"
                    lines.append(f"  {ts} {sign}{round(log['amount'], 2):g} 积分{tp}{remark}")
                yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            # 查自己
            logs = await self.db.get_points_log(gid, uin, 10)
            if not logs:
                yield event.plain_result("你暂无积分流水")
                try: event.stop_event()
                except: pass
                return
            lines = [f"你最近 {len(logs)} 条积分流水："]
            type_map = {"add": "获得", "deduct": "扣除"}
            for log in logs:
                tp = type_map.get(log["type"], log["type"])
                remark = f" ({log['remark']})" if log.get("remark") else ""
                ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                sign = "+" if log["type"] == "add" else "-"
                lines.append(f"  {ts} {sign}{round(log['amount'], 2):g} 积分{tp}{remark}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 查账单一个月 / 查账单一年（时间范围账单）
        if cmd in ("查账单一个月", "账单一个月") or cmd in ("查账单一年", "账单一年"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            # 封禁用户不能查账单
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            # 时间范围: 一个月=30天, 一年=365天
            days = 30 if "一个月" in cmd else 365
            since_ts = int(time.time()) - days * 24 * 3600
            type_map = {"add": "充值", "deduct": "消费"}
            label = "近30天" if days == 30 else "近一年"
            # 管理员/代理可查他人: @用户 或 查账单X QQ号
            at_qqs = await self._get_at_qqs(event)
            if at_qqs and await self._can_manage(event):
                for target in at_qqs:
                    logs = await self.db.get_bills_since(gid, target, since_ts)
                    if not logs:
                        yield event.plain_result(f"用户 {target} {label}暂无账单")
                        continue
                    lines = [f"用户 {target} {label}账单（{len(logs)}条）："]
                    for log in logs:
                        tp = type_map.get(log["type"], log["type"])
                        svc = f" ({log['service']})" if log.get("service") else ""
                        ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                        lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
                    yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            # 消息里含@但没识别到目标用户
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请输入QQ号或确保对方已绑定QQ")
                return
            # 管理员/代理按QQ号查别人
            if await self._can_manage(event) and len(parts) >= 2:
                target = parts[1].strip()
                logs = await self.db.get_bills_since(gid, target, since_ts)
                if not logs:
                    yield event.plain_result(f"用户 {target} {label}暂无账单")
                    try: event.stop_event()
                    except: pass
                    return
                lines = [f"用户 {target} {label}账单（{len(logs)}条）："]
                for log in logs:
                    tp = type_map.get(log["type"], log["type"])
                    svc = f" ({log['service']})" if log.get("service") else ""
                    ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                    lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
                yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            # 查自己
            logs = await self.db.get_bills_since(gid, uin, since_ts)
            if not logs:
                yield event.plain_result(f"你{label}暂无账单记录")
                try: event.stop_event()
                except: pass
                return
            lines = [f"你{label}账单（{len(logs)}条）："]
            for log in logs:
                tp = type_map.get(log["type"], log["type"])
                svc = f" ({log['service']})" if log.get("service") else ""
                ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 查账单 / 账单
        if cmd == "查账单" or cmd == "账单":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            # 封禁用户不能查账单
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            limit = 10
            for p in parts:
                if p.isdigit():
                    v = int(p)
                    if 1 <= v <= 50:
                        limit = v
                        break
            type_map = {"add": "充值", "deduct": "消费"}
            # 管理员/代理可查他人: @用户 或 查账单 QQ号 [条数]
            at_qqs = await self._get_at_qqs(event)
            if at_qqs and await self._can_manage(event):
                for target in at_qqs:
                    logs = await self.db.get_bills(gid, target, limit)
                    if not logs:
                        yield event.plain_result(f"用户 {target} 暂无账单")
                        continue
                    lines = [f"用户 {target} 最近 {len(logs)} 条账单："]
                    for log in logs:
                        tp = type_map.get(log["type"], log["type"])
                        svc = f" ({log['service']})" if log.get("service") else ""
                        ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                        lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
                    yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            # 消息里含@但没识别到目标用户
            if '@' in msg:
                yield event.plain_result("未识别到被@的用户，请输入QQ号（如：查账单 10001）或确保对方已绑定QQ")
                return
            if await self._can_manage(event) and len(parts) >= 2:
                target = parts[1].strip()
                logs = await self.db.get_bills(gid, target, limit)
                if not logs:
                    yield event.plain_result(f"用户 {target} 暂无账单")
                    try: event.stop_event()
                    except: pass
                    return
                lines = [f"用户 {target} 最近 {len(logs)} 条账单："]
                for log in logs:
                    tp = type_map.get(log["type"], log["type"])
                    svc = f" ({log['service']})" if log.get("service") else ""
                    ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                    lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
                yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            logs = await self.db.get_bills(gid, uin, limit)
            if not logs:
                yield event.plain_result("你暂无账单记录")
                try: event.stop_event()
                except: pass
                return
            lines = [f"你最近 {len(logs)} 条账单："]
            for log in logs:
                tp = type_map.get(log["type"], log["type"])
                svc = f" ({log['service']})" if log.get("service") else ""
                ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                lines.append(f"  #{log['id']} {ts} {tp} {round(log['amount'], 2)}{unit}{svc}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 设置赠送规则（代理/管理员，每个群独立）
        if cmd == "设置赠送":
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能设置赠送规则")
                return
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            parts_rule = msg[4:].strip()
            if not parts_rule:
                rules = await self.db.get_gift_rules(gid)
                if rules:
                    lines = ["当前赠送规则："]
                    for r in rules:
                        th = int(r["threshold"]) if r["threshold"] == int(r["threshold"]) else r["threshold"]
                        gf = int(r["gift"]) if r["gift"] == int(r["gift"]) else r["gift"]
                        lines.append(f"  存 {th} 送 {gf}")
                else:
                    lines = ["暂无赠送规则"]
                lines.append("")
                lines.append("格式: 设置赠送 存入金额 赠送金额")
                lines.append("例: 设置赠送 100 20 (存100送20)")
                lines.append("设置赠送 清空 - 清除所有规则")
                yield event.plain_result("\n".join(lines))
                try: event.stop_event()
                except: pass
                return
            if parts_rule == "清空":
                await self.db.clear_gift_rules(gid)
                yield event.plain_result("已清除本群所有赠送规则")
                try: event.stop_event()
                except: pass
                return
            nums = parts_rule.split()
            num_re = re.compile(r"\d+(?:\.\d+)?")
            if len(nums) != 2 or not num_re.fullmatch(nums[0]) or not num_re.fullmatch(nums[1]):
                yield event.plain_result("格式: 设置赠送 存入金额 赠送金额")
                return
            th, gf = float(nums[0]), float(nums[1])
            if th <= 0 or gf <= 0:
                yield event.plain_result("存入金额和赠送金额必须大于0")
                return
            await self.db.add_gift_rule(gid, th, gf)
            yield event.plain_result(f"已添加赠送规则: 存 {nums[0]} 送 {nums[1]}")
            try: event.stop_event()
            except: pass
            return

        # 删除赠送规则（代理/管理员）
        if cmd == "删除赠送":
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能删除赠送规则")
                return
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if len(parts) < 2:
                yield event.plain_result("格式: 删除赠送 存入金额")
                return
            threshold = parts[1]
            if not re.fullmatch(r"-?\d+(?:\.\d+)?", threshold):
                yield event.plain_result("请输入存入金额（数字）")
                return
            ok = await self.db.remove_gift_rule(gid, float(threshold))
            yield event.plain_result(f"已删除规则: 存 {threshold} 的赠送规则" if ok else f"未找到存 {threshold} 的赠送规则")
            try: event.stop_event()
            except: pass
            return

        # 查看赠送（代理/管理员）
        if cmd == "查看赠送":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能查看赠送规则")
                return
            rules = await self.db.get_gift_rules(gid)
            if not rules:
                yield event.plain_result("本群暂无赠送规则")
                try: event.stop_event()
                except: pass
                return
            lines = ["本群赠送规则："]
            for r in rules:
                th = int(r["threshold"]) if r["threshold"] == int(r["threshold"]) else r["threshold"]
                gf = int(r["gift"]) if r["gift"] == int(r["gift"]) else r["gift"]
                lines.append(f"  存 {th} 送 {gf}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 用前须知
        if cmd in ("用前须知", "须知"):
            notice = (self.config.get("notice_text") or "").strip()
            if not notice:
                notice = (
                    "【用前须知】\n"
                    "1. 本系统为预存管理系统，请在群内使用。\n"
                    "2. 首次使用请先在本群发送「绑定群 群号」绑定当前群（群里任何人都可以绑定）。\n"
                    "3. 绑定后需管理员授权（授权群/授权一个月/授权一年）方可使用。\n"
                    "4. 发送「菜单」或「帮助」查看功能列表。\n"
                    "5. 如有问题请联系管理员。"
                )
            yield event.plain_result(notice)
            try: event.stop_event()
            except: pass
            return

        # 菜单
        if cmd in ("菜单", "help", "帮助"):
            # 支持自定义菜单
            custom_menu = (self.config.get("menu_text") or "").strip()
            if custom_menu:
                yield event.plain_result(custom_menu)
                try: event.stop_event()
                except: pass
                return
            is_admin_user = await self._is_admin(event)
            is_agent_user = await self._is_agent(event) if str(event.get_group_id()) not in ("", "None") else False
            lines = ["菜单", "━━━━━━━━━━━━━━━━━━"]
            lines.append("【基础功能】所有人")
            lines.append("  绑定QQ QQ号 / 解绑QQ / 查绑定")
            lines.append("  绑定群 群号 / 查授权 / 查询当前绑定群")
            lines.append("  预存 / 查预存 [QQ号] / 扣预存 金额")
            lines.append("  充值 卡密（群里/私聊均可）")
            lines.append("  查账单 / 账单 [QQ号]")
            lines.append("  查账单一个月 / 查账单一年")
            lines.append("  我的统计 / 消费排行 / 积分排行")
            lines.append("  运行状态 / 系统状态")
            lines.append("  代理列表 / 查代理 [QQ号]")
            lines.append("  用前须知 / 须知 / 查看单位")
            lines.append("  菜单 / 帮助（查看本菜单）")
            lines.append("  查封禁 / 封禁列表 / 黑名单")
            lines.append("━━━━━━━━━━━━━━━━━━")
            lines.append("【会员专区】")
            lines.append("  我的会员 / 会员列表 / 查看等级 / 卡价")
            if is_agent_user or is_admin_user:
                lines.append("  办卡 QQ号 等级 [天数] / 续卡 QQ号 等级 [天数]")
                lines.append("  取消会员卡 QQ号 [或 @用户 / 全部]")
                lines.append("  查会员 [QQ号] / 设置卡价 等级 价格")
                lines.append("  设置等级 名称 折扣 / 删除等级 名称")
            lines.append("━━━━━━━━━━━━━━━━━━")
            lines.append("【积分专区】")
            lines.append("  签到 / 查积分 / 积分流水")
            if is_agent_user or is_admin_user:
                lines.append("  扣积分 QQ号 数量 / 加积分 QQ号 数量")
            lines.append("  设置积分比例 1:N / 设置签到积分 N / 查看积分配置")
            if is_agent_user or is_admin_user:
                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append("【代理功能】")
                lines.append("  加预存 QQ号 金额 / 加预存 @用户 金额")
                lines.append("  （@ 可以放指令前面：@张三 加预存 10；@ 多人时结果合并成一条消息）")
                lines.append("  扣预存 QQ号 金额 / 扣预存 @用户 金额")
                lines.append("  查预存 @用户 / 查账单 @用户 / 查预存全部")
                lines.append("  批量加预存 QQ号1 QQ号2 ... 金额")
                lines.append("  统计 / 操作日志 / 经营报表")
                lines.append("  生成卡密 / 生成授权卡密 / 查卡密（仅私聊）")
                lines.append("  设置赠送 存入 赠送 / 删除赠送 存入 / 查看赠送")
                lines.append("  开启积分 / 关闭积分 / 开启会员 / 关闭会员 / 查看功能")
                lines.append("  设置单位 单位名")
                lines.append("  清空预存 [确认] / 清空预存 彻底 确认（一键清空本群预存）")
                lines.append("  （旧称「余额」系列照旧可用：余额/查余额/加余额/扣余额）")
                lines.append("  解绑群（管理员任意群；代理只能解绑自己代理的群）")
            if is_admin_user:
                lines.append("━━━━━━━━━━━━━━━━━━")
                lines.append("【管理员功能】")
                lines.append("  授权群 群号 日期 / 授权一个月 群号 / 授权一年 群号")
                lines.append("  取消授权 [群号] / 授权列表")
                lines.append("  添加代理 QQ号 / 删除代理 QQ号")
                lines.append("  封禁 QQ号 / 解封 QQ号")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 消费排行（所有人，需本群授权）
        if cmd in ("消费排行", "消费榜", "排行"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            rank = await self.db.get_spend_rank(gid, 10)
            if not rank:
                yield event.plain_result("本群暂无消费记录")
                try: event.stop_event()
                except: pass
                return
            lines = ["本群消费排行 TOP10："]
            lines.append("━━━━━━━━━━━━━━━━━━")
            for i, (u, amt) in enumerate(rank, 1):
                medal = f"{i}."
                lines.append(f"{medal} {u}  {amt:g}{unit}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 积分排行（所有人，需开启积分）
        if cmd in ("积分排行", "积分榜"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            feats = await self.db.get_group_features(gid)
            if not feats["points"]:
                yield event.plain_result("本群未开启积分功能，请联系管理员/代理开启")
                return
            rank = await self.db.get_points_rank(gid, 10)
            if not rank:
                yield event.plain_result("本群暂无积分记录")
                try: event.stop_event()
                except: pass
                return
            lines = ["本群积分排行 TOP10："]
            lines.append("━━━━━━━━━━━━━━━━━━")
            for i, (u, pts) in enumerate(rank, 1):
                medal = f"{i}."
                lines.append(f"{medal} {u}  {pts:g}积分")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 运行状态（模板可配置）
        if cmd in ("运行状态", "系统状态"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            try:
                st = await self.db.get_system_status()
                start_ts = await self.db.get_start_time()
                total_users = await self.db.count_total_users()
            except Exception as e:
                yield event.plain_result(f"状态查询失败：{e}")
                return
            # 计算运行时长
            now_ts = int(time.time())
            uptime_sec = max(0, now_ts - start_ts)
            days, rem = divmod(uptime_sec, 86400)
            hours, rem = divmod(rem, 3600)
            mins = rem // 60
            if days > 0:
                uptime_txt = f"{days}天{hours}小时"
            elif hours > 0:
                uptime_txt = f"{hours}小时{mins}分钟"
            else:
                uptime_txt = f"{mins}分钟"
            # 渲染模板
            tpl = self.config.get("status_template") or "连接状态：{status}\n运行时长：{uptime}"
            rendered = tpl.format(
                status=st["status"],
                uptime=uptime_txt,
                users=total_users,
                unit=unit,
            )
            lines = ["运行状态", "━━━━━━━━━━━━━━━━━━", rendered, "━━━━━━━━━━━━━━━━━━"]
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

                # 统计
        if cmd == "统计":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能查看统计")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            stats = await self.db.get_group_stats(gid)
            yield event.plain_result(
                f"本群统计\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"总充值: {stats['total_add']}元\n"
                f"总消费: {stats['total_deduct']}元\n"
                f"当前总预存: {stats['total_balance']}元\n"
                f"用户数: {stats['user_count']}人"
            )
            try: event.stop_event()
            except: pass
            return

        # 经营报表（代理/管理员，每群独立）
        if cmd in ("经营报表", "报表"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能查看经营报表")
                return
            # 时间范围：默认本月，支持 上月
            now = datetime.now()
            if len(parts) > 1 and parts[1] in ("上月", "上个月"):
                # 上个月
                first_this = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                last_month_end = first_this - timedelta(seconds=1)
                start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                end = last_month_end
                label = f"{start.strftime('%Y-%m')}"
            else:
                start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                end = int(time.time())
                label = f"{now.strftime('%Y-%m')}"
            start_ts = int(start.timestamp()) if isinstance(start, datetime) else int(start)
            end_ts = int(end) if not isinstance(end, datetime) else int(end.timestamp())
            r = await self.db.get_business_report(gid, start_ts, end_ts)
            lines = [
                f"本群经营报表（{label}）",
                "━━━━━━━━━━━━━━━━━━",
                f"充值收入",
                f"  充值总额：{r['add_sum']:g} 元（{r['add_cnt']}笔）",
                f"  其中卡密：{r['card_sum']:g} 元（{r['card_cnt']}张）",
                f"  赠送支出：{r['gift_sum']:g} 元",
                f"消费支出",
                f"  消费总额：{r['deduct_sum']:g} 元（{r['deduct_cnt']}笔）",
                f"用户数据",
                f"  用户总数：{r['total_users']} 人（有预存{r['active_users']}人）",
                f"  本月新增：{r['new_users']} 人",
                f"会员数据",
                f"  当前会员：{r['member_total']} 人",
                f"  本月办/续卡：{r['member_new']} 人",
                f"积分数据",
                f"  积分发放：{r['pts_sum']:g} 分（{r['pts_cnt']}笔）",
                f"  其中消费送：{r['pts_spend']:g} 分",
                "━━━━━━━━━━━━━━━━━━",
                f"充值-赠送后：{round(r['add_sum'] - r['gift_sum'], 2):g} 元",
            ]
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 我的统计
        if cmd == "我的统计":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            uin = await self._get_uin(event)
            # 封禁用户不能查看统计
            if await self.db.is_banned(gid, uin, self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            stats = await self.db.get_user_stats(gid, uin)
            bal = await self.db.get_balance(gid, uin)
            yield event.plain_result(
                f"你的统计\n"
                f"━━━━━━━━━━━━━━━━━━\n"
                f"总充值: {stats['total_add']}元\n"
                f"总消费: {stats['total_deduct']}元\n"
                f"当前预存: {bal}元"
            )
            try: event.stop_event()
            except: pass
            return

        # 操作日志（管理员/代理）
        if cmd == "操作日志":
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能查看操作日志")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            limit = 20
            for p in parts:
                if p.isdigit() and 1 <= int(p) <= 50:
                    limit = int(p)
                    break
            logs = await self.db.get_operation_logs(gid, limit)
            if not logs:
                yield event.plain_result("暂无操作日志")
                try: event.stop_event()
                except: pass
                return
            lines = [f"操作日志（最近{len(logs)}条）："]
            for log in logs:
                ts = datetime.fromtimestamp(log["created_at"]).strftime("%m-%d %H:%M")
                amt = f" {round(log['amount'], 2)}{unit}" if log["amount"] else ""
                detail = f" ({log['detail']})" if log.get("detail") else ""
                lines.append(f"  {ts} {log['operator_qq']} {log['action']} {log['target_qq']}{amt}{detail}")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 批量加预存（管理员/代理）
        if cmd in ("批量加预存", "批量加余额"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            if not await self._can_manage(event):
                yield event.plain_result("只有管理员或代理才能批量加预存")
                return
            if not await self._check_auth(event):
                yield event.plain_result(await self._auth_fail_reason(event))
                return
            # 操作者被封禁则不允许操作
            if await self.db.is_banned(gid, await self._get_uin(event), self._sid(event)):
                yield event.plain_result("你已被封禁，无法使用预存功能")
                return
            if len(parts) < 3:
                yield event.plain_result("格式: 批量加预存 QQ号1 QQ号2 ... 金额")
                return
            try:
                amt = _amt(parts[-1])
            except:
                yield event.plain_result("最后一个参数必须是金额（数字）")
                return
            if amt <= 0:
                yield event.plain_result("金额必须大于0")
                return
            targets = [p.strip() for p in parts[1:-1] if p.strip().isdigit()]
            if not targets:
                yield event.plain_result("请提供至少一个QQ号")
                return
            # 过滤被封禁用户
            valid_targets = []
            for t in targets:
                if not await self._is_target_banned(gid, t):
                    valid_targets.append(t)
            if not valid_targets:
                yield event.plain_result("所有目标用户均被封禁，无法批量加预存")
                return
            targets = valid_targets
            gift, _gift_rule = await self.db.get_best_gift(gid, amt)
            total_add = round(amt + gift, 2) if gift > 0 else round(amt, 2)
            for target in targets:
                nb = await self.db.add_balance(gid, target, total_add, await self._get_uin(event), f"批量充值{round(amt, 2)}送{round(gift, 2)}" if gift > 0 else "批量充值")
                await self.db.add_operation_log(gid, await self._get_uin(event), "批量加预存", target, total_add)
            if gift > 0:
                yield event.plain_result(f"已为 {len(targets)} 人各加 {round(amt, 2)} {unit}(每人赠送 {round(gift, 2)} {unit})")
            else:
                yield event.plain_result(f"已为 {len(targets)} 人各加 {round(amt, 2)} {unit}")
            try: event.stop_event()
            except: pass
            return

        # 封禁（管理员）
        if cmd == "封禁":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能封禁用户")
                return
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            qq = parts[1] if len(parts) > 1 else ""
            if not qq:
                yield event.plain_result("格式: 封禁 QQ号")
                return
            qq = qq.strip()
            # 查该QQ绑定的原始标识（openid），记录后换绑定也无法绕过
            target_origin = await self.db.is_qq_bound(qq)
            await self.db.ban_user(gid, qq, await self._get_uin(event), target_origin or "")
            if target_origin:
                yield event.plain_result(f"已全局封禁用户 {qq}（绑定身份已记录，换绑定也无法绕过）")
            else:
                yield event.plain_result(f"已全局封禁用户 {qq}（所有群生效）")
            try: event.stop_event()
            except: pass
            return

        # 解封（管理员）
        if cmd == "解封":
            if not await self._is_admin(event):
                yield event.plain_result("只有管理员才能解封用户")
                return
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            qq = parts[1] if len(parts) > 1 else ""
            if not qq:
                yield event.plain_result("格式: 解封 QQ号")
                return
            ok = await self.db.unban_user(gid, qq.strip())
            yield event.plain_result(f"已解封用户 {qq}（全局解除）" if ok else f"用户 {qq} 未被封禁")
            try: event.stop_event()
            except: pass
            return

        # 查封禁列表（所有人可看）
        if cmd in ("查封禁", "封禁列表", "黑名单"):
            banned = await self.db.list_banned_users()
            if not banned:
                yield event.plain_result("暂无被封禁的用户")
                try: event.stop_event()
                except: pass
                return
            lines = [f"全局封禁列表（共{len(banned)}人）："]
            from datetime import datetime as _bd
            for i, b in enumerate(banned, 1):
                ts = _bd.fromtimestamp(b["created_at"]).strftime("%Y-%m-%d")
                # ID = 原始标识（openid）或原封禁QQ；当前绑定QQ = 最新绑定
                bid = b.get("origin_id") or b["uin"]
                cur_qq = b.get("current_qq") or b["uin"]
                lines.append(f"{i}. ID:{bid} 当前QQ:{cur_qq}（{b['banned_by']}封  {ts}）")
            yield event.plain_result("\n".join(lines))
            try: event.stop_event()
            except: pass
            return

        # 查授权 / 查询当前绑定群 / 查询QQ群号
        if cmd in ("查授权", "查询当前绑定群", "查询QQ群号"):
            gid = str(event.get_group_id())
            if not gid or gid == "None":
                yield event.plain_result("请在群内使用")
                return
            info = await self.db.get_group_auth(gid)
            # openid -> 真实QQ群号（未绑定则显示openid兜底）
            number = await self.db.get_group_number_by_openid(gid)
            display = number if number else gid
            if not info or info["status"] != "active" or info["expire_at"] <= int(time.time()):
                yield event.plain_result(f"群号 {display} 未授权或已过期")
                return
            yield event.plain_result(f"群号 {display} 授权有效，到期时间：{datetime.fromtimestamp(info['expire_at']).strftime('%Y-%m-%d')}")
            try: event.stop_event()
            except: pass
            return
