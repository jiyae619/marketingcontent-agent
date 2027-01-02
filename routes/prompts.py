"""The writing instructions for each platform."""

import hashlib
import os

from . import voice

VALID_PLATFORMS = ['linkedin', 'instagram', 'circle', 'kakaotalk', 'whatsapp', 'x']


def prompt_hash(channel_template: str) -> str:
    """Version fingerprint of a channel prompt template.

    Computed from the raw `## AI Prompt` slice BEFORE voice injection, so it
    identifies the channel template independent of per-user voice (which is
    tracked separately by voice_version).
    """
    return hashlib.sha256(channel_template.encode('utf-8')).hexdigest()[:12]


def load_prompt_from_md(platform):
    """Extract AI Prompt section from markdown file"""
    md_path = f'docs/{platform}.md'

    if not os.path.exists(md_path):
        raise FileNotFoundError(f'Documentation file not found: {md_path}')

    with open(md_path, 'r', encoding='utf-8') as f:
        content = f.read()

    # Extract content between "## AI Prompt" and next "##"
    start_marker = '## AI Prompt'
    start_idx = content.find(start_marker)

    if start_idx == -1:
        raise ValueError(f'AI Prompt section not found in {md_path}')

    # Find the start of the prompt content (after the header)
    prompt_start = start_idx + len(start_marker)

    # Find the next "##" header
    next_header_idx = content.find('\n##', prompt_start)

    if next_header_idx == -1:
        # No next header, take until end of file
        prompt_content = content[prompt_start:]
    else:
        prompt_content = content[prompt_start:next_header_idx]

    # Clean up the prompt (remove leading/trailing whitespace)
    prompt = prompt_content.strip()

    return prompt


def show(req):
    """GET /api/prompts/<platform>"""
    platform = req.path.split('/')[-1]

    if platform not in VALID_PLATFORMS:
        req.send_json(404, {'error': f'Invalid platform. Must be one of: {", ".join(VALID_PLATFORMS)}'})
        return

    try:
        prompt = load_prompt_from_md(platform)
        prompt = voice.with_examples(platform, prompt)
        req.send_json(200, {'platform': platform, 'prompt': prompt})
    except Exception as e:
        req.send_json(500, {'error': f'Failed to load prompt: {str(e)}'})
