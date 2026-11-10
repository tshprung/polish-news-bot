"""Record provider-reported token counts without article text or credentials."""
import logging

log = logging.getLogger(__name__)


def chat_completion(client, *, stage, **kwargs):
    response = client.chat.completions.create(**kwargs)
    usage = getattr(response, 'usage', None)
    prompt = getattr(usage, 'prompt_tokens', None)
    output = getattr(usage, 'completion_tokens', None)
    if type(prompt) is int and type(output) is int:
        details = getattr(usage, 'prompt_tokens_details', None)
        cached = getattr(details, 'cached_tokens', 0)
        cached = cached if type(cached) is int else 0
        log.info('API usage: stage=%s model=%s input_tokens=%d cached_input_tokens=%d output_tokens=%d',
                 stage, kwargs.get('model'), prompt, cached, output)
    return response
