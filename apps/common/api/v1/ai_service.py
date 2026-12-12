"""
Server-Side Google Gemini AI Proxy & Subscription Entitlement Service.

Keeps GEMINI_API_KEY strictly on the backend server (.env), enforces server-side
subscription entitlements and rate quotas, and proxies chat reply / brand pitch
generation requests cleanly to Google Gemini Flash with graceful local fallback.
"""

import json
import urllib.error
import urllib.request
from datetime import date
from typing import Any, Dict, List, Optional

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import PermissionDenied


FREE_DAILY_AI_LIMIT = 10

SYSTEM_INSTRUCTION = (
    "You are an elite AI Business Partner and Communication Assistant for top social media "
    "content creators on Influencers.com. Write natural, courteous, high-converting messages to brands. "
    "Rules: 1) Sound warm and human, never robotic. 2) Directly address what the brand asked. "
    "3) Blend any casual greeting or creator cue smoothly. 4) Output ONLY the message text ready to send."
)


def check_and_consume_ai_quota(user, *, consume: bool = True) -> Dict[str, Any]:
    """
    Verify user's subscription entitlement and optionally consume one AI credit if on the Free tier.

    :param user: Authenticated Django User instance.
    :param consume: When True, increments the daily Free-tier usage counter.
    :return: Dictionary describing entitlement status {'is_pro': bool, 'remaining': int | None}.
    :raises PermissionDenied: If Free tier user has exhausted their daily AI quota.
    """
    from apps.billing.models import Subscription, SubscriptionStatus

    # Step 1: Check for an active paid subscription on the server (never trust client flags)
    active_sub = (
        Subscription.objects.select_related('plan')
        .filter(
            user=user,
            status__in=[SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING],
            is_deleted=False,
        )
        .first()
    )
    is_pro = bool(active_sub and active_sub.plan and active_sub.plan.price_cents > 0)

    if is_pro:
        return {'is_pro': True, 'remaining': None}

    # Step 2: Enforce server-side daily trial quota for Free tier users
    today_key = f"ai_free_quota:{user.id}:{date.today().isoformat()}"
    used = cache.get(today_key, 0)
    if used >= FREE_DAILY_AI_LIMIT:
        raise PermissionDenied(
            f"Daily free AI quota ({FREE_DAILY_AI_LIMIT} requests) reached. "
            "Upgrade to Pro Creator for unlimited Google Gemini AI."
        )

    if consume:
        cache.set(today_key, used + 1, timeout=86400)
        return {'is_pro': False, 'remaining': max(0, FREE_DAILY_AI_LIMIT - (used + 1))}
    return {'is_pro': False, 'remaining': max(0, FREE_DAILY_AI_LIMIT - used)}


def _call_gemini_flash(prompt: str, max_tokens: int = 350, temperature: float = 0.7) -> Optional[str]:
    """
    Invoke Google Gemini 1.5 Flash REST API using the server-side GEMINI_API_KEY.

    :param prompt: Complete structured text prompt.
    :param max_tokens: Maximum output token limit.
    :param temperature: Sampling temperature.
    :return: Generated text string or None if unconfigured/failed.
    """
    api_key = getattr(settings, 'GEMINI_API_KEY', '') or ''
    api_key = api_key.strip()
    if not api_key or 'your-api-key' in api_key.lower():
        return None

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"gemini-1.5-flash:generateContent?key={api_key}"
    )
    payload = json.dumps({
        'contents': [{'parts': [{'text': prompt}]}],
        'generationConfig': {
            'temperature': temperature,
            'maxOutputTokens': max_tokens,
        },
    }).encode('utf-8')

    req = urllib.request.Request(
        url,
        data=payload,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            candidates = data.get('candidates') or []
            if not candidates:
                return None
            parts = candidates[0].get('content', {}).get('parts') or []
            if not parts:
                return None
            text = (parts[0].get('text') or '').strip()
            return text.strip('"\'') if text else None
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError, KeyError, TimeoutError):
        return None


def _fallback_chat_reply(brand_name: str, last_brand_message: str, creator_cue: str) -> str:
    """
    Deterministic, natural fallback reply builder when GEMINI_API_KEY is not configured.

    :param brand_name: Counterparty brand name.
    :param last_brand_message: Latest brand message body.
    :param creator_cue: Rough creator note or greeting.
    :return: Polished response string.
    """
    brand = (brand_name or 'Brand').strip()
    cue = (creator_cue or '').strip()
    lower = cue.lower()

    if any(k in lower for k in ('how are you', 'how r u', 'good morning', 'good afternoon', 'hello')) or lower in ('hi', 'hey') or lower.startswith('hey '):
        if any(k in (last_brand_message or '').lower() for k in ('date', 'upload', 'draft', 'when')):
            return (
                f"Hi {brand} Team! Hope you're doing great and having a productive week! "
                "Regarding the next draft upload: I am wrapping up the final edits and color grade, "
                "and will share the revised cut by Friday afternoon for your review."
            )
        return (
            f"Hi {brand} Team! Hope you're doing well and having a wonderful week! "
            "I'm making solid progress on our deliverables and excited to share updates shortly."
        )

    if cue:
        formatted_cue = cue[0].upper() + cue[1:]
        return (
            f"Hi {brand} Team! {formatted_cue}. "
            "Please let me know if this works for your schedule!"
        )

    return (
        f"Hi {brand} Team! Thank you for following up. I am reviewing your note and will "
        "get back with the milestone update shortly."
    )


def generate_chat_reply_service(
    *,
    user,
    brand_name: str,
    campaign_name: str = '',
    last_brand_message: str = '',
    creator_cue: str = '',
    chat_history: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Generate a polished, context-aware chat reply via server-side Gemini proxy or fallback.

    :param user: Authenticated creator/user requesting AI assistance.
    :param brand_name: Target brand display name.
    :param campaign_name: Campaign title context.
    :param last_brand_message: Latest message from brand.
    :param creator_cue: Rough creator cue to blend into the response.
    :param chat_history: Recent conversation message dictionaries.
    :return: Dictionary with 'text', 'provider', 'is_pro', and 'remaining_credits'.
    :raises PermissionDenied: If Free tier daily quota is exhausted.
    """
    # Step 1: Verify quota without deducting before Gemini succeeds
    quota = check_and_consume_ai_quota(user, consume=False)

    # Step 2: Build compact prompt context
    history_lines = []
    for item in (chat_history or [])[-4:]:
        speaker = 'Creator (You)' if item.get('isMe') else f"Brand ({brand_name})"
        body = str(item.get('body', ''))[:300]
        history_lines.append(f'{speaker}: "{body}"')

    prompt = (
        f"{SYSTEM_INSTRUCTION}\n\n"
        f"CONTEXT:\nBrand: {brand_name}\nCampaign: {campaign_name or 'Brand Collaboration'}\n"
        + (f"Recent History:\n" + "\n".join(history_lines) + "\n" if history_lines else "")
        + f'Latest Message from Brand: "{last_brand_message or "No prior message"}"\n'
        + (
            f'Creator rough cue/note: "{creator_cue}"\n'
            if creator_cue
            else "Creator wants a helpful, courteous reply addressing the brand's latest question.\n"
        )
        + f"TASK: Write the exact reply the creator should send to {brand_name}."
    )

    # Step 3: Call Gemini Flash if configured on server; only deduct credit upon real Gemini output
    gemini_text = _call_gemini_flash(prompt, max_tokens=350, temperature=0.7)
    if gemini_text:
        quota = check_and_consume_ai_quota(user, consume=True)
        return {
            'text': gemini_text,
            'provider': 'gemini',
            'is_pro': quota['is_pro'],
            'remaining_credits': quota['remaining'],
        }

    return {
        'text': _fallback_chat_reply(brand_name, last_brand_message, creator_cue),
        'provider': 'server-fallback',
        'is_pro': quota['is_pro'],
        'remaining_credits': quota['remaining'],
    }


def generate_brand_pitch_service(
    *,
    user,
    brand_name: str,
    industry: str,
    creator_niche: str,
    creator_handle: str,
    pitch_format: str = 'DM',
    tone: str = 'creative',
) -> Dict[str, Any]:
    """
    Generate a tailored brand outreach pitch via server-side Gemini proxy or template fallback.

    :param user: Authenticated creator requesting pitch generation.
    :param brand_name: Target brand name.
    :param industry: Brand vertical / industry.
    :param creator_niche: Creator niche summary.
    :param creator_handle: Creator social handle.
    :param pitch_format: 'DM', 'EMAIL', or 'RATE_CARD'.
    :param tone: 'creative', 'roi', or 'concise'.
    :return: Dictionary with 'text', 'provider', 'is_pro', and 'remaining_credits'.
    :raises PermissionDenied: If Free tier daily quota is exhausted.
    """
    # Step 1: Verify quota without deducting before Gemini succeeds
    quota = check_and_consume_ai_quota(user, consume=False)

    prompt = (
        f"{SYSTEM_INSTRUCTION}\n\n"
        f"TASK: Write a high-converting {pitch_format} pitch for creator {creator_handle} "
        f"(Niche: {creator_niche}) pitching {brand_name} ({industry}). "
        f"Tone: {tone}. Output ONLY the pitch text."
    )

    gemini_text = _call_gemini_flash(prompt, max_tokens=450, temperature=0.75)
    if gemini_text:
        quota = check_and_consume_ai_quota(user, consume=True)
        return {
            'text': gemini_text,
            'provider': 'gemini',
            'is_pro': quota['is_pro'],
            'remaining_credits': quota['remaining'],
        }

    fallback = (
        f"Hi {brand_name} Team! I'm {creator_handle}, a {creator_niche} creator. "
        f"I love what your team is building in {industry} and would love to pitch a creative "
        f"content partnership tailored for high audience retention. Can I share a quick concept?"
    )
    return {
        'text': fallback,
        'provider': 'server-fallback',
        'is_pro': quota['is_pro'],
        'remaining_credits': quota['remaining'],
    }

