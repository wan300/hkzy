import json
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
UNITS = [
    "北京代表处",
    "上海代表处",
    "深圳代表处",
    "浙江代表处",
    "江苏代表处",
    "山东代表处",
    "广州代表处",
    "川藏代表处",
    "福建代表处",
    "新疆代表处",
    "辽宁办事处",
    "江西办事处",
    "安徽办事处",
    "陕西办事处",
    "山西代表处",
    "湖北办事处",
    "云南办事处",
    "内蒙古办事处",
    "渠道部",
    "泛政府系统部",
    "金融系统部",
]
INDUSTRIES = [
    "大企业",
    "安平",
    "金融",
    "数字政府",
    "互联网",
    "智能制造",
    "交通",
    "医疗",
    "通装",
    "教育",
    "油气矿山",
    "电力",
    "分销/ISV",
    "JDJG",
]
LINES = ["通用计算", "智能计算", "商业解决方案"]
PRODUCTS = [
    ["920", "920X", "AT3500 G3"],
    ["910C", "卡多多", "AT800 3000"],
    ["天擎", "液冷", "R5300 G5"],
]
SOURCES = {
    "sales_ledger": "商业市场台账",
    "ppl_projects": "PPL明细台账",
    "business_goals": "整体目标台账",
    "report_attainment": "整体达成",
    "report_products": "产品分析",
    "report_solution": "商解专项",
    "report_industry": "行业达成",
    "report_units": "重点单元",
}
DEFAULTS = {
    "greeting": True,
    "suggest": True,
    "tts": True,
    "stt": True,
    "model": True,
    "hot": True,
    "threshold": 3,
    "intro": "欢迎使用智能AI问数，您可以向我咨询经营数据、报表分析相关问题。",
    "starters": [
        "2026年各经营单元的收入和完成率分别是多少？",
        "各产品线收入占比",
        "目前有多少高风险项目？列出名称和金额",
    ],
}
PRESETS = [
    ("GPT-4o", "gpt-4o", "https://api.openai.com/v1"),
    ("GPT-4o-mini", "gpt-4o-mini", "https://api.openai.com/v1"),
    ("Claude Sonnet 4.6", "claude-sonnet-4-6", "https://api.anthropic.com/v1"),
    ("DeepSeek-V3", "deepseek-chat", "https://api.deepseek.com/v1"),
    (
        "Qwen2.5-72B",
        "qwen2.5-72b-instruct",
        "https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    ("GLM-4-Plus", "glm-4-plus", "https://open.bigmodel.cn/api/paas/v4"),
    ("Moonshot-v1", "moonshot-v1-8k", "https://api.moonshot.cn/v1"),
]


def now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def uid():
    return uuid4().hex


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False)


def question_key(question):
    text = unicodedata.normalize("NFKC", question).casefold()
    text = re.sub(r"[\s，,。！？!?、：:]+", "", text)
    text = re.sub(r"^(请问|请帮我查一下|帮我查一下|请查询)", "", text)
    return text.replace("已计收收入", "收入").replace("达成率", "完成率")


def data_dir():
    return Path(os.environ.get("QA_DATA_DIR", ROOT.parent / "data")).resolve()


@contextmanager
def database(readonly=False):
    path = data_dir() / "wenshu.sqlite3"
    con = sqlite3.connect(
        path.as_uri() + "?mode=ro" if readonly else str(path), uri=readonly, timeout=10
    )
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        with con:
            yield con
    finally:
        con.close()


def config(con):
    return {
        row[0]: json.loads(row[1])
        for row in con.execute("SELECT config_key,config_value_json FROM app_configs")
    }


def initialize():
    data_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(data_dir() / "wenshu.sqlite3", os.O_CREAT | os.O_RDWR, 0o600))
    with database() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(
            "BEGIN IMMEDIATE;\n" + (ROOT / "schema.sql").read_text(encoding="utf8")
        )
        if "request_hash" not in {
            r[1] for r in con.execute("PRAGMA table_info(qa_requests)")
        }:
            con.execute("ALTER TABLE qa_requests ADD COLUMN request_hash TEXT")
        columns = {row[1] for row in con.execute("PRAGMA table_info(qa_feedbacks)")}
        for name, definition in [
            ("category", "TEXT DEFAULT '数据异常'"),
            ("answer_version", "INTEGER"),
        ]:
            if name not in columns:
                con.execute(f"ALTER TABLE qa_feedbacks ADD COLUMN {name} {definition}")
        if "basis" not in {r[1] for r in con.execute("PRAGMA table_info(qa_examples)")}:
            con.execute("ALTER TABLE qa_examples RENAME TO prior_examples")
            con.execute(
                "CREATE TABLE IF NOT EXISTS qa_examples(question TEXT NOT NULL, sql TEXT NOT NULL, logic TEXT NOT NULL, scope TEXT NOT NULL, basis INTEGER, PRIMARY KEY(question,scope));"
            )
            for row in con.execute("SELECT * FROM prior_examples"):
                con.execute(
                    "INSERT INTO qa_examples VALUES(?,?,?,?,NULL)",
                    (
                        row["question"],
                        row["sql"],
                        row["logic"],
                        dumps(sorted(json.loads(row["scope"]))),
                    ),
                )
            con.execute("DROP TABLE prior_examples")
        # Normalize the pre-upgrade counters once, preserving meaningful historical frequency.
        if con.execute("PRAGMA user_version").fetchone()[0] < 1:
            from .conversation import conversation_reply

            rows = con.execute(
                "SELECT * FROM qa_query_stats ORDER BY last_asked_at"
            ).fetchall()
            con.execute("DELETE FROM qa_query_stats")
            for r in rows:
                if isinstance(conversation_reply(r["display_question"], None), str):
                    continue
                con.execute(
                    """INSERT INTO qa_query_stats VALUES(?,?,?,?) ON CONFLICT(normalized_question)
                    DO UPDATE SET ask_count=ask_count+excluded.ask_count,display_question=excluded.display_question,last_asked_at=excluded.last_asked_at""",
                    (
                        question_key(r["display_question"]),
                        r["display_question"],
                        r["ask_count"],
                        r["last_asked_at"],
                    ),
                )
            con.execute("PRAGMA user_version=1")
        # Existing single-user data belongs to the historical demo administrator.
        if con.execute("PRAGMA user_version").fetchone()[0] < 2:
            for table, columns, key in [
                (
                    "qa_favorites",
                    "question_text TEXT, created_at TEXT",
                    "question_text",
                ),
                (
                    "qa_pins",
                    "question TEXT, scope TEXT, headline TEXT, saved_at TEXT",
                    "question,scope",
                ),
                (
                    "qa_query_stats",
                    "normalized_question TEXT, display_question TEXT, ask_count INTEGER, last_asked_at TEXT",
                    "normalized_question",
                ),
                (
                    "qa_requests",
                    "id TEXT, session_id TEXT, canceled INTEGER DEFAULT 0, request_hash TEXT",
                    "id",
                ),
            ]:
                if "owner" in {
                    r[1] for r in con.execute(f"PRAGMA table_info({table})")
                }:
                    continue
                fields = ",".join(field.split()[0] for field in columns.split(","))
                con.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy")
                con.execute(
                    f"CREATE TABLE {table} ({columns}, owner TEXT NOT NULL, PRIMARY KEY(owner,{key}))"
                )
                con.execute(
                    f"INSERT INTO {table} SELECT {fields},'管理员' FROM {table}_legacy"
                )
                con.execute(f"DROP TABLE {table}_legacy")
            # Retain the old examples for inspection. Their author was never authenticated.
            con.execute(
                "CREATE TABLE qa_examples_pre_auth AS SELECT * FROM qa_examples"
            )
            con.execute("DELETE FROM qa_examples")
            con.execute("PRAGMA user_version=2")
        request_columns = {r[1] for r in con.execute("PRAGMA table_info(qa_requests)")}
        for name, kind in (("attempt", "TEXT"), ("expires_at", "REAL")):
            if name not in request_columns:
                con.execute(f"ALTER TABLE qa_requests ADD COLUMN {name} {kind}")
        con.executemany(
            "INSERT OR IGNORE INTO app_configs VALUES(?,?,?)",
            [(k, dumps(v), now()) for k, v in DEFAULTS.items()],
        )
        if not con.execute("SELECT 1 FROM llm_models LIMIT 1").fetchone():
            con.execute(
                "INSERT INTO llm_models VALUES(?,?,?,?,?,?,?,?)",
                ("local", "本地演示引擎", "", "", "local", 1, 1, now()),
            )
            for name, model, url in PRESETS:
                con.execute(
                    "INSERT INTO llm_models VALUES(?,?,?,?,?,?,?,?)",
                    (model, name, url, "", model, 1, 0, now()),
                )
        con.execute("""UPDATE llm_models SET base_url='https://api.anthropic.com/v1',model_name='claude-sonnet-4-6',
            name=CASE WHEN EXISTS(SELECT 1 FROM llm_models WHERE name='Claude Sonnet 4.6') THEN name ELSE 'Claude Sonnet 4.6' END
            WHERE id='claude-3-5-sonnet-latest' AND is_default=1 AND model_name='claude-3-5-sonnet-latest'
            AND base_url IN ('','https://api.anthropic.com/v1') AND api_key_encrypted=''""")
        if not con.execute("SELECT 1 FROM sales_ledger LIMIT 1").fetchone():
            seed_business(con)


def seed_business(con):
    provinces = [
        "北京",
        "上海",
        "广东",
        "浙江",
        "江苏",
        "山东",
        "广东",
        "四川",
        "福建",
        "新疆",
        "辽宁",
        "江西",
        "安徽",
        "陕西",
        "山西",
        "湖北",
        "云南",
        "内蒙古",
        "全国",
        "全国",
        "全国",
    ]
    for year in (2025, 2026):
        for i, unit in enumerate(UNITS):
            target = 8000 + 253 * i + (year - 2025) * 300
            con.execute(
                "INSERT INTO business_goals VALUES(?,?,?,?,?,?)",
                (
                    unit,
                    year,
                    target,
                    round(target * 0.24, 2),
                    round(target * 0.8, 2),
                    f"{year}-12-31",
                ),
            )
            for month in range(1, 13):
                for line, name in enumerate(LINES):
                    n = (i + month + line * 3) % 14
                    industry = INDUSTRIES[n]
                    category = "政企" if n in (0, 1, 3, 6, 7, 8, 9, 13) else "商业"
                    growth = (
                        1
                        if year == 2025
                        else (0.62 if i % 6 == 0 else 1.12 + (i % 4) * 0.04)
                    )
                    amount = round(
                        (160 + (i * 71 + month * 27 + line * 55) % 380) * growth, 2
                    )
                    revenue = round(amount * (0.68 + month * 0.012), 2)
                    paid = round(revenue * 0.79, 2)
                    model = PRODUCTS[line][(month + i) % 3]
                    customer = f"{provinces[i]}{industry}示范客户{month:02}"
                    code = f"{year}-{i:02}-{month:02}-{line}"
                    date = f"{year}-{month:02}-15"
                    con.execute(
                        "INSERT INTO sales_ledger VALUES(" + ",".join("?" * 19) + ")",
                        (
                            code,
                            date,
                            year,
                            "华科销售有限公司",
                            "中国区",
                            unit,
                            provinces[i],
                            category,
                            industry,
                            name,
                            model,
                            customer,
                            1 + (month * i + line) % 30,
                            amount,
                            revenue,
                            paid,
                            round(revenue - paid, 2),
                            (month - 1) // 3 + 1,
                            month,
                        ),
                    )
                    if month in (3, 9):
                        risk = ["低风险", "中风险", "高风险"][(i + line + month) % 3]
                        stage = ["商机", "方案", "投标", "商务", "签约", "交付"][
                            (i + line + month) % 6
                        ]
                        con.execute(
                            "INSERT INTO ppl_projects VALUES("
                            + ",".join("?" * 20)
                            + ")",
                            (
                                code,
                                customer + name + "项目",
                                unit,
                                category,
                                industry,
                                f"负责人{i + 1:02}",
                                customer,
                                name,
                                model,
                                5 + line,
                                amount,
                                round(amount / 1.13, 2),
                                date[:7],
                                risk,
                                "低风险",
                                risk,
                                risk,
                                stage,
                                int(stage in ("签约", "交付")),
                                f"{stage}阶段，正在跟踪交付窗口与客户预算。",
                            ),
                        )


if __name__ == "__main__":
    initialize()
    print(data_dir() / "wenshu.sqlite3")
