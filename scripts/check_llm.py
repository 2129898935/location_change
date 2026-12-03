"""快速连通性测试：验证 .env 中的硅基流动 API Key 与 Qwen3 JSON 输出是否正常。"""

import json
import sys
from pathlib import Path

from openai import OpenAI

# 确保项目根目录在 sys.path 中
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.settings import get_settings


def main() -> None:
    cfg = get_settings()
    if not cfg.llm_api_key or cfg.llm_api_key.startswith("sk-your-"):
        print("[ERROR] 请先复制 .env.example 为 .env，并填入真实的 LLM_API_KEY。")
        sys.exit(1)

    print(f"Base URL : {cfg.llm_base_url}")
    print(f"Model    : {cfg.llm_model}")
    print(f"Thinking : {cfg.llm_enable_thinking}")
    print("正在发送测试请求...")

    client = OpenAI(
        api_key=cfg.llm_api_key,
        base_url=cfg.llm_base_url,
        timeout=cfg.llm_timeout_sec,
        max_retries=cfg.llm_max_retries,
    )

    extra_body = {"enable_thinking": cfg.llm_enable_thinking}
    resp = client.chat.completions.create(
        model=cfg.llm_model,
        temperature=cfg.llm_temperature,
        response_format={"type": "json_object"},
        extra_body=extra_body,
        messages=[
            {
                "role": "system",
                "content": "你是行政区划抽取助手，请严格输出 JSON，包含 status 和 message 两个字段。",
            },
            {
                "role": "user",
                "content": "请返回 status='ok' 以及一句简短中文确认消息。",
            },
        ],
    )

    content = resp.choices[0].message.content or ""
    parsed = json.loads(content)
    print("[OK] API 连通成功，返回 JSON：")
    print(json.dumps(parsed, ensure_ascii=False, indent=2))
    if resp.usage:
        print(
            f"[Usage] prompt_tokens={resp.usage.prompt_tokens}, "
            f"completion_tokens={resp.usage.completion_tokens}"
        )


if __name__ == "__main__":
    main()
