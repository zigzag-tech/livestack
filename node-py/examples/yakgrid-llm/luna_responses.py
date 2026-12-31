"""Chat ↔ stateless Responses for GPT-6 Luna. Only pass caller-defined functions."""
from credit_ledger import LUNA


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(part, dict) and part.get("type") == "text"
                                         for part in content):
        return "".join(part["text"] for part in content)
    raise ValueError("unsupported message content")


def request_body(chat, limit):
    items = []
    for message in chat["messages"]:
        role = message["role"]
        content = message.get("content")
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                          "output": _text(content)})
            continue
        if role not in ("system", "developer", "user", "assistant"):
            raise ValueError("unsupported message role")
        if content is not None:
            items.append({"role": role, "content": _text(content)})
        for call in message.get("tool_calls") or []:
            func = call["function"]
            items.append({"type": "function_call", "call_id": call["id"],
                          "name": func["name"], "arguments": func["arguments"]})
    body = {"model": LUNA, "input": items, "max_output_tokens": limit,
            "reasoning": {"effort": "max"}, "store": False}
    if chat.get("tools"):
        # Never accept a provider-hosted tool or its billing options through a nested field.
        body["tools"] = [
            {"type": "function", "strict": False, **{k: t["function"][k]
              for k in ("name", "description", "parameters", "strict") if k in t["function"]}}
            for t in chat["tools"]
        ]
        choice = chat.get("tool_choice", "auto")
        if isinstance(choice, dict):
            choice = {"type": "function", "name": choice["function"]["name"]}
        body["tool_choice"] = choice
        if "parallel_tool_calls" in chat:
            body["parallel_tool_calls"] = chat["parallel_tool_calls"]
    fmt = chat.get("response_format")
    if fmt:
        if fmt["type"] == "json_schema":
            fmt = {"type": "json_schema", "strict": False, **fmt["json_schema"]}
        body["text"] = {"format": fmt}
    return body


def chat_reply(response):
    texts = []
    calls = []
    for item in response["output"]:
        if item["type"] == "message":
            texts.extend(part["text"] for part in item["content"] if part["type"] == "output_text")
        elif item["type"] == "function_call":
            calls.append({"id": item["call_id"], "type": "function",
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
    message = {"role": "assistant", "content": "".join(texts) or None}
    if calls:
        message["tool_calls"] = calls
    reason = "tool_calls" if calls else "stop"
    if response["status"] != "completed":
        reason = "length"
    usage = response["usage"]
    return {"id": response["id"], "object": "chat.completion", "created": response["created_at"],
            "model": response["model"], "choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": {"prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"],
                      "total_tokens": usage["total_tokens"],
                      "prompt_tokens_details": usage.get("input_tokens_details", {}),
                      "completion_tokens_details": usage.get("output_tokens_details", {})}}
