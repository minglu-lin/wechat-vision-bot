"""OpenAI-only routing. Retired settings are inspected only by the explicit migration."""
import re
from urllib.parse import urlsplit

TERRA = "gpt-6.1-terra"
SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
CHAT = "https://api.openai.com/v1/chat/completions"
RESPONSES = "https://api.openai.com/v1/responses"
IMAGES = "https://api.openai.com/v1/images/generations"
IMAGE_MODELS = ("gpt-image-1", "gpt-image-1-mini", "gpt-image-1.5", "gpt-image-2")

_RETIRED = re.compile(
    r"^\s*(?:请|麻烦|帮我)?\s*(?:使用|调用|用|切(?:换)?(?:到|至|成)?|换(?:成|到)?|走|指定|/)\s*"
    r"(?:gemini|谷歌模型|carbon|argon|hydro(?:gen)?|kimi|luna)(?![a-z])", re.I)


def retired_command(text):
    return bool(_RETIRED.match(text or ""))


def window_model(cfg):
    return SOL if cfg.get("ocr_model") == SOL else TERRA


def image_model(cfg):
    model = cfg.get("image_model")
    return model if model in IMAGE_MODELS else ASTRA


def allowed(model, url):
    if url == IMAGES:
        return model in IMAGE_MODELS
    return url in (CHAT, RESPONSES) and model in (TERRA, SOL, ASTRA)


def google_key(value):
    return str(value or "").strip().startswith(("AIza", "AQ."))


def migrate(settings):
    cfg = dict(settings)
    for field in ("gemini_api_key", "gemini_api_keys", "gemini_base_url", "gemini_model",
                  "google_gemini_api_key"):
        cfg.pop(field, None)
    if google_key(cfg.get("api_key")):
        cfg.pop("api_key")
    if urlsplit(str(cfg.get("base_url", ""))).hostname == "generativelanguage.googleapis.com":
        cfg.pop("base_url")
    if str(cfg.get("model", "")).lower().startswith("gemini"):
        cfg.pop("model")
    for field in ("openai_api_key", "gpt_api_key"):
        if google_key(cfg.get(field)):
            cfg.pop(field)
    if isinstance(cfg.get("openai_api_keys"), list):
        cfg["openai_api_keys"] = [v for v in cfg["openai_api_keys"]
                                  if not google_key(v.get("key") if isinstance(v, dict) else v)]
    cfg.update(ocr_provider="openai", ocr_model=window_model(cfg), gpt_think_model=ASTRA,
               image_model=image_model(cfg), openai_base_url=CHAT)
    return cfg
