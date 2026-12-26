import json

import httpx
import pytest
from groq import Groq

from services.llm_service import LLMService


@pytest.mark.parametrize("model, max_tokens, effort", [
    ("openai/gpt-oss-120b", 2000, "low"),
    ("some-other-model", 500, None),
])
def test_token_limit_leaves_room_for_reasoning(model, max_tokens, effort):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        answer = '{"text": 0.4, "audio": 0.3, "video": 0.3}'
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 1, "model": model,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": answer}}],
        })

    service = LLMService()
    service.model = model
    service.client = Groq(api_key="fake", http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    weights = service.determine_weights_from_job_description("d", "t", [], has_coding=False)

    assert weights["text"] == 0.4
    assert (sent[0]["model"], sent[0]["max_tokens"], sent[0].get("reasoning_effort")) == (model, max_tokens, effort)
