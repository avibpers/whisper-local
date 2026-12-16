# llm/transports/codex.py
# The ChatGPT subscription through the Codex backend: OpenAI's Responses API
# at chatgpt.com/backend-api/codex/responses. It only answers streamed
# (`stream: true`, `store: false`), so the answer is always read as server-sent
# events. System messages become `instructions`; the rest become `input`.
# Ported from BaileysWhatsAPP providers/codex/{index,sse}.ts.

import json
import uuid

from .. import http
from ..images import data_urls
from ..sse import iter_events
from ..types import ProviderError
from .chat_completions import with_json_instruction

DEFAULT_INSTRUCTIONS = 'You are a helpful assistant.'


# Chat messages → (instructions, input) for the Responses API. A message with
# pictures becomes input_text plus one input_image each.
def to_responses_input(messages: list) -> tuple:
    instructions, items = [], []
    for m in messages:
        content = str(m.get('content') or '')
        if m.get('role') == 'system':
            instructions.append(content)
        elif m.get('images'):
            items.append({'role': m.get('role') or 'user', 'content': [
                {'type': 'input_text', 'text': content},
                *({'type': 'input_image', 'image_url': url} for url in data_urls(m))]})
        else:
            items.append({'role': m.get('role') or 'user', 'content': content})
    return '\n\n'.join(instructions) or DEFAULT_INSTRUCTIONS, items


# `web`: the model may search the web (the Responses API's own web_search
# tool; it decides when). Measured on the ChatGPT login, 2026-11-19: a
# weather question answered from the web in 3.7 s, 0.4 s more than without.
def complete(base_url: str, headers: dict, model: str, messages: list, json_mode=None,
             on_text=None, timeout: float = 60, web: bool = False):
    if json_mode:
        # No JSON mode on this surface.
        messages = with_json_instruction(messages)
    instructions, items = to_responses_input(messages)
    payload = {'model': model, 'instructions': instructions, 'input': items, 'stream': True, 'store': False}
    if web:
        payload['tools'] = [{'type': 'web_search'}]
    hdrs = {**headers, 'openai-beta': 'responses=experimental', 'session_id': str(uuid.uuid4())}
    searches = []
    with http.post_stream(f"{base_url.rstrip('/')}/responses", payload, hdrs, timeout) as resp:
        answer = parse_stream(iter_events(resp), on_text, searches)
    # Allowed to search: whether it did, as a fourth item (llm._answer).
    return (*answer, bool(searches)) if web else answer


# Reads the event stream to the end. Text arrives as output_text deltas; the
# final `response.completed` carries usage and the whole output, used when no
# delta came through. A `response.failed` or `error` event raises.
# `searches`: gets one item per web search the model made (a
# `web_search_call` event or output item).
def parse_stream(events, on_text=None, searches: list = None) -> tuple:
    parts, usage, failure = [], {}, None
    for event, data in events:
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        kind = obj.get('type') or event or ''
        if searches is not None and (kind.startswith('response.web_search_call')
                                     or (obj.get('item') or {}).get('type') == 'web_search_call'):
            searches.append(kind)
        if kind == 'response.output_text.delta' and isinstance(obj.get('delta'), str):
            parts.append(obj['delta'])
            if on_text:
                on_text(obj['delta'])
        elif kind == 'response.completed':
            response = obj.get('response') or {}
            usage = response.get('usage') or {}
            if searches is not None:
                searches.extend(item for item in response.get('output') or []
                                if isinstance(item, dict) and item.get('type') == 'web_search_call')
            if not parts:
                for item in response.get('output') or []:
                    if item.get('type') == 'message':
                        for piece in item.get('content') or []:
                            if piece.get('text'):
                                parts.append(piece['text'])
                if parts and on_text:
                    on_text(''.join(parts))
        elif kind in ('response.failed', 'error'):
            failure = (obj.get('response') or {}).get('error') or obj.get('error') or obj
    if failure:
        message = failure.get('message') if isinstance(failure, dict) else str(failure)
        raise ProviderError(f"Codex: {message or json.dumps(failure)[:200]}")
    return ''.join(parts), int(usage.get('input_tokens') or 0), int(usage.get('output_tokens') or 0)


# GET {base}/models?client_version=… → [{id, label}]. Rows hidden from pickers
# (`visibility: hide`) are left out.
def list_models(base_url: str, headers: dict, client_version: str, timeout: float = 15) -> list:
    data = http.get_json(f"{base_url.rstrip('/')}/models?client_version={client_version}", headers, timeout)
    out = []
    for row in data.get('models') or []:
        slug = row.get('slug') or row.get('id')
        if slug and row.get('visibility', 'list') in ('', 'list', None):
            out.append({'id': slug, 'label': row.get('display_name') or slug})
    return out
