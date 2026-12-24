"""Eligibility for protected engine capacity, independent of caller identity."""

# Only these controls have known effects on the text reaching the engine.
# New capabilities remain on general capacity until their costs are understood.
_FIELDS = frozenset({
    "model", "messages", "temperature", "max_tokens", "stream", "n", "best_of",
    "chat_template_kwargs", "continue_final_message", "add_generation_prompt",
    "logprobs", "top_logprobs", "priority", "structured_outputs",
    "harmony_urgency", "harmony_max_wait_s", "harmony_prefer", "harmony_requires", "harmony_regions",
})
_MAX_TEXT_BYTES = 8192


def _simple_chat(body):
    if not isinstance(body, dict) or len(body) > len(_FIELDS) or body.keys() - _FIELDS:
        return False
    if body.get("stream", False) is not False:
        return False
    if any(type(body.get(k, 1)) is not int or body.get(k, 1) != 1 for k in ("n", "best_of")):
        return False
    limit = body.get("max_tokens")
    if type(limit) is not int or not 1 <= limit <= 256:
        return False
    if any(type(body.get(k, False)) is not bool for k in
           ("logprobs", "continue_final_message", "add_generation_prompt")):
        return False
    count = body.get("top_logprobs", 0)
    if type(count) is not int or not 0 <= count <= 20:
        return False
    temperature = body.get("temperature", 0)
    if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
        return False
    if type(body.get("priority", 0)) is not int or not isinstance(body.get("model", ""), str):
        return False
    template = body.get("chat_template_kwargs", {})
    if not isinstance(template, dict) or len(template) > 1 or template.keys() - {"enable_thinking"}:
        return False
    if type(template.get("enable_thinking", False)) is not bool:
        return False
    if "structured_outputs" in body:
        structured = body["structured_outputs"]
        if not isinstance(structured, dict) or len(structured) != 1:
            return False
        choices = structured.get("choice")
        if not isinstance(choices, list) or not 1 <= len(choices) <= 20:
            return False
        if any(not isinstance(t, str) or not 1 <= len(t) <= 32 for t in choices):
            return False
    return True


def bounded_text(body):
    """Only for chat/completions. Streams, tools, images and unknown shapes are ordinary work."""
    if not _simple_chat(body):
        return False
    messages = body.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 32:
        return False
    remaining = _MAX_TEXT_BYTES
    for msg in messages:
        if not isinstance(msg, dict) or len(msg) != 2 or msg.get("role") not in ("system", "user", "assistant"):
            return False
        text = msg.get("content")
        if not isinstance(text, str) or len(text) > remaining:
            return False
        try:
            remaining -= len(text.encode("utf-8"))
        except UnicodeEncodeError:
            return False
        if remaining < 0:
            return False
    return remaining < _MAX_TEXT_BYTES
