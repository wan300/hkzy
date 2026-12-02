"""Short conversational turns that do not require looking up business data."""

import re

from .planner import Plan

DEFINITIONS = {
    "商解完成率": "商解完成率 = 商业解决方案产品线的已计收收入 ÷ 同期商解专项目标 × 100%。",
    "完成率": "商业完成率 = 同期已计收收入 ÷ 商业目标 × 100%。跨经营单元汇总时，先分别加总收入与目标，再相除。目标为零时完成率无定义。",
    "目标缺口": "目标缺口 = 商业目标 − 同期已计收收入。正值表示尚未达标，负值表示超额。",
    "同比": "同比变化率 =（本期值 − 上年同期值）÷ 上年同期值 × 100%。缺少基期或基期为零时无法计算。",
    "环比": "环比变化率 =（本期值 − 上一期值）÷ 上一期值 × 100%。上一期随问题的月份或季度确定。",
    "收入": "本项目的收入口径是已计收收入。销售额对应合同金额，回款对应实际已收款项。",
    "销售额": "销售额按合同金额统计；收入按已计收收入统计，两者可以属于不同确认期间。",
    "占比": "占比 = 某组指标值 ÷ 本次筛选范围内的指标总额 × 100%。更改数据源或筛选条件会改变分母。",
}


RANK = r"(?:刚才|其中|上表中)?(?:哪个|哪一个|谁)(?:单元|经营单元|产品线)?(?:最高|最低|最多|最少)(?:呢)?"


def conversation_reply(question, previous, pending_rank=None):
    q = re.sub(r"[\s，,。！？!?、：:]", "", question.lower())
    q = re.sub(r"^(?:请问|请教一下|麻烦问一下|我想了解一下)", "", q)
    q = re.sub(r"(?:吗|呢)$", "", q) if q != "在吗" else q
    if re.fullmatch(
        r"(?:你好呀?|您好|嗨|哈[啰喽罗]|在吗|早上好|下午好|晚上好|hello|hi|hey)+", q
    ):
        return "你好！我可以帮你查收入、目标达成和商机，也可以解释指标口径。你想先看哪一项？"
    if re.fullmatch(r"(?:谢谢(?:你)?|多谢|感谢|好的|明白了|再见)", q):
        return "很高兴帮到你。还有经营数据或指标口径想了解时，可以接着问。"
    if re.fullmatch(
        r"(?:你好|您好)?(?:你是谁|(?:请)?介绍一下(?:你自己|自己|这个助手)|(?:你|这个助手)?(?:能|可以|会)(?:帮我)?(?:做|查|回答)什么(?:问题)?|(?:你|这里|这个助手)(?:有|支持)(?:什么|哪些)功能|(?:怎么|如何)(?:用|使用)(?:你|这个助手|这个平台)?|使用帮助|帮助)",
        q,
    ):
        return "我可以按经营单元、产品线或行业分析收入，比较目标达成情况，也能筛选商机项目。查具体数值时请勾选相关台账；也可以直接问“完成率怎么算”。"
    q = (
        q.replace("达成率", "完成率")
        .replace("商业完成率", "完成率")
        .replace("目标差距", "目标缺口")
    )
    for metric, definition in DEFINITIONS.items():
        if re.fullmatch(
            rf"(?:请)?(?:解释(?:一下)?|什么是|如何计算|怎么计算|怎么算){metric}(?:的(?:含义|口径))?|{metric}(?:是)?(?:的)?(?:什么(?:意思|含义)?|怎么算(?:的)?|怎么计算(?:的)?|如何计算|计算(?:公式|口径)|公式|口径)(?:是什么)?",
            q,
        ):
            return definition
    metrics = (previous or {}).get("stats", [])
    if pending_rank and metrics:
        requested = re.sub(r"^(?:按|看|比较)", "", q)
        matching = [s for s in metrics if requested and requested in s["column"]]
        if len(matching) == 1:
            q = pending_rank
            metrics = matching
    if re.fullmatch(RANK, q):
        if not previous or not metrics:
            return "你想比较哪个指标、哪组对象和哪个期间？例如“2026 年哪个经营单元收入最高”。"
        if len(metrics) != 1:
            names = "、".join(s["column"].split("_")[0] for s in metrics)
            return f"上轮结果包含{names}。你希望按哪一列比较？"
        col = '"' + metrics[0]["column"].replace('"', '""') + '"'
        extreme = "MAX" if re.search("最高|最多", q) else "MIN"
        return Plan(
            f"WITH prior AS ({previous['sql']}) SELECT * FROM prior WHERE {col}=(SELECT {extreme}({col}) FROM prior)",
            "在上轮查询范围内重新取数，保留达到该指标极值的所有记录。",
        )
    return None
