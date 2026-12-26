import os
import time
import aiosqlite

DB_DIR = os.path.join("data", "plugin_data", "astrbot_plugin_yucun")
DB_PATH = os.path.join(DB_DIR, "yucun.db")

class YucunDB:
    def __init__(self):
        os.makedirs(DB_DIR, exist_ok=True)
        self._conn = None

    async def _get_conn(self):
        if self._conn is None:
            self._conn = await aiosqlite.connect(DB_PATH)
            self._conn.row_factory = aiosqlite.Row
            await self._conn.execute("PRAGMA journal_mode=WAL")
            await self._init_tables()
        return self._conn

    async def _init_tables(self):
        conn = await self._get_conn()
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_bind (
            group_openid TEXT PRIMARY KEY,
            group_number TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_auth (
            group_id TEXT PRIMARY KEY,
            expire_at INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'active',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS openid_bind (
            openid TEXT PRIMARY KEY,
            qq TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_agents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            agent_qq TEXT NOT NULL,
            added_by TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(group_id, agent_qq)
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS balances (
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            balance REAL NOT NULL DEFAULT 0.0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (group_id, uin)
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS bill_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            service TEXT DEFAULT '',
            operator_uin TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_bill_log ON bill_log(group_id, uin, created_at)")
        await conn.execute("""CREATE TABLE IF NOT EXISTS admin_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_qq TEXT NOT NULL UNIQUE,
            added_by TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS operation_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            operator_qq TEXT NOT NULL,
            action TEXT NOT NULL,
            target_qq TEXT NOT NULL,
            amount REAL DEFAULT 0,
            detail TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS gift_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            threshold REAL NOT NULL,
            gift_amount REAL NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        # 全局封禁表（uin 全局唯一，跨群生效；origin_id 记录原始标识防止换绑定绕过）
        await conn.execute("""CREATE TABLE IF NOT EXISTS banned_users (
            group_id TEXT DEFAULT '',
            uin TEXT NOT NULL,
            origin_id TEXT DEFAULT '',
            banned_by TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY (uin)
        )""")
        # 积分表（群+用户 维度）
        await conn.execute("""CREATE TABLE IF NOT EXISTS points (
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            points REAL NOT NULL DEFAULT 0.0,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (group_id, uin)
        )""")
        # 签到记录表（防重复签到）
        await conn.execute("""CREATE TABLE IF NOT EXISTS signin_records (
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            last_sign_date TEXT NOT NULL,
            total_days INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (group_id, uin)
        )""")
        # 积分流水表
        await conn.execute("""CREATE TABLE IF NOT EXISTS points_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            type TEXT NOT NULL,
            amount REAL NOT NULL,
            operator_uin TEXT NOT NULL,
            remark TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_points_log ON points_log(group_id, uin, created_at)")
        # 群积分配置表（每群独立的积分比例/签到积分）
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_points_config (
            group_id TEXT PRIMARY KEY,
            consume_ratio REAL,
            sign_points REAL,
            updated_at INTEGER NOT NULL
        )""")
        # 会员卡表（每群+用户 一张卡）
        await conn.execute("""CREATE TABLE IF NOT EXISTS member_cards (
            group_id TEXT NOT NULL,
            uin TEXT NOT NULL,
            level TEXT NOT NULL,
            expire_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            PRIMARY KEY (group_id, uin)
        )""")
        # 群会员卡价格表（每群独立）
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_card_prices (
            group_id TEXT PRIMARY KEY,
            prices TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )""")
        # 群功能开关表（积分/会员卡 每群独立开关，默认关闭）
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_feature_switches (
            group_id TEXT PRIMARY KEY,
            points_enabled INTEGER NOT NULL DEFAULT 0,
            member_enabled INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        )""")
        # 群等级配置表（每群独立的等级名称+折扣，JSON）
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_level_config (
            group_id TEXT PRIMARY KEY,
            levels TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )""")
        # 卡密表（每群独立）
        await conn.execute("""CREATE TABLE IF NOT EXISTS cards (
            code TEXT PRIMARY KEY,
            group_id TEXT NOT NULL,
            amount REAL NOT NULL,
            used INTEGER NOT NULL DEFAULT 0,
            used_by TEXT DEFAULT '',
            used_at INTEGER DEFAULT 0,
            created_by TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_cards_group ON cards(group_id)")
        # 兼容旧库：给 cards 增加 类型/天数（授权卡密用）
        for _ddl in ("ALTER TABLE cards ADD COLUMN ctype TEXT DEFAULT 'balance'",
                     "ALTER TABLE cards ADD COLUMN days INTEGER DEFAULT 0"):
            try:
                await conn.execute(_ddl)
            except Exception:
                pass
        # 群单位配置表（每群独立预存单位）
        await conn.execute("""CREATE TABLE IF NOT EXISTS group_units (
            group_id TEXT PRIMARY KEY,
            unit TEXT NOT NULL DEFAULT '元',
            updated_at INTEGER NOT NULL
        )""")
        # 系统状态表（记录首次启动时间）
        await conn.execute("""CREATE TABLE IF NOT EXISTS system_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at INTEGER NOT NULL
        )""")
        # ===== 自动迁移：给旧表补新增列 =====
        await self._migrate(conn)
        await conn.commit()

    async def _migrate(self, conn):
        """检查旧表是否缺少新增列，缺少则 ALTER TABLE 补上"""
        migrations = [
            ("banned_users", "origin_id", "TEXT DEFAULT ''"),
        ]
        for tbl, col, col_def in migrations:
            try:
                cur = await conn.execute(f"PRAGMA table_info({tbl})")
                rows = await cur.fetchall()
                cols = [r[1] for r in rows]
                if col not in cols:
                    await conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {col_def}")
            except Exception:
                pass

    # 绑定群号
    async def bind_group_number(self, group_openid, group_number):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT OR REPLACE INTO group_bind (group_openid, group_number, created_at) VALUES (?,?,?)",
            (group_openid, group_number, now)
        )
        await conn.commit()

    async def get_group_openid_by_number(self, group_number):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT group_openid FROM group_bind WHERE group_number=?", (str(group_number),))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def unbind_group_number(self, group_openid):
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM group_bind WHERE group_openid=?", (group_openid,))
        await conn.commit()
        return cur.rowcount > 0

    async def get_group_number_by_openid(self, group_openid):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT group_number FROM group_bind WHERE group_openid=?", (group_openid,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    # 授权
    async def set_group_auth(self, group_id, expire_at):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT OR REPLACE INTO group_auth (group_id, expire_at, status, created_at, updated_at) VALUES (?,?,'active',?,?)",
            (group_id, expire_at, now, now)
        )
        await conn.commit()

    async def check_group_auth(self, group_id):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT expire_at, status FROM group_auth WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return False
        if row["status"] != "active":
            return False
        if row["expire_at"] <= int(time.time()):
            return False
        return True

    async def get_group_auth(self, group_id):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM group_auth WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def remove_group_auth(self, group_id):
        conn = await self._get_conn()
        await conn.execute("DELETE FROM group_auth WHERE group_id=?", (group_id,))
        await conn.commit()

    async def list_group_auths(self):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM group_auth ORDER BY group_id")
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # 绑定QQ
    async def bind_openid(self, openid, qq):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute("INSERT OR REPLACE INTO openid_bind (openid, qq, created_at) VALUES (?,?,?)", (openid, qq, now))
        await conn.commit()

    async def get_qq_by_openid(self, openid):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT qq FROM openid_bind WHERE openid=?", (openid,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def is_qq_bound(self, qq):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT openid FROM openid_bind WHERE qq=?", (qq,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def unbind_openid(self, openid):
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM openid_bind WHERE openid=?", (openid,))
        await conn.commit()
        return cur.rowcount > 0

    # 代理管理
    async def add_agent(self, group_id, agent_qq, added_by, max_agents=5):
        """添加代理，返回 'ok' / 'exists' / 'limit'（max_agents<=0 表示不限制）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT 1 FROM group_agents WHERE group_id=? AND agent_qq=?", (group_id, agent_qq))
        if await cur.fetchone():
            return "exists"
        if max_agents and max_agents > 0:
            cur = await conn.execute("SELECT COUNT(*) FROM group_agents WHERE group_id=?", (group_id,))
            row = await cur.fetchone()
            if row and row[0] >= max_agents:
                return "limit"
        now = int(time.time())
        await conn.execute(
            "INSERT OR IGNORE INTO group_agents (group_id, agent_qq, added_by, created_at) VALUES (?,?,?,?)",
            (group_id, agent_qq, added_by, now)
        )
        await conn.commit()
        return "ok"

    async def remove_agent(self, group_id, agent_qq):
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM group_agents WHERE group_id=? AND agent_qq=?", (group_id, agent_qq))
        await conn.commit()
        return cur.rowcount > 0

    async def get_agents(self, group_id):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT agent_qq FROM group_agents WHERE group_id=? ORDER BY created_at", (group_id,))
        rows = await cur.fetchall()
        return [str(r[0]) for r in rows]

    async def is_agent(self, group_id, agent_qq):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT 1 FROM group_agents WHERE group_id=? AND agent_qq=?", (group_id, agent_qq))
        return await cur.fetchone() is not None

    async def get_agent_groups(self, agent_qq):
        """查询用户是哪些群的代理（返回 group_id 列表）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT group_id FROM group_agents WHERE agent_qq=? ORDER BY created_at", (agent_qq,))
        rows = await cur.fetchall()
        return [str(r[0]) for r in rows]

    async def get_group_number(self, group_id):
        """获取群绑定号（别名，兼容）"""
        return await self.get_group_number_by_openid(group_id)

    # ===== 群预存单位 =====
    async def get_group_unit(self, group_id):
        """获取群预存单位，无配置返回 None"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT unit FROM group_units WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        return str(row[0]) if row else None

    async def set_group_unit(self, group_id, unit):
        """设置群预存单位"""
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_units (group_id, unit, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET unit=?, updated_at=?",
            (group_id, unit, now, unit, now)
        )
        await conn.commit()

    # 预存
    async def get_balance(self, group_id, uin):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT balance FROM balances WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        return round(row[0], 2) if row else 0.0

    async def add_balance(self, group_id, uin, amount, operator_uin="", service=""):
        amount = round(float(amount), 2)
        if amount <= 0:
            return await self.get_balance(group_id, uin)
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO balances (group_id, uin, balance, updated_at) VALUES (?,?,?,?) ON CONFLICT(group_id,uin) DO UPDATE SET balance=balance+?, updated_at=?",
            (group_id, uin, amount, now, amount, now)
        )
        await conn.commit()
        await self._add_bill(group_id, uin, "add", amount, service, operator_uin)
        # 读取时已 round，这里直接返回干净的预存
        return await self.get_balance(group_id, uin)

    async def deduct_balance(self, group_id, uin, amount, operator_uin="", service=""):
        amount = round(float(amount), 2)
        if amount <= 0:
            return False, 0.0
        conn = await self._get_conn()
        now = int(time.time())
        # 原子扣款: 预存足够才扣（WHERE balance >= ?），避免并发超扣
        # 先 round 预存再比较，消除浮点累加误差（如 9.8999999999 < 9.9 误判）
        cur = await conn.execute(
            "UPDATE balances SET balance=round(balance-?, 2), updated_at=? "
            "WHERE group_id=? AND uin=? AND round(balance, 2)>=?",
            (amount, now, group_id, uin, amount)
        )
        await conn.commit()
        if cur.rowcount == 0:
            # 可能是预存不足或记录不存在
            return False, 0.0
        await self._add_bill(group_id, uin, "deduct", amount, service, operator_uin)
        return True, await self.get_balance(group_id, uin)

    async def _add_bill(self, group_id, uin, type_, amount, service, operator_uin):
        amount = round(float(amount), 2)
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO bill_log (group_id, uin, type, amount, service, operator_uin, created_at) VALUES (?,?,?,?,?,?,?)",
            (group_id, uin, type_, amount, service, operator_uin, now)
        )
        await conn.commit()

    async def get_bills(self, group_id, uin="", limit=10):
        conn = await self._get_conn()
        if uin:
            cur = await conn.execute("SELECT * FROM bill_log WHERE group_id=? AND uin=? ORDER BY created_at DESC LIMIT ?", (group_id, uin, limit))
        else:
            cur = await conn.execute("SELECT * FROM bill_log WHERE group_id=? ORDER BY created_at DESC LIMIT ?", (group_id, limit))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_bills_since(self, group_id, uin, since_ts, limit=500):
        """按时间范围查账单（since_ts 为起始时间戳）"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT * FROM bill_log WHERE group_id=? AND uin=? AND created_at>=? ORDER BY created_at DESC LIMIT ?",
            (group_id, uin, since_ts, limit)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_all_balances(self, group_id):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT uin, balance FROM balances WHERE group_id=? ORDER BY balance DESC", (group_id,))
        rows = await cur.fetchall()
        return [(str(r[0]), round(r[1], 2)) for r in rows]

    # 动态管理员
    async def add_admin(self, qq, added_by):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute("INSERT OR IGNORE INTO admin_list (admin_qq, added_by, created_at) VALUES (?,?,?)", (qq, added_by, now))
        await conn.commit()

    async def remove_admin(self, qq):
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM admin_list WHERE admin_qq=?", (qq,))
        await conn.commit()
        return cur.rowcount > 0

    async def list_admins(self):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT admin_qq FROM admin_list ORDER BY created_at")
        rows = await cur.fetchall()
        return [str(r[0]) for r in rows]

    async def is_dynamic_admin(self, qq):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT 1 FROM admin_list WHERE admin_qq=?", (qq,))
        return await cur.fetchone() is not None

    # 操作日志
    async def add_operation_log(self, group_id, operator_qq, action, target_qq, amount=0, detail=""):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO operation_log (group_id, operator_qq, action, target_qq, amount, detail, created_at) VALUES (?,?,?,?,?,?,?)",
            (group_id, operator_qq, action, target_qq, amount, detail, now)
        )
        await conn.commit()

    async def get_operation_logs(self, group_id, limit=20):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM operation_log WHERE group_id=? ORDER BY created_at DESC LIMIT ?", (group_id, limit))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # 统计
    async def get_group_stats(self, group_id):
        conn = await self._get_conn()
        # 总充值
        cur = await conn.execute("SELECT COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND type='add'", (group_id,))
        total_add = (await cur.fetchone())[0]
        # 总消费
        cur = await conn.execute("SELECT COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND type='deduct'", (group_id,))
        total_deduct = (await cur.fetchone())[0]
        # 当前总预存
        cur = await conn.execute("SELECT COALESCE(SUM(balance),0) FROM balances WHERE group_id=?", (group_id,))
        total_balance = (await cur.fetchone())[0]
        # 用户数
        cur = await conn.execute("SELECT COUNT(*) FROM balances WHERE group_id=?", (group_id,))
        user_count = (await cur.fetchone())[0]
        return {
            "total_add": round(total_add, 2),
            "total_deduct": round(total_deduct, 2),
            "total_balance": round(total_balance, 2),
            "user_count": user_count
        }

    async def get_user_stats(self, group_id, uin):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND uin=? AND type='add'", (group_id, uin))
        total_add = (await cur.fetchone())[0]
        cur = await conn.execute("SELECT COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND uin=? AND type='deduct'", (group_id, uin))
        total_deduct = (await cur.fetchone())[0]
        return {
            "total_add": round(total_add, 2),
            "total_deduct": round(total_deduct, 2)
        }

    # ===== 排行 =====
    async def get_spend_rank(self, group_id, limit=10, since_ts=0):
        """消费排行：按消费总额（deduct）排，可选时间范围"""
        conn = await self._get_conn()
        if since_ts:
            cur = await conn.execute(
                "SELECT uin, SUM(amount) as total FROM bill_log WHERE group_id=? AND type='deduct' AND created_at>=? "
                "GROUP BY uin ORDER BY total DESC LIMIT ?",
                (group_id, since_ts, limit)
            )
        else:
            cur = await conn.execute(
                "SELECT uin, SUM(amount) as total FROM bill_log WHERE group_id=? AND type='deduct' "
                "GROUP BY uin ORDER BY total DESC LIMIT ?",
                (group_id, limit)
            )
        rows = await cur.fetchall()
        return [(str(r[0]), round(r[1], 2)) for r in rows]

    async def get_points_rank(self, group_id, limit=10):
        """积分排行：按当前积分排"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT uin, points FROM points WHERE group_id=? ORDER BY points DESC LIMIT ?",
            (group_id, limit)
        )
        rows = await cur.fetchall()
        return [(str(r[0]), round(r[1], 2)) for r in rows]

    # ===== 经营报表 =====
    async def get_business_report(self, group_id, start_ts, end_ts):
        """经营报表：统计指定时间段内的经营数据（每群独立）"""
        conn = await self._get_conn()
        
        # 充值收入（bill_log type='add'）
        cur = await conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND type='add' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        add_cnt, add_sum = await cur.fetchone()
        
        # 消费支出（bill_log type='deduct'）
        cur = await conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND type='deduct' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        deduct_cnt, deduct_sum = await cur.fetchone()
        
        # 卡密充值（bill_log service 含 '卡密'）
        cur = await conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM bill_log WHERE group_id=? AND type='add' AND service LIKE '%卡密%' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        card_cnt, card_sum = await cur.fetchone()
        
        # 赠送金额（从 service 里解析「送X」部分，非卡密）
        import re as _re
        cur = await conn.execute(
            "SELECT service FROM bill_log WHERE group_id=? AND type='add' AND service LIKE '%送%' AND service NOT LIKE '%卡密%' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        gift_sum = 0.0
        for row in await cur.fetchall():
            m = _re.search(r'送([0-9.]+)', str(row[0] or ''))
            if m:
                try:
                    gift_sum += float(m.group(1))
                except:
                    pass
        gift_sum = round(gift_sum, 2)
        
        # 用户总数 / 有预存用户
        cur = await conn.execute("SELECT COUNT(DISTINCT uin) FROM balances WHERE group_id=?", (group_id,))
        total_users = (await cur.fetchone())[0]
        cur = await conn.execute("SELECT COUNT(DISTINCT uin) FROM balances WHERE group_id=? AND balance>0", (group_id,))
        active_users = (await cur.fetchone())[0]
        
        # 新增用户（本时间段内首次出现的用户）
        cur = await conn.execute(
            "SELECT COUNT(DISTINCT uin) FROM bill_log WHERE group_id=? AND created_at>=? AND created_at<=? AND uin NOT IN "
            "(SELECT DISTINCT uin FROM bill_log WHERE group_id=? AND created_at<?)",
            (group_id, start_ts, end_ts, group_id, start_ts)
        )
        new_users = (await cur.fetchone())[0]
        
        # 会员数据
        cur = await conn.execute(
            "SELECT COUNT(*) FROM member_cards WHERE group_id=? AND expire_at>?",
            (group_id, int(time.time()))
        )
        member_total = (await cur.fetchone())[0]
        cur = await conn.execute(
            "SELECT COUNT(*) FROM member_cards WHERE group_id=? AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        member_new = (await cur.fetchone())[0]
        
        # 积分发放（points_log type='add'）
        cur = await conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM points_log WHERE group_id=? AND type='add' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        pts_cnt, pts_sum = await cur.fetchone()
        
        # 消费送积分
        cur = await conn.execute(
            "SELECT COALESCE(SUM(amount),0) FROM points_log WHERE group_id=? AND type='add' AND remark LIKE '%消费送%' AND created_at>=? AND created_at<=?",
            (group_id, start_ts, end_ts)
        )
        pts_spend = (await cur.fetchone())[0]
        
        return {
            "add_cnt": add_cnt or 0, "add_sum": round(add_sum or 0, 2),
            "deduct_cnt": deduct_cnt or 0, "deduct_sum": round(deduct_sum or 0, 2),
            "card_cnt": card_cnt or 0, "card_sum": round(card_sum or 0, 2),
            "gift_sum": round(gift_sum or 0, 2),
            "total_users": total_users or 0, "active_users": active_users or 0, "new_users": new_users or 0,
            "member_total": member_total or 0, "member_new": member_new or 0,
            "pts_cnt": pts_cnt or 0, "pts_sum": round(pts_sum or 0, 2), "pts_spend": round(pts_spend or 0, 2),
        }

    # ===== 系统运行状态（不暴露后端信息）=====
    async def get_start_time(self):
        """获取系统首次启动时间（没有则记录当前）"""
        conn = await self._get_conn()
        now = int(time.time())
        try:
            cur = await conn.execute("SELECT value FROM system_meta WHERE key='start_time'")
            row = await cur.fetchone()
            if row:
                return int(row[0])
            # 记录首次启动
            await conn.execute("INSERT OR REPLACE INTO system_meta (key, value, updated_at) VALUES ('start_time',?,?)", (str(now), now))
            await conn.commit()
            return now
        finally:
            pass

    async def count_total_users(self):
        """统计累计使用过的用户数（去重所有出现过的QQ）"""
        conn = await self._get_conn()
        try:
            cur = await conn.execute("SELECT COUNT(*) FROM (SELECT DISTINCT uin FROM balances UNION SELECT DISTINCT uin FROM bill_log UNION SELECT DISTINCT uin FROM points UNION SELECT DISTINCT uin FROM member_cards) ")
            return (await cur.fetchone())[0] or 0
        finally:
            pass

    async def get_system_status(self):
        """统计预存系统运行状态（只统计业务数据，不含后端/系统信息）"""
        conn = await self._get_conn()
        now = int(time.time())
        try:
            # 群数量
            cur = await conn.execute("SELECT COUNT(*) FROM group_bind")
            bound_groups = (await cur.fetchone())[0] or 0
            cur = await conn.execute("SELECT COUNT(*) FROM group_auth WHERE status='active' AND expire_at>?", (now,))
            auth_groups = (await cur.fetchone())[0] or 0
            # 用户数量
            cur = await conn.execute("SELECT COUNT(*) FROM (SELECT DISTINCT group_id, uin FROM balances)")
            bal_users = (await cur.fetchone())[0] or 0
            cur = await conn.execute("SELECT COUNT(*) FROM balances WHERE balance>0")
            active_users = (await cur.fetchone())[0] or 0
            # 预存
            cur = await conn.execute("SELECT COALESCE(SUM(balance),0) FROM balances")
            total_balance = (await cur.fetchone())[0] or 0
            # 积分
            cur = await conn.execute("SELECT COUNT(*) FROM points WHERE points>0")
            pts_users = (await cur.fetchone())[0] or 0
            cur = await conn.execute("SELECT COALESCE(SUM(points),0) FROM points")
            total_points = (await cur.fetchone())[0] or 0
            # 会员
            cur = await conn.execute("SELECT COUNT(*) FROM member_cards WHERE expire_at>?", (now,))
            member_cnt = (await cur.fetchone())[0] or 0
            # 卡密
            cur = await conn.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN used=1 THEN 1 ELSE 0 END),0) FROM cards")
            row = await cur.fetchone()
            total_cards = row[0] or 0
            used_cards = row[1] or 0
            # 累计流水
            cur = await conn.execute("SELECT COUNT(*) FROM bill_log")
            bill_total = (await cur.fetchone())[0] or 0
            cur = await conn.execute("SELECT COUNT(*) FROM points_log")
            pts_log_total = (await cur.fetchone())[0] or 0
            # 封禁
            cur = await conn.execute("SELECT COUNT(*) FROM banned_users")
            banned_cnt = (await cur.fetchone())[0] or 0
            # 数据库健康（能连上即正常）
            return {
                "bound_groups": bound_groups,
                "auth_groups": auth_groups,
                "bal_users": bal_users,
                "active_users": active_users,
                "total_balance": round(total_balance, 2),
                "pts_users": pts_users,
                "total_points": round(total_points, 2),
                "member_cnt": member_cnt,
                "total_cards": total_cards,
                "used_cards": used_cards,
                "bill_total": bill_total,
                "pts_log_total": pts_log_total,
                "banned_cnt": banned_cnt,
                "status": "正常",
            }
        except Exception:
            # 查询失败时返回错误状态
            return {
                "status": "异常",
                "bound_groups": 0, "auth_groups": 0,
                "bal_users": 0, "active_users": 0, "total_balance": 0,
                "pts_users": 0, "total_points": 0, "member_cnt": 0,
                "total_cards": 0, "used_cards": 0,
                "bill_total": 0, "pts_log_total": 0, "banned_cnt": 0,
            }

    # 封禁
    async def ban_user(self, group_id, uin, banned_by, origin_id=""):
        """全局封禁用户（跨群生效）。origin_id 为原始标识（openid），防止换绑定绕过"""
        conn = await self._get_conn()
        now = int(time.time())
        # 若已有该 uin 的封禁，保留旧 origin_id；否则用新传入的
        cur = await conn.execute("SELECT origin_id FROM banned_users WHERE uin=?", (uin,))
        row = await cur.fetchone()
        old_origin = str(row[0]) if row and row[0] else ""
        final_origin = origin_id or old_origin
        # 注意：不要用 ON CONFLICT(uin)
        # 老库里的 banned_users 主键是 (group_id, uin)，ON CONFLICT(uin) 会直接报
        # "ON CONFLICT clause does not match any PRIMARY KEY or UNIQUE constraint"
        cur = await conn.execute("SELECT 1 FROM banned_users WHERE uin=?", (uin,))
        if await cur.fetchone():
            await conn.execute(
                "UPDATE banned_users SET group_id=?, origin_id=?, banned_by=?, created_at=? WHERE uin=?",
                (str(group_id), final_origin, banned_by, now, uin))
        else:
            await conn.execute(
                "INSERT INTO banned_users (group_id, uin, origin_id, banned_by, created_at) VALUES (?,?,?,?,?)",
                (str(group_id), uin, final_origin, banned_by, now))
        await conn.commit()

    async def unban_user(self, group_id, uin):
        """全局解封用户"""
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM banned_users WHERE uin=?", (uin,))
        await conn.commit()
        return cur.rowcount > 0

    async def list_banned_users(self):
        """列出所有被全局封禁的用户（含当前绑定QQ）"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT b.uin, b.origin_id, b.banned_by, b.created_at, "
            "(SELECT o.qq FROM openid_bind o WHERE o.openid=b.origin_id) AS current_qq "
            "FROM banned_users b ORDER BY b.created_at DESC"
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ===== 卡密系统（每群独立）=====
    async def create_cards(self, group_id, count, amount, created_by, code_length=12, ctype="balance", days=0):
        """批量生成卡密，返回卡密码列表（大小写混合，位数可配，去重防碰撞）"""
        import string as _string
        import random as _random
        conn = await self._get_conn()
        now = int(time.time())
        codes = []
        length = max(4, min(int(code_length), 64))
        charset = _string.ascii_letters + _string.digits  # 大写+小写+数字
        # 预取已存在的卡密，避免碰撞
        cur = await conn.execute("SELECT code FROM cards")
        existing = {str(r[0]) for r in await cur.fetchall()}
        attempts = 0
        while len(codes) < count and attempts < count * 200:
            code = ''.join(_random.choices(charset, k=length))
            attempts += 1
            if code in existing:
                continue  # 撞了，重新生成
            existing.add(code)
            await conn.execute(
                "INSERT INTO cards (code, group_id, amount, used, created_by, created_at, ctype, days) VALUES (?,?,?,0,?,?,?,?)",
                (code, group_id, amount, created_by, now, ctype, int(days or 0))
            )
            codes.append(code)
        await conn.commit()
        return codes

    async def get_card_info(self, code):
        """查卡密信息（大小写敏感，原样匹配）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM cards WHERE code=?", (code.strip(),))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def use_card(self, code, group_id, uin):
        """使用卡密充值（原子操作，只能本群用、一次性，大小写敏感）"""
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute(
            "UPDATE cards SET used=1, used_by=?, used_at=? WHERE code=? AND used=0 AND (group_id=? OR group_id='')",
            (uin, now, code.strip(), group_id)
        )
        await conn.commit()
        ok = cur.rowcount > 0
        if ok:
            # 通用卡（group_id 为空）被使用后，记下它是在哪个群生效的
            await conn.execute("UPDATE cards SET group_id=? WHERE code=? AND group_id=''", (group_id, code.strip()))
            await conn.commit()
        return ok

    async def list_cards(self, group_id, limit=20):
        """列出群内卡密（含使用状态）"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT * FROM cards WHERE group_id=? ORDER BY created_at DESC LIMIT ?",
            (group_id, limit)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def list_cards_all_groups(self, limit=50):
        """列出通用卡（未绑定群的授权卡）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM cards WHERE group_id='' ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]

    async def count_cards(self, group_id):
        """统计群内卡密（总数/已用/未用）"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT COUNT(*) as total, SUM(CASE WHEN used=1 THEN 1 ELSE 0 END) as used_cnt, "
            "SUM(CASE WHEN used=0 THEN 1 ELSE 0 END) as unused_cnt FROM cards WHERE group_id=?",
            (group_id,)
        )
        row = await cur.fetchone()
        return {"total": row[0] or 0, "used": row[1] or 0, "unused": row[2] or 0}

    async def extend_auth(self, group_id, days):
        """给群授权延长 days 天（已过期则从现在算），返回新的到期时间戳"""
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute("SELECT expire_at FROM group_auth WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        base = row[0] if (row and row[0] > now) else now
        expire = int(base + int(days) * 86400)
        await conn.execute(
            "INSERT INTO group_auth (group_id, expire_at, status, created_at, updated_at) VALUES (?,?,'active',?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET expire_at=?, status='active', updated_at=?",
            (group_id, expire, now, now, expire, now))
        await conn.commit()
        return expire

    async def merge_uin(self, old_uin, new_uin):
        """把 old_uin（如 openid）名下的余额/积分/签到/会员卡 合并到 new_uin（QQ号）名下。
        返回合并的条目数；两边都有记录时相加（会员卡取较晚到期的那张）。"""
        if not old_uin or not new_uin or old_uin == new_uin:
            return 0
        conn = await self._get_conn()
        now = int(time.time())
        moved = 0
        # 预存余额
        cur = await conn.execute("SELECT group_id, balance FROM balances WHERE uin=?", (old_uin,))
        for gid, bal in await cur.fetchall():
            cur2 = await conn.execute("SELECT 1 FROM balances WHERE group_id=? AND uin=?", (gid, new_uin))
            if await cur2.fetchone():
                await conn.execute("UPDATE balances SET balance = balance + ?, updated_at=? WHERE group_id=? AND uin=?",
                                   (bal or 0, now, gid, new_uin))
            else:
                await conn.execute("INSERT INTO balances (group_id,uin,balance,updated_at) VALUES (?,?,?,?)",
                                   (gid, new_uin, bal or 0, now))
            await conn.execute("DELETE FROM balances WHERE group_id=? AND uin=?", (gid, old_uin))
            moved += 1
        # 积分
        cur = await conn.execute("SELECT group_id, points FROM points WHERE uin=?", (old_uin,))
        for gid, pts in await cur.fetchall():
            cur2 = await conn.execute("SELECT 1 FROM points WHERE group_id=? AND uin=?", (gid, new_uin))
            if await cur2.fetchone():
                await conn.execute("UPDATE points SET points = points + ?, updated_at=? WHERE group_id=? AND uin=?",
                                   (pts or 0, now, gid, new_uin))
            else:
                await conn.execute("INSERT INTO points (group_id,uin,points,updated_at) VALUES (?,?,?,?)",
                                   (gid, new_uin, pts or 0, now))
            await conn.execute("DELETE FROM points WHERE group_id=? AND uin=?", (gid, old_uin))
            moved += 1
        # 签到记录
        try:
            cur = await conn.execute("SELECT group_id, last_sign_date, total_days FROM signin_records WHERE uin=?", (old_uin,))
            for gid, last_d, days in await cur.fetchall():
                cur2 = await conn.execute("SELECT 1 FROM signin_records WHERE group_id=? AND uin=?", (gid, new_uin))
                if await cur2.fetchone():
                    await conn.execute("UPDATE signin_records SET total_days = total_days + ? WHERE group_id=? AND uin=?",
                                       (days or 0, gid, new_uin))
                else:
                    await conn.execute("INSERT INTO signin_records (group_id,uin,last_sign_date,total_days) VALUES (?,?,?,?)",
                                       (gid, new_uin, last_d, days or 0))
                await conn.execute("DELETE FROM signin_records WHERE group_id=? AND uin=?", (gid, old_uin))
                moved += 1
        except Exception:
            pass
        # 会员卡（保留到期更晚的）
        try:
            cur = await conn.execute("SELECT group_id, level, expire_at FROM member_cards WHERE uin=?", (old_uin,))
            for gid, lv, exp in await cur.fetchall():
                cur2 = await conn.execute("SELECT expire_at FROM member_cards WHERE group_id=? AND uin=?", (gid, new_uin))
                row2 = await cur2.fetchone()
                if row2 and row2[0] >= (exp or 0):
                    pass
                else:
                    await conn.execute("INSERT INTO member_cards (group_id,uin,level,expire_at,created_at,updated_at) "
                                       "VALUES (?,?,?,?,?,?) ON CONFLICT(group_id,uin) DO UPDATE SET level=?, expire_at=?, updated_at=?",
                                       (gid, new_uin, lv, exp, now, now, lv, exp, now))
                await conn.execute("DELETE FROM member_cards WHERE group_id=? AND uin=?", (gid, old_uin))
                moved += 1
        except Exception:
            pass
        await conn.commit()
        return moved

    async def is_banned(self, group_id, uin, origin_id=""):
        """全局封禁检查（跨群生效）。uin 为绑定QQ，origin_id 为原始标识，任一命中即封禁"""
        conn = await self._get_conn()
        if origin_id:
            cur = await conn.execute("SELECT 1 FROM banned_users WHERE uin=? OR origin_id=?", (uin, origin_id))
        else:
            cur = await conn.execute("SELECT 1 FROM banned_users WHERE uin=?", (uin,))
        return await cur.fetchone() is not None

    # 赠送规则（每个群独立）
    async def add_gift_rule(self, group_id, threshold, gift_amount):
        threshold = round(float(threshold), 2)
        gift_amount = round(float(gift_amount), 2)
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT OR IGNORE INTO gift_rules (group_id, threshold, gift_amount, created_at) VALUES (?,?,?,?)",
            (group_id, threshold, gift_amount, now)
        )
        await conn.commit()

    async def get_gift_rules(self, group_id):
        conn = await self._get_conn()
        cur = await conn.execute("SELECT threshold, gift_amount FROM gift_rules WHERE group_id=? ORDER BY threshold ASC", (group_id,))
        rows = await cur.fetchall()
        return [{"threshold": r[0], "gift": r[1]} for r in rows]

    async def remove_gift_rule(self, group_id, threshold):
        conn = await self._get_conn()
        cur = await conn.execute("DELETE FROM gift_rules WHERE group_id=? AND threshold=?", (group_id, threshold))
        await conn.commit()
        return cur.rowcount > 0

    async def clear_gift_rules(self, group_id):
        conn = await self._get_conn()
        await conn.execute("DELETE FROM gift_rules WHERE group_id=?", (group_id,))
        await conn.commit()

    async def get_best_gift(self, group_id, amount):
        """根据金额获取最优赠送"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT threshold, gift_amount FROM gift_rules WHERE group_id=? AND threshold <= ? ORDER BY gift_amount DESC LIMIT 1", (group_id, amount))
        row = await cur.fetchone()
        if row:
            return round(row[1], 2), f"存{round(row[0], 2):g}送{round(row[1], 2):g}"
        return 0, None

    # ===== 积分系统 =====
    async def get_points(self, group_id, uin):
        """查询用户积分"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT points FROM points WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        return round(row[0], 2) if row else 0.0

    async def add_points(self, group_id, uin, amount, operator_uin="", remark=""):
        """加积分（原子操作）"""
        amount = round(float(amount), 2)
        if amount <= 0:
            return await self.get_points(group_id, uin)
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO points (group_id, uin, points, updated_at) VALUES (?,?,?,?) ON CONFLICT(group_id,uin) DO UPDATE SET points=points+?, updated_at=?",
            (group_id, uin, amount, now, amount, now)
        )
        await conn.commit()
        await self._add_points_log(group_id, uin, "add", amount, operator_uin, remark)
        return await self.get_points(group_id, uin)

    async def deduct_points(self, group_id, uin, amount, operator_uin="", remark=""):
        """扣积分（原子操作，防负数）"""
        amount = round(float(amount), 2)
        if amount <= 0:
            return False, await self.get_points(group_id, uin)
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute(
            "UPDATE points SET points=round(points-?, 2), updated_at=? WHERE group_id=? AND uin=? AND round(points, 2)>=?",
            (amount, now, group_id, uin, amount)
        )
        await conn.commit()
        if cur.rowcount == 0:
            return False, await self.get_points(group_id, uin)
        await self._add_points_log(group_id, uin, "deduct", amount, operator_uin, remark)
        return True, await self.get_points(group_id, uin)

    async def _add_points_log(self, group_id, uin, type_, amount, operator_uin, remark):
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO points_log (group_id, uin, type, amount, operator_uin, remark, created_at) VALUES (?,?,?,?,?,?,?)",
            (group_id, uin, type_, amount, operator_uin, remark, now)
        )
        await conn.commit()

    async def get_points_log(self, group_id, uin="", limit=10):
        """积分流水"""
        conn = await self._get_conn()
        if uin:
            cur = await conn.execute("SELECT * FROM points_log WHERE group_id=? AND uin=? ORDER BY created_at DESC LIMIT ?", (group_id, uin, limit))
        else:
            cur = await conn.execute("SELECT * FROM points_log WHERE group_id=? ORDER BY created_at DESC LIMIT ?", (group_id, limit))
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ===== 签到系统 =====
    async def check_signin(self, group_id, uin):
        """检查今日是否已签到，返回 (是否已签, 连续天数, 总天数)"""
        conn = await self._get_conn()
        today = time.strftime("%Y-%m-%d")
        cur = await conn.execute("SELECT last_sign_date, total_days FROM signin_records WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        if not row:
            return False, 0, 0
        return row[0] == today, 0, row[1]

    async def do_signin(self, group_id, uin):
        """执行签到，返回 (是否新签到, 总天数)"""
        conn = await self._get_conn()
        today = time.strftime("%Y-%m-%d")
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        cur = await conn.execute("SELECT last_sign_date, total_days FROM signin_records WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        if row and row[0] == today:
            return False, row[1]  # 今天已签
        if row:
            new_total = row[1] + 1
        else:
            new_total = 1
        await conn.execute(
            "INSERT INTO signin_records (group_id, uin, last_sign_date, total_days) VALUES (?,?,?,?) ON CONFLICT(group_id,uin) DO UPDATE SET last_sign_date=?, total_days=?",
            (group_id, uin, today, new_total, today, new_total)
        )
        await conn.commit()
        return True, new_total

    # ===== 群积分配置 =====
    async def get_group_points_config(self, group_id):
        """获取群积分配置（返回 consume_ratio / sign_points，可能为 None）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT consume_ratio, sign_points FROM group_points_config WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return {"consume_ratio": None, "sign_points": None}
        return {"consume_ratio": row[0], "sign_points": row[1]}

    async def set_group_consume_ratio(self, group_id, ratio):
        """设置群消费积分比例"""
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_points_config (group_id, consume_ratio, sign_points, updated_at) VALUES (?,?,NULL,?) "
            "ON CONFLICT(group_id) DO UPDATE SET consume_ratio=?, updated_at=?",
            (group_id, ratio, now, ratio, now)
        )
        await conn.commit()

    async def set_group_sign_points(self, group_id, sign_points):
        """设置群签到积分"""
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_points_config (group_id, consume_ratio, sign_points, updated_at) VALUES (?,NULL,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET sign_points=?, updated_at=?",
            (group_id, sign_points, now, sign_points, now)
        )
        await conn.commit()

    # ===== 会员卡系统 =====
    async def get_member_card(self, group_id, uin):
        """查询用户会员卡（未过期才有效）"""
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute("SELECT * FROM member_cards WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        if not row:
            return None
        card = dict(row)
        if card["expire_at"] <= now:
            return None  # 已过期视为无卡
        return card

    async def get_member_card_raw(self, group_id, uin):
        """查询原始记录（含过期卡，用于续卡/提醒）"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT * FROM member_cards WHERE group_id=? AND uin=?", (group_id, uin))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def issue_card(self, group_id, uin, level, days=30):
        """开卡：新卡 = 当前时间 + days 天"""
        conn = await self._get_conn()
        now = int(time.time())
        expire = now + days * 86400
        await conn.execute(
            "INSERT INTO member_cards (group_id, uin, level, expire_at, created_at, updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(group_id,uin) DO UPDATE SET level=?, expire_at=?, updated_at=?",
            (group_id, uin, level, expire, now, now, level, expire, now)
        )
        await conn.commit()
        return expire

    async def renew_card(self, group_id, uin, level, days=30):
        """续卡：在现有到期时间上 + days 天（已过期则从现在算）"""
        conn = await self._get_conn()
        now = int(time.time())
        raw = await self.get_member_card_raw(group_id, uin)
        if raw and raw["expire_at"] > now:
            base = raw["expire_at"]
        else:
            base = now
        new_expire = base + days * 86400
        await conn.execute(
            "INSERT INTO member_cards (group_id, uin, level, expire_at, created_at, updated_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(group_id,uin) DO UPDATE SET level=?, expire_at=?, updated_at=?",
            (group_id, uin, level, new_expire, now, now, level, new_expire, now)
        )
        await conn.commit()
        return new_expire

    async def revoke_card(self, group_id, uin):
        """取消会员卡（删除记录，含已过期卡）。成功返回被取消的卡信息 dict，无卡返回 None"""
        conn = await self._get_conn()
        raw = await self.get_member_card_raw(group_id, uin)
        if not raw:
            return None
        await conn.execute("DELETE FROM member_cards WHERE group_id=? AND uin=?", (group_id, uin))
        await conn.commit()
        return raw

    async def revoke_all_cards(self, group_id):
        """取消本群全部会员卡，返回取消数量"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT COUNT(*) FROM member_cards WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        cnt = row[0] if row else 0
        if cnt:
            await conn.execute("DELETE FROM member_cards WHERE group_id=?", (group_id,))
            await conn.commit()
        return cnt

    # ===== 一键清空预存 =====
    async def get_group_balance_summary(self, group_id):
        """返回本群 (用户数, 预存合计)"""
        conn = await self._get_conn()
        cur = await conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(balance),0) FROM balances WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return 0, 0.0
        return row[0], round(float(row[1] or 0), 2)

    async def clear_group_balances(self, group_id):
        """清空本群所有用户预存（归零，保留用户档案与账单），返回 (人数, 原余额合计)"""
        conn = await self._get_conn()
        cnt, total = await self.get_group_balance_summary(group_id)
        if cnt:
            now = int(time.time())
            await conn.execute("UPDATE balances SET balance=0, updated_at=? WHERE group_id=?", (now, group_id))
            await conn.commit()
        return cnt, total

    async def clear_group_all(self, group_id):
        """彻底清空本群所有预存业务数据（复用过期清理），返回清理项数"""
        return await self.cleanup_expired_group(group_id)

    async def get_member_level(self, group_id, uin):
        """获取有效会员等级（无卡/过期返回 None）"""
        card = await self.get_member_card(group_id, uin)
        return card["level"] if card else None

    async def list_expiring_members(self, group_id, hours=24):
        """列出即将到期（N小时内）的会员，用于提醒"""
        conn = await self._get_conn()
        now = int(time.time())
        deadline = now + hours * 3600
        cur = await conn.execute(
            "SELECT * FROM member_cards WHERE group_id=? AND expire_at>? AND expire_at<=?",
            (group_id, now, deadline)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def list_active_members(self, group_id):
        """列出群内所有有效会员，按到期时间排序（即将到期的在前）"""
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute(
            "SELECT * FROM member_cards WHERE group_id=? AND expire_at>? ORDER BY expire_at ASC",
            (group_id, now)
        )
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def count_active_members(self, group_id):
        """统计群内有效会员数量"""
        conn = await self._get_conn()
        now = int(time.time())
        cur = await conn.execute(
            "SELECT COUNT(*) FROM member_cards WHERE group_id=? AND expire_at>?",
            (group_id, now)
        )
        row = await cur.fetchone()
        return row[0] if row else 0

    async def set_group_card_prices(self, group_id, prices):
        """设置群会员卡价格，prices 为 dict {level: price}"""
        import json
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_card_prices (group_id, prices, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET prices=?, updated_at=?",
            (group_id, json.dumps(prices, ensure_ascii=False), now, json.dumps(prices, ensure_ascii=False), now)
        )
        await conn.commit()

    async def get_group_card_prices(self, group_id):
        """获取群会员卡价格 dict"""
        import json
        conn = await self._get_conn()
        cur = await conn.execute("SELECT prices FROM group_card_prices WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return {}
        try:
            return json.loads(row[0])
        except:
            return {}

    # ===== 群功能开关 =====
    async def get_group_features(self, group_id):
        """获取群功能开关: {points: bool, member: bool}，默认全关"""
        conn = await self._get_conn()
        cur = await conn.execute("SELECT points_enabled, member_enabled FROM group_feature_switches WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return {"points": False, "member": False}
        return {"points": bool(row[0]), "member": bool(row[1])}

    async def set_points_enabled(self, group_id, enabled):
        """开启/关闭群积分功能"""
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_feature_switches (group_id, points_enabled, member_enabled, updated_at) VALUES (?,?,0,?) "
            "ON CONFLICT(group_id) DO UPDATE SET points_enabled=?, updated_at=?",
            (group_id, 1 if enabled else 0, now, 1 if enabled else 0, now)
        )
        await conn.commit()

    async def set_member_enabled(self, group_id, enabled):
        """开启/关闭群会员卡功能"""
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_feature_switches (group_id, points_enabled, member_enabled, updated_at) VALUES (?,0,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET member_enabled=?, updated_at=?",
            (group_id, 1 if enabled else 0, now, 1 if enabled else 0, now)
        )
        await conn.commit()

    # ===== 群等级配置（等级名+折扣，每群独立）=====
    async def get_group_levels(self, group_id):
        """获取群等级配置 dict {等级名: 折扣}，无配置返回 {}"""
        import json
        conn = await self._get_conn()
        cur = await conn.execute("SELECT levels FROM group_level_config WHERE group_id=?", (group_id,))
        row = await cur.fetchone()
        if not row:
            return {}
        try:
            return json.loads(row[0])
        except:
            return {}

    async def set_group_levels(self, group_id, levels):
        """保存群等级配置 dict {等级名: 折扣}"""
        import json
        conn = await self._get_conn()
        now = int(time.time())
        await conn.execute(
            "INSERT INTO group_level_config (group_id, levels, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(group_id) DO UPDATE SET levels=?, updated_at=?",
            (group_id, json.dumps(levels, ensure_ascii=False), now, json.dumps(levels, ensure_ascii=False), now)
        )
        await conn.commit()

    # ===== 自动清理（授权过期超N天）=====
    async def cleanup_expired_group(self, group_id):
        """清理指定群的所有业务数据（预存/账单/积分/会员/赠送/绑定/配置/封禁），返回清理项数"""
        conn = await self._get_conn()
        total = 0
        tables = [
            ("balances", "group_id"),
            ("bill_log", "group_id"),
            ("points", "group_id"),
            ("points_log", "group_id"),
            ("signin_records", "group_id"),
            ("member_cards", "group_id"),
            ("gift_rules", "group_id"),
            ("operation_log", "group_id"),
            # banned_users 是全局封禁，不随群清理
            # group_bind 群绑定保留（续费后无需重新绑定）
            ("group_agents", "group_id"),
            ("group_auth", "group_id"),
            ("group_points_config", "group_id"),
            ("group_card_prices", "group_id"),
            ("group_level_config", "group_id"),
            ("group_feature_switches", "group_id"),
        ]
        for tbl, col in tables:
            try:
                cur = await conn.execute(f"DELETE FROM {tbl} WHERE {col}=?", (group_id,))
                total += cur.rowcount
            except:
                pass
        # 注意：openid_bind 是用户维度的，不随群清理
        await conn.commit()
        return total

    async def get_expired_groups(self, grace_days):
        """找出授权过期超过 grace_days 天的群（返回 [(group_id, expire_at)]）"""
        conn = await self._get_conn()
        now = int(time.time())
        threshold = now - grace_days * 86400
        cur = await conn.execute(
            "SELECT group_id, expire_at FROM group_auth WHERE status='active' AND expire_at<=?",
            (threshold,)
        )
        rows = await cur.fetchall()
        return [(str(r[0]), r[1]) for r in rows]
