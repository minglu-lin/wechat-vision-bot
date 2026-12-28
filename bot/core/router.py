"""Three-stage quota-aware task router and Sol->Astra runtime escalation skill.

Stage 1: Piggyback zero-cost semantic triage (`task_kind`, `difficulty`) from the
         already-running Vision OCR pass (`gpt-6.1-terra`), adding 0 extra HTTP requests.
Stage 2: Combine visual triage with structural signals (attachments, images, cards, URLs,
         code/math patterns, and key-pool health) into L1_BANTER / L2_INVESTIGATOR / L3_DEEP,
         preserving fixed prompt prefixes so OpenAI Prompt Caching hits consistently.
Stage 3: Provide `escalate_to_astra` virtual skill to L2 (`gpt-6.2-sol`) turns so ambiguous,
         conflicting, or unexpectedly deep questions seamlessly hand off gathered evidence
         to `gpt-6.3-astra` without repeating paid searches.
"""
import os
import re
import sqlite3
from typing import Callable, Dict, Optional

from .policy import ASTRA, SOL, retired_command

TASK_KINDS = ("banter", "lookup", "research", "reasoning", "media_gen")
DIFFICULTIES = ("low", "medium", "high")

ESCALATE_TOOL_NAME = "escalate_to_astra"
ESCALATE_TOOL_DEF = {
    "type": "function",
    "function": {
        "name": ESCALATE_TOOL_NAME,
        "description": (
            "高难度任务上报升级技能：当你（当前轻量先锋模型）在首轮检索或审题后发现问题涉及多源数据矛盾、"
            "复杂金融/宏观/政经因果链深度推演、高难代码/数学推导，或需要顶配推理模型做最终综合裁决时调用。"
            "系统会保留你本轮已抓取的全部搜索与网页证据，无缝移交顶配模型 gpt-6.3-astra 完成最终回答。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "简要说明升级原因（如：多方数据冲突需深度交叉核验 / 涉及复杂宏观量化推演）",
                },
                "focus": {
                    "type": "string",
                    "description": "可选：交接给顶配模型重点攻克的核心疑点或计算目标",
                },
            },
            "required": ["reason"],
        },
    },
}

DEEP_REASONING_PATTERNS = (
    r"(?:写一段?|编写|实现|手写|设计)(?:个|一个)?(?:代码|程序|脚本|算法|函数|类|模块)",
    r"(?:代码|程序|算法)(?:重构|优化|调试|排查|分析|实现)",
    r"(?:leetcode|动态规划|二叉树|红黑树|快速排序|递归|贪心|图论)",
    r"(?:数学证明|公式推导|求导|微积分|拉格朗日|矩阵|线性代数|特征值|傅里叶|偏微分)",
    r"(?:深度思考|深度分析|底层原理|架构设计|形式化验证|博弈论|深度解读|底层逻辑|推演|深度拆解|估值模型|因果链|多空博弈)",
    r"(?:蒙特卡洛|回归分析|概率模拟|irr|内部收益率|柱状图|饼图|散点图|热力图|函数曲线|复利曲线)",
)

EXPLICIT_ASTRA_RE = re.compile(r"(?:\bgpt\b|6\.3\s*astra|astra\s*模型|用\s*astra\b)", re.I)
EXPLICIT_SOL_RE = re.compile(r"(?:6\.2\s*sol|sol\s*模型|用\s*sol\b)", re.I)

CREATIVE_IMAGE_RE = re.compile(
    r"(?:画一[张幅个]|生成一[张幅个]|帮我画|文生图|重绘|改图|把背景换|风格迁移|重新生成一[张幅])",
    re.I,
)

SWALLOWED_INQUIRY_RE = re.compile(
    r"(?:被吞|被夹|吞掉|吞了|屏蔽了|消息呢|消息在哪|回复呢|怎么不回|怎么没回|挂了吗|被ban|装死|看不见你发|发一下\s*box)",
    re.I,
)

# Any cue that could plausibly benefit from search, live feeds, maps, finance, images, or utilities
NEEDS_TOOLS_RE = re.compile(
    r"[?？]|"
    r"(?:什么|怎么|如何|为什么|为啥|多少|几个|哪[里家个位年天]|是谁|谁是|是不是|有没有|能不能|真假|真的吗|"
    r"搜|查|检索|核实|求证|出处|新闻|最新|最近|今天|昨天|今年|刚刚|实时|快讯|电报|热搜|"
    r"价格|定价|多少钱|收费|汇率|股价|行情|走势|大盘|涨|跌|财报|估值|赔率|预测|概率|加息|降息|"
    r"天气|气温|下雨|推荐|好吃|餐馆|美食|商场|买衣服|攀岩|健身|酒吧|博物馆|地铁|公交|路线|怎么走|"
    r"画|生图|照片|图片|壁纸|表情包|截图|走势图|曲线|"
    r"计算|算一下|算算|求一下|骰子|硬币|抽签|随机|"
    r"\bip\b|归属地|github|arxiv|论文|维基|百科|polymarket|reddit|bilibili|b站|油管|youtube|视频|"
    r"柱状图|饼图|散点图|图表|复利|房贷|贷款|利率|模拟|统计|"
    r"总结|分析|解读|评价|对比|区别|展开|细说|详细)",
    re.I,
)

CODE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".cpp", ".c", ".h", ".java", ".sql", ".sh"}


def normalize_triage(triage_info: Optional[dict]) -> Dict[str, str]:
    """Validate optional piggybacked triage fields from Vision OCR."""
    if not isinstance(triage_info, dict):
        return {}
    out: Dict[str, str] = {}
    kind = str(triage_info.get("task_kind") or "").strip().lower()
    diff = str(triage_info.get("difficulty") or "").strip().lower()
    if kind in TASK_KINDS:
        out["task_kind"] = kind
    if diff in DIFFICULTIES:
        out["difficulty"] = diff
    return out


def strip_mentions(text: str) -> str:
    s = (text or "").strip()
    s = re.sub(r"^(?:@(?:AIbot|Albot|aibot|bot|微信小号)\b[\s,，:：]*|(?:AIbot|Albot|aibot|bot)\b[\s,，:：]+)+", "", s, flags=re.I)
    s = re.sub(r"(?:\s*@(?:AIbot|Albot|aibot|bot|微信小号)\b)+$", "", s, flags=re.I)
    return s.strip()


class TaskRouter:
    """Quota-aware router separating L1 banter, L2 tool investigation, and L3 deep reasoning."""

    @classmethod
    def route(
        cls,
        content: str,
        *,
        cfg: dict,
        quote_info: dict = None,
        image_info: dict = None,
        file_info: dict = None,
        card_info: dict = None,
        triage_info: dict = None,
        store=None,
        get_keys_fn: Optional[Callable] = None,
        log_fn: Optional[Callable] = None,
    ) -> dict:
        raw_text = (content or "").strip()
        clean_text = strip_mentions(raw_text)
        lower_text = clean_text.lower()

        if retired_command(clean_text):
            return {
                "provider": "disabled",
                "model": "",
                "reasoning_effort": "low",
                "reason": "指定模型已停用",
                "tier": "DISABLED",
                "use_tools": False,
                "max_tool_rounds": 0,
                "allow_escalate": False,
            }

        triage = normalize_triage(triage_info)
        t_kind = triage.get("task_kind", "")
        t_diff = triage.get("difficulty", "")

        has_img = bool(image_info and image_info.get("has_image"))
        has_file = bool(file_info and (file_info.get("has_file") or file_info.get("file_name") or file_info.get("file_content")))
        has_card = bool(card_info and (card_info.get("is_card") or card_info.get("title") or card_info.get("url")))
        quoted_text = str((quote_info or {}).get("quoted_content") or "").strip() if isinstance(quote_info, dict) and quote_info.get("has_quote") else ""
        has_url = bool(re.search(r"https?://", raw_text, re.I) or re.search(r"https?://", quoted_text, re.I))

        has_code_file = False
        if file_info and file_info.get("file_name"):
            f_ext = os.path.splitext(str(file_info["file_name"]))[1].lower()
            has_code_file = f_ext in CODE_EXTENSIONS

        deep_code = has_code_file and any(
            kw in lower_text for kw in ("debug", "排查", "报错", "重构", "优化", "实现", "分析", "为什么", "bug")
        )
        deep_pattern = any(re.search(p, lower_text) for p in DEEP_REASONING_PATTERNS)
        explicit_astra = bool(EXPLICIT_ASTRA_RE.search(lower_text))
        explicit_sol = bool(EXPLICIT_SOL_RE.search(lower_text)) and not explicit_astra
        deep = bool(deep_code or deep_pattern or t_diff == "high" or t_kind == "reasoning")

        sol_keys = get_keys_fn(model=SOL) if get_keys_fn else ["default"]
        astra_keys = get_keys_fn(model=ASTRA) if get_keys_fn else ["default"]

        astra_slow = False
        astra_reserved = False
        if store is not None:
            try:
                astra_slow = bool(store.congested(ASTRA, cfg.get("route_slow_ms", 30000)))
            except sqlite3.Error:
                if log_fn:
                    log_fn("拥堵统计不可用，保持默认健康状态")
        if get_keys_fn is not None:
            astra_reserved = len(astra_keys) <= int(cfg.get("reserve_openai_keys", 0) or 0)

        # 0. Explicit operator disable of adaptive_routing -> keep legacy Astra-all behavior
        if not cfg.get("adaptive_routing", True):
            return {
                "provider": "openai",
                "model": ASTRA,
                "reasoning_effort": "medium" if deep else "low",
                "reason": "固定主模型策略 · " + ("深度推理" if deep else "图文理解" if has_img else "常规对话"),
                "tier": "L3_DEEP",
                "use_tools": True,
                "max_tool_rounds": 4 if deep else 3,
                "allow_escalate": False,
            }

        # 1. Explicit user model selection in prompt
        if explicit_sol and sol_keys:
            return {
                "provider": "openai",
                "model": SOL,
                "reasoning_effort": "medium" if deep else "low",
                "reason": "用户指定 Sol 模型",
                "tier": "L2_INVESTIGATOR",
                "use_tools": True,
                "max_tool_rounds": 3,
                "allow_escalate": False,
            }
        if explicit_astra:
            return {
                "provider": "openai",
                "model": ASTRA if (astra_keys or not sol_keys) else SOL,
                "reasoning_effort": "medium" if deep else "low",
                "reason": "用户指定主模型" if (astra_keys or not sol_keys) else "主模型无可用密钥 · 降级 Sol",
                "tier": "L3_DEEP",
                "use_tools": True,
                "max_tool_rounds": 4,
                "allow_escalate": False,
            }

        # 2. L3_DEEP: High-difficulty reasoning, coding/math, visual analysis, attachments, or AI drawing
        creative_img = bool(t_kind == "media_gen" or CREATIVE_IMAGE_RE.search(clean_text))
        if deep or has_img or has_file or creative_img:
            # If Astra is unavailable (or congested/reserved on non-deep file/creative turns), fall back to Sol
            if (not astra_keys or (not deep and not has_img and (astra_slow or astra_reserved))) and sol_keys:
                why = "主模型无可用密钥" if not astra_keys else ("响应缓慢" if astra_slow else "保留可用密钥")
                return {
                    "provider": "openai",
                    "model": SOL,
                    "reasoning_effort": "medium" if deep else "low",
                    "reason": f"复杂任务分流 Sol · {why}",
                    "tier": "L2_INVESTIGATOR",
                    "use_tools": True,
                    "max_tool_rounds": 3,
                    "allow_escalate": False,
                }
            label = (
                "深度推理攻坚" if deep
                else "多模态看图精读" if has_img
                else "文档附件精读" if has_file
                else "多模态创作"
            )
            return {
                "provider": "openai",
                "model": ASTRA,
                "reasoning_effort": "medium" if deep else "low",
                "reason": f"L3 高阶路由 · {label}",
                "tier": "L3_DEEP",
                "use_tools": True,
                "max_tool_rounds": 4 if (deep or has_file) else 3,
                "allow_escalate": False,
            }

        # 3. Quota-saving Sol tiers (L1_BANTER & L2_INVESTIGATOR) when Sol keys exist
        if not sol_keys:
            return {
                "provider": "openai",
                "model": ASTRA,
                "reasoning_effort": "low",
                "reason": "Sol 无可用密钥 · 回退 Astra",
                "tier": "L3_DEEP",
                "use_tools": True,
                "max_tool_rounds": 3,
                "allow_escalate": False,
            }

        is_swallowed = bool(SWALLOWED_INQUIRY_RE.search(clean_text))
        quote_has_media = bool(quoted_text and re.search(r"《|🔗|http|分享文章卡片|\[图片\]|\[文件", quoted_text, re.I))
        needs_tools = bool(
            has_card
            or has_url
            or is_swallowed
            or quote_has_media
            or t_kind in ("lookup", "research", "media_gen")
            or t_diff == "medium"
            or NEEDS_TOOLS_RE.search(clean_text)
            or len(clean_text) > 42
        )

        if not needs_tools:
            return {
                "provider": "openai",
                "model": SOL,
                "reasoning_effort": "low",
                "reason": "L1 轻骑兵分流 · 群聊闲聊免工具直出",
                "tier": "L1_BANTER",
                "use_tools": False,
                "max_tool_rounds": 0,
                "allow_escalate": False,
            }

        can_escalate = bool(astra_keys and not astra_slow and not astra_reserved)
        effort = "medium" if (t_kind == "research" or t_diff == "medium") else "low"
        sub_reason = "多步联网调查" if t_kind == "research" else ("网页卡片阅读" if (has_card or has_url) else "常规检索与工具")
        if astra_slow or astra_reserved:
            sub_reason += " · " + ("主模型缓慢" if astra_slow else "保留主密钥")
        return {
            "provider": "openai",
            "model": SOL,
            "reasoning_effort": effort,
            "reason": f"L2 先锋调查员 · {sub_reason}",
            "tier": "L2_INVESTIGATOR",
            "use_tools": True,
            "max_tool_rounds": 3,
            "allow_escalate": can_escalate,
        }
